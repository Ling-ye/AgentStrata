from __future__ import annotations

import os
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from chatcopilot.agent.runtimes.codex_app_server import AppServerProjector
from chatcopilot.contracts.agent import AgentContentDelta, AgentMessageObserved, LlmCallFinished, SpanFinished, SpanUpdated
from chatcopilot.contracts.cancellation import CancellationRequested
from chatcopilot.core.agent_process import AgentProcessAdapter
from chatcopilot.external_tools.codex_cli.app_server import AppServerProcess, CodexRpcError, run_app_server


def projector(events, *, initial_usage=None):
    value = AppServerProjector(model="fixture", iteration=0, trace_id="run-fixture", llm_span_id="backend",
        parent_span_id="actor", context_snapshot_id="context", on_event=events.append,
        on_thread_started=lambda _: None, initial_usage=initial_usage)
    value.bind_thread("thread-fixture")
    value.consume_notification("turn/started", {"threadId": "thread-fixture", "turn": {"id": "turn-fixture"}})
    return value


def emit(value, method, **params):
    value.consume_notification(method, {"threadId": "thread-fixture", "turnId": "turn-fixture", **params})


def test_public_summary_sections_messages_tools_and_final_are_separate():
    events = []
    value = projector(events, initial_usage={})
    emit(value, "item/started", item={"type": "reasoning", "id": "reason"})
    emit(value, "item/reasoning/summaryTextDelta", itemId="reason", summaryIndex=0, delta="Checking")
    emit(value, "item/reasoning/summaryTextDelta", itemId="reason", summaryIndex=1, delta="Resolved")
    value.flush(force=True)
    emit(value, "item/reasoning/textDelta", itemId="reason", delta="hidden-content")
    emit(value, "item/completed", item={"type": "reasoning", "id": "reason",
        "summary": ["Checking", "Resolved"], "content": ["hidden-content"]})
    emit(value, "item/started", item={"type": "agentMessage", "id": "progress", "phase": "commentary", "text": ""})
    emit(value, "item/agentMessage/delta", itemId="progress", delta="Working")
    emit(value, "item/completed", item={"type": "agentMessage", "id": "progress", "phase": "commentary", "text": "Working"})
    emit(value, "item/started", item={"type": "commandExecution", "id": "cmd", "command": "pwd", "cwd": "/workspace"})
    emit(value, "item/commandExecution/outputDelta", itemId="cmd", delta="/workspace")
    emit(value, "item/completed", item={"type": "commandExecution", "id": "cmd", "command": "pwd",
        "aggregatedOutput": "/workspace", "exitCode": 0, "status": "completed"})
    emit(value, "item/completed", item={"type": "mcpToolCall", "id": "mcp", "server": "fixture", "tool": "lookup",
        "arguments": {"query": "topic"}, "result": {"content": ["result"]}, "status": "completed"})
    emit(value, "item/completed", item={"type": "fileChange", "id": "file", "changes": [{"path": "demo", "diff": "+one"}]})
    final = {"type": "agentMessage", "id": "final", "phase": "final_answer", "text": "Done"}
    emit(value, "item/completed", item=final)
    emit(value, "item/completed", item=final)
    emit(value, "item/agentMessage/delta", itemId="final", delta="late")
    emit(value, "thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 10, "outputTokens": 4,
        "cachedInputTokens": 5, "reasoningOutputTokens": 2, "totalTokens": 14}})
    emit(value, "turn/completed", turn={"id": "turn-fixture", "status": "completed"})
    value.finish(returncode=0)
    assert value.final_text == "Done"
    assert len([e for e in events if isinstance(e, AgentMessageObserved) and e.message_kind == "final"]) == 1
    deltas = [e for e in events if isinstance(e, AgentContentDelta)]
    assert {e.content_kind for e in deltas} == {"message", "public_summary", "command_output"}
    assert [e.section for e in deltas if e.content_kind == "public_summary"] == [0, 1]
    saved = [AgentProcessAdapter().project(e) for e in events]
    assert "hidden-content" not in repr(saved) and "late" not in repr(saved)
    assert "aggregated_output" in repr(saved) and "topic" in repr(saved) and "+one" in repr(saved)
    finished = [e for e in events if isinstance(e, LlmCallFinished)]
    assert len(finished) == 1 and finished[0].usage["total_tokens"] == 14


