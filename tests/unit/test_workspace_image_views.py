import base64
import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from chatcopilot.agent.context.task_framing import frame_task_content, frame_task_message, prepared_image_inputs, task_image_refs
from chatcopilot.agent.runtimes.dynamic_tools import DynamicToolBridge
from chatcopilot.agent.tools.executor import ToolExecutor
from chatcopilot.agent.tools.registry import discover_tools
from chatcopilot.contracts.agent import AgentTask, ResourceRef
from chatcopilot.contracts.execution_scope import ExecutionScope
from chatcopilot.core.image_content import validate_image_file
from chatcopilot.core.image_views import model_preview
from chatcopilot.core.llm_client import expand_local_image_blocks
from chatcopilot.core.workspace_runtime import Workspace, MiddlewareWorkspaceService
from chatcopilot.evals.image_delivery_fixture import ImageDeliveryFixture


def ref(path):
    source = validate_image_file(path)
    return ResourceRef(name=path.name, path=str(path), size_bytes=source.size_bytes,
                       sha256=source.sha256, media_type=source.media_type)


@pytest.fixture(name="scene")
def shared_image_scene(tmp_path):
    ws = Workspace(root=tmp_path / "workspace", chat_kind="group", chat_id="group", user_id="user").ensure()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    service = MiddlewareWorkspaceService(workspace=ws, workspace_root=tmp_path, runtime_state_root=private,
                                         execution_scope=ExecutionScope((ws.root,), (ws.root,)))
    first = ws.uploads / "first.png"
    Image.new("RGB", (120, 64), "green").save(first)
    second = ws.uploads / "second.png"
    image = Image.new("RGBA", (2400, 1000), (255, 255, 255, 0))
    ImageDraw.Draw(image).rectangle((1560, 200, 1599, 239), fill="#1122ee")
    image.save(second)
    return service, AgentTask(text="标出第 2 张图的蓝框", resources=(ref(first), ref(second)))


def test_model_routes_share_preview_and_original_identity(scene):
    _, task = scene
    urls, receipts = prepared_image_inputs(task)
    content = expand_local_image_blocks([{"role": "user", "content": frame_task_content(task)}])[0]["content"]
    assert [p["image_url"]["url"] for p in content if p["type"] == "image_url"] == list(urls)
    assert "图 1 | file://first.png" in frame_task_message(task)
    assert "图 2 | file://second.png" in frame_task_message(task)
    assert receipts[0].model_view is None
    preview = base64.b64decode(urls[1].partition(",")[2])
    assert receipts[1].sha256 == task.resources[1].sha256
    assert receipts[1].model_view.sha256 == sha256(preview).hexdigest() != receipts[1].sha256
    assert receipts[1].model_view.size_bytes == len(preview) <= 512 * 1024
    with Image.open(BytesIO(preview)) as img:
        assert img.width == 1280 and img.getpixel((1, 1))[3] == 0


def test_original_crop_annotation_and_qq_delivery(scene, tmp_path):
    service, task = scene
    tools = discover_tools(tool_packs=("workspace.images", "workspace.read_write"))
    cfg = {"channel_kind": "group", "external_fixtures": {"delivery": "acknowledged"}}
    with ImageDeliveryFixture(tmp_path, service.workspace, cfg) as qq:
        executor = ToolExecutor(list(tools), workspace_service=service, file_sender=qq.sender, caller_role_hint="user")
        def call(name, args):
            return executor.execute(name, args, input_images=task_image_refs(task))
        try:
            crop = call("read_image", {"source": "image:2", "box": [1560, 200, 1600, 240]})
            assert crop.ok, crop.error
            assert crop.data["original_size"] == [2400, 1000] and crop.data["preview_size"] == [40, 40]
            with Image.open(crop.images[0].path) as image:
                assert image.getpixel((0, 0)) == (17, 34, 238, 255)
            marked = call("annotate_image", {"source": "image:2", "marks": [{"box": [1550, 190, 1610, 250]}]})
            assert marked.ok, marked.error
            with Image.open(marked.outputs[0]) as image:
                assert image.size == (2400, 1000)
                assert image.getpixel((1609, 249)) == (232, 68, 54, 255)
            assert ref(Path(task.resources[1].path)).sha256 == task.resources[1].sha256
            assert qq.evidence()["actions"] == []
            sent = call("send_files_to_user", {"files": [marked.data["path"]]})
            assert sent.ok, sent.error
            action, = qq.evidence()["actions"]
            segment, = action["params"]["message"]
            assert segment["type"] == "image"
            raw = base64.b64decode(segment["data"]["file"].removeprefix("base64://"))
            assert sha256(raw).hexdigest() == marked.data["sha256"]
            assert call("read_image", {"source": marked.data["path"]}).ok
        finally:
            executor.close()
        assert not Path(crop.images[0].path).exists()
        assert Path(marked.outputs[0]).is_file()


