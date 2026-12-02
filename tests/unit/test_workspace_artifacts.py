import base64
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from chatcopilot.agent.mcp.tool_wrapper import _wrap_remote_tool
from chatcopilot.agent.mcp.stateless import _serialize_stateless_result
from chatcopilot.agent.tools.builtin.workspace import artifacts
from chatcopilot.agent.tools.builtin.workspace_tools import TOOLS
from chatcopilot.agent.tools.executor import ToolExecutor
from chatcopilot.botspec import load_botspec
from chatcopilot.botspec.mcp import load_mcp_server_configs
from chatcopilot.contracts.execution_scope import ExecutionScope
from chatcopilot.contracts.tools import tool_access_allowed
from chatcopilot.core import public_download
from chatcopilot.core.workspace_runtime import Workspace
from chatcopilot.core.workspace_runtime.service import MiddlewareWorkspaceService
from chatcopilot.evals.image_delivery_fixture import ImageDeliveryFixture
from tests.unit.test_mcp_image_results import PNG, raw_result


@pytest.fixture
def service(tmp_path):
    ws = Workspace(root=tmp_path / "shared", chat_kind="group", chat_id="room",
                   user_id="owner", scope="group_shared").ensure()
    private = tmp_path / "actor"
    private.mkdir(mode=0o700)
    return MiddlewareWorkspaceService(workspace=ws, workspace_root=tmp_path, runtime_state_root=private,
                                      execution_scope=ExecutionScope((ws.root,), (ws.root,)))


def test_public_file_is_published_only_after_verification(service, monkeypatch):
    data = b"resource\x00bytes"
    args = {"url": "https://example.org/file", "filename": "资料.zip", "sha256": sha256(data).hexdigest()}
    executor = ToolExecutor(list(TOOLS), workspace_service=service, caller_role_hint="owner")
    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "fetch_public_bytes", lambda *a, **kw: pytest.fail("unexpected network access"))
        denied = executor.execute("download_resource", args, role="user")
        assert denied.error_code == "tool_permission_denied"
        for unsafe in ("../file", "C:\\file", ".env", "file:stream", "NUL.txt"):
            assert not executor.execute("download_resource", {**args, "filename": unsafe}).ok
    monkeypatch.setattr(artifacts, "fetch_public_bytes", lambda *a, **kw: (data, "application/octet-stream"))
    assert not executor.execute("download_resource", {**args, "sha256": "0" * 64}).ok
    assert not list(service.workspace.downloads.iterdir())
    result = executor.execute("download_resource", args)
    assert result.ok and result.data == {"size_bytes": len(data), "path": "downloads/资料.zip", "sha256": args["sha256"]}
    path = Path(result.outputs[0])
    path.write_bytes(b"keep")
    assert not executor.execute("download_resource", args).ok
    assert path.read_bytes() == b"keep"
    executor.close()


def test_linked_download_directory_is_denied_before_fetch(service, tmp_path, monkeypatch):
    outside = tmp_path / "other"
    outside.mkdir()
    service.workspace.downloads.rmdir()
    service.workspace.downloads.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(artifacts, "fetch_public_bytes", lambda *a, **kw: pytest.fail("unexpected network access"))
    executor = ToolExecutor(list(TOOLS), workspace_service=service, caller_role_hint="owner")
    assert not executor.execute("download_resource", {"url": "https://example.org/", "filename": "a.txt"}).ok
    assert not list(outside.iterdir())
    executor.close()


@pytest.mark.parametrize("status,announced", [(206, "3"), (200, "8")])
def test_partial_response_cannot_be_published(service, monkeypatch, status, announced):
    body = BytesIO(b"abc")
    response = SimpleNamespace(status=status, read1=body.read1, getheader={"Content-Length": announced}.get)
    connection = SimpleNamespace(sock=None, request=lambda *a, **kw: None,
                                 getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(public_download, "_resolve_dns", lambda *a: [(None, None, None, None, ("93.184.216.34", 443))])
    monkeypatch.setattr(public_download, "_PinnedHTTPSConnection", lambda *a: connection)
    executor = ToolExecutor(list(TOOLS), workspace_service=service, caller_role_hint="owner")
    result = executor.execute("download_resource", {"url": "https://example.org/file", "filename": "a.bin"})
    assert not result.ok and not list(service.workspace.downloads.iterdir())
    executor.close()


@pytest.fixture
def qq_delivery(tmp_path, service):
    declaration = {"channel_kind": "group", "external_fixtures": {"delivery": "acknowledged"}}
    with ImageDeliveryFixture(tmp_path, service.workspace, declaration) as delivery:
        yield delivery


def test_qq_catalog_and_actor_scoped_screenshot_export(service, monkeypatch, qq_delivery):
    spec = load_botspec(Path(__file__).resolve().parents[2] / "bots/lingye-copilot-qq/bot.yaml")
    monkeypatch.delenv("AGENTSTRATA_WINDOWS_MCP_PYTHON", raising=False)
    assert "windows-desktop" not in {c.id for c in load_mcp_server_configs(spec)}
    monkeypatch.setenv("AGENTSTRATA_WINDOWS_MCP_PYTHON", r"C:\desktop\python.exe")
    config = next(c for c in load_mcp_server_configs(spec) if c.id == "windows-desktop")
    assert config.risk == "interactive" and config.max_concurrency == 1 and not config.retry_on_timeout
    assert {"Snapshot", "ObservePrimary", "Click", "Type"}.issubset(config.allowed_tools)
    result = _serialize_stateless_result(raw_result(), max_chars=1000)
    tool = _wrap_remote_tool(config, SimpleNamespace(call_tool=lambda *a: result),
                             SimpleNamespace(name="Screenshot"), "desktop_Screenshot")
    assert not tool_access_allowed("user", tool.access)
    executor = ToolExecutor([*TOOLS, tool], workspace_service=service, caller_role_hint="owner",
                            file_sender=qq_delivery.sender)
    other = ToolExecutor(list(TOOLS), workspace_service=service, caller_role_hint="owner")
    try:
        observed = executor.execute(tool.name, {})
        assert observed.ok, observed.error
        ref = observed.images[0]
        temporary = Path(ref.path)
        assert temporary.is_relative_to(service.runtime_state_root)
        assert not list(service.workspace.results.iterdir())
        args = {"sha256": observed.to_llm_payload()["images"][0]["sha256"]}
        assert not other.execute("save_tool_image", args).ok
        assert not executor.execute("save_tool_image", args, role="user").ok
        saved = executor.execute("save_tool_image", args)
        assert saved.ok, saved.error
        published = service.workspace.root / saved.data["path"]
        assert published.read_bytes() == PNG
        assert not qq_delivery.evidence()["actions"]
        sent = executor.execute("send_files_to_user", {"files": [saved.data["path"]]})
        assert sent.ok, sent.error
        action, = qq_delivery.evidence()["actions"]
        segment, = action["params"]["message"]
        assert segment["type"] == "image"
        assert base64.b64decode(segment["data"]["file"].removeprefix("base64://")) == PNG
        temporary.write_bytes(b"changed")
        assert not executor.execute("save_tool_image", args).ok
        temporary.write_bytes(PNG)
    finally:
        other.close()
        executor.close()
    assert not temporary.exists() and published.read_bytes() == PNG
