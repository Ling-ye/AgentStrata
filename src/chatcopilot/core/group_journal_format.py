"""Shared on-disk representation of the group conversation journal."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from chatcopilot.contracts.identity import ConversationIdentity


def _json_line(item: Mapping[str, Any]) -> bytes:
    text = json.dumps(dict(item), ensure_ascii=False, separators=(",", ":"))
    return (text + "\n").encode("utf-8")


def encode_retained_records(
    records: Sequence[Mapping[str, Any]], *, max_records: int, max_bytes: int
) -> tuple[Sequence[Mapping[str, Any]], bytes]:
    """Keep the newest suffix. The writer rejects a newest record too large to fit."""
    candidates = records[-max_records:]
    lines = [_json_line(item) for item in candidates]
    size = sum(map(len, lines))
    first = 0
    while size > max_bytes and first < len(lines) - 1:
        size -= len(lines[first])
        first += 1
    return candidates[first:], b"".join(lines[first:])


def journal_content_fields(
    records: Sequence[Mapping[str, Any]], journal_payload: bytes
) -> dict[str, int | str]:
    """Summarize newly created or validated records and the exact bytes on disk."""
    return {
        "first_sequence": records[0]["sequence"] if records else 0,
        "last_sequence": records[-1]["sequence"] if records else 0,
        "record_count": len(records),
        "journal_sha256": hashlib.sha256(journal_payload).hexdigest(),
    }


def encode_metadata(
    conversation: ConversationIdentity,
    *,
    epoch: str,
    generation: int,
    records: Sequence[Mapping[str, Any]],
    journal_payload: bytes,
) -> bytes:
    return _json_line(
        {
            "schema_version": 1,
            "epoch": epoch,
            "generation": generation,
            "platform": conversation.platform,
            "chat_kind": conversation.chat_kind,
            "chat_id": conversation.chat_id,
            **journal_content_fields(records, journal_payload),
        }
    )