def test_references_scope_orientation_and_card(scene, tmp_path):
    service, task = scene
    ws = service.workspace
    outside = tmp_path / "other.png"
    Image.new("RGB", (42, 24)).save(outside)
    (ws.uploads / "link.png").symlink_to(outside)
    rotated = Image.new("RGB", (60, 40))
    exif = rotated.getexif()
    exif[274] = 6
    rotated.save(ws.uploads / "rotated.jpg", exif=exif)
    executor = ToolExecutor(list(discover_tools(tool_packs=("workspace.images",))), workspace_service=service,
                            caller_role_hint="user")
    try:
        for source in ("image:0", "image:3", "../other.png", str(outside), "uploads/link.png"):
            assert not executor.execute("read_image", {"source": source}, input_images=task_image_refs(task)).ok
        assert not executor.execute("read_image", {"source": "image:2"}).ok
        admitted = ws.attachments / "inbound" / "fixture-event" / "original.png"
        admitted.parent.mkdir(parents=True)
        admitted.write_bytes(Path(task.resources[1].path).read_bytes())
        previous = executor.execute("read_image", {"source": "attachments/inbound/fixture-event/original.png"})
        assert previous.ok and previous.data["source_sha256"] == task.resources[1].sha256
        assert not executor.execute("read_image", {"source": "uploads/rotated.jpg", "box": [0, 0, 41, 60]}).ok
        assert executor.execute("read_image", {"source": "uploads/rotated.jpg"}).data["original_size"] == [40, 60]
        card = executor.execute("render_image_card", {"title": "Status", "rows": [{"label":"Result","value":"Complete"}]})
        assert card.ok, card.error
        with Image.open(card.outputs[0]) as image:
            assert image.format == "PNG" and image.width == 960 and len(image.getcolors(image.width * image.height)) > 2
        Path(task.resources[1].path).write_bytes(outside.read_bytes())
        assert not executor.execute("annotate_image", {"source": "image:2", "marks": [{"box": [0, 0, 4, 4]}]},
                                    input_images=task_image_refs(task)).ok
    finally:
        executor.close()


def test_dynamic_tool_turn_uses_its_own_admitted_images(scene):
    service, task = scene
    tools = discover_tools(tool_packs=("workspace.images",))
    executor = ToolExecutor(list(tools), workspace_service=service, caller_role_hint="user")
    relay = DynamicToolBridge(tools=tools, executor=executor)
    gen = relay.begin_turn(trace_id="t", parent_span_id="s", depth=0, input_images=task_image_refs(task))
    try:
        params = {"namespace": "agentstrata", "tool": "read_image", "arguments": {"source": "image:2"},
                  "threadId": "main", "callId": "read"}
        assert not relay.call(params, main_thread_id="main", generation=gen+1)["success"]
        result = relay.call(params, main_thread_id="main", generation=gen)
        assert result["success"] and result["contentItems"][1]["type"] == "inputImage"
    finally:
        executor.close()


def test_preview_preserves_transparent_pixels_and_handles_thin_image(tmp_path):
    path = tmp_path / "thin.png"
    Image.new("RGBA", (1, 6000), (1, 2, 3, 0)).save(path)
    preview = model_preview(validate_image_file(path))
    with Image.open(BytesIO(preview.data)) as image:
        assert image.size == (1, 1280) and image.getpixel((0, 0))[3] == 0

