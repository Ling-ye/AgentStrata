"""Turn public resources and selected session images into ordinary workspace files."""
from __future__ import annotations

import hashlib
import ntpath
import os
from pathlib import Path, PureWindowsPath
import time
from uuid import uuid4

from chatcopilot.contracts.resources import DOWNLOAD_BATCH_TIMEOUT_SECONDS, OUTBOUND_FILE_MAX_BYTES
from chatcopilot.contracts.tools import ToolContext, ToolDef, ToolResult, object_schema
from chatcopilot.core.file_publication import open_directory_no_links, publish_new_file
from chatcopilot.core.image_content import validate_image_file
from chatcopilot.core.public_download import fetch_public_bytes


def _destination(ctx: ToolContext, directory: str, name: str) -> Path:
    if ctx.workspace is None or ctx.execution_scope is None:
        raise PermissionError("当前工具缺少会话工作区或执行权限绑定")
    reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved()
    if (not name or name.startswith(".") or name.endswith((".", " ")) or not name.isprintable()
            or any(ch in '<>:"/\\|?*' for ch in name) or reserved):
        raise ValueError("filename 必须是普通文件名")
    path = ctx.workspace.root / directory / name
    if not ctx.execution_scope.permits(path, write=True) or path.resolve() != path:
        raise PermissionError("目标必须位于当前会话的可写普通目录")
    return path


def _publish(path: Path, data: bytes, digest: str, ctx: ToolContext) -> ToolResult:
    fd = open_directory_no_links(path.parent)
    try:
        publish_new_file(fd, name=path.name, data=data)
    except FileExistsError:
        raise ValueError("同名文件已存在，请选择其他文件名") from None
    finally:
        os.close(fd)
    relative = path.relative_to(ctx.workspace.root).as_posix()
    return ToolResult(ok=True, summary=f"已保存 {relative}（{len(data)} 字节）。",
                      outputs=[str(path)], data={"path": relative, "size_bytes": len(data), "sha256": digest})


def _download_resource(args, ctx: ToolContext) -> ToolResult:
    path = _destination(ctx, "downloads", args["filename"])
    deadline = time.monotonic() + DOWNLOAD_BATCH_TIMEOUT_SECONDS
    data, _ = fetch_public_bytes(args["url"], max_bytes=OUTBOUND_FILE_MAX_BYTES, deadline=deadline)
    digest = hashlib.sha256(data).hexdigest()
    if "sha256" in args and args["sha256"].lower() != digest:
        raise ValueError("下载内容与预期 SHA-256 不符")
    return _publish(path, data, digest, ctx)


def _save_tool_image(args, ctx: ToolContext) -> ToolResult:
    digest = args["sha256"].lower()
    ref = ctx.resolve_tool_image(digest) if ctx.resolve_tool_image else None
    if ref is None:
        raise ValueError("当前会话没有此图片，请使用当前工具回执中的 images[].sha256")
    image = validate_image_file(ref.path, declared_media_type=ref.media_type,
                                expected_size_bytes=ref.size_bytes, expected_sha256=digest)
    path = _destination(ctx, "results", f"image-{uuid4().hex}{image.extension}")
    return _publish(path, image.data, image.sha256, ctx)


_DIGEST = {"type": "string", "pattern": "^[a-fA-F0-9]{64}$"}
_FILE = object_schema({"path": {"type": "string"}, "size_bytes": {"type": "integer"}, "sha256": _DIGEST},
                      required=("path", "size_bytes", "sha256"))

TOOLS = (
    ToolDef(
        name="download_resource", access="owner", category="agent.workspace", owner="agent", module=__name__,
        aliases=["资源下载", "下载文件", "download_file"],
        summary="从公网 HTTP(S) 直链下载一个文件到当前会话 downloads/。可校验 SHA-256，单文件约 48 MiB。回传请使用 send_files_to_user。",
        input_schema=object_schema({"url": {"type": "string", "minLength": 1},
                                    "filename": {"type": "string", "minLength": 1, "description": "含扩展名的普通文件名"},
                                    "sha256": {**_DIGEST, "description": "可选，来源提供的预期 SHA-256"}},
                                   required=("url", "filename")),
        output_schema=_FILE, handler=_download_resource, artifact_kinds=("file",),
    ),
    ToolDef(
        name="save_tool_image", access="owner", category="agent.workspace", owner="agent", module=__name__,
        aliases=["保存截图", "导出工具图片", "save_screenshot"],
        summary="按 images[].sha256 把当前会话的一张工具截图保存到 results/。需要回传时将返回的 path 交给 send_files_to_user。",
        input_schema=object_schema({"sha256": _DIGEST}, required=("sha256",)),
        output_schema=_FILE, handler=_save_tool_image, artifact_kinds=("file",),
    ),
)
