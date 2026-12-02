from __future__ import annotations

from tests.prompt_plan_fixture import prompt_plan, runtime_route

import base64
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from chatcopilot.agent.runtimes.codex import CodexRuntimeAdapter
from chatcopilot.agent.langgraph_session import LangGraphAgentSession
from chatcopilot.agent.tools.executor import ToolExecutor
from chatcopilot.contracts.agent import (
    AgentTask,
    ContextSnapshotPrepared,
    InputResourcesDispatched,
    ResourceRef,
)
from chatcopilot.core.llm_client import ChatResult, LLMClient
from chatcopilot.core.config import ChatConfig, LLMConfig
from chatcopilot.contracts.execution import TurnExecutionContext, HostRuntimePolicy
from chatcopilot.contracts.tools import (
    ToolContext,
    ToolDef,
    ToolResult,
    build_openai_schema,
    object_schema,
)


_PNG_BYTES = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAGCAIAAABxZ0isAAAAE0lEQVR4nGP8v5QBK2DCLkwfCQD36QGwPDGg/gAAAABJRU5ErkJggg==")


class _Limiter:
    @contextmanager
    def slot(self):
        yield


class _Completions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(
            content="image received",
            reasoning_content="",
            tool_calls=None,
        )
        choice = SimpleNamespace(message=message, finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None)


class _ScriptedLLM:
    model = "vision-test"

    def __init__(self, results: list[ChatResult]) -> None:
        self.results = list(results)

    def chat(self, **_kwargs):
        return self.results.pop(0)


