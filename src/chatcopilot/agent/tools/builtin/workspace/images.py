"""Public-image download and conversation-delivery helpers."""
from __future__ import annotations

import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Sequence

from chatcopilot.agent.tools.file_delivery import (
    FileDeliveryResult,
    get_current_file_sender,
)
from chatcopilot.core.workspace_context import resolve_workspace
from chatcopilot.contracts.tools import ToolContext, ToolResult
from chatcopilot.contracts.resources import (
    DOWNLOAD_BATCH_TIMEOUT_SECONDS,
    OUTBOUND_FILE_MAX_BYTES, OUTBOUND_RESOURCE_SOURCE_CHARS,
)
from chatcopilot.core.download_deadline import remaining_download_seconds
from chatcopilot.core.public_download import fetch_public_bytes

_IMAGE_DEFAULT_LIMIT = 3
_IMAGE_DEFAULT_MAX_BYTES = OUTBOUND_FILE_MAX_BYTES
_IMAGE_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_IMAGE_EXT_BY_KIND = {
    "jpeg": ".jpg",
    "png": ".png",
    "gif": ".gif",
    "webp": ".webp",
}
_IMAGE_KIND_BY_MIME = {
    media_type: extension.removeprefix(".").replace("jpg", "jpeg")
    for media_type, extension in _IMAGE_EXT_BY_MIME.items()
}
@dataclass(frozen=True)
class _ImageDownloadBatch:
    paths: tuple[Path, ...]
    failures: tuple[str, ...]


def _handler_download_image_urls(
    args: Dict[str, Any], _ctx: ToolContext
) -> ToolResult:
    raw_urls = args.get("urls")
    if not isinstance(raw_urls, (list, tuple)) or not raw_urls:
        raise ValueError("缺少必填参数: urls (非空数组)")

    limit = int(args.get("limit") or _IMAGE_DEFAULT_LIMIT)
    if limit <= 0:
        raise ValueError("limit 必须为正整数")

    max_bytes = int(args.get("max_bytes") or _IMAGE_DEFAULT_MAX_BYTES)
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须为正整数")
    if max_bytes > OUTBOUND_FILE_MAX_BYTES:
        raise ValueError(f"max_bytes 超过单文件预算 {OUTBOUND_FILE_MAX_BYTES} bytes")

    ws = resolve_workspace(create=True)
    batch = _download_image_batch(raw_urls, workspace=ws, limit=limit, max_bytes=max_bytes)
    if not batch.paths:
        raise RuntimeError(_no_images_error(batch.failures))

    lines = [
        f"已下载 {len(batch.paths)} 张图片到 downloads/images/，可继续调用 send_files_to_user 发送。",
        *[f"- {ws.relpath(path)} ({path.stat().st_size} bytes)" for path in batch.paths],
    ]
    if batch.failures:
        lines.append(f"另有 {len(batch.failures)} 个 URL 下载失败。")
    return ToolResult(
        ok=True,
        summary="\n".join(lines),
        outputs=[str(path) for path in batch.paths],
        data={
            "downloaded_count": len(batch.paths),
            "failed_count": len(batch.failures),
        },
        file_type_hint="image",
    )


def _handler_send_image_urls_to_user(
    args: Dict[str, Any], _ctx: ToolContext
) -> ToolResult:
    raw_urls = args.get("urls")
    if not isinstance(raw_urls, (list, tuple)) or not raw_urls:
        raise ValueError("缺少必填参数: urls (非空数组)")

    sender = get_current_file_sender()
    if sender is None:
        return ToolResult(
            ok=False,
            error="当前会话未注入文件回传通道，未下载或发送图片。",
            error_code="file_delivery_unavailable",
            stage="preflight",
        )

    message = str(args.get("message") or "").strip()
    ws = resolve_workspace(create=True)
    batch = _download_image_batch(
        raw_urls,
        workspace=ws,
        limit=len(raw_urls),
        max_bytes=_IMAGE_DEFAULT_MAX_BYTES,
    )
    if not batch.paths:
        return ToolResult(
            ok=False,
            error=_no_images_error(batch.failures),
            error_code="image_download_failed",
            stage="download",
            details={"failed_count": len(batch.failures)},
        )

    try:
        delivery = sender([str(path) for path in batch.paths], message)
    except Exception:  # noqa: BLE001 - delivery may already have reached OneBot
        return ToolResult(
            ok=False,
            error="图片已下载，但平台发送结果未确认；不要自动重试或声称已经发送。",
            error_code="image_delivery_unconfirmed",
            stage="delivery",
            details={
                "downloaded_count": len(batch.paths),
                "failed_count": len(batch.failures),
                "delivery_status": "unknown",
            },
        )

    if not isinstance(delivery, FileDeliveryResult) or (
        len(delivery.sent_paths) != len(batch.paths)
        or len(delivery.sent_names) != len(batch.paths)
    ):
        return ToolResult(
            ok=False,
            error="平台返回的图片发送回执不完整；不要声称已经发送。",
            error_code="image_delivery_receipt_invalid",
            stage="delivery_receipt",
            details={
                "downloaded_count": len(batch.paths),
                "failed_count": len(batch.failures),
                "delivery_status": "unknown",
            },
        )

    summary = f"已发送 {len(delivery.sent_paths)} 张图片到当前会话：{', '.join(delivery.sent_names)}"
    if batch.failures:
        summary += f"；另有 {len(batch.failures)} 个 URL 下载失败。"
        summary += "\n" + "\n".join(batch.failures)
    return ToolResult(
        ok=True,
        summary=summary,
        outputs=list(delivery.sent_paths),
        data={
            "downloaded_count": len(batch.paths),
            "sent_count": len(delivery.sent_paths),
            "sent_names": list(delivery.sent_names),
            "failed_count": len(batch.failures),
        },
        file_type_hint="image",
    )


