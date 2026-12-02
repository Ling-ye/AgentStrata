"""把 AgentTask 翻译成发给 LLM 的首条 user message。

负责把上层提供的资源句柄格式化成 LLM 可读的清单，让 LLM 在不调用 list 工具的
情况下也能立刻拿到本轮可用资源的全貌。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from chatcopilot.contracts.agent import AgentTask, ImageByteIdentity, InputResourceReceipt, ResourceRef
from chatcopilot.core.image_views import model_preview
from chatcopilot.core.llm_client import expand_local_image_blocks
from chatcopilot.core.image_content import (
    ImageContentError, SUPPORTED_IMAGE_MEDIA_TYPES,
    normalize_image_media_type,
    ValidatedImage,
    validate_image_file,
)


def frame_task_message(task: AgentTask) -> str:
    """渲染 AgentTask 为单条 user 文本。"""
    lines: list[str] = []
    body = (task.text or "").strip()
    if body:
        lines.append(body)

    if task.resources:
        if lines:
            lines.append("")
        lines.append("[本轮资源]")
        index = 0
        for resource in task.resources:
            label = ""
            if _is_image(resource):
                index += 1
                label = f"图 {index} | "
            lines.append(_format_resource(resource, label=label))

    if task.related_images is not None:
        group = task.related_images
        label = "引用消息" if group.origin == "reply" else "本对话最近一次有图的消息"
        if group.images:
            start = len(task_image_refs(task))
            lines.append(f"[{label}，可按需用 read_image 读取]")
            for number, ref in enumerate(group.images, 1):
                lines.append(f"第 {number} 张 → image:{start + number} ({ref.name})")
        else:
            lines.append(f"[{label}没有可用的已接收图片]")
    return "\n".join(lines).strip() or task.text


def frame_task_content(
    task: AgentTask,
    *,
    text: str | None = None,
) -> str | list[dict[str, Any]]:
    """Build persistable user content without embedding image bytes."""
    framed_text = frame_task_message(task) if text is None else text
    image_blocks = [
        block
        for resource in task.resources
        if (block := _local_image_block(resource)) is not None
    ]
    if not image_blocks:
        return framed_text
    content = [{"type": "text", "text": framed_text}]
    for index, block in enumerate(image_blocks, 1):
        content.extend(({"type": "text", "text": f"图 {index}"}, block))
    return content


def _format_resource(resource: ResourceRef, *, label: str = "") -> str:
    parts = [f"- {label}{resource.kind}://{resource.name}"]
    parts.append(f"path={resource.path}")
    if resource.schema:
        schema_kv = ", ".join(f"{k}={v}" for k, v in resource.schema.items())
        if schema_kv:
            parts.append(f"schema=[{schema_kv}]")
    return " | ".join(parts)


def _is_image(resource: ResourceRef) -> bool:
    return resource.kind == "file" and normalize_image_media_type(resource.media_type) in SUPPORTED_IMAGE_MEDIA_TYPES


def task_image_refs(task: AgentTask) -> tuple[ResourceRef, ...]:
    return tuple(resource for resource in task.resources if _is_image(resource))


def tool_image_refs(task: AgentTask) -> tuple[ResourceRef, ...]:
    current = task_image_refs(task)
    return current + task.related_images.images if task.related_images else current


def source_receipt(index: int, image: ValidatedImage, preview: ValidatedImage) -> InputResourceReceipt:
    view = None if preview.sha256 == image.sha256 else ImageByteIdentity(preview.media_type, preview.size_bytes, preview.sha256)
    return InputResourceReceipt(sequence=index, media_type=image.media_type, size_bytes=image.size_bytes,
                                sha256=image.sha256, model_view=view)


def prepared_image_inputs(task: AgentTask, *, skipped: list[int] | None = None):
    urls, receipts = [], []
    last_error = None
    for index, ref in enumerate(task_image_refs(task)):
        try:
            source = validate_image_file(ref.path, declared_media_type=ref.media_type,
                                         expected_size_bytes=ref.size_bytes, expected_sha256=ref.sha256)
            preview = model_preview(source)
        except ImageContentError as exc:
            last_error = exc
            if skipped is not None:
                skipped.append(index + 1)
            continue
        urls.append(preview.data_url())
        receipts.append(source_receipt(index, source, preview))
    if last_error is not None and not urls:
        raise last_error
    return tuple(urls), tuple(receipts)


def project_task_images(messages: list[dict], task: AgentTask, cache: dict[str, ValidatedImage],
                        *, on_rejected: Callable[[str, str, str], None] | None = None):
    """Prepare wire-only pixels and report only current inputs present in the effective request."""
    has_images = any(isinstance(message.get("content"), list) and
                     any(isinstance(b, dict) and b.get("type") == "local_image" for b in message["content"])
                     for message in messages)
    if not has_images:
        return messages, ()
    refs = task_image_refs(task)
    admitted = {ref.sha256 for ref in refs}
    observed = {}

    def prepare(source: ValidatedImage) -> ValidatedImage:
        if source.sha256 not in admitted:
            return model_preview(source)
        if source.sha256 not in cache:
            cache[source.sha256] = model_preview(source)
        return cache[source.sha256]

    def capture(path, source, preview):
        observed[(path, source.sha256)] = source_receipt(0, source, preview)

    rejected = {}
    def unreadable(path, digest, exc):
        numbers = [str(i) for i, ref in enumerate(refs, 1) if (ref.path, ref.sha256) == (path, digest)]
        notice = ("图 " + "、".join(numbers) if numbers else "历史图片") + " 无法读取。"
        rejected[(path, digest)] = exc
        if on_rejected is not None:
            on_rejected(path, digest, notice)
        return notice

    wire = expand_local_image_blocks(messages, on_image=capture, prepare_preview=prepare, on_unreadable=unreadable)
    if refs and all((ref.path, ref.sha256) in rejected for ref in refs):
        raise next(iter(rejected.values()))
    receipts = tuple(replace(receipt, sequence=i) for i, ref in enumerate(refs)
                     if (receipt := observed.get((ref.path, ref.sha256))) is not None)
    return wire, receipts


def mark_unreadable_image(messages: list[dict], path: str, digest: str, notice: str) -> None:
    """Replace only the invalid descriptor. Keep siblings and their original positions."""
    for message in messages:
        parts = message.get("content")
        if not isinstance(parts, list):
            continue
        for i, part in enumerate(parts):
            desc = part.get("local_image") if isinstance(part, dict) else None
            if isinstance(desc, dict) and (desc.get("path"), desc.get("sha256")) == (path, digest):
                parts[i] = {"type": "text", "text": notice}


def _local_image_block(resource: ResourceRef) -> dict[str, Any] | None:
    media_type = normalize_image_media_type(resource.media_type)
    if resource.kind != "file" or media_type not in SUPPORTED_IMAGE_MEDIA_TYPES:
        return None
    return {
        "type": "local_image",
        "local_image": {
            "path": resource.path,
            "media_type": media_type,
            "size_bytes": resource.size_bytes,
            "sha256": resource.sha256,
        },
    }


def validated_image_resource_receipts(
    task: AgentTask,
) -> tuple[InputResourceReceipt, ...]:
    """Validate image bytes and return only path-free ordered identities."""

    return prepared_image_inputs(task)[1]


__all__ = [
    "frame_task_content",
    "frame_task_message",
    "validated_image_resource_receipts",
]
