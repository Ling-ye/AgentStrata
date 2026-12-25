"""Local HTTP protocol for the independently supplied HZM desktop client."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from hashlib import sha256
import hmac
from pathlib import Path
import secrets
import time
import wave

from aiohttp import web

from chatcopilot.protocols.gateway_client import GatewayClientError

from ..bridge import ConversationBridge

# This exact page can submit owner input. Never let an HTTP caller pick a file or digest.
PAGE = "haizawa_mitsuru_live2d.html"
PAGE_SHA256 = "b93bd11cb7e73a3800482ad548f4b42c35d9559fbccf036eae92d83dfd4366e9"
PORT = 8767
HOST = f"127.0.0.1:{PORT}"
ORIGIN = "http://" + HOST


def checked_page(path: Path) -> tuple[bytes, str]:
    with path.open("rb") as stream:
        page = stream.read(16 * 1024**2 + 1)
    if sha256(page).hexdigest() != PAGE_SHA256:
        raise ValueError("Unexpected local client version")
    script = page.decode().replace("\r\n", "\n").split("<script>", 1)[1].split("</script>", 1)[0]
    sig = base64.b64encode(sha256(script.encode()).digest()).decode("ascii")
    policy = (
        "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; "
        f"script-src 'sha256-{sig}'; style-src 'unsafe-inline'; connect-src 'self' blob: data:; "
        "img-src data: blob: 'self'; font-src data:; media-src blob: data: 'self'"
    )
    return page, policy


def _boundary(ticket: str):
    if len(ticket) < 32:
        raise ValueError("Missing private bootstrap ticket")
    entry = ("/open/" + ticket).encode()
    cookie = secrets.token_hex(32)

    @web.middleware
    async def gate(request, handler):
        nonlocal entry
        if request.remote != "127.0.0.1" or request.headers.get("Host") != HOST:
            raise web.HTTPForbidden()
        if request.method == "GET" and entry and hmac.compare_digest(request.path.encode(), entry):
            entry = b""
            response = web.HTTPSeeOther(location="/")
            response.set_cookie("as_hzm", cookie, httponly=True, samesite="Strict", path="/")
            response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            raise response
        if not hmac.compare_digest(request.cookies.get("as_hzm", "").encode(), cookie.encode()):
            raise web.HTTPForbidden()
        if request.method == "POST" and (
            request.headers.get("Origin") != ORIGIN
            or request.content_type != "application/json"
            or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
        ):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
                "Cross-Origin-Resource-Policy": "same-origin",
                "X-Frame-Options": "DENY",
            }
        )
        return response

    return gate


def _error(reason: str, status: int = 400):
    return web.json_response({"error": reason}, status=status)


async def _body(request):
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    return data


def _answer(text):
    return web.json_response(
        {
            "id": "as-" + secrets.token_hex(10),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "AgentStrata",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
        }
    )


def create_adapter(
    page: Path,
    bridge: ConversationBridge,
    synthesize: Callable[[str], Awaitable[bytes]],
    *,
    ticket: str,
    notice: str,
) -> web.Application:
    html, policy = checked_page(page)
    lock = asyncio.Lock()
    voice_lock = asyncio.Lock()

    async def index(request):
        return web.Response(
            body=html,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Content-Security-Policy": policy,
                "Permissions-Policy": "camera=(),microphone=(),geolocation=()",
            },
        )

    async def health(request):
        # The upstream client checks this literal before selecting its same-origin API.
        return web.json_response(
            {
                "ok": True,
                "engine": "Hzm-AI-Bot",
                "provider": "AgentStrata",
                "config_ready": True,
                "model_label": "AgentStrata · local TTS",
                "voice": True,
            }
        )

    async def completion(request):
        if request.headers.get("Authorization") != "Bearer hzm-local":
            raise web.HTTPForbidden()
        data = await _body(request)
        messages = data.get("messages")
        if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
            return _error("需要用户消息")
        # The browser's history isn't authoritative for the Gateway session.
        last = messages[-1]
        text = last.get("content")
        if (
            last.get("role") != "user"
            or not isinstance(text, str)
            or not 0 < len(text.strip()) <= 12000
            or data.get("stream")
        ):
            return _error("仅接受非流式文字输入")
        text = text.strip()
        try:
            if text == "/stop":
                await bridge.cancel()
                return _answer("已请求停止本轮对话。")
            if lock.locked():
                return _error("上一轮仍在处理，请稍候", 409)
            async with lock:
                if text != "/resume" and bridge.has_pending_turn:
                    return _error("原请求结果待确认，请输入 /resume 查询或 /stop 停止", 409)
                reply = await (bridge.resume() if text == "/resume" else bridge.chat(text))
                if reply.state != "completed" or not reply.text.strip():
                    return _error("本轮未返回文字", 409)
                return _answer(reply.text)
        except (GatewayClientError, RuntimeError, ValueError, TimeoutError):
            return _error("AgentStrata 暂未完成对话，请检查模型连接或使用 /resume 核对原请求", 502)

    async def tts(request):
        data = await _body(request)
        text = data.get("input") or data.get("text")
        if not isinstance(text, str):
            return _error("需要朗读文字")
        text = speech_text(text, notice)
        if not 0 < len(text) <= 3500:
            return _error("朗读文字长度须为 1 到 3500")
        try:
            async with voice_lock:
                audio = await synthesize(text)
            return web.Response(body=audio, content_type="audio/wav")
        except (ValueError, TimeoutError, OSError, wave.Error, EOFError):
            return _error("本机配音不可用", 503)

    app = web.Application(client_max_size=512 * 1024, middlewares=[_boundary(ticket)])
    app.add_routes(
        [
            web.get("/", index),
            web.get("/v1/health", health),
            web.get("/health", health),
            web.post("/v1/chat/completions", completion),
            web.post("/tts", tts),
        ]
    )
    return app


def speech_text(text: str, notice: str) -> str:
    return text.strip().replace("\r\n", "\n").removesuffix("\n\n" + notice).rstrip()
