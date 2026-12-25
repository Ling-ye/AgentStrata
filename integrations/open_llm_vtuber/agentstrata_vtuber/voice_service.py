"""Authenticated loopback transport shared by local speech engines."""

import hmac
import re
from threading import Lock
from typing import Callable

from fastapi import FastAPI, HTTPException, Request, Response


def create_voice_app(
    synthesize: Callable[[str], bytes], *, voice_id: str, auth: str, port: int, engine: str
) -> FastAPI:
    if not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{32,128}", auth):
        raise ValueError("Set a private voice Bearer credential")
    credential = auth.encode("ascii")
    lock = Lock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"ok": True, "engine": engine}

    @app.get("/tts")
    def tts(request: Request, text: str, ref_audio_path: str, text_lang: str = "auto"):
        if (
            request.headers.get("host") != f"127.0.0.1:{port}"
            or "origin" in request.headers
            or "sec-fetch-site" in request.headers
            or not hmac.compare_digest(request.headers.get("authorization", "").encode("utf-8"), credential)
        ):
            raise HTTPException(status_code=403)
        if ref_audio_path != voice_id:
            raise HTTPException(status_code=404, detail="Voice is not available")
        if not text.strip() or len(text) > 12000 or text_lang not in {"auto", "zh", "en"}:
            raise HTTPException(status_code=400, detail="Expected Chinese or English dialogue text")
        # Both local engines reuse the same model buffers across requests.
        with lock:
            audio = synthesize(text)
        return Response(audio, media_type="audio/wav")

    return app
