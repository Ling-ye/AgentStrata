"""Exercise the single-file client without a private page, model credentials or GPU."""

from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
import json
import sys
import wave

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import CookieJar

from chatcopilot.core.model_settings import ModelSettingsStore, resolve_binding
from chatcopilot.project import source_notice
from integrations.open_llm_vtuber.agentstrata_vtuber.bridge import Reply
from integrations.open_llm_vtuber.agentstrata_vtuber.hazel import client, codex, voice
from integrations.open_llm_vtuber.agentstrata_vtuber.managed_voice import VoiceEndpoint


def wav(samples=32, rate=48000):
    buf = BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        out.writeframes(bytes(samples * 2))
    return buf.getvalue()


def test_unexpected_page_rejected(tmp_path):
    page = tmp_path / client.PAGE
    page.write_text("<script>throw Error()</script>")
    with pytest.raises(ValueError, match="version"):
        client.checked_page(page)


class Dialogue:
    def __init__(self, notice):
        self.notice = notice
        self.seen = []
        self.has_pending_turn = False
        self.entered = asyncio.Event()
        self.stopped = asyncio.Event()

    async def chat(self, text):
        self.seen.append(text)
        if text == "wait":
            self.entered.set()
            await self.stopped.wait()
            return Reply("s", "r", "", "aborted")
        if text == "lost":
            self.has_pending_turn = True
            raise RuntimeError("private diagnostics")
        return Reply("s", "r", text + "\n\n" + self.notice, "completed")

    async def cancel(self):
        self.stopped.set()

    async def resume(self):
        self.has_pending_turn = False
        return Reply("s", "r", "resumed", "completed")


