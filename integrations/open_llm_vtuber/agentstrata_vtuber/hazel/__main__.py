"""Start the optional Windows web client against one installed Companion instance."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing, suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import aiohttp
from aiohttp import web

from chatcopilot.core.application_installation import installation
from chatcopilot.core.private_sqlite import private_lock
from chatcopilot.core.settings import load_local_env_values
from chatcopilot.deployment.systemd import require_free_port
from chatcopilot.project import source_notice
from chatcopilot.protocols.gateway_client import GatewayWebSocketClient

from ..bridge import ConversationBridge
from ..config import AdapterConfig
from ..managed_voice import VoiceEndpoint
from .client import ORIGIN, PAGE, PORT, create_adapter
from .voice import synthesize


@asynccontextmanager
async def application(root: Path, overrides: dict):
    env = {
        **os.environ,
        **overrides,
        "PYTHONPATH": str(root / "src"),
        "PYTHONSAFEPATH": "1",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = await asyncio.create_subprocess_exec(
        str(root / ".venv/Scripts/python.exe"),
        "-m",
        "chatcopilot",
        "app",
        "run",
        "--root",
        str(root),
        "--watch-stdin",
        cwd=root,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        async with asyncio.timeout(180):
            while line := await proc.stdout.readline():
                with suppress(ValueError):
                    if json.loads(line).get("ok") is True:
                        break
            else:
                raise RuntimeError("Companion did not start")
        yield
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 90)


@asynccontextmanager
async def local_voice(python: Path, assets: Path, port: int):
    from chatcopilot.core.windows_process import ProcessJob

    require_free_port(port)
    auth = "Bearer " + secrets.token_urlsafe(40)
    endpoint = VoiceEndpoint(f"http://127.0.0.1:{port}/tts", auth)
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "WINDIR",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "PROGRAMDATA",
            "PROGRAMFILES",
            "CUDA_PATH",
            "COMSPEC",
        }
    }
    env.update(
        AGENTSTRATA_HAZEL_VOICE_AUTH=auth,
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(Path(__file__).resolve().parents[2]),
    )
    command = [
        str(python),
        "-m",
        "agentstrata_vtuber.hazel.voice",
        "--assets",
        str(assets),
        "--port",
        str(port),
    ]
    with closing(ProcessJob(allow_breakaway=False)) as job, (assets / "inference.log").open("ab") as log:
        with closing(job.spawn(command, cwd=assets, env=env, output=log)) as proc:
            async with aiohttp.ClientSession(trust_env=False) as http, asyncio.timeout(300):
                while proc.poll() is None:
                    if job.owns_listener(port):
                        with suppress(aiohttp.ClientError, TimeoutError):
                            async with http.get(
                                f"http://127.0.0.1:{port}/health", timeout=2, allow_redirects=False
                            ) as result:
                                if (
                                    result.status == 200
                                    and (await result.json()).get("engine") == "gpt-sovits-v5dev"
                                ):
                                    break
                    await asyncio.sleep(0.5)
                else:
                    raise RuntimeError("Voice worker exited. Check inference.log")
            yield endpoint


def browser_command(url: str, assets: Path):
    for key, name in (
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
    ):
        folder = os.environ.get(key)
        if folder and (exe := Path(folder) / name).is_file():
            return [
                str(exe),
                "--app=" + url,
                "--user-data-dir=" + str(assets / "stock/browser-profile"),
                "--disable-background-mode",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--disable-background-networking",
                "--disable-speech-api",
            ]
    raise RuntimeError("Chrome or Edge is required")


async def run(args):
    from chatcopilot.deployment.windows_runtime import observe

    installed = installation(args.root)
    if installed is None or installed.bot_id != "live2d-desktop":
        raise ValueError("Select an installed Windows Companion")
    data = installed.root / ".agentstrata-data"
    assets = data / "voice-tools/hazel"
    cfg = data / "plugins/open-llm-vtuber/config"
    conf = AdapterConfig.load(
        cfg / "adapter.json", load_local_env_values(cfg / "runtime.env", expand_home=True)
    )
    identity = hashlib.sha256((assets / "reference/neutral.wav").read_bytes()).hexdigest()
    # The disclosure must match this deployment, not the launcher's shell.
    deployment = load_local_env_values(installed.control / "runtime.env", expand_home=True)
    os.environ["CHATCOPILOT_SOURCE_URL"] = deployment.get("CHATCOPILOT_SOURCE_URL", "")
    bridge = ConversationBridge(GatewayWebSocketClient(conf.gateway), client_id=conf.gateway.client_id)
    bridge.select_history("hazel-client", "local-dialogue")
    ticket = secrets.token_urlsafe(32)
    command = browser_command(f"{ORIGIN}/open/{ticket}", assets)
    require_free_port(PORT)
    with private_lock(assets / "launcher.lock"):
        if observe(installed.root)["state"] != "stopped":
            raise RuntimeError("Exit the desktop client first")
        async with AsyncExitStack() as stack:

            async def speak(text):
                return await asyncio.to_thread(synthesize, text, lambda s: endpoint.generate(s, identity))

            app = create_adapter(
                assets / "stock" / PAGE, bridge, speak, ticket=ticket, notice=source_notice()
            )
            endpoint = await stack.enter_async_context(
                local_voice(args.voice_python, assets, args.voice_port)
            )
            overrides = {}
            if args.codex_home is not None:
                from .codex import local_model

                overrides = await stack.enter_async_context(local_model(installed.control, args.codex_home))
            await stack.enter_async_context(application(installed.root, overrides))
            stack.push_async_callback(bridge.close)
            await asyncio.wait_for(bridge.client.ensure_connected(), 20)
            runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=12)
            await runner.setup()
            stack.push_async_callback(runner.cleanup)
            await web.TCPSite(runner, "127.0.0.1", PORT).start()
            window = await asyncio.create_subprocess_exec(
                *command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            if await window.wait():
                raise RuntimeError("The client window closed unexpectedly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Installed Companion root")
    parser.add_argument(
        "--voice-python", type=Path, required=True, help="Python executable in the v5 environment"
    )
    parser.add_argument("--voice-port", type=int, default=9917)
    parser.add_argument(
        "--codex-home", type=Path, help="Opt in to local CLI inference using this authorized login"
    )
    args = parser.parse_args()
    if sys.platform != "win32" or not args.voice_python.is_absolute() or not args.voice_python.is_file():
        parser.error("Windows and an absolute path to an existing voice Python are required")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
