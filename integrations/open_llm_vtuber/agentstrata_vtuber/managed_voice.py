"""Use the companion's private managed voice worker with the upstream TTS interface."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import requests


@dataclass(frozen=True)
class VoiceEndpoint:
    url: str
    auth: str = field(repr=False)

    def __post_init__(self):
        address = urlsplit(self.url)
        if (address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port
                or address.path != "/tts" or address.username is not None or address.query or address.fragment
                or not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{32,128}", self.auth)):
            raise ValueError("Invalid companion voice endpoint")

    def generate(self, text: str, identifier: str, language: str = "zh") -> bytes:
        if not re.fullmatch(r"[a-f0-9]{64}", identifier):
            raise ValueError("Playback needs a recorded character voice")
        with requests.Session() as client:
            client.trust_env = False
            response = client.get(self.url, params={"text": text, "text_lang": language,
                "ref_audio_path": identifier}, headers={"Authorization": self.auth},
                allow_redirects=False, timeout=120)
        response.raise_for_status()
        if response.status_code != 200 or not response.content.startswith(b"RIFF"):
            raise ValueError("Voice worker did not return a WAV")
        return response.content


def install() -> None:
    endpoints = {}
    for provider in ("GPT_SOVITS", "INDEX_TTS"):
        url = os.environ.get(f"AGENTSTRATA_{provider}_URL")
        auth = os.environ.get(f"AGENTSTRATA_{provider}_AUTH")
        if not url or not auth:
            continue
        endpoint = VoiceEndpoint(url, auth)
        if url in endpoints and endpoints[url] != endpoint:
            raise ValueError("Conflicting credentials for companion voice endpoint")
        endpoints[url] = endpoint
    if not endpoints:
        return
    from open_llm_vtuber.tts.tts_factory import TTSFactory
    from open_llm_vtuber.tts.tts_interface import TTSInterface

    original = TTSFactory.get_tts_engine

    class VoiceEngine(TTSInterface):
        def __init__(self, url: str, identifier: str, language: str):
            if not re.fullmatch(r"[a-f0-9]{64}", identifier):
                raise ValueError("Playback needs a recorded character voice")
            self.url, self.identifier, self.language = url, identifier, language

        def generate_audio(self, text, file_name_no_ext=None):
            audio = endpoints[self.url].generate(text, self.identifier, self.language)
            path = self.generate_cache_file_name(file_name_no_ext, "wav")
            Path(path).write_bytes(audio)
            return path

    def factory(engine_type, **options):
        api_url = options.get("api_url")
        if engine_type == "gpt_sovits_tts" and api_url in endpoints:
            return VoiceEngine(api_url, options.get("ref_audio_path", ""), options.get("text_lang", "auto"))
        return original(engine_type, **options)

    TTSFactory.get_tts_engine = staticmethod(factory)