def _image_resource(path: Path) -> ResourceRef:
    data = path.read_bytes()
    return ResourceRef(
        name=path.name,
        path=str(path),
        kind="file",
        media_type="image/png",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _llm_client(completions: _Completions) -> LLMClient:
    client = object.__new__(LLMClient)
    client._closed = False
    client._cfg = LLMConfig(model="vision-test")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    client._limiter = _Limiter()
    return client


def test_native_expands_image_only_at_request_boundary(tmp_path: Path) -> None:
    image_path = tmp_path / "input.png"
    image_path.write_bytes(_PNG_BYTES)
    resource = _image_resource(image_path)
    completions = _Completions()
    session = LangGraphAgentSession(
        session_id="multimodal-native",
        llm=_llm_client(completions),
        executor=ToolExecutor(caller_role_hint="owner", tools=[]),
        tools_schema=[],
        prompt_plan=prompt_plan("system"),
        resolved_runtime_id="langgraph",
        stream_first_turn=False,
    )
    events: list[object] = []

    result = session.run_task(
        AgentTask(
            text="describe this image",
            resources=(resource,),
            execution=TurnExecutionContext(origin="evaluation", turn_index=3),
        ),
        on_event=events.append,
    )

    assert result.final_text == "image received"
    outbound_content = next(
        message["content"]
        for message in completions.calls[0]["messages"]
        if isinstance(message.get("content"), list)
    )
    image_blocks = [block for block in outbound_content if block.get("type") == "image_url"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")

    transcript = json.dumps(session.snapshot_messages(), ensure_ascii=False)
    assert '"type": "local_image"' in transcript
    assert str(image_path) in transcript
    assert "data:image" not in transcript
    assert "base64," not in transcript
    dispatch = next(event for event in events if isinstance(event, InputResourcesDispatched))
    assert dispatch.runtime_id == "langgraph"
    assert dispatch.turn_index == 3
    assert dispatch.request_id
    assert dispatch.resources[0].sequence == 0
    assert dispatch.resources[0].media_type == "image/png"
    assert dispatch.resources[0].size_bytes == len(_PNG_BYTES)
    assert dispatch.resources[0].sha256 == hashlib.sha256(_PNG_BYTES).hexdigest()
    context = next(event for event in events if isinstance(event, ContextSnapshotPrepared))
    assert context.coverage == "partial"
    assert context.resources == dispatch.resources
    assert "binary_resource_payload_not_persisted" in context.omitted
    assert "local_resource_paths" in context.omitted
    assert str(image_path) not in json.dumps(list(context.effective_messages), ensure_ascii=False)
    assert context.resource_path_omission_count > 0


def test_native_tool_loop_keeps_resource_receipts_on_every_context_snapshot(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "input.png"
    image_path.write_bytes(_PNG_BYTES)
    resource = _image_resource(image_path)
    def ping_handler(_args: dict, _context: ToolContext) -> ToolResult:
        return ToolResult(ok=True, summary="pong")

    ping = ToolDef(
        name="ping",
        summary="Ping once",
        input_schema=object_schema(),
        output_schema=object_schema(),
        handler=ping_handler,
    )
    tool_call = {
        "id": "call-ping",
        "type": "function",
        "function": {"name": "ping", "arguments": "{}"},
    }
    session = LangGraphAgentSession(
        session_id="multimodal-tool-loop",
        llm=_ScriptedLLM(
            [
                ChatResult(tool_calls=[tool_call], finish_reason="tool_calls"),
                ChatResult(content="done", finish_reason="stop"),
            ]
        ),
        executor=ToolExecutor(caller_role_hint="owner", tools=[ping]),
        tools_schema=[build_openai_schema(ping)],
        prompt_plan=prompt_plan("system"),
        resolved_runtime_id="langgraph",
        stream_first_turn=False,
    )
    events: list[object] = []

    session.run_task(
        AgentTask(text="inspect twice", resources=(resource,)),
        on_event=events.append,
    )

    contexts = [event for event in events if isinstance(event, ContextSnapshotPrepared)]
    dispatches = [event for event in events if isinstance(event, InputResourcesDispatched)]
    assert len(contexts) == 2
    assert len(dispatches) == 2
    assert all(len(context.resources) == 1 for context in contexts)
    assert all(context.coverage == "partial" for context in contexts)


def test_codex_images_remain_typed_rpc_inputs_instead_of_command_arguments(tmp_path: Path) -> None:
    image_path = tmp_path / "input.png"
    image_path.write_bytes(_PNG_BYTES)
    task = AgentTask(
        text="inspect the screenshot",
        resources=(_image_resource(image_path),),
    )
    routing = SimpleNamespace(
        code_command="codex exec",
        code_model="gpt-test",
        code_reasoning_effort="medium",
    )
    config = ChatConfig(
        routing=routing,
        llm=LLMConfig(provider="openai", api="openai_responses", model="gpt-test"),
    )
    route = runtime_route("codex", config.llm)
    backend = CodexRuntimeAdapter(
        route=route,
        tool_names=set(),
        runtime_config=config,
    )
    state = SimpleNamespace(
        extensions="", extension_env={}, pending_exchanges=[], host_policy=HostRuntimePolicy(), isolate_runtime_state=False,
        execution_scope=None,
        role_hint="user",
        gateway_config=tmp_path / "gateway.json",
        codex_home=tmp_path / "runtime",
        allowed_tool_names=frozenset(),
        prompt_plan=prompt_plan("system"),
        access_mode="workspace",
        workdir=tmp_path,
        native_session_id="",
        route=route,
    )
    from chatcopilot.agent.context.task_framing import prepared_image_inputs
    urls, receipts = prepared_image_inputs(task)

    with mock.patch(
        "chatcopilot.agent.runtimes.codex.build_app_server_command",
        side_effect=lambda **_kwargs: ["codex", "app-server"],
    ):
        initial = backend._command(state)
        state.native_session_id = "thread-native-1"
        resumed = backend._command(state)
        without_image = backend._command(state)

    assert initial == resumed == without_image == ["codex", "app-server"]
    assert urls == ("data:image/png;base64," + base64.b64encode(_PNG_BYTES).decode(),)
    assert receipts[0].sha256 == hashlib.sha256(_PNG_BYTES).hexdigest()
    assert str(image_path) in backend._prompt(state, task)