def test_codex_wire_carries_the_prepared_preview_bytes(scene, tmp_path):
    from tests.unit.test_codex_app_server import run_fixture

    _, task = scene
    urls, receipts = prepared_image_inputs(task)
    run_fixture(tmp_path, "image", image_urls=urls)
    blocks = json.loads((tmp_path / "requests.txt.input").read_text())
    assert blocks[1:] == [{"type": "image", "url": url} for url in urls]
    assert sha256(base64.b64decode(blocks[2]["url"].split(",")[1])).hexdigest() == receipts[1].model_view.sha256


def test_langgraph_crop_tool_and_invalid_image_preflight(scene, monkeypatch):
    from chatcopilot.agent.langgraph_session import LangGraphAgentSession
    from chatcopilot.contracts.agent import InputResourcesDispatched
    from chatcopilot.contracts.chat_result import ChatResult
    from chatcopilot.contracts.tools import build_openai_schema
    from tests.prompt_plan_fixture import prompt_plan

    service, task = scene
    tools = discover_tools(tool_packs=("workspace.images",))
    executor = ToolExecutor(list(tools), workspace_service=service, caller_role_hint="user")
    calls, encodings = [], []
    from chatcopilot.agent.context import task_framing

    def counted(source):
        encodings.append(source.sha256)
        return model_preview(source)
    monkeypatch.setattr(task_framing, "model_preview", counted)

    class Model:
        model = "fixture"

        def chat(self, **kwargs):
            messages = kwargs["messages"]
            calls.append(messages)
            if len(calls) == 1:
                return ChatResult(tool_calls=[{"id": "crop", "type": "function", "function": {
                    "name": "read_image", "arguments": json.dumps({"source": "image:2", "box": [1560, 200, 1600, 240]})
                }}], finish_reason="tool_calls")
            pixels = next(block["image_url"]["url"] for block in messages[-1]["content"] if block["type"] == "image_url")
            with Image.open(BytesIO(base64.b64decode(pixels.split(",")[1]))) as crop:
                assert crop.size == (40, 40) and crop.getpixel((0, 0)) == (17, 34, 238, 255)
            return ChatResult(content="blue", finish_reason="stop")

    session = LangGraphAgentSession(session_id="fixture", llm=Model(), executor=executor,
        tools_schema=[build_openai_schema(tool) for tool in tools], prompt_plan=prompt_plan("fixture"),
        resolved_runtime_id="langgraph", stream_first_turn=False)
    try:
        events = []
        result = session.run_task(task, on_event=events.append)
        assert result.final_text == "blue" and len(calls) == 2
        assert encodings.count(task.resources[1].sha256) == 1
        receipts = [e for e in events if isinstance(e, InputResourcesDispatched)]
        assert len(receipts) == 2 and receipts[0].resources[1].model_view is not None
        # A signature alone does not prove that the pixel data is decodable.
        invalid = service.workspace.uploads / "invalid.png"
        invalid.write_bytes(b"\x89PNG\r\n\x1a\ninvalid")
        failed = session.run_task(AgentTask(text="read", resources=(ref(invalid),)), on_event=events.append)
        assert failed.failure.code == "image_input_invalid" and len(calls) == 2
        # The next valid turn can use the original images again.
        calls.clear()
        recovered = session.run_task(task, on_event=events.append)
        assert recovered.final_text == "blue" and len(calls) == 2
    finally:
        session.close()


def test_high_entropy_preview_meets_byte_budget_without_replacing_original(tmp_path):
    path = tmp_path / "texture.png"
    Image.effect_noise((1280, 1200), 100).save(path)
    source = validate_image_file(path)
    assert source.size_bytes > 512 * 1024
    preview = model_preview(source)
    assert preview.size_bytes <= 512 * 1024 and preview.sha256 != source.sha256
    assert validate_image_file(path).sha256 == source.sha256


def test_animation_preview_is_the_first_frame(tmp_path):
    path = tmp_path / "animation.gif"
    Image.new("RGB", (16, 16), "red").save(path, save_all=True,
        append_images=[Image.new("RGB", (16, 16), "blue")], duration=100, loop=0)
    source = validate_image_file(path)
    preview = model_preview(source)
    with Image.open(BytesIO(preview.data)) as image:
        assert image.format == "PNG" and image.n_frames == 1 and image.getpixel((0, 0)) == (255, 0, 0)
    assert source.data == path.read_bytes()
