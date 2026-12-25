"""Protected filesystem implementation for persona and conversation memory."""
from __future__ import annotations

from chatcopilot.core import file_lock as fcntl
import hashlib
import os
from chatcopilot.core import storage_files as fs
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator
from chatcopilot.core.file_integrity import FileMetadataError, require_regular_file
from chatcopilot.core.memory_intent import memory_scope_for_request

from chatcopilot.contracts.persistent_state import (
    PERSONA_INITIAL_TEMPLATE,
    PERSONA_MAX_BYTES,
    PERSONA_SCOPES,
    MemoryAppendReceipt,
    has_meaningful_persona,
)
from chatcopilot.contracts.workspace import (
    WorkspaceView,
    normalize_chat_kind,
)


_STATE_RELPATH = (".conversation-state", "persistent")


class PersistentStateSecurityError(RuntimeError):
    """Protected state cannot be opened without weakening its filesystem boundary."""


class FilesystemPersistentConversationState:
    """Persona and memory selected solely from trusted runtime workspace identity."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        workspace: WorkspaceView,
        platform: str,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.workspace = workspace
        self.platform = (platform or "unknown").strip().lower() or "unknown"
        self.state_root = self.workspace_root.joinpath(*_STATE_RELPATH)

    @property
    def memory_scope(self) -> str:
        return "group" if self._is_group() else "user"

    def _member_state(self) -> _GroupMemberMemory:
        return _GroupMemberMemory(
            workspace_root=self.workspace_root, workspace=self.workspace, platform=self.platform,
        )

    def memory_for_request(self, text: str) -> FilesystemPersistentConversationState:
        if self.memory_scope == "group" and memory_scope_for_request(text, is_group=True) == "group_member":
            return self._member_state()
        return self

    def persona_layers(self) -> tuple[tuple[str, str], ...]:
        scopes = ("global", "group") if self._is_group() else ("global", "user")
        layers: list[tuple[str, str]] = []
        for scope in scopes:
            text = self.persona_snapshot(scope).strip()
            if has_meaningful_persona(text):
                layers.append((scope, text))
        return tuple(layers)

    def persona_snapshot(self, scope: str) -> str:
        path = self._persona_path(scope)
        return self._read_protected(path, max_bytes=PERSONA_MAX_BYTES)

    def persona_set(self, scope: str, text: str) -> None:
        body = self._normalize_persona(text)
        self._write_protected(
            self._persona_path(scope),
            body if body.endswith("\n") else body + "\n",
            max_bytes=PERSONA_MAX_BYTES,
        )

    def persona_clear(self, scope: str) -> None:
        self._write_protected(
            self._persona_path(scope),
            PERSONA_INITIAL_TEMPLATE,
            max_bytes=PERSONA_MAX_BYTES,
        )

    def _memory_store(self):
        from chatcopilot.core.memory_records import MemoryRecordStore

        return MemoryRecordStore(self)

    def memory_snapshot(self, *, offset: int = 0, limit: int = 100) -> str:
        """Paged active view for explicit inspection, never prompt injection."""
        return self._memory_store().snapshot(offset=offset, limit=limit)

    def memory_context(self, query: str = "") -> str:
        from chatcopilot.core.memory_records import render_memory_context

        records = self._memory_store().context_records(query)
        member_records = ()
        if self.memory_scope == "group" and self.workspace.user_id:
            member_records = self._member_state()._memory_store().context_records(query)
        return render_memory_context(records, member_records)

    def memory_search(self, query: str, *, limit: int = 5, offset: int = 0):
        return self._memory_store().search(query, limit=limit, offset=offset)

    def memory_read(self, item_id: str):
        return self._memory_store().read(item_id)

    def memory_append(
        self,
        *,
        text: str,
        section: str,
        source_turn: str = "",
        origin: str = "explicit",
        supersedes_id: str = "",
    ) -> MemoryAppendReceipt:
        return self._memory_store().append(
            text=text,
            section=section,
            source_actor=str(self.workspace.user_id or ""),
            source_turn=source_turn,
            origin=origin,
            supersedes_id=supersedes_id,
        )

    def memory_update(
        self, item_id: str, *, text: str, expected_version: int,
        source_turn: str = "",
    ):
        return self._memory_store().update(
            item_id, text=text, expected_version=expected_version,
            source_actor=str(self.workspace.user_id or ""), source_turn=source_turn,
        )

    def memory_delete(self, item_id: str, *, expected_version: int) -> bool:
        return self._memory_store().delete(
            item_id, expected_version=expected_version
        )

    def memory_clear(self) -> None:
        self._memory_store().clear()

    def _persona_path(self, scope: str) -> Path:
        normalized = (scope or "user").strip().lower()
        if normalized not in PERSONA_SCOPES:
            raise ValueError(f"scope 只能是 {', '.join(PERSONA_SCOPES)}；收到 {scope!r}")
        if normalized == "group" and not self._is_group():
            raise ValueError("当前不在群聊，无法设置 group 人格；请使用 user 或 global。")
        if normalized == "user" and self._is_group():
            raise ValueError("群聊不提供 user 人格层；请使用 group 或 global。")
        if normalized == "global":
            return self.state_root / "persona" / "global" / "PERSONA.md"
        return (
            self.state_root
            / "persona"
            / normalized
            / self._identity_digest(normalized)
            / "PERSONA.md"
        )

    def _memory_db_path(self) -> Path:
        scope = self.memory_scope
        return (
            self.state_root
            / "memory"
            / scope
            / self._identity_digest(scope)
            / "memory.db"
        )

    def _identity_digest(self, scope: str) -> str:
        if scope == "group_member":
            group = str(self.workspace.chat_id or "").strip()
            actor = str(self.workspace.user_id or "").strip()
            if not group or not actor or not self._is_group():
                raise PersistentStateSecurityError("本群成员记忆需要已验证的群和发送者身份")
            return hashlib.sha256("\0".join((self.platform, scope, group, actor)).encode()).hexdigest()
        if scope == "group":
            stable_id = str(self.workspace.chat_id or "").strip()
            kind = "group"
        else:
            stable_id = str(self.workspace.user_id or "").strip()
            kind = "user"
        if not stable_id:
            raise PersistentStateSecurityError(
                f"当前会话缺少稳定 {kind} 身份，拒绝访问持久状态"
            )
        payload = "\0".join((self.platform, kind, stable_id)).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _is_group(self) -> bool:
        return normalize_chat_kind(self.workspace.chat_kind, self.workspace.chat_id) == "group"

    def _normalize_persona(self, text: str) -> str:
        stripped = (text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
        if not stripped:
            raise ValueError("text 不能为空")
        if len((stripped + "\n").encode("utf-8")) > PERSONA_MAX_BYTES:
            raise ValueError(
                f"人格正文超过 {PERSONA_MAX_BYTES} 字节，请精简后再写。"
            )
        return stripped


    def _read_protected(self, path: Path, *, max_bytes: int) -> str:
        try:
            fs.lstat(path)
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise PersistentStateSecurityError("持久状态无法安全检查") from exc
        self._validate_state_parents(path.parent)
        return self._read_fd(path, max_bytes=max_bytes)

    def _read_fd(self, path: Path, *, max_bytes: int) -> str:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | fs.O_NOFOLLOW
        try:
            fd = fs.open(path, flags)
        except OSError as exc:
            raise PersistentStateSecurityError("持久状态无法安全打开") from exc
        try:
            file_stat = fs.fstat(fd)
            self._validate_file(file_stat)
            if file_stat.st_size > max_bytes:
                raise ValueError(f"持久状态体积超过上限 {max_bytes} 字节")
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > max_bytes:
                raise ValueError(f"持久状态体积超过上限 {max_bytes} 字节")
            try:
                return raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise PersistentStateSecurityError("持久状态不是有效 UTF-8") from exc
        finally:
            os.close(fd)

    def _write_protected(self, path: Path, body: str, *, max_bytes: int) -> None:
        self._update_protected(path, lambda _current: body, max_bytes=max_bytes)

    def _update_protected(
        self,
        path: Path,
        update: Callable[[str], str],
        *,
        max_bytes: int,
    ) -> None:
        self._ensure_state_parent(path.parent)
        with self._locked(path):
            current = self._read_protected(path, max_bytes=max_bytes)
            body = update(current)
            raw = body.encode("utf-8")
            if len(raw) > max_bytes:
                raise ValueError(f"写入后持久状态会超过上限 {max_bytes} 字节")
            self._replace_atomic(path, raw)

    def _ensure_state_parent(self, target: Path) -> None:
        try:
            relative = target.resolve(strict=False).relative_to(self.state_root.resolve(strict=False))
        except ValueError as exc:
            raise PersistentStateSecurityError("持久状态路径越出保护根") from exc
        # Create from the workspace root one component at a time, checking every
        # protected component after creation. The aggregate workspace root itself
        # is deployment-owned and resolved before this class is constructed.
        current = self.workspace_root
        for part in (*_STATE_RELPATH, *relative.parts):
            current = current / part
            created = False
            try:
                fs.mkdir(current, 0o700)
                created = True
            except FileExistsError:
                pass
            except OSError as exc:
                raise PersistentStateSecurityError("持久状态目录无法创建") from exc
            try:
                directory_stat = fs.lstat(current)
            except OSError as exc:
                raise PersistentStateSecurityError("持久状态目录无法检查") from exc
            if (
                stat.S_ISLNK(directory_stat.st_mode)
                or not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != fs.geteuid()
                or (not created and stat.S_IMODE(directory_stat.st_mode) != 0o700)
            ):
                raise PersistentStateSecurityError("持久状态目录类型、owner 或权限不安全")
            if created and stat.S_IMODE(directory_stat.st_mode) != 0o700:
                try:
                    current.chmod(0o700)
                except OSError as exc:
                    raise PersistentStateSecurityError("持久状态目录权限无法设置") from exc

    def _validate_state_parents(self, target: Path) -> None:
        try:
            relative = target.relative_to(self.workspace_root)
        except ValueError as exc:
            raise PersistentStateSecurityError("持久状态路径越出 workspace 根") from exc
        current = self.workspace_root
        for part in relative.parts:
            current = current / part
            try:
                directory_stat = fs.lstat(current)
            except OSError as exc:
                raise PersistentStateSecurityError("持久状态目录无法检查") from exc
            if (
                stat.S_ISLNK(directory_stat.st_mode)
                or not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != fs.geteuid()
                or stat.S_IMODE(directory_stat.st_mode) != 0o700
            ):
                raise PersistentStateSecurityError("持久状态目录类型、owner 或权限不安全")

    @contextmanager
    def _locked(self, path: Path) -> Iterator[None]:
        lock_path = path.with_name(path.name + ".lock")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | fs.O_NOFOLLOW
        try:
            fd = fs.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise PersistentStateSecurityError("持久状态锁无法安全打开") from exc
        try:
            self._validate_file(fs.fstat(fd))
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _replace_atomic(self, path: Path, raw: bytes) -> None:
        if path.exists() or path.is_symlink():
            try:
                self._validate_file(fs.lstat(path))
            except OSError as exc:
                raise PersistentStateSecurityError("持久状态目标无法检查") from exc
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(16)}")
        fd = fs.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | fs.O_NOFOLLOW, 0o600)
        try:
            fs.fchmod(fd, 0o600)
            written = 0
            while written < len(raw):
                written += os.write(fd, raw[written:])
            fs.fsync(fd)
            os.close(fd)
            fd = -1
            fs.replace(temporary, path)
            directory_fd = fs.open(path.parent, os.O_RDONLY | fs.O_DIRECTORY)
            try:
                fs.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _validate_file(file_stat: os.stat_result) -> None:
        try:
            require_regular_file(file_stat, owner_uid=fs.geteuid(), mode=0o600, single_link=True)
        except FileMetadataError as exc:
            raise PersistentStateSecurityError(
                "持久状态文件的类型、owner、链接或权限不安全"
            ) from exc


class _GroupMemberMemory(FilesystemPersistentConversationState):
    @property
    def memory_scope(self) -> str:
        return "group_member"


def _insert_line_under_section(body: str, header: str, new_line: str) -> str:
    lines = body.splitlines()
    insert_at = len(lines)
    in_section = False
    for idx, line in enumerate(lines):
        if line.strip() == header:
            in_section = True
            insert_at = idx + 1
            continue
        if in_section:
            if line.strip().startswith("## "):
                insert_at = idx
                while insert_at > 0 and not lines[insert_at - 1].strip():
                    insert_at -= 1
                break
            insert_at = idx + 1
    if not in_section:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend((header, new_line))
    else:
        lines.insert(insert_at, new_line)
    result = "\n".join(lines)
    return result if result.endswith("\n") else result + "\n"


__all__ = [
    "FilesystemPersistentConversationState",
    "PersistentStateSecurityError",
]