def test_browser_to_gateway_and_voice(tmp_path, monkeypatch):
    html = b"<script>const probe = 1;\r\n</script>"
    page = tmp_path / client.PAGE
    page.write_bytes(html)
    monkeypatch.setattr(client, "PAGE_SHA256", hashlib.sha256(html).hexdigest())
    monkeypatch.setenv("CHATCOPILOT_SOURCE_URL", "http://127.0.0.1:12495/agentstrata/source.zip")
    notice = source_notice()
    bridge = Dialogue(notice)
    calls = []

    async def speak(text):
        calls.append(text)
        if text == "failed":
            raise ValueError("private details")
        return wav()

    async def run():
        ticket = "t" * 40
        app = client.create_adapter(page, bridge, speak, ticket=ticket, notice=notice)
        headers = {"Host": client.HOST, "Origin": client.ORIGIN, "Authorization": "Bearer hzm-local"}
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True), headers=headers) as browser:

            async def chat(text, **overrides):
                body = {
                    "messages": [
                        {"role": "system", "content": "untrusted"},
                        {"role": "user", "content": text},
                    ]
                }
                return await browser.post("/v1/chat/completions", json=body | overrides)

            assert (await browser.get("/")).status == 403
            assert (await chat("denied")).status == 403
            assert (await browser.post("/tts", json={"text": "denied"})).status == 403
            entry = "/open/" + ticket
            response = await browser.get(entry, allow_redirects=False)
            assert response.status == 303 and response.cookies["as_hzm"]["httponly"]
            assert (await browser.get(entry, allow_redirects=False)).status != 303
            response = await browser.get("/")
            assert await response.read() == html
            assert "script-src 'sha256-" in response.headers["Content-Security-Policy"]
            assert (await (await browser.get("/v1/health")).json())["engine"] == "Hzm-AI-Bot"
            for bad in ({"Host": "example.test"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
                assert (await browser.post("/tts", json={"text": "denied"}, headers=bad)).status == 403
            assert (
                await browser.post("/v1/chat/completions", json={}, headers={"Authorization": "bogus"})
            ).status == 403
            assert (await chat("denied", messages=[{"role": "system", "content": "denied"}])).status == 400
            assert (await chat("denied", stream=True)).status == 400
            assert not calls and not bridge.seen
            original = "正文提到了 AGPL-3.0-only。\n\n请看 https://example.com/docs"
            result = await (await chat(original)).json()
            visible = result["choices"][0]["message"]["content"]
            assert visible == original + "\n\n" + notice
            assert bridge.seen == [original]
            audio = await browser.post("/tts", json={"input": visible, "text": visible})
            assert audio.content_type == "audio/wav" and await audio.read() == wav()
            assert calls == [original]
            assert (await browser.post("/tts", json={"text": visible.replace("\n", "\r\n")})).status == 200
            assert calls[-1] == original
            assert client.speech_text(visible + "\n更多", notice) == visible + "\n更多"
            assert client.speech_text(visible + "!", notice) == visible + "!"
            assert (await browser.post("/tts", json={"text": " "})).status == 400
            assert (await browser.post("/tts", json={"text": "failed"})).status == 503
            assert (await chat("lost")).status == 502
            assert (await chat("again")).status == 409
            assert (await (await chat("/resume")).json())["choices"][0]["message"]["content"] == "resumed"
            pending = asyncio.create_task(chat("wait"))
            await asyncio.wait_for(bridge.entered.wait(), 2)
            assert (await chat("racing")).status == 409
            assert (await chat("/stop")).status == 200
            assert (await pending).status == 409
            assert bridge.seen == [original, "lost", "wait"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "text,mode",
    [
        ("今天过得不错。", "neutral"),
        ("想要哪一种口味的果冻？", "curious"),
        ("好耶！", "happy"),
        ("早点休息，晚安。", "gentle"),
        ("小心！", "fierce"),
    ],
)
def test_emotion(text, mode):
    assert voice.emotion(text) == mode


def test_long_audio_stays_one_wav():
    text = "你好。" * 151
    parts = []

    def generate(chunk):
        parts.append(chunk)
        return wav(len(chunk))

    with wave.open(BytesIO(voice.synthesize(text, generate))) as result:
        assert result.getnframes() == len(text)
        assert result.getframerate() == 48000
    assert "".join(parts) == text and max(map(len, parts)) <= 180
    for invalid in (wav(0), wav(30, 16000), wav()[:-10]):
        with pytest.raises(ValueError):
            voice.synthesize("测试", lambda s: invalid)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:9917/tts",
        "http://example.com/tts",
        "http://127.0.0.1:9917/tts?s=1",
        "http://127.0.0.1:9917/invalid",
    ],
)
def test_voice_is_loopback_only(url):
    with pytest.raises(ValueError):
        VoiceEndpoint(url, "Bearer " + "g" * 40)


def model_store(tmp_path):
    settings = ModelSettingsStore(tmp_path / "llm.json")
    doc = {
        "connections": {
            "local": {
                "kind": "openai_compatible",
                "auth": {"mode": "api_key", "key_env": "EXAMPLE_MODEL_KEY"},
            }
        },
        "profiles": {"original": {"connection": "local", "model": "original"}},
        "bindings": {"chat": "original"},
    }
    settings.save(doc, revision=settings.view()["revision"])
    return settings


def test_cli_session_restores_binding_and_preserves_edits(tmp_path):
    store = model_store(tmp_path)
    before = store.read()
    with pytest.raises(TimeoutError):
        with codex.temporary_binding(tmp_path, 12345):
            active = store.read()
            config = resolve_binding("chat", document=active, environment={codex.KEY: "k" * 40})
            assert config.model == "gpt-6.2-sol" and config.reasoning_effort == "medium"
            assert config.api_key and config.api_key not in json.dumps(active)
            active["bindings"]["other"] = "original"
            store.save(active, revision=store.view()["revision"])
            raise TimeoutError
    before["bindings"]["other"] = "original"
    assert store.read() == before
    assert not (tmp_path / "companion-model.json").exists()


def test_cli_does_not_overwrite_an_edited_profile(tmp_path):
    store = model_store(tmp_path)
    with pytest.raises(RuntimeError, match="preserved"):
        with codex.temporary_binding(tmp_path, 12345):
            doc = store.read()
            doc["profiles"][codex.TAG]["model"] = "user-selection"
            store.save(doc, revision=store.view()["revision"])
    assert store.read()["profiles"][codex.TAG]["model"] == "user-selection"