def test_thread_metadata_is_not_persisted_as_resume_before_turn_acceptance():
    persisted = []
    value = AppServerProjector(model="fixture", iteration=0, trace_id="run", llm_span_id="backend",
        parent_span_id="actor", context_snapshot_id="context", on_event=lambda _: None,
        on_thread_started=persisted.append)
    value.bind_thread("thread-fixture")
    assert persisted == []
    value.consume_notification("turn/started", {"threadId": "thread-fixture", "turn": {"id": "turn-fixture"}})
    value.consume_notification("turn/started", {"threadId": "thread-fixture", "turn": {"id": "turn-fixture"}})
    assert persisted == ["thread-fixture"]


def test_buffered_message_keeps_start_order_and_initial_public_text():
    events = []
    value = projector(events)
    emit(value, "item/started", item={"type": "agentMessage", "id": "message", "phase": "commentary", "text": "first "})
    emit(value, "item/started", item={"type": "reasoning", "id": "reasoning"})
    emit(value, "item/agentMessage/delta", itemId="message", delta="second")
    value.flush(force=True)
    assert isinstance(events[0], AgentMessageObserved) and events[0].phase == "start"
    assert events[1].kind == "reasoning"
    assert next(e.text for e in events if isinstance(e, AgentContentDelta)) == "first second"


def test_resumed_usage_uses_baseline_and_never_claims_unknown_thread_total():
    for baseline, expected in [(None, None), ({"inputTokens": 100, "outputTokens": 30, "totalTokens": 130}, 15)]:
        events = []
        value = projector(events, initial_usage=baseline)
        emit(value, "thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 110,
            "outputTokens": 35, "totalTokens": 145, "cachedInputTokens": 0, "reasoningOutputTokens": 0}})
        emit(value, "turn/completed", turn={"id": "turn-fixture", "status": "completed"})
        value.finish(returncode=0)
        usage = next(e.usage for e in events if isinstance(e, LlmCallFinished))
        assert (usage["total_tokens"] if usage else None) == expected


def test_plan_revisions_remain_visible_and_terminal_error_has_provider_detail():
    events = []
    value = projector(events)
    for status in ("pending", "inProgress", "completed"):
        emit(value, "turn/plan/updated", plan=[{"step": "check", "status": status}])
    emit(value, "turn/completed", turn={"id": "turn-fixture", "status": "failed", "error": {"message": "fixture failure"}})
    value.finish(returncode=0)
    plans = [e for e in events if isinstance(e, SpanUpdated) and e.kind == "plan"]
    assert [e.revision for e in plans] == [1, 2, 3]
    finished = next(e for e in events if isinstance(e, SpanFinished) and e.kind == "plan")
    assert not finished.ok and finished.data["output"]["plan"][0]["status"] == "completed"
    assert value.failure_detail == "fixture failure"


def test_provider_error_info_survives_until_terminal_and_ignores_other_turns():
    value = projector([])
    emit(value, "error", error={"message": "Authentication request failed", "codexErrorInfo": "usageLimitExceeded"})
    emit(value, "error", turnId="other", error={"message": "other", "codexErrorInfo": "unauthorized"})
    emit(value, "turn/completed", turn={"id": "turn-fixture", "status": "failed",
        "error": {"message": "final failure", "codexErrorInfo": None}})
    assert value.failure_info == "usageLimitExceeded"
    assert value.failure_detail == "final failure"
    emit(value, "error", error={"message": "late error", "codexErrorInfo": "unauthorized"})
    assert value.failure_info == "usageLimitExceeded"


