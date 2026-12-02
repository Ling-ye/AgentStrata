"""Publish complete private files without replacing existing entries or traversing links."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import stat

from chatcopilot.core import storage_files as fs
from chatcopilot.core.file_integrity import require_regular_file


def open_directory_no_links(path: Path) -> int:
    absolute = Path(os.path.abspath(os.fspath(path)))
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= fs.O_DIRECTORY | fs.O_NOFOLLOW
    fd = fs.open(absolute.anchor or os.sep, flags)
    try:
        for part in absolute.parts[1:]:
            if part in {"", ".", ".."}:
                raise OSError("unsafe workspace path component")
            next_fd = fs.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def _validate_private_file(current: os.stat_result) -> None:
    require_regular_file(
        current, owner_uid=fs.geteuid() if os.name == "posix" else None,
        mode=0o600, single_link=True,
    )


def unlink_matching_file(
    dir_fd: int,
    name: str,
    *,
    expected: tuple[int, int] | None,
) -> bool:
    try:
        current = fs.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(current.st_mode):
        return False
    if expected is not None and (current.st_dev, current.st_ino) != expected:
        return False
    try:
        fs.unlink(name, dir_fd=dir_fd)
    except OSError:
        return False
    return True


def publish_new_file(dir_fd: int, *, name: str, data: bytes) -> tuple[int, int]:
    if not name or name in {".", ".."} or Path(name).name != name or (os.name == "nt" and ":" in name):
        raise ValueError("Publication requires one filename")
    temp_name = f".tmp-{secrets.token_hex(16)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_CLOEXEC", 0) | fs.O_NOFOLLOW
    temp_fd: int | None = None
    temp_exists = False
    final_exists = False
    identity: tuple[int, int] | None = None
    created_identity: tuple[int, int] | None = None
    try:
        temp_fd = fs.open(temp_name, flags, 0o600, dir_fd=dir_fd)
        temp_exists = True
        fs.fchmod(temp_fd, 0o600)
        initial = fs.fstat(temp_fd)
        _validate_private_file(initial)
        created_identity = (initial.st_dev, initial.st_ino)
        remaining = memoryview(data)
        while remaining:
            written = os.write(temp_fd, remaining)
            if written <= 0:
                raise OSError("short resource write")
            remaining = remaining[written:]
        fs.fsync(temp_fd)
        fs.link(
            temp_name,
            name,
            src_dir_fd=dir_fd,
            dst_dir_fd=dir_fd,
            follow_symlinks=False,
        )
        final_exists = True
        fs.unlink(temp_name, dir_fd=dir_fd)
        temp_exists = False
        current = fs.fstat(temp_fd)
        _validate_private_file(current)
        if current.st_size != len(data):
            raise OSError("resource file size drifted during publication")
        destination = fs.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if (
            (destination.st_dev, destination.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise OSError("resource destination identity changed during publication")
        identity = (current.st_dev, current.st_ino)
        fs.fsync(dir_fd)
        return identity
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if identity is None and final_exists:
            unlink_matching_file(dir_fd, name, expected=created_identity)
        if temp_exists:
            try:
                fs.unlink(temp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