def test_codex_calls_are_requests_to_the_existing_tool_registry():
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    output = json.dumps({"content": "", "calls": [{"name": "lookup", "arguments": "{}"}]})
    with pytest.raises(ValueError):
        codex.decode(output, [])
    with pytest.raises(ValueError):
        codex.decode(output.replace("{}", "[]"), tools)
    body = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": output, "phase": "final_answer"},
    }
    lines = json.dumps(body).encode()
    with pytest.raises(RuntimeError):
        codex._parse(lines, tools)
    content, calls, usage = codex._parse(lines + b'\n{"type":"turn.completed"}', tools)
    assert not content and calls[0]["function"]["name"] == "lookup"
    assert (
        json.loads(codex.response({}, (content, calls, usage)).text)["choices"][0]["finish_reason"]
        == "tool_calls"
    )
    stream = codex.response({"stream": True}, (content, calls, usage))
    assert stream.text.endswith("data: [DONE]\n\n")


def test_codex_accepts_only_inline_image_data(tmp_path):
    with pytest.raises(ValueError):
        codex.request_body(
            {"messages": [{"content": [{"type": "image_url", "image_url": {"url": "file:///unexpected"}}]}]},
            tmp_path,
        )
    assert not list(tmp_path.iterdir())


def test_model_endpoint_checks_auth_and_effort_before_inference(tmp_path, monkeypatch):
    seen = []

    async def fake(exe, home, data):
        seen.append(data["messages"])
        return ("答复", [], {"total_tokens": 3})

    monkeypatch.setattr(codex, "infer", fake)

    async def run():
        key = "t" * 40
        headers = {"Authorization": "Bearer " + key}
        app = codex.model_api(tmp_path / "codex.exe", tmp_path, key)
        async with TestClient(TestServer(app)) as http:
            payload = {"model": codex.MODEL, "messages": [{"role": "user", "content": "test"}]}
            path = "/v1/chat/completions"
            assert (await http.post(path, json=payload)).status == 403
            for blocked in ({"Origin": client.ORIGIN}, {"Host": "example.org"}):
                assert (await http.post(path, json=payload, headers=headers | blocked)).status == 403
            assert (
                await http.post(path, json=payload | {"reasoning_effort": "low"}, headers=headers)
            ).status == 400
            assert not seen
            result = await http.post(path, json=payload, headers=headers)
            assert (await result.json())["choices"][0]["message"]["content"] == "答复"
            assert seen == [payload["messages"]]

    asyncio.run(run())


def test_crash_marker_cannot_replace_other_models(tmp_path):
    store = model_store(tmp_path)
    previous = store.read()
    with codex.temporary_binding(tmp_path, 57432):
        stale = store.read()
        record = (tmp_path / "companion-model.json").read_bytes()
    store.save(stale, revision=store.view()["revision"])
    (tmp_path / "companion-model.json").write_bytes(record)
    with codex.temporary_binding(tmp_path, 57433):
        assert resolve_binding("chat", document=store.read()).base_url.endswith(":57433/v1")
    assert store.read() == previous