def test_cancel_flushes_bounded_observed_text_and_ignores_other_turns():
    events = []
    value = projector(events)
    emit(value, "item/started", item={"type": "commandExecution", "id": "cmd", "command": "test"})
    emit(value, "item/commandExecution/outputDelta", itemId="cmd", delta="x" * 100000)
    emit(value, "item/commandExecution/outputDelta", itemId="cmd", delta="wrong-turn", turnId="other")
    value.fail(reason="cancelled")
    assert "wrong-turn" not in repr(events)
    delta = next(e for e in events if isinstance(e, AgentContentDelta))
    final = next(e for e in events if isinstance(e, SpanFinished) and e.kind == "command")
    assert len(delta.text.encode()) == 48 * 1024 and delta.capture_state == "truncated"
    assert final.data["status"] == "cancelled"
    assert final.data["output"]["aggregated_output"] == delta.text


_SERVER = '''
import json,sys,time
mode=sys.argv[1]
def send(value): print(json.dumps(value), flush=True)
for raw in sys.stdin:
 r=json.loads(raw);method=r.get('method');params=r.get('params',{})
 if len(sys.argv)>2 and method:
  with open(sys.argv[2],'a') as audit: audit.write(method+'\\n')
 if mode=='no_ack:'+str(method): continue
 if method=='initialized': continue
 if method=='initialize':
  assert params['capabilities']['experimentalApi'] is True
  if mode=='rpc_error':
   send({'id':r['id'],'error':{'code':-32601,'message':'authentication method unavailable',
     'data':{'codexErrorInfo':'badRequest','token':'fixture-private-data'}}})
   continue
  send({'id':r['id'],'result':{}})
 elif method=='account/login/start': send({'id':r['id'],'result':{}})
 elif method in ('thread/start','thread/resume'):
  if method=='thread/resume': assert params['excludeTurns'] is True
  send({'id':r['id'],'result':{'thread':{'id':params.get('threadId','thread-fixture')},'instructionSources':[]}})
 elif method=='turn/start':
  if mode=='image':
   with open(sys.argv[2]+'.input','w') as out: json.dump(params['input'],out)
  if mode=='disconnect': sys.exit(0)
  send({'id':r['id'],'result':{'turn':{'id':'turn-fixture'}}})
  send({'method':'turn/started','params':{'threadId':'thread-fixture','turn':{'id':'turn-fixture'}}})
  if mode=='interaction':
   send({'id':91,'method':'item/permissions/requestApproval','params':{}})
  elif mode=='large':
   send({'method':'item/completed','params':{'threadId':'thread-fixture','turnId':'turn-fixture',
     'item':{'id':'cmd','type':'commandExecution','command':'cat log','aggregatedOutput':'x'*(2*1024*1024),'exitCode':0}}})
   send({'method':'turn/completed','params':{'threadId':'thread-fixture','turn':{'id':'turn-fixture','status':'completed'}}})
  elif mode in ('complete','slow','image'):
   if mode=='slow': time.sleep(.8)
   send({'method':'item/completed','params':{'threadId':'thread-fixture','turnId':'turn-fixture',
     'item':{'id':'answer','type':'agentMessage','phase':'final_answer','text':'done'}}})
   send({'method':'turn/completed','params':{'threadId':'thread-fixture','turn':{'id':'turn-fixture','status':'completed'}}})
 elif method=='turn/interrupt':
  send({'id':r['id'],'result':{}})
  send({'method':'turn/completed','params':{'threadId':'thread-fixture','turn':{'id':'turn-fixture','status':'interrupted'}}})
'''


def run_fixture(tmp_path, mode, *, on_poll=lambda: None, thread_id="", timeout_seconds=2,
                request_timeout_seconds=None, authentication=None, connection=None, image_urls=()):
    script = tmp_path / "server.py"
    script.write_text(_SERVER)
    events, threads = [], []
    result = run_app_server([sys.executable, str(script), mode, str(tmp_path / "requests.txt")], cwd=tmp_path, env=dict(os.environ),
        prompt="fixture", model="model", effort="medium", thread_id=thread_id, image_paths=(), image_urls=image_urls, timeout_seconds=timeout_seconds,
        on_notification=lambda method, params: events.append((method, params)), on_thread=threads.append, on_poll=on_poll,
        request_timeout_seconds=request_timeout_seconds, authentication=authentication, connection=connection)
    return result, threads, events


