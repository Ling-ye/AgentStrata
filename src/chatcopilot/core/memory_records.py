"""Protected, conversation-scoped memory records and bounded local recall."""
from __future__ import annotations

import hashlib
import os
from chatcopilot.core import storage_files as fs
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from collections.abc import Callable
from datetime import datetime, timezone
from itertools import zip_longest
from typing import Any, Iterator
from uuid import uuid4

from chatcopilot.contracts.persistent_state import (
    MEMORY_MAX_ITEM_CHARS,
    MEMORY_SECTIONS,
    MemoryAppendReceipt,
    MemoryRecord,
)
from chatcopilot.core.memory_policy import evaluate_memory_content
from chatcopilot.core.memory_intent import episode_topic

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_items (
    item_id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    section TEXT NOT NULL,
    source_actor TEXT NOT NULL,
    source_turn TEXT NOT NULL,
    origin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    supersedes_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memory_items_active
ON memory_items(status, updated_at DESC);
"""
_COLUMNS = (
    "item_id", "text", "section", "source_actor", "source_turn", "origin",
    "created_at", "updated_at", "version", "status", "supersedes_id",
)
_MAX_CONTEXT_CHARS = 12_000
_WORD_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+", re.IGNORECASE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(row: sqlite3.Row) -> MemoryRecord:
    return MemoryRecord(**{key: row[key] for key in _COLUMNS})


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _bigrams(text: str) -> set[str]:
    return {
        word[index : index + 2]
        for word in _WORD_RE.findall(_normalized(text))
        for index in range(len(word) - 1)
    }


def _query_scorer(query: str) -> Callable[[str], float]:
    q = _normalized(query)
    words = _WORD_RE.findall(q)
    pairs = _bigrams(q)

    def score(candidate: str) -> float:
        c = _normalized(candidate)
        if q in c:
            return 100.0 + len(q) / max(len(c), 1)
        exact = sum(1 for word in words if word in c)
        overlap = len(pairs & _bigrams(c)) / len(pairs) if pairs else 0.0
        return exact * 10.0 + overlap * 5.0

    return score


class MemoryRecordStore:
    """A single trusted conversation's database; the caller never selects its path."""

    def __init__(self, state: Any) -> None:
        self._state = state
        self._path = state._memory_db_path()

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        path = self._path
        try:
            fs.lstat(path)
            exists = True
        except FileNotFoundError:
            exists = False
        if not exists and not write:
            yield None
            return
        if write:
            self._state._ensure_state_parent(path.parent)
        else:
            self._state._validate_state_parents(path.parent)
        with self._state._locked(path):
            try:
                fs.lstat(path)
                exists = True
            except FileNotFoundError:
                exists = False
            if not exists:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | fs.O_NOFOLLOW
                try:
                    fd = fs.open(path, flags, 0o600)
                except OSError as exc:
                    raise RuntimeError("记忆存储无法安全创建") from exc
                os.close(fd)
            self._state._validate_file(fs.lstat(path))
            try:
                conn = sqlite3.connect(path, timeout=5, isolation_level=None)
            except sqlite3.Error as exc:
                raise RuntimeError("记忆存储不可用") from exc
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("PRAGMA secure_delete=ON")
                if write:
                    conn.executescript(_SCHEMA)
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.commit()
            except sqlite3.Error as exc:
                if write:
                    conn.rollback()
                raise RuntimeError("记忆存储不可用") from exc
            except BaseException:
                if write:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def _active(self, *, offset: int = 0, limit: int = 100) -> tuple[MemoryRecord, ...]:
        _validate_page(offset=offset, limit=limit)
        with self._connection(write=False) as conn:
            if conn is None:
                return ()
            rows = conn.execute(
                "SELECT * FROM memory_items WHERE status='active' "
                "ORDER BY updated_at DESC, item_id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return tuple(_record(row) for row in rows)

    def snapshot(self, *, offset: int = 0, limit: int = 100) -> str:
        records = self._active(offset=offset, limit=limit)
        if not records:
            return ""
        sections: list[str] = ["# Memory"]
        for section in MEMORY_SECTIONS:
            entries = [item for item in reversed(records) if item.section == section]
            if entries:
                sections.extend(("", f"## {section}"))
                for item in entries:
                    timestamp = item.created_at[:16].replace("T", " ")
                    sections.append(f"- {timestamp} {item.text}")
        return "\n".join(sections) + "\n"

    def search(self, query: str, *, limit: int = 5, offset: int = 0) -> tuple[MemoryRecord, ...]:
        _validate_page(offset=offset, limit=limit)
        if not query.strip():
            return self._active(offset=offset, limit=limit)
        with self._connection(write=False) as conn:
            if conn is None:
                return ()
            conn.create_function("memory_score", 1, _query_scorer(query), deterministic=True)
            return self._matches(conn, limit=limit, offset=offset)

    @staticmethod
    def _matches(conn: sqlite3.Connection, *, limit: int, offset: int = 0) -> tuple[MemoryRecord, ...]:
        rows = conn.execute(
            "SELECT *, memory_score(text) AS relevance FROM memory_items "
            "WHERE status='active' AND relevance > 0 "
            "ORDER BY relevance DESC, updated_at DESC, item_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return tuple(map(_record, rows))

    def context_records(self, query: str) -> tuple[MemoryRecord, ...]:
        with self._connection(write=False) as conn:
            if conn is None:
                return ()
            rows = conn.execute(
                "SELECT * FROM memory_items WHERE status='active' AND "
                "(section='decisions' OR (section='facts' AND "
                "(text LIKE '%偏好%' OR text LIKE '%习惯%' OR text LIKE '%默认%' OR text LIKE '%喜欢%'))) "
                "ORDER BY updated_at DESC, item_id DESC LIMIT 4"
            ).fetchall()
            related: tuple[MemoryRecord, ...] = ()
            topic = episode_topic(query)
            if query.strip():
                conn.create_function("memory_score", 1, _query_scorer(topic or query), deterministic=True)
                related = self._matches(conn, limit=5)
            episodes = []
            if topic is not None:
                episodes = conn.execute(
                    "SELECT * FROM memory_items WHERE status='active' AND section='episodes' "
                    "AND (? = '' OR memory_score(text) > 0) "
                    "ORDER BY CASE WHEN ? != '' THEN memory_score(text) END DESC, "
                    "created_at DESC, rowid DESC LIMIT 2", (topic, topic),
                ).fetchall()
        # Reserve room for the question even when several long defaults are present.
        candidates = [*map(_record, episodes), *related[:1], *map(_record, rows), *related[1:]]
        return tuple(dict.fromkeys(candidates))

    def read(self, item_id: str) -> MemoryRecord | None:
        with self._connection(write=False) as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM memory_items WHERE item_id=?", (item_id,)
            ).fetchone()
            return _record(row) if row is not None else None

    def append(
        self,
        *,
        text: str,
        section: str,
        source_actor: str,
        source_turn: str,
        origin: str,
        supersedes_id: str = "",
    ) -> MemoryAppendReceipt:
        text = (text or "").strip()
        section = (section or "facts").strip() or "facts"
        if not text or len(text) > MEMORY_MAX_ITEM_CHARS:
            raise ValueError("记忆条目为空或超过单条长度上限")
        if section not in MEMORY_SECTIONS:
            raise ValueError(f"section 只能是 {', '.join(MEMORY_SECTIONS)}")
        if origin not in {"explicit", "automatic"}:
            raise ValueError("无效记忆来源")
        decision = evaluate_memory_content(text, scope=self._state.memory_scope)
        if not decision.allowed:
            raise ValueError(decision.reason)
        with self._connection(write=True) as conn:
            assert conn is not None
            existing = conn.execute(
                "SELECT item_id, version FROM memory_items WHERE status='active' AND text=?",
                (text,),
            ).fetchone()
            if existing is None and origin == "automatic" and source_turn:
                existing = conn.execute(
                    "SELECT item_id, version FROM memory_items "
                    "WHERE source_turn=? AND text=? ORDER BY created_at DESC LIMIT 1",
                    (source_turn, text),
                ).fetchone()
            if existing is not None:
                if supersedes_id and existing["item_id"] != supersedes_id:
                    changed = conn.execute(
                        "UPDATE memory_items SET status='superseded', updated_at=? "
                        "WHERE item_id=? AND status='active'",
                        (_now(), supersedes_id),
                    ).rowcount
                    if changed != 1:
                        raise ValueError("被替换的记忆不存在或已失效")
                return MemoryAppendReceipt(
                    created=False,
                    scope=self._state.memory_scope,
                    item_id=existing["item_id"],
                    version=existing["version"],
                    content_sha256=_digest(text),
                )
            if supersedes_id:
                changed = conn.execute(
                    "UPDATE memory_items SET status='superseded', updated_at=? "
                    "WHERE item_id=? AND status='active'",
                    (_now(), supersedes_id),
                ).rowcount
                if changed != 1:
                    raise ValueError("被替换的记忆不存在或已失效")
            item_id = uuid4().hex
            now = _now()
            conn.execute(
                "INSERT INTO memory_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id, text, section, source_actor, source_turn, origin,
                    now, now, 1, "active", supersedes_id,
                ),
            )
        return MemoryAppendReceipt(
            created=True,
            scope=self._state.memory_scope,
            item_id=item_id,
            version=1,
            content_sha256=_digest(text),
        )

    def update(
        self, item_id: str, *, text: str, expected_version: int,
        source_actor: str, source_turn: str,
    ) -> MemoryRecord:
        text = (text or "").strip()
        if not text or len(text) > MEMORY_MAX_ITEM_CHARS:
            raise ValueError("记忆条目为空或超过单条长度上限")
        decision = evaluate_memory_content(text, scope=self._state.memory_scope)
        if not decision.allowed:
            raise ValueError(decision.reason)
        with self._connection(write=True) as conn:
            assert conn is not None
            changed = conn.execute(
                "UPDATE memory_items SET text=?, source_actor=?, source_turn=?, "
                "origin='explicit', version=version+1, updated_at=? "
                "WHERE item_id=? AND version=? AND status='active'",
                (text, source_actor, source_turn, _now(), item_id, expected_version),
            ).rowcount
            if changed != 1:
                raise ValueError("记忆不存在、已失效或版本已变化")
            row = conn.execute(
                "SELECT * FROM memory_items WHERE item_id=?", (item_id,)
            ).fetchone()
            assert row is not None
            return _record(row)

    def delete(self, item_id: str, *, expected_version: int) -> bool:
        with self._connection(write=True) as conn:
            assert conn is not None
            changed = conn.execute(
                "UPDATE memory_items SET text='', status='deleted', version=version+1, "
                "updated_at=? WHERE item_id=? AND version=? AND status='active'",
                (_now(), item_id, expected_version),
            ).rowcount
            return changed == 1

    def clear(self) -> None:
        with self._connection(write=True) as conn:
            assert conn is not None
            conn.execute(
                "UPDATE memory_items SET text='', status='deleted', version=version+1, "
                "updated_at=? WHERE text!=''",
                (_now(),),
            )


def render_memory_context(
    conversation: tuple[MemoryRecord, ...], member: tuple[MemoryRecord, ...],
) -> str:
    """Share one prompt budget between the current conversation and its speaker."""
    output: list[str] = []
    remaining = _MAX_CONTEXT_CHARS
    for shared, personal in zip_longest(conversation, member):
        for item, audience in ((personal, "本群当前发言人 · "), (shared, "")):
            if item is None:
                continue
            label = audience
            if item.section == "episodes":
                label += f"情景 · 记录于 {item.created_at} · "
            line = f"- [{label}{item.item_id}] {item.text}"
            if len(line) + 1 <= remaining:
                output.append(line)
                remaining -= len(line) + 1
    return "\n".join(output)


def _validate_page(*, offset: int, limit: int) -> None:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("offset 必须为非负整数，limit 必须在 1 到 100 之间")


__all__ = ["MemoryRecordStore"]