def test_cli_model_invocation_is_isolated(tmp_path, monkeypatch):
    calls = []

    class FakeProcess:
        returncode = 0

        async def communicate(self, data):
            assert json.loads(data)["messages"][0]["content"] == "你好"
            return (b'{"type":"turn.failed"}\n', b"")

    async def start(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-test-value")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    with pytest.raises(RuntimeError, match="failed"):
        asyncio.run(
            codex.infer(tmp_path / "codex.exe", tmp_path, {"messages": [{"role": "user", "content": "你好"}]})
        )
    args, options = calls[0]
    assert args[1:8] == ("exec", "--model", "gpt-6.2-sol", "--effort", "medium", "--sandbox", "read-only")
    assert "--ephemeral" in args and "--no-subagents" in args
    assert "OPENAI_API_KEY" not in options["env"]
    assert not options["cwd"].exists()


def test_audio_transport_uses_bearer_without_forwarding_proxy(monkeypatch):
    from integrations.open_llm_vtuber.agentstrata_vtuber import managed_voice

    seen = []

    class Response:
        status_code = 200
        content = wav()

        def raise_for_status(self):
            pass

    def get(session, url, **kwargs):
        seen.append((session.trust_env, kwargs["allow_redirects"], kwargs["headers"]["Authorization"]))
        return Response()

    monkeypatch.setattr(managed_voice.requests.Session, "get", get)
    auth = "Bearer " + "b" * 40
    endpoint = VoiceEndpoint("http://127.0.0.1:9917/tts", auth)
    assert endpoint.generate("test", "a" * 64) == Response.content
    assert seen == [(False, False, auth)]
    assert auth not in repr(endpoint)
    Response.status_code = 302
    with pytest.raises(ValueError):
        endpoint.generate("test", "a" * 64)


def test_hazel_can_enter_local_model_with_configured_windows_cli(tmp_path, monkeypatch):
    exe = tmp_path / "codex.exe"
    exe.touch()
    monkeypatch.setenv("AGENTSTRATA_WINDOWS_CODEX_BIN", str(exe))
    store = model_store(tmp_path)
    before = store.read()

    async def exercise():
        async with codex.local_model(tmp_path, tmp_path) as env:
            model = resolve_binding("chat", document=store.read(), environment=env)
            assert model.model == codex.MODEL and model.reasoning_effort == codex.EFFORT
            assert model.api_key == env[codex.KEY]
            assert model.base_url.startswith("http://127.0.0.1:")

    asyncio.run(exercise())
    assert store.read() == before


def test_hazel_windows_codex_discovery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from chatcopilot.external_tools.codex_service import native_host

    exe = tmp_path / "app/resources/codex.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    monkeypatch.setattr(native_host.shutil, "which", lambda name: str(exe) if name == "codex.exe" else None)
    assert native_host.executable("") == (exe.resolve(), "path")
    with pytest.raises(ValueError, match="absolute_path"):
        native_host.executable("relative/codex.exe")

    monkeypatch.setattr(native_host.shutil, "which", lambda _: None)
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    def probe(command, **kwargs):
        assert "Get-AppxPackage -Name OpenAI.Codex" in command[-1] and kwargs["check"]
        return SimpleNamespace(stdout=str(tmp_path).encode("utf-8-sig"))

    monkeypatch.setattr(native_host.subprocess, "run", probe)
    assert native_host.executable("") == (exe.resolve(), "desktop")


def test_hazel_npm_wrapper_is_resolved_not_executed(tmp_path, monkeypatch):
    from chatcopilot.external_tools.codex_service import native_host

    monkeypatch.setattr(native_host.platform, "machine", lambda: "AMD64")
    shim = tmp_path / "codex.cmd"
    shim.touch()
    package = tmp_path / "node_modules/@openai/codex"
    payload = package / "vendor/x86_64-pc-windows-msvc/bin/codex.exe"
    payload.parent.mkdir(parents=True)
    payload.touch()
    meta = package / "package.json"
    meta.write_text(json.dumps({"name": "@openai/codex", "bin": {"codex": "bin/codex.js"}}))
    assert native_host.executable(str(shim)) == (payload.resolve(), "configured")
    meta.write_text("{}")
    with pytest.raises(ValueError, match="unknown_windows_codex_launcher"):
        native_host.executable(str(shim))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process job")
def test_hazel_voice_job_disallows_breakaway_without_changing_default():
    from contextlib import closing
    import win32job
    from chatcopilot.core.windows_process import ProcessJob

    def flags(job):
        info = win32job.QueryInformationJobObject(job.handle, win32job.JobObjectExtendedLimitInformation)
        return info["BasicLimitInformation"]["LimitFlags"]

    with closing(ProcessJob()) as default, closing(ProcessJob(allow_breakaway=False)) as voice_job:
        assert flags(default) & win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        assert not flags(voice_job) & win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        assert flags(voice_job) & win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
