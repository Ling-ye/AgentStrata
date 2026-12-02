"""Read admitted images and produce ordinary, explicitly deliverable workspace PNGs."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from uuid import uuid4

from PIL import Image

from chatcopilot.agent.tools.builtin.workspace.artifacts import _destination, _publish, _FILE
from chatcopilot.contracts.tool_packs import static_tool_provider
from chatcopilot.contracts.tools import ToolContext, ToolDef, ToolResult, object_schema
from chatcopilot.core import storage_files as fs
from chatcopilot.core.file_integrity import require_regular_file
from chatcopilot.core.file_publication import open_directory_no_links
from chatcopilot.core.image_content import HARD_IMAGE_INPUT_MAX_BYTES, validate_image_bytes, validate_image_file
from chatcopilot.core.image_geometry import image_section, map_pixel
from chatcopilot.core.image_render import annotate, text_card
from chatcopilot.core.image_views import checked_box, encode_png, oriented_pixels, preview_pixels
from chatcopilot.core.tool_images import store_tool_images


def _source(source: str, ctx: ToolContext):
    if source.startswith("image:"):
        index = source.removeprefix("image:")
        if not index.isascii() or not index.isdecimal() or not 1 <= int(index) <= len(ctx.input_images):
            raise ValueError("图号必须来自本轮已接收的图片")
        ref = ctx.input_images[int(index) - 1]
        if ref.schema and ref.schema.get("image_history"):
            return _workspace_source(Path(ref.path), ctx, ref), None
    elif source.startswith(("view:", "sha256:")):
        ref = ctx.resolve_tool_image(source.partition(":")[2]) if ctx.resolve_tool_image else None
        if ref is None:
            raise ValueError("当前会话没有此工具图片")
    else:
        if ctx.workspace is None or ctx.execution_scope is None:
            raise PermissionError("缺少当前会话的工作区绑定")
        relative = Path(source)
        if relative.is_absolute() or not relative.parts or any(p.startswith(".") for p in relative.parts):
            raise ValueError("请使用普通工作区文件的相对路径")
        path = ctx.workspace.resolve_relative(relative)
        return _workspace_source(path, ctx), None
    image = validate_image_file(ref.path, declared_media_type=ref.media_type,
                                expected_size_bytes=ref.size_bytes, expected_sha256=ref.sha256)
    return image, (ref.schema or {}).get("desktop_capture")


def _workspace_source(path, ctx, expected=None):
    if ctx.workspace is None or ctx.execution_scope is None:
        raise PermissionError("缺少当前会话的工作区绑定")
    if ctx.tool_image_root is not None:
        private_views = ctx.tool_image_root / ".cc-connect" / "attachments" / "tool-images"
        if path.is_relative_to(private_views):
            raise PermissionError("工具截图须使用当前会话的摘要引用")
    if not path.is_relative_to(ctx.workspace.root) or not ctx.execution_scope.permits(path) or path.resolve() != path:
        raise PermissionError("图片必须位于当前会话可读的普通目录")
    directory = open_directory_no_links(path.parent)
    try:
        fd = fs.open(path.name, os.O_RDONLY | fs.O_NOFOLLOW | fs.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = fs.fstat(fd)
            require_regular_file(info)
            if info.st_size > HARD_IMAGE_INPUT_MAX_BYTES or (expected and info.st_size != expected.size_bytes):
                raise ValueError("图片超限或已改变")
            return validate_image_bytes(stream.read(HARD_IMAGE_INPUT_MAX_BYTES + 1),
                                        declared_media_type=expected.media_type if expected else None,
                                        expected_sha256=expected.sha256 if expected else None)
    finally:
        os.close(directory)


def _read(args, ctx: ToolContext) -> ToolResult:
    if "section" in args and "box" in args:
        raise ValueError("section 与 box 只能选一个")
    source, capture = _source(args["source"], ctx)
    with oriented_pixels(source) as original:
        size = original.size
        region, layout = image_section(size, args.get("section"))
        if "box" in args:
            region = checked_box(args["box"], size)
        photographic = source.media_type == "image/jpeg"
        if region != (0, 0, *size):
            with original.crop(region) as crop:
                preview = preview_pixels(crop, photographic=photographic)
        else:
            preview = preview_pixels(original, photographic=photographic)
    with Image.open(BytesIO(preview.data)) as view:
        preview_size = list(view.size)
    ref, = store_tool_images((preview,), ctx.tool_image_root)
    geometry = {"source_sha256": source.sha256, "original_size": list(size), "box": list(region), "preview_size": preview_size}
    ref = replace(ref, schema={**ref.schema, "image_view": {**geometry, "capture": capture}})
    return ToolResult(ok=True, summary="已从原图读取指定区域。后续裁剪、标注使用原图像素。",
                      images=(ref,), data={**geometry, "sections": layout, "view": ref.name})


def _same_observed_region(earlier, fresh, view) -> bool:
    if earlier.sha256 == fresh.sha256:
        return True
    def selected_pixels(ref):
        source = validate_image_file(ref.path, declared_media_type=ref.media_type,
                                     expected_size_bytes=ref.size_bytes, expected_sha256=ref.sha256)
        with oriented_pixels(source) as image:
            if tuple(view["original_size"]) != image.size:
                return None
            with image.crop(view["box"]) as crop:
                return crop.mode, sha256(crop.tobytes()).digest()
    first = selected_pixels(earlier)
    return first is not None and first == selected_pixels(fresh)


def _map_point(args, ctx):
    resolve = ctx.resolve_tool_image
    ref = resolve(args["view"]) if resolve else None
    view = (ref.schema or {}).get("image_view") if ref and ref.name == args["view"] else None
    if not view:
        raise ValueError("请使用本会话 read_image 回执中的 view")
    point = map_pixel(args["point"], view["preview_size"], view["box"])
    data = {"original_point": point, "status": "image_only"}
    capture = view["capture"]
    if capture:
        data["status"] = "needs_new_capture"
        if fresh_name := args.get("current_capture"):
            fresh = resolve(fresh_name)
            other = (fresh.schema or {}).get("desktop_capture") if fresh and fresh.name == fresh_name else None
            if not other or other["server"] != capture["server"] or other["observed_ns"] <= capture["observed_ns"]:
                raise ValueError("核对需提供同一桌面后一次显示器观察回执中的图片 name")
            earlier = resolve(capture["name"])
            if (not earlier or other["region"] != capture["region"]
                    or not _same_observed_region(earlier, fresh, view)):
                data["status"] = "screen_changed"
            else:
                data.update(status="matched", desktop_point=map_pixel(point, view["original_size"], capture["region"]))
    return ToolResult(ok=True, summary="坐标基于所选观测；屏幕变化时重新观察目标。", data=data)


def _output(ctx, path, image):
    png = encode_png(image)
    return _publish(path, png.data, png.sha256, ctx)


def _annotate(args, ctx: ToolContext) -> ToolResult:
    path = _destination(ctx, "results", f"marked-{uuid4().hex}.png")
    source, _ = _source(args["source"], ctx)
    with oriented_pixels(source) as image:
        annotate(image, args["marks"])
        return _output(ctx, path, image)


def _card(args, ctx: ToolContext) -> ToolResult:
    path = _destination(ctx, "results", f"card-{uuid4().hex}.png")
    with text_card(args["title"], args["rows"]) as image:
        return _output(ctx, path, image)


_SOURCE = {"type": "string", "minLength": 1,
           "description": "使用上下文给出的 image:N、普通工作区路径、view:工具图片名称或 sha256:摘要。"}
_BOX = {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer", "minimum": 0},
        "description": "原图像素 [左,上,右,下]，右下不含。"}
_MARK = object_schema({"box": _BOX, "label": {"type": "string", "maxLength": 64}}, required=("box",))
_ROW = object_schema({"label": {"type": "string", "minLength": 1, "maxLength": 96},
                      "value": {"type": "string", "minLength": 1, "maxLength": 512}}, required=("label", "value"))
_SIZE = {"type": "array", "items": {"type": "integer"}}
TOOLS = (
    ToolDef(name="read_image", summary="查看图片或从原图裁出局部放大阅读；返回像素和坐标映射。", aliases=["读图", "放大图片", "裁剪"],
            input_schema=object_schema({"source": _SOURCE, "box": _BOX, "section": {"anyOf": [
                {"type": "integer", "minimum": 1}, {"const": "last"}], "description": "按段读长图，1 为首段，last 为末段。"}},
                                       required=("source",)),
            output_schema=object_schema({"source_sha256": {"type": "string"}, "original_size": _SIZE,
                                         "preview_size": _SIZE, "box": _BOX, "sections": {"type": "object"}, "view": {"type": "string"}}),
            handler=_read, access="member", category="agent.workspace", owner="agent", module=__name__),
    ToolDef(name="map_image_point", summary="把 read_image 的预览点换回原图坐标。桌面点需用新的同屏截图核对；优先按控件定位。",
            aliases=["桌面坐标换算"], access="owner", category="agent.workspace", owner="agent", module=__name__,
            input_schema=object_schema({"view": {"type": "string"}, "point": {**_SIZE, "minItems": 2, "maxItems": 2},
                                        "current_capture": {"type": "string", "description": "新 ObservePrimary / ObserveDisplay 图片的 name"}},
                                       required=("view", "point")),
            output_schema=object_schema({"original_point": _SIZE, "desktop_point": _SIZE, "status": {"type": "string"}}),
            handler=_map_point),
    ToolDef(name="annotate_image", summary="在原图副本上框选、编号或标注，返回可回传的 PNG 路径。",
            aliases=["标注图片", "画框"],
            input_schema=object_schema({"source": _SOURCE, "marks": {"type": "array", "minItems": 1, "maxItems": 64,
                                                                      "items": _MARK}}, required=("source", "marks")),
            output_schema=_FILE, handler=_annotate, access="member", category="agent.workspace", owner="agent",
            module=__name__, artifact_kinds=("file",)),
    ToolDef(name="render_image_card", summary="把标题和多行标签、内容渲染为清晰的 PNG 信息卡；用 send_files_to_user 回传。",
            aliases=["文转图", "生成图片卡片"],
            input_schema=object_schema({"title": {"type": "string", "minLength": 1, "maxLength": 128},
                                        "rows": {"type": "array", "minItems": 1, "maxItems": 32, "items": _ROW}},
                                       required=("title", "rows")),
            output_schema=_FILE, handler=_card, access="member", category="agent.workspace", owner="agent",
            module=__name__, artifact_kinds=("file",)),
)

TOOL_PROVIDER = static_tool_provider("workspace-images", packs={"workspace.images": TOOLS}, module=__name__)