def _download_image_batch(
    raw_urls: Sequence[object],
    *,
    workspace: Any,
    limit: int,
    max_bytes: int,
) -> _ImageDownloadBatch:
    out_dir = workspace.downloads / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    if out_dir.is_symlink() or not workspace.is_inside(out_dir):
        raise PermissionError("图片下载目录越出工作区")

    downloaded: List[Path] = []
    failed: List[str] = []
    seen: set[str] = set()
    remaining_source_chars = OUTBOUND_RESOURCE_SOURCE_CHARS
    deadline = time.monotonic() + DOWNLOAD_BATCH_TIMEOUT_SECONDS
    for index, raw_url in enumerate(raw_urls, start=1):
        if len(downloaded) >= limit:
            break
        url = str(raw_url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        available_bytes = min(max_bytes, ((remaining_source_chars - 9) // 4) * 3)
        if available_bytes <= 0:
            failed.append("其余图片未下载：合计资源预算已耗尽")
            break
        try:
            remaining_download_seconds(deadline)
            target = _download_one_image_url(out_dir, url, max_bytes=available_bytes, deadline=deadline)
        except TimeoutError:
            failed.append("其余图片未下载：下载批次时间预算已耗尽")
            break
        except Exception as exc:  # noqa: BLE001 - one bad candidate must not block valid peers
            failed.append(
                f"URL #{index} {_safe_url_label(url)}：{type(exc).__name__}: {exc}"
            )
            continue
        if not workspace.is_inside(target):
            raise PermissionError("下载目标越出工作区")
        downloaded.append(target)
        remaining_source_chars -= 9 + ((target.stat().st_size + 2) // 3) * 4
    return _ImageDownloadBatch(tuple(downloaded), tuple(failed))


def _download_one_image_url(out_dir: Path, url: str, *, max_bytes: int, deadline: float) -> Path:
    data, content_type = fetch_public_bytes(
        url, max_bytes=max_bytes, deadline=deadline, accept="image/webp,image/png,image/jpeg,image/gif,*/*;q=0.8",
    )
    remaining_download_seconds(deadline)
    kind = _detect_image_kind(data)
    if kind is None:
        raise ValueError("响应内容不是受支持的图片格式")
    if content_type and content_type != "application/octet-stream":
        declared_kind = _IMAGE_KIND_BY_MIME.get(content_type)
        if declared_kind is None:
            raise ValueError(f"响应 Content-Type 不是图片: {content_type}")
        if declared_kind != kind:
            raise ValueError("响应 Content-Type 与图片签名不匹配")

    with tempfile.NamedTemporaryFile(
        mode="wb",
        prefix="image_",
        suffix=_IMAGE_EXT_BY_KIND[kind],
        dir=out_dir,
        delete=False,
    ) as handle:
        handle.write(data)
        return Path(handle.name)


def _safe_url_label(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or "<unknown-host>"
        port = parsed.port
        default_port = 443 if scheme == "https" else 80
        netloc = host if port in (None, default_port) else f"{host}:{port}"
        path = parsed.path or "/"
        return urllib.parse.urlunsplit((scheme, netloc, path, "", ""))
    except (TypeError, ValueError):
        return "<invalid-url>"


def _no_images_error(failures: Sequence[str]) -> str:
    details = "\n".join(failures[:5])
    return "没有成功下载任何图片。" + (f"\n失败明细:\n{details}" if details else "")


def _detect_image_kind(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


__all__ = [
    "_IMAGE_DEFAULT_LIMIT",
    "_IMAGE_DEFAULT_MAX_BYTES",
    "_handler_download_image_urls",
    "_handler_send_image_urls_to_user",
]
