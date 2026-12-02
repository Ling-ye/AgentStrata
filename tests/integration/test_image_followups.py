import asyncio
import base64
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from chatcopilot.agent.context.task_framing import frame_task_message, prepared_image_inputs, tool_image_refs
from chatcopilot.agent.mcp.stateless import _serialize_stateless_result
from chatcopilot.agent.mcp.tool_wrapper import _wrap_remote_tool
from chatcopilot.agent.tools.executor import ToolExecutor
from chatcopilot.agent.tools.registry import discover_tools
from chatcopilot.application.resources import ResourceMaterializationService
from chatcopilot.application.turns.preparation import prepare_channel_turn
from chatcopilot.application.execution_scope import execution_scope
from chatcopilot.application.workspaces import build_actor_workspace
from chatcopilot.contracts.agent import AgentTask
from chatcopilot.contracts.identity import ConversationIdentity
from chatcopilot.contracts.resources import FetchedResource
from chatcopilot.contracts.runtime import McpServerConfig
from tests.unit.test_workspace_image_views import shared_image_scene  # noqa: F401 - shared actor workspace fixture
from tests.unit.test_application_actor_runtime import _principal
from tests.unit.test_qq_onebot_codec import _group, _decode, BOT, ACTOR


def png(color, size=(100, 100), patch=None):
    im = Image.new("RGB", size, color)
    if patch:
        ImageDraw.Draw(im).rectangle(patch, fill="black")
    out = BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def test_reply_private_scope_order_and_latest_group(tmp_path, monkeypatch):
    assets = {"a.png": png("red"), "b.png": png("blue"), "c.png": png("yellow")}
    class Fetcher:
        async def fetch(self, ticket, *, max_bytes):
            name = ticket.provider_ref["file"]
            return FetchedResource(assets[name], name=name, media_type="image/png")

    def receive(mid, names=(), *, reply=None, actor=ACTOR, group="30003"):
        message = [{"type": "at", "data": {"qq": BOT}}, {"type": "text", "data": {"text": "看第二张图"}}]
        if reply:
            message.append({"type": "reply", "data": {"id": reply}})
        message.extend({"type": "image", "data": {"file": name}} for name in names)
        _, _, decoded = _decode(_group(message, message_id=mid, group_id=group, user_id=actor,
                                        sender={"user_id":actor}), observed_at=1000 + mid)
        principal = replace(_principal(actor), conversation=ConversationIdentity("qq","group",group))
        return asyncio.run(prepare_channel_turn(workspace_root=tmp_path, resource_materializer=ResourceMaterializationService(Fetcher()),
            event=decoded.event, principal=principal, session_id="chat", run_id=str(mid), canonical_text="看第二张图", now=1000+mid))
    first = receive(1, ("a.png","b.png"))
    receive(2, ("c.png",), actor="20003")
    quoted = receive(3, reply="1")
    assert not quoted.resource_refs and quoted.related_images.origin == "reply"
    assert [r.sha256 for r in quoted.related_images.images] == [r.sha256 for r in first.resource_refs]
    assert [r.name for r in receive(4).related_images.images] == ["c.png"]
    assert not receive(5, reply="999").related_images.images
    assert not receive(6, reply="1", group="90909").related_images.images
    both = receive(7, ("c.png",), reply="1")
    task = AgentTask(text="标注引用消息的第二张", resources=both.resource_refs, related_images=both.related_images)
    assert "第 2 张 → image:3" in frame_task_message(task) and len(prepared_image_inputs(task)[0]) == 1
    binding = build_actor_workspace(workspace_root=tmp_path, principal=_principal(ACTOR))
    binding.service.execution_scope = execution_scope("user", binding.workspace.root)
    ex = ToolExecutor(list(discover_tools(tool_packs=("workspace.images",))), workspace_service=binding.service, caller_role_hint="user")
    try:
        r = ex.execute("read_image", {"source":"image:3"}, input_images=tool_image_refs(task))
        assert r.ok and r.data["source_sha256"] == sha256(assets["b.png"]).hexdigest()
        mark = ex.execute("annotate_image", {"source":"image:3","marks":[{"box":[25,25,75,75]}]}, input_images=tool_image_refs(task))
        assert mark.ok, mark.error
        with Image.open(mark.outputs[0]) as output:
            assert output.getpixel((99,99)) == (0,0,255) and output.getpixel((74,74)) == (232,68,54)
        Path(first.resource_refs[1].path).write_bytes(assets["a.png"])
        assert not ex.execute("read_image", {"source":"image:3"}, input_images=tool_image_refs(task)).ok
    finally:
        ex.close()
    files = set(binding.workspace.attachments.rglob("*.png"))
    def fail(*args, **kwargs):
        raise OSError("fixture database failure")
    monkeypatch.setattr("chatcopilot.application.turns.preparation.image_history", fail)
    with pytest.raises(RuntimeError, match="references unavailable"):
        receive(8, ("a.png",))
    assert set(binding.workspace.attachments.rglob("*.png")) == files


