"""Per-turn operations for the LangGraph runtime.

LangGraph owns control flow. This module owns Agent-layer semantics:
task framing, ``AgentEvent`` emission, tool-result
messages, lifecycle intents, produced resources, and ``AgentResult`` assembly.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any

from chatcopilot.agent.context import (
    frame_task_content,
    frame_task_message,
)
from chatcopilot.agent.context.task_framing import mark_unreadable_image, project_task_images, tool_image_refs
from chatcopilot.agent.context.token_estimator import (
    estimate_prompt_tokens,
)
from chatcopilot.agent.context.topic import TopicDecision
from chatcopilot.agent.lifecycle import (
    reset_lifecycle_intent_collector,
    set_lifecycle_intent_collector,
)
from chatcopilot.core.image_content import ImageContentError, ValidatedImage
from chatcopilot.core.llm_client import ChatResult
from chatcopilot.core.visible_model_response import project_visible_response
from chatcopilot.agent.process import ProcessMessage
from chatcopilot.core.observability_redaction import (
    omit_local_resource_paths,
    omit_private_reasoning_messages,
)
from chatcopilot.contracts.agent import (
    AgentResult,
    AgentStopReason,
    AgentTask,
    ContextSnapshotPrepared,
    DeferredLifecycleIntent,
    EventSink,
    FinalText,
    InputResourcesDispatched,
    LlmCallStarted,
    LlmCallFinished,
    TextDelta,
    ToolCatalogObserved,
    ToolFinished,
    ToolStarted,
    TopicDecisionMade,
    TurnError,
)
from chatcopilot.contracts.cancellation import (
    CancellationProbe,
    CancellationRequested,
)
from chatcopilot.agent.response_integrity import ResponseIntegrityResult
from chatcopilot.agent.turn_support import (
    EMPTY_MODEL_REPLY_TEXT as _EMPTY_MODEL_REPLY_TEXT,
    FINALIZE_SELF_UPDATE_TOOL as _FINALIZE_SELF_UPDATE_TOOL,
    SEARCH_INFORMATION_TOOL as _SEARCH_INFORMATION_TOOL,
    paths_to_resources as _paths_to_resources,
    primary_artifact_kind as _primary_artifact_kind,
    repeated_search_result as _repeated_search_result,
    safe_emit as _safe_emit,
    task_trace_id as _task_trace_id,
    tool_fingerprint as _tool_fingerprint,
)
from chatcopilot.contracts.tools import ToolResult
from chatcopilot.agent.trace import (
    TraceContext,
    new_span_id,
    new_trace_id,
    reset_trace,
    set_trace,
)

from chatcopilot.contracts.execution import RuntimeFailure
_LOGGER = logging.getLogger("chatcopilot.agent.turn")


@dataclass
class TurnState:
    """Mutable state for one AgentTask run.

    The state intentionally contains only Agent-layer values.  Platform
    delivery remains in middleware, and runtime-specific execution details stay
    in the runtime session.
    """

    messages: list[dict[str, Any]]
    started_at: float
    trace_id: str
    root_span: str | None
    context_kind: str = "sliding_window"
    topic_decision: TopicDecision | None = None
    llm_view: list[dict[str, Any]] | None = None
    final_text: str = ""
    stop_reason: AgentStopReason = "end_turn"
    failure: RuntimeFailure | None = None
    consecutive_failures: int = 0
    tool_calls_used: int = 0
    produced_paths: list[tuple[str, str]] = field(default_factory=list)
    last_successful_tool_summary: str = ""
    last_successful_search_summary: str = ""
    recent_tool_fingerprints: list[str] = field(default_factory=list)
    successful_operations: list[str] = field(default_factory=list)
    lifecycle_intents: list[DeferredLifecycleIntent] = field(default_factory=list)
    iteration: int = 0
    done: bool = False
    response_integrity: ResponseIntegrityResult | None = None
    last_tool_finish_time: float = 0.0
    wrapup_injected: bool = False
    wrapup_remaining: int = 0
    model_span_id: str | None = None


@dataclass
class TurnOps:
    """Common operations used by Agent runtimes during one turn."""

    session: Any
    task: AgentTask
    on_event: EventSink
    cancellation: CancellationProbe | None = None
    _input_previews: dict[str, ValidatedImage] = field(default_factory=dict, init=False)

    def raise_if_cancelled(self) -> None:
        if self.cancellation is not None:
            self.cancellation.raise_if_cancelled()

    def initial_state(self) -> TurnState:
        self.raise_if_cancelled()
        user_text = frame_task_message(self.task)
        context = (self.task.turn_context or "").strip()
        if context:
            user_text = f"{user_text}\n\n{context}".strip()
        rag_snippet = self.session._retrieve_context(self.task.text)
        self.raise_if_cancelled()
        if rag_snippet:
            user_text = f"{user_text}\n\n{rag_snippet}".strip()
        user_content = frame_task_content(self.task, text=user_text)
        self.session._messages.append({"role": "user", "content": user_content})

        trace_id = self.session.trace_id or _task_trace_id(self.task) or new_trace_id()
        root_span = self.session.trace_parent_span_id or (
            self.task.execution.trace.parent_span_id
            if _task_trace_id(self.task) == trace_id else None
        )
        started_at = time.monotonic()
        state = TurnState(
            messages=self.session._messages,
            started_at=started_at,
            trace_id=trace_id,
            root_span=root_span,
            last_tool_finish_time=started_at,
        )

        if self.session.disclosure is not None:
            self.emit(ToolCatalogObserved(
                phase="host_prepared",
                tools=tuple(tool.name for tool in self.session.disclosure.tools),
                trace_id=trace_id,
                parent_span_id=root_span or "",
                source="session_disclosure",
                runtime_id=self.session.runtime_id,
            ))

        if self.session.topic_classifier is not None:
            routing_started_at = time.time()
            topic_messages = _text_only_messages(
                self.session._messages,
                prompt_prefix_length=self.session.prompt_prefix_length,
            )
            decision = self.session.topic_classifier.classify(
                messages=topic_messages,
                current_user_text=user_text,
                metadata=self.task.metadata,
            )
            routing_finished_at = time.time()
            state.topic_decision = decision
            state.context_kind = decision.context_kind or state.context_kind
            self.emit(
                TopicDecisionMade(
                    decision=decision.kind,
                    context_kind=decision.context_kind,
                    confidence=decision.confidence,
                    reason=decision.reason,
                    source=decision.source,
                    model=decision.model,
                    usage=decision.usage,
                    started_at=routing_started_at,
                    finished_at=routing_finished_at,
                    elapsed_s=round(routing_finished_at - routing_started_at, 4),
                )
            )

        self.raise_if_cancelled()

        return state

    def emit(self, event: Any) -> None:
        _safe_emit(self.on_event, event)

    def should_stop_before_llm(self, state: TurnState) -> bool:
        if self.should_stop_before_tool(state):
            return True
        if self.session.hard_iteration_cap is not None and state.iteration >= self.session.hard_iteration_cap:
            self.session._repair_orphan_tool_calls(self.session._messages)
            text = (
                f"（已达迭代硬上限 {self.session.hard_iteration_cap} 轮，无条件停止。"
                "如有需要请追问以继续。）"
            )
            self.finish_text(state, text, stop_reason="iteration_cap")
            return True
        if (
            state.iteration >= self.session.max_tool_iterations
            and not state.wrapup_injected
            and not self.session._is_healthy(
                state.recent_tool_fingerprints, state.consecutive_failures
            )
        ):
            state.wrapup_injected = True
            state.wrapup_remaining = 2
        if state.wrapup_injected and state.wrapup_remaining <= 0:
            self.session._repair_orphan_tool_calls(self.session._messages)
            self.finish_text(
                state,
                f"（已用完 {state.iteration} 轮迭代（soft={self.session.max_tool_iterations}），"
                "收尾后停止本轮。如需继续请追问。）",
                stop_reason="iteration_cap",
            )
            return True
        return False

    def should_stop_before_tool(self, state: TurnState) -> bool:
        """Check cancellation and deadlines before any model or tool side effect."""
        self.raise_if_cancelled()
        if state.done:
            return True
        if self.session._hard_timed_out(state.started_at):
            self.finish_timeout(state, hard=True)
            return True
        if not state.wrapup_injected and self.session._soft_timed_out(state.started_at):
            if self.session.hard_timeout_seconds is None:
                self.finish_timeout(state)
                return True
            if not self.session._has_recent_tool_activity(state.last_tool_finish_time):
                state.wrapup_injected = True
                state.wrapup_remaining = 2
        return False

    def call_llm(self, state: TurnState) -> ChatResult | None:
        self.raise_if_cancelled()
        call_messages = self._build_llm_call_messages(state)
        self.session._repair_orphan_tool_calls(call_messages)
        iteration = state.iteration
        model = (self.task.execution.model_selection.model if self.task.execution.model_selection is not None
                 else getattr(self.session.llm, "model", ""))
        call_span_id = new_span_id()
        state.model_span_id = call_span_id
        observed_message = ProcessMessage(self.on_event, trace_id=state.trace_id,
            parent_span_id=call_span_id, runtime_id=self.session.runtime_id,
            depth=self.session.trace_depth)
        try:
            wire_messages, image_receipts = project_task_images(
                call_messages, self.task, self._input_previews,
                on_rejected=lambda path, digest, note: mark_unreadable_image(self.session._messages, path, digest, note),
            )
        except ImageContentError as exc:
            detail = str(exc)
            state.failure = RuntimeFailure("image_input_invalid", "interaction", detail, False, False)
            self.emit(TurnError(code="image_input_invalid", message=detail))
            self.finish_text(state, detail, stop_reason="runtime_error")
            return
        prompt_estimate = estimate_prompt_tokens(call_messages, self.session.tools_schema)
        snapshot_id = f"ctx_{call_span_id}"
        safe_session = omit_private_reasoning_messages(self.session._messages)
        safe_effective = omit_private_reasoning_messages(call_messages)
        path_safe_session = omit_local_resource_paths(safe_session.messages)
        path_safe_effective = omit_local_resource_paths(safe_effective.messages)
        reasoning_omission_count = safe_session.omission_count + safe_effective.omission_count
        resource_path_omission_count = (
            path_safe_session.omission_count + path_safe_effective.omission_count
        )
        omitted: list[str] = []
        if len(call_messages) < len(self.session._messages):
            omitted.append("context_window_messages_excluded")
        if call_messages != self.session._messages:
            omitted.append("context_view_transformed")
        if image_receipts:
            omitted.append("binary_resource_payload_not_persisted")
        if reasoning_omission_count:
            omitted.append("provider_private_reasoning")
        if resource_path_omission_count:
            omitted.append("local_resource_paths")
        partial_capture = bool(
            image_receipts or reasoning_omission_count or resource_path_omission_count
        )
        snapshot = ContextSnapshotPrepared(
                snapshot_id=snapshot_id,
                runtime_id=self.session.runtime_id,
                model=model,
                iteration=iteration,
                session_messages=path_safe_session.messages,
                effective_messages=path_safe_effective.messages,
                tool_schemas=tuple(copy.deepcopy(self.session.tools_schema)),
                resources=image_receipts,
                coverage="partial" if partial_capture else "exact_model_input",
                omitted=tuple(omitted),
                context_kind=state.context_kind,
                trace_id=state.trace_id,
                span_id=call_span_id,
                parent_span_id=state.root_span,
                depth=self.session.trace_depth,
                estimated_tokens=int(prompt_estimate["tokens"]),
                model_selection=(self.task.execution.model_selection.to_payload()
                                 if self.task.execution.model_selection else {"model": model}),
                private_reasoning_omission_count=reasoning_omission_count,
                resource_path_omission_count=resource_path_omission_count,
            )
        response_transport = getattr(getattr(self.session.llm, "config", None), "api", "chat_completions") in {"openai_responses", "chatgpt_responses"}
        if not response_transport:
            self.emit(snapshot)

        def prepared_wire(payload):
            def omit_binary(value):
                if isinstance(value, dict):
                    return {key: ("[image binary omitted]" if key == "image_url" and isinstance(item, str) and item.startswith("data:")
                                  else omit_binary(item)) for key, item in value.items()}
                if isinstance(value, (tuple, list)):
                    return [omit_binary(item) for item in value]
                return value
            cleaned = omit_private_reasoning_messages(({"role": "assistant", "content": omit_binary(payload)},))
            safe = omit_local_resource_paths(cleaned.messages)
            body = safe.messages[0]["content"]
            omitted_fields = tuple(snapshot.omitted)
            if cleaned.omission_count:
                omitted_fields += ("provider_private_reasoning",)
            self.emit(replace(snapshot, effective_messages=({"protocol": "responses", "request": body},),
                context_kind="responses_request", coverage="partial" if image_receipts or omitted_fields else "exact_model_input",
                omitted=omitted_fields))

        self.emit(
            LlmCallStarted(
                model=model,
                iteration=iteration,
                runtime_id=self.session.runtime_id,
                trace_id=state.trace_id,
                span_id=call_span_id,
                parent_span_id=state.root_span,
                depth=self.session.trace_depth,
                input_message_count=len(call_messages),
                input_estimated_tokens=int(prompt_estimate["tokens"]),
                system_estimated_tokens=int(prompt_estimate["system_tokens"]),
                tool_schema_count=len(self.session.tools_schema),
                tool_schema_estimated_tokens=int(prompt_estimate["tool_schema_tokens"]),
                estimator_version=str(prompt_estimate["estimator_version"]),
                context_kind=state.context_kind,
                context_snapshot_id=snapshot_id,
                request_parameters={"model": model, "stream": self.session.stream_first_turn and iteration == 0},
            )
        )
        chat_kwargs: dict[str, Any] = {
            "messages": wire_messages,
            "tools": self.session.tools_schema,
            "stream": self.session.stream_first_turn and iteration == 0,
            "on_content_delta": (
                self._wrap_text_delta(observed_message)
                if self.session.stream_first_turn and iteration == 0
                else None
            ),
        }
        if self.cancellation is not None:
            chat_kwargs["cancellation"] = self.cancellation
        if response_transport:
            chat_kwargs["on_request_prepared"] = prepared_wire
        if self.task.execution.model_selection is not None:
            selection = self.task.execution.model_selection
            chat_kwargs["model"] = selection.model
            chat_kwargs["reasoning_effort"] = selection.reasoning_effort
        self.raise_if_cancelled()
        try:
            result = self.session.llm.chat(**chat_kwargs)
        except CancellationRequested:
            observed_message.finish(status="cancelled")
            self.emit(LlmCallFinished(model=model, iteration=iteration, ok=False, finish_reason="cancelled",
                trace_id=state.trace_id, span_id=call_span_id, parent_span_id=state.root_span,
                depth=self.session.trace_depth, runtime_id=self.session.runtime_id,
                context_snapshot_id=snapshot_id))
            raise
        except Exception as exc:  # noqa: BLE001
            observed_message.finish(status="failed")
            _LOGGER.error("LLM 调用失败: %s", type(exc).__name__)
            err_text = "（与模型通信失败；请检查模型配置、凭据或连接状态后再试）"
            from chatcopilot.core.observability_redaction import redact_observability_payload, collect_observability_secrets
            private = getattr(getattr(self.session.llm, "config", None), "api_key", "")
            detail = redact_observability_payload(str(exc), secrets=(*collect_observability_secrets(), private)).value
            from chatcopilot.core.model_credentials import CredentialError
            state.failure = RuntimeFailure(type(exc).__name__, "authentication" if isinstance(exc, CredentialError) else "model",
                err_text, isinstance(exc, CredentialError), False)
            self.emit(
                LlmCallFinished(
                    model=model,
                    iteration=iteration,
                    runtime_id=self.session.runtime_id,
                    finish_reason="failed",
                    usage=None,
                    ok=False,
                    trace_id=state.trace_id,
                    span_id=call_span_id,
                    parent_span_id=state.root_span,
                    depth=self.session.trace_depth,
                    input_message_count=len(call_messages),
                    input_estimated_tokens=int(prompt_estimate["tokens"]),
                    system_estimated_tokens=int(prompt_estimate["system_tokens"]),
                    tool_schema_count=len(self.session.tools_schema),
                    tool_schema_estimated_tokens=int(prompt_estimate["tool_schema_tokens"]),
                    estimator_version=str(prompt_estimate["estimator_version"]),
                    context_kind=state.context_kind,
                    context_snapshot_id=snapshot_id,
                    visible_response={"error": {"code": type(exc).__name__, "message": detail}},
                )
            )
            self.emit(TurnError(code=type(exc).__name__, message=detail))
            self.finish_text(state, err_text, stop_reason="llm_error")
            return None

        observed_message.finish(result.content)

        if image_receipts:
            raw_turn = self.task.execution.turn_index
            turn_index = raw_turn if isinstance(raw_turn, int) and raw_turn >= 0 else 0
            self.emit(
                InputResourcesDispatched(
                    runtime_id=self.session.runtime_id,
                    turn_index=turn_index,
                    request_id=call_span_id,
                    resources=image_receipts,
                )
            )

        self.emit(
            LlmCallFinished(
                model=model,
                iteration=iteration,
                runtime_id=self.session.runtime_id,
                finish_reason=result.finish_reason,
                usage=result.usage,
                visible_response=project_visible_response(
                    result.content, result.tool_calls,
                    omitted=("provider_private_reasoning",) if result.reasoning_content else (),
                ),
                trace_id=state.trace_id,
                span_id=call_span_id,
                parent_span_id=state.root_span,
                depth=self.session.trace_depth,
                input_message_count=len(call_messages),
                input_estimated_tokens=int(prompt_estimate["tokens"]),
                system_estimated_tokens=int(prompt_estimate["system_tokens"]),
                tool_schema_count=len(self.session.tools_schema),
                tool_schema_estimated_tokens=int(prompt_estimate["tool_schema_tokens"]),
                estimator_version=str(prompt_estimate["estimator_version"]),
                context_kind=state.context_kind,
                context_snapshot_id=snapshot_id,
            )
        )

        self.raise_if_cancelled()
        assistant_msg = result.to_message()
        self.session._messages.append(assistant_msg)
        if state.llm_view is not None and state.llm_view is not self.session._messages:
            state.llm_view.append(assistant_msg)
        state.messages = self.session._messages
        state.iteration = iteration + 1

        if result.content:
            self.emit(FinalText(text=result.content))
            state.final_text = result.content

        if not result.tool_calls:
            self.finish_without_tool_result(state, result_content=result.content)
        elif state.wrapup_injected:
            state.wrapup_remaining -= 1
        return result

    def last_assistant_tool_calls(self) -> list[dict[str, Any]]:
        last = self.session._messages[-1] if self.session._messages else {}
        calls = last.get("tool_calls") if isinstance(last, dict) else None
        return list(calls or [])

    def execute_tool_call(self, state: TurnState, tool_call: dict[str, Any]) -> None:
        if self.should_stop_before_tool(state):
            return
        model_name, model_args = self.session._parse_tool_call(tool_call)
        disclosure = self.session.disclosure
        discovery = disclosure is not None and model_name in {"tool_search", "tool_describe"}
        if (
            not discovery
            and self.session.max_tool_calls is not None
            and state.tool_calls_used >= self.session.max_tool_calls
        ):
            self.finish_tool_call_cap(state)
            return

        name, args = model_name, model_args
        prepared: ToolResult | None = None
        if disclosure is not None:
            if model_name == "tool_search":
                prepared = disclosure.search(model_args)
            elif model_name == "tool_describe":
                prepared = disclosure.describe(model_args)
            elif model_name == "tool_call":
                resolved = disclosure.resolve_call(model_args)
                if isinstance(resolved, ToolResult):
                    prepared = resolved
                else:
                    name, args = resolved
            elif model_name in disclosure.deferred:
                prepared = ToolResult(
                    ok=False, error="tool unavailable directly", error_code="tool_not_found"
                )

        span_id = new_span_id()
        self.emit(
            ToolStarted(
                name=name,
                arguments=args,
                trace_id=state.trace_id,
                span_id=span_id,
                parent_span_id=state.root_span,
                depth=self.session.trace_depth,
                tool_call_id=tool_call.get("id"), model_span_id=state.model_span_id,
                runtime_id=self.session.runtime_id,
            )
        )

        tool_result = prepared if prepared is not None else self._run_tool(state, name, args, span_id)
        if not discovery:
            state.tool_calls_used += 1
        state.last_tool_finish_time = time.monotonic()
        state.recent_tool_fingerprints.append(_tool_fingerprint(name, args))
        model_result = self._append_tool_message(
            state, tool_call, model_name, tool_result, execution_name=name
        )

        self.emit(
            ToolFinished(
                name=name,
                ok=tool_result.ok,
                summary=tool_result.summary,
                error=None if tool_result.ok else (tool_result.error or "工具执行失败"),
                trace_id=state.trace_id,
                span_id=span_id,
                parent_span_id=state.root_span,
                depth=self.session.trace_depth,
                data=tool_result.to_llm_payload(),
                execution_result=tool_result.to_llm_payload(),
                model_result=model_result,
                tool_call_id=tool_call.get("id"), model_span_id=state.model_span_id,
                runtime_id=self.session.runtime_id,
            )
        )

        if not discovery:
            committed = tool_result.data.get("committed")
            if committed is True or (tool_result.ok and committed is not False):
                state.successful_operations.append(name)

        if not tool_result.ok:
            if not discovery:
                state.consecutive_failures += 1
            if not discovery and state.consecutive_failures >= self.session.max_consecutive_tool_failures:
                fail_text = (
                    f"（连续 {state.consecutive_failures} 次工具失败，已停止自动重试；"
                    "请检查参数后再试或换一种问法）"
                )
                self.finish_text(state, fail_text, stop_reason="tool_failure_cap")
            self.raise_if_cancelled()
            return

        if not discovery:
            state.consecutive_failures = 0
        if not discovery and tool_result.summary:
            state.last_successful_tool_summary = tool_result.summary
            if name == _SEARCH_INFORMATION_TOOL and tool_result.data.get("ok") is True:
                state.last_successful_search_summary = tool_result.summary
        if not discovery:
            artifact_kind = _primary_artifact_kind(tool_result.artifact_kinds)
            if artifact_kind:
                for output in tool_result.outputs or []:
                    item = (output, artifact_kind) if isinstance(output, str) else None
                    if item is not None and item not in state.produced_paths:
                        state.produced_paths.append(item)
        self.raise_if_cancelled()

    def finish_without_tool_result(self, state: TurnState, *, result_content: str) -> None:
        final_text = state.final_text or result_content
        if not final_text and state.last_successful_tool_summary:
            final_text = state.last_successful_tool_summary
            self.emit(FinalText(text=final_text))
            self._patch_last_assistant_content(final_text, state)
        elif not final_text:
            final_text = _EMPTY_MODEL_REPLY_TEXT
            self.emit(FinalText(text=final_text))
            self._patch_last_assistant_content(final_text, state)
            _LOGGER.warning(
                "LLM returned empty assistant reply without tool calls | sid=%s",
                self.session.session_id,
            )
        state.final_text = final_text
        state.response_integrity = self.session._run_response_integrity(
            final_text,
            successful_operations=tuple(state.successful_operations),
        )
        if any(issue.startswith("missing_receipt:") for issue in state.response_integrity.issues):
            final_text = "未能确认该操作已完成：本轮缺少相应的可信成功回执。"
            self.emit(FinalText(text=final_text))
            self._patch_last_assistant_content(final_text, state)
            state.final_text = final_text
        state.done = True

    def finish_timeout(self, state: TurnState, *, hard: bool = False) -> None:
        limit = self.session.hard_timeout_seconds if hard else self.session.timeout_seconds
        self.session._repair_orphan_tool_calls(self.session._messages)
        text = f"（已达执行超时{'硬' if hard else ''}上限 {limit} 秒，停止本轮。）"
        self.finish_text(state, text, stop_reason="timeout_cap")

    def finish_tool_call_cap(self, state: TurnState) -> None:
        limit = self.session.max_tool_calls or 0
        self.session._repair_orphan_tool_calls(self.session._messages)
        self.finish_text(
            state,
            self.session._tool_call_cap_text(limit),
            stop_reason="tool_call_cap",
        )

    def finish_text(
        self,
        state: TurnState,
        text: str,
        *,
        stop_reason: AgentStopReason,
    ) -> None:
        self.emit(FinalText(text=text))
        self.session._messages.append({"role": "assistant", "content": text})
        if state.llm_view is not None and state.llm_view is not self.session._messages:
            state.llm_view.append({"role": "assistant", "content": text})
        state.messages = self.session._messages
        state.final_text = text
        state.stop_reason = stop_reason
        state.done = True

    def append_user_instruction(self, state: TurnState, text: str) -> None:
        message = {"role": "user", "content": text}
        self.session._messages.append(message)
        if state.llm_view is not None and state.llm_view is not self.session._messages:
            state.llm_view.append(message)
        state.messages = self.session._messages

    def result_from_state(self, state: TurnState) -> AgentResult:
        final_text = state.final_text or _EMPTY_MODEL_REPLY_TEXT
        return AgentResult(
            final_text=final_text,
            stop_reason=state.stop_reason,
            produced_resources=_paths_to_resources(state.produced_paths),
            message_count=len(self.session._messages),
            response_integrity=state.response_integrity,
            lifecycle_intents=tuple(state.lifecycle_intents),
            failure=state.failure,
        )

    def cancelled_result(self, state: TurnState | None = None) -> AgentResult:
        self.session._repair_orphan_tool_calls(self.session._messages)
        if state is not None:
            state.final_text = ""
            state.stop_reason = "cancelled"
            state.done = True
        return AgentResult(
            final_text="",
            stop_reason="cancelled",
            produced_resources=(
                _paths_to_resources(state.produced_paths) if state is not None else ()
            ),
            message_count=len(self.session._messages),
        )

    def _build_llm_call_messages(self, state: TurnState) -> list[dict[str, Any]]:
        if state.iteration == 0 and self.session.context_manager is not None:
            state.llm_view = self.session.context_manager.prepare_messages(
                self.session._messages,
                topic_decision=state.topic_decision,
                prompt_prefix_length=self.session.prompt_prefix_length,
            )
        elif state.llm_view is None:
            state.llm_view = self.session._messages
        return self.session._maybe_inject_budget_warning(
            state.llm_view,
            iteration=state.iteration,
            tool_calls_used=state.tool_calls_used,
            wrapup=state.wrapup_injected,
        )

    def _wrap_text_delta(self, observed: ProcessMessage):
        def _delta(text: str) -> None:
            self.raise_if_cancelled()
            if text:
                observed.append(text)
                self.emit(TextDelta(text=text))
            self.raise_if_cancelled()

        return _delta

    def _run_tool(
        self,
        state: TurnState,
        name: str,
        args: dict[str, Any],
        span_id: str,
    ) -> ToolResult:
        if name == _SEARCH_INFORMATION_TOOL and state.last_successful_search_summary:
            return _repeated_search_result(state.last_successful_search_summary)
        if name == _FINALIZE_SELF_UPDATE_TOOL:
            rejected = self.session.executor.validate_call(name, args)
            return rejected if rejected is not None else self._register_finalize_intent(state, args)

        bubbled: list[DeferredLifecycleIntent] = []

        def collect(intent: DeferredLifecycleIntent) -> None:
            if state.lifecycle_intents or bubbled:
                raise RuntimeError("only one deferred lifecycle intent is allowed per turn")
            bubbled.append(intent)

        trace_token = set_trace(
            TraceContext(
                trace_id=state.trace_id,
                span_id=span_id,
                depth=self.session.trace_depth,
                sink=self.on_event,
            )
        )
        lifecycle_token = set_lifecycle_intent_collector(collect)
        try:
            result = self.session.executor.execute(
                name,
                args,
                request_text=self.task.text, input_images=tool_image_refs(self.task),
            )
        finally:
            reset_lifecycle_intent_collector(lifecycle_token)
            reset_trace(trace_token)
        if result.ok and bubbled:
            state.lifecycle_intents.extend(bubbled)
        return result

    def _register_finalize_intent(
        self,
        state: TurnState,
        args: dict[str, Any],
    ) -> ToolResult:
        if not (state.final_text or "").strip():
            return ToolResult(
                ok=False,
                summary="",
                outputs=[],
                console="",
                doc_links=[],
                error=(
                    "finalize_self_update requires a non-empty user-facing final summary "
                    "before registering the deferred lifecycle intent"
                ),
            )
        if state.lifecycle_intents:
            return ToolResult(
                ok=False,
                summary="",
                outputs=[],
                console="",
                doc_links=[],
                error="only one deferred lifecycle intent is allowed per turn",
            )
        state.lifecycle_intents.append(
            DeferredLifecycleIntent(
                name="finalize_self_update",
                arguments=dict(args),
                source="subagent" if self.session.trace_depth > 0 else "main",
            )
        )
        return ToolResult(
            ok=True,
            summary="已登记延迟自更新；最终回复完成 ACP 投递后才会启动重启。",
            outputs=[],
            console="",
            doc_links=[],
        )

    def _append_tool_message(
        self,
        state: TurnState,
        tool_call: dict[str, Any],
        name: str,
        tool_result: ToolResult,
        *,
        execution_name: str | None = None,
    ) -> dict[str, Any]:
        payload = tool_result.to_llm_payload()
        if self.session.tool_payload_filter is not None:
            payload = self.session.tool_payload_filter(payload)
        payload = self.session.executor.project_result(execution_name or name, payload)
        tool_msg = {
            "role": "tool",
            "tool_call_id": tool_call.get("id", ""),
            "name": name,
            "content": json.dumps(payload, ensure_ascii=False),
        }
        if tool_result.ok and tool_result.images:
            from chatcopilot.core.tool_images import image_content_blocks
            tool_msg["content"] = [{"type": "text", "text": tool_msg["content"]},
                                   *image_content_blocks(tool_result.images)]
        self.session._messages.append(tool_msg)
        if state.llm_view is not None and state.llm_view is not self.session._messages:
            state.llm_view.append(tool_msg)
        state.messages = self.session._messages
        return tool_msg

    def _patch_last_assistant_content(self, text: str, state: TurnState) -> None:
        if self.session._messages and self.session._messages[-1].get("role") == "assistant":
            self.session._messages[-1]["content"] = text
        if (
            state.llm_view is not None
            and state.llm_view is not self.session._messages
            and state.llm_view
            and state.llm_view[-1].get("role") == "assistant"
        ):
            state.llm_view[-1]["content"] = text


def _text_only_messages(
    messages: list[dict[str, Any]],
    *,
    prompt_prefix_length: int,
) -> list[dict[str, Any]]:
    """Return a topic-routing view containing only textual content blocks."""
    out: list[dict[str, Any]] = []
    if (
        isinstance(prompt_prefix_length, bool)
        or not isinstance(prompt_prefix_length, int)
        or prompt_prefix_length < 0
        or prompt_prefix_length > len(messages)
    ):
        raise ValueError("prompt_prefix_length is outside the message view")
    for message in messages[prompt_prefix_length:]:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, list):
            item["content"] = "\n".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ).strip()
        out.append(item)
    return out


__all__ = ["TurnOps", "TurnState"]