@pytest.mark.parametrize("size", [2 * 1024 * 1024, 9 * 1024 * 1024])
def test_stdio_accepts_bounded_multi_megabyte_command_record(tmp_path, size):
    script = tmp_path / "server.py"
    script.write_text(_SERVER.replace("2*1024*1024", str(size)))
    events = []
    run_app_server([sys.executable, str(script), "large"], cwd=tmp_path, env=dict(os.environ),
        prompt="fixture", model="model", effort="medium", thread_id="", image_paths=(), timeout_seconds=3,
        on_notification=lambda method, params: events.append((method, params)), on_thread=lambda _: None,
        on_poll=lambda: None)
    command = next(params["item"] for method, params in events
                   if method == "item/completed" and params["item"]["type"] == "commandExecution")
    assert len(command["aggregatedOutput"]) == size


def test_stdio_honors_explicit_smaller_record_budget(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(_SERVER)
    with pytest.raises(RuntimeError, match="protocol record exceeds"):
        run_app_server([sys.executable, str(script), "large"], cwd=tmp_path, env=dict(os.environ),
            prompt="fixture", model="model", effort="medium", thread_id="", image_paths=(), timeout_seconds=3,
            on_notification=lambda *_: None, on_thread=lambda _: None, on_poll=lambda: None,
            max_record_bytes=1024 * 1024)


@pytest.mark.parametrize("thread_id", ["", "thread-fixture"])
@pytest.mark.parametrize("timeout_seconds", [2, None])
def test_stdio_handshake_new_and_resume(tmp_path, thread_id, timeout_seconds):
    result, threads, events = run_fixture(tmp_path, "complete", thread_id=thread_id, timeout_seconds=timeout_seconds)
    assert result.returncode == 0 and threads == ["thread-fixture"]
    assert any(method == "item/completed" for method, _ in events)


@pytest.mark.parametrize("mode,match", [("disconnect", "disconnected"), ("interaction", "interaction rejected")])
def test_stdio_disconnect_and_permission_requests_fail_without_replay(tmp_path, mode, match):
    with pytest.raises(RuntimeError, match=match):
        run_fixture(tmp_path, mode)


def test_stdio_cancellation_and_timeout_are_bounded(tmp_path):
    started = time.monotonic()
    def cancel():
        if time.monotonic() - started > .25:
            raise CancellationRequested()
    with pytest.raises(CancellationRequested):
        run_fixture(tmp_path, "wait", on_poll=cancel, request_timeout_seconds=.5)
    assert time.monotonic() - started < 4
    with pytest.raises(subprocess.TimeoutExpired):
        run_fixture(tmp_path, "wait")


def test_rpc_error_retains_code_and_data_without_rendering_private_data(tmp_path):
    with pytest.raises(CodexRpcError) as caught:
        run_fixture(tmp_path, "rpc_error")
    error = caught.value
    assert error.method == "initialize" and error.code == -32601
    assert error.data == {"codexErrorInfo": "badRequest", "token": "fixture-private-data"}
    assert "fixture-private-data" not in str(error)


@pytest.mark.parametrize("method", ["initialize", "account/login/start", "thread/start", "thread/resume", "turn/start"])
def test_control_request_timeout_does_not_wait_for_turn_deadline_or_replay(tmp_path, method):
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_fixture(tmp_path, "no_ack:" + method, timeout_seconds=20, request_timeout_seconds=.5,
            thread_id="thread-fixture" if method == "thread/resume" else "",
            authentication={"type": "chatgptAuthTokens", "accessToken": "fixture", "chatgptAccountId": "account"})
    assert caught.value.cmd == "App Server " + method
    assert time.monotonic() - started < 3
    assert (tmp_path / "requests.txt").read_text().splitlines().count(method) == 1


def test_control_request_is_also_bounded_by_remaining_turn_time(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_fixture(tmp_path, "no_ack:initialize", timeout_seconds=.2, request_timeout_seconds=20)
    assert isinstance(caught.value.cmd, list)  # The existing turn deadline fired first.


def test_acknowledged_long_turn_and_reused_connection_outlive_request_timeout(tmp_path):
    connection = []
    try:
        result, _, _ = run_fixture(tmp_path, "slow", request_timeout_seconds=.5, connection=connection)
        assert result.returncode == 0
        pid = connection[0].process.pid
        result, _, _ = run_fixture(tmp_path, "slow", thread_id="thread-fixture",
            request_timeout_seconds=.5, connection=connection)
        assert result.returncode == 0 and connection[0].process.pid == pid
    finally:
        for process in connection:
            process.__exit__(None, None, None)


_DUPLEX_SERVER = '''
import json,sys
turn=0
waiting=set()
def send(v): print(json.dumps(v), flush=True)
def done():
 send({'method':'turn/completed','params':{'threadId':'thread','turn':{'id':str(turn),'status':'completed'}}})
 send({'id':'idle-refresh','method':'account/chatgptAuthTokens/refresh','params':{}})
for line in sys.stdin:
 r=json.loads(line);m=r.get('method');p=r.get('params',{})
 if m=='initialized': continue
 if m in ('initialize','account/login/start'): send({'id':r['id'],'result':{}})
 elif m in ('thread/start','thread/resume'):
  if m=='thread/start': assert p['dynamicTools'][0]['name']=='agentstrata'
  send({'id':r['id'],'result':{'thread':{'id':'thread'}}})
 elif m=='turn/start':
  turn+=1
  send({'id':r['id'],'result':{'turn':{'id':str(turn)}}})
  if turn==1:
   waiting={'tool','input','refresh'}
   for i,m in [('tool','item/tool/call'),('input','item/tool/requestUserInput'),('refresh','account/chatgptAuthTokens/refresh')]:
    send({'id':i,'method':m,'params':{'threadId':'thread','turnId':str(turn)}})
  else: done()
 elif m=='turn/interrupt':
  send({'id':r['id'],'result':{}})
  send({'method':'turn/completed','params':{'threadId':'thread','turn':{'id':str(turn),'status':'interrupted'}}})
 elif not m:
  waiting.discard(r.get('id'))
  if r.get('id')!='idle-refresh' and not waiting: done()
'''


def test_duplex_requests_do_not_block_refresh_and_idle_connection_reuses(tmp_path):
    script = tmp_path / "duplex.py"
    script.write_text(_DUPLEX_SERVER)
    release, tool_ready, input_ready, refreshed, idle_refreshed = (threading.Event() for _ in range(5))
    connection = []
    def handler(method, params):
        if method == "account/chatgptAuthTokens/refresh":
            (refreshed if params else idle_refreshed).set()
            return {"accessToken": "fixture", "chatgptAccountId": "account"}
        (tool_ready if method == "item/tool/call" else input_ready).set()
        assert release.wait(3)
        return {"success": True} if method == "item/tool/call" else {"answers": {}}
    def run(thread_id):
        return run_app_server([sys.executable, str(script)], cwd=tmp_path, env=dict(os.environ),
            prompt="test", model="test", effort="medium", thread_id=thread_id, image_paths=(), timeout_seconds=5,
            on_notification=lambda *args: None, on_thread=lambda *args: None, on_poll=lambda: None,
            on_request=handler, connection=connection, dynamic_tools=[{"type":"namespace", "name":"agentstrata", "tools":[]}])
    try:
        with ThreadPoolExecutor() as pool:
            future = pool.submit(run, "")
            assert tool_ready.wait(3) and input_ready.wait(3) and refreshed.wait(3)
            assert not future.done()
            release.set()
            assert future.result(timeout=3).returncode == 0
        assert idle_refreshed.wait(3)
        pid = connection[0].process.pid
        assert run("thread").returncode == 0
        assert len(connection) == 1 and connection[0].process.pid == pid
    finally:
        release.set()
        for item in connection:
            item.__exit__(None, None, None)


def test_app_server_closes_all_pipes_after_failed_flush(tmp_path):
    with AppServerProcess([sys.executable, "-c", "pass"], cwd=tmp_path, env=dict(os.environ),
                          timeout_seconds=5, on_notification=lambda *_: None, on_poll=lambda: None) as rpc:
        rpc.process.wait(timeout=5)
        with pytest.raises(BrokenPipeError):
            rpc.send({"id": "late-reply", "result": {}})
    assert all(stream.closed for stream in (rpc.process.stdin, rpc.process.stdout, rpc.process.stderr))