def test_sections_cover_original_and_keep_bottom_code(scene):
    service, _ = scene
    p = service.workspace.uploads / "long.png"
    im = Image.new("RGB",(1080,8000),"white")
    ImageDraw.Draw(im).text((80,7800),"ERR-1042", fill="black")
    im.save(p)
    ex = ToolExecutor(list(discover_tools(tool_packs=("workspace.images",))), workspace_service=service,caller_role_hint="user")
    try:
        def read(**kw):
            return ex.execute("read_image", {"source":"uploads/long.png", **kw})
        whole = read()
        assert whole.data["sections"] == {"axis":"y","count":7}
        assert whole.data["preview_size"] == [173,1280]
        last = read(section="last")
        assert last.ok and last.data["sections"]["index"] == 7
        box = last.data["box"]
        with Image.open(last.images[0].path) as out:
            assert out.size == (1080,1280) and out.tobytes() == im.crop(box).tobytes()
        prev = read(section=6)
        assert prev.data["box"][3] > box[1] and box[3] == 8000
        assert not read(section=8).ok and not read(section=1,box=[0,0,1,1]).ok
    finally:
        ex.close()


def test_map_point_requires_a_new_matching_display_observation(scene):
    service, _ = scene
    region = [-200,-100,0,100]
    payload = {}
    def capture(data, bounds):
        payload["result"] = _serialize_stateless_result({"content":[{"type":"image","mimeType":"image/png",
            "data":base64.b64encode(data).decode(),"_meta":{"agentstrata/desktop-region":bounds}}]}, max_chars=1000)
        r = ex.execute("desktop_ObserveDisplay", {})
        assert r.ok, r.error
        return r.images[0].name
    tool = _wrap_remote_tool(McpServerConfig(id="windows-desktop",risk="interactive"),
                             SimpleNamespace(call_tool=lambda *args:payload["result"]),
                             SimpleNamespace(name="ObserveDisplay"),"desktop_ObserveDisplay")
    ex = ToolExecutor([tool,*discover_tools(tool_packs=("workspace.images",))],workspace_service=service,caller_role_hint="owner")
    try:
        first = capture(png("white"),region)
        r = ex.execute("read_image",{"source":"view:"+first,"box":[10,20,50,60]})
        assert r.ok, r.error
        args = {"view":r.data["view"],"point":[5,10]}
        def map_to(capture_name):
            return ex.execute("map_image_point",{**args,"current_capture":capture_name})
        assert ex.execute("map_image_point",args).data == {"original_point":[15,30],"status":"needs_new_capture"}
        assert not map_to(first).ok
        second = capture(png("white", patch=[70,70,90,90]),region)
        assert map_to(second).data == {"original_point":[15,30],"status":"matched","desktop_point":[-169,-39]}
        moved_window = capture(png("white",patch=[12,23,30,38]),region)
        assert map_to(moved_window).data == {"original_point":[15,30],"status":"screen_changed"}
        moved_monitor = capture(png("white"),[0,0,200,200])
        assert map_to(moved_monitor).data["status"] == "screen_changed"
        assert not ex.execute("map_image_point",args,role="user").ok
    finally:
        ex.close()


def test_bad_middle_preserves_two_real_images_and_original_numbers(scene):
    from chatcopilot.agent.context.task_framing import frame_task_content, project_task_images, mark_unreadable_image
    from tests.unit.test_workspace_image_views import ref

    service, sources = scene
    bad = service.workspace.uploads / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
    task = AgentTask(text="比较图1和图3，指出不能读的图", resources=(
        sources.resources[0], ref(bad), sources.resources[1]))
    skipped = []
    urls, receipts = prepared_image_inputs(task, skipped=skipped)
    assert skipped == [2] and [r.sequence for r in receipts] == [0, 2]
    history = [{"role": "user", "content": frame_task_content(task)}]
    wire, actual = project_task_images(history,task,{},on_rejected=lambda p,d,n:mark_unreadable_image(history,p,d,n))
    assert [b["image_url"]["url"] for b in wire[0]["content"] if b["type"] == "image_url"] == list(urls)
    assert actual == receipts
    assert any("图 2 无法读取" in part.get("text","") for part in history[0]["content"])
    assert [b["local_image"]["sha256"] for b in history[0]["content"] if b["type"]=="local_image"] == [
        sources.resources[0].sha256, sources.resources[1].sha256]
    # The following turn retains both good pixels; it cannot relabel the bad second image as the third.
    follow, _ = project_task_images(history, AgentTask(text="再看一下"), {})
    assert len([b for b in follow[0]["content"] if b["type"] == "image_url"]) == 2
