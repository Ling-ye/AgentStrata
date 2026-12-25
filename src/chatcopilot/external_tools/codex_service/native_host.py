"""Locate the native Windows Codex binary without executing shell wrappers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess


def npm_payload(shim):
    # Resolve official npm metadata without executing the cmd/PowerShell launcher.
    root = shim.parent / "node_modules/@openai/codex"
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    if package.get("name") != "@openai/codex" or package.get("bin") != {"codex": "bin/codex.js"}:
        raise ValueError("unknown_windows_codex_launcher")
    cpu = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower()
    )
    if not cpu:
        raise ValueError("unsupported_windows_architecture")
    triple = ("x86_64" if cpu == "x64" else "aarch64") + "-pc-windows-msvc"
    name = "@openai/codex-win32-" + cpu
    for parent in (root, *root.parents):
        dep = parent / "node_modules" / name
        if not dep.is_dir():
            continue
        meta = json.loads((dep / "package.json").read_text(encoding="utf-8"))
        if (
            name not in package.get("optionalDependencies", {})
            or meta.get("name") not in {name, "@openai/codex"}
            or meta.get("os") != ["win32"]
            or meta.get("cpu") != [cpu]
        ):
            raise ValueError("unknown_windows_codex_launcher")
        root = dep
        break
    for layout in ("bin", "codex"):
        path = (root / "vendor" / triple / layout / "codex.exe").resolve()
        if path.is_relative_to(root.resolve()) and path.is_file():
            return path
    raise ValueError("windows_codex_not_installed")


def executable(configured):
    origin = "configured"
    if configured:
        candidate = Path(configured)
        if not candidate.is_absolute():
            raise ValueError("windows_executable_requires_absolute_path")
    else:
        origin = "path"
        found = shutil.which("codex.exe") or shutil.which("codex.cmd") or shutil.which("codex.ps1")
        if not found:
            origin = "desktop"
            system = (
                Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            )
            probe = subprocess.run(
                [
                    str(system),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); (Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
                ],
                capture_output=True,
                timeout=15,
                check=True,
            )
            directory = probe.stdout.decode("utf-8-sig").strip()
            if not directory:
                raise ValueError("windows_codex_not_installed")
            found = Path(directory) / "app/resources/codex.exe"
        candidate = Path(found)
    if candidate.name.casefold() in {"codex.cmd", "codex.ps1"}:
        candidate = npm_payload(candidate)
        if not configured:
            origin = "npm"
    if candidate.name.casefold() != "codex.exe" or not candidate.is_file():
        raise ValueError("windows_codex_not_installed")
    return candidate.resolve(), origin
