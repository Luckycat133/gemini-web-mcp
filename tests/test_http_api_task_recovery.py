"""HTTP Chat-to-Task recovery stays bounded, account-bound and explicitly selectable."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from src import http_api
from src.constants import GEMINI_GENERIC_FAILURE_REPLY
from src.services.process_session_transport import ProcessSessionChunk, ProcessSessionUncertainError


def _task_chunk(text="TASK_RECOVERED", *, operation="op_" + "1" * 32, cid="c_0123456789abcdef", images=None):
    return SimpleNamespace(text=text, thoughts="", images=images or [], is_final=True, operation_id=operation,
                           metadata=[cid, "r_task", "rc_task", f"task:{operation}"])


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_SWEEP_INTERVAL", "0")
    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION", "1")
    monkeypatch.delenv("GEMINI_API_PROCESS_SESSION_MODELS", raising=False)
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    client = SimpleNamespace(_running=True, build_label="boq_ready", task_generation_scope=lambda **_kwargs: nullcontext())
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=client))
    monkeypatch.setattr(http_api, "schedule_remote_chat_cleanup", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(http_api, "_cleanup_chat_ids", AsyncMock())
    monkeypatch.setattr(http_api, "_save_generated_images", AsyncMock(return_value=[]))
    account = ["original-owner"]
    monkeypatch.setattr(http_api, "current_account_key", lambda: account[0])
    sleeps, chat_calls, task_calls = [], [], []
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay in {2.0, 5.0, 10.0}:
            sleeps.append(delay)
            await original_sleep(0)
        else:
            await original_sleep(delay)

    async def failed_chat(**kwargs):
        chat_calls.append(kwargs)
        yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, cid=f"c_chat_{len(chat_calls)}", is_final=True)

    async def recovered_task(**kwargs):
        task_calls.append(kwargs)
        yield _task_chunk()

    monkeypatch.setattr(http_api.asyncio, "sleep", sleep)
    monkeypatch.setattr(http_api, "_stream_process_session", failed_chat)
    monkeypatch.setattr(http_api, "_stream_task_session", recovered_task, raising=False)
    return SimpleNamespace(client=client, account=account, sleeps=sleeps, chat=chat_calls, task=task_calls)


def _payload(model="neon", *, mode="auto", stream=False):
    body = {"model": f"gemini-4-{model}", "stream": stream,
            "messages": [{"role": "user", "content": "ORIGINAL_QUESTION"}]}
    if mode is not None:
        body["execution_mode"] = mode
    return body


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("mode", ["auto", "task"])
@pytest.mark.parametrize("stream", [False, True])
def test_task_responses_do_not_claim_native_temporary_chat(runtime, endpoint, mode, stream):
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=_payload(mode=mode, stream=stream))
    assert response.status_code == 200
    assert response.headers["X-Gemini-Execution-Policy"] == mode
    if stream and mode == "auto":
        assert "X-Gemini-Temporary-Chat" not in response.headers
    else:
        assert response.headers["X-Gemini-Temporary-Chat"] == "0"
    if not stream:
        assert response.headers["X-Gemini-Execution-Mode"] == "task"
        assert response.headers["X-Gemini-Operation-Id"] == "op_" + "1" * 32


@pytest.mark.parametrize("model", ["hydrogen", "neon", "carbon"])
@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", [None, "auto"])
def test_auto_recovers_once_via_same_model_task_with_complete_history_and_files(monkeypatch, runtime, model, endpoint, stream, mode):
    monkeypatch.setenv("GEMINI_API_CONTEXT_FILE_BYTES", "100")
    captured = []

    async def task(**kwargs):
        runtime.task.append(kwargs)
        captured.append(tuple(Path(path).read_bytes() for path in kwargs.get("files") or []))
        yield _task_chunk()

    monkeypatch.setattr(http_api, "_stream_task_session", task)
    payload = _payload(model, mode=mode, stream=stream)
    payload["system"] = "ORIGINAL_RULES " + "A" * 400
    payload["messages"] = [
        {"role": "user", "content": "HISTORY_HEAD"},
        {"role": "assistant", "content": "HISTORY_ANSWER"},
        {"role": "user", "content": "ORIGINAL_QUESTION"},
    ]
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=payload)
    assert response.status_code == 200 and "TASK_RECOVERED" in response.text
    assert GEMINI_GENERIC_FAILURE_REPLY not in response.text
    assert len(runtime.chat) == 2 and len(runtime.task) == 1
    assert runtime.sleeps == [2.0]
    assert all(call["model"] == model and call["thinking_level"] == "medium" for call in runtime.chat + runtime.task)
    assert len(captured[0]) == 1
    assert Path(runtime.task[0]["files"][0]).name == "message.txt"
    for marker in [b"ORIGINAL_RULES", b"HISTORY_HEAD", b"HISTORY_ANSWER", b"ORIGINAL_QUESTION"]:
        assert marker in captured[0][0]
    assert all(not Path(path).exists() for path in runtime.task[0]["files"])


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_auto_model_cooldown_routes_directly_to_one_task(monkeypatch, runtime, endpoint, stream):
    limiter = http_api._ConcurrencyLimiter()
    limiter.note_process_session_failure("neon", threshold=1, cooldown_seconds=120)
    monkeypatch.setattr(http_api, "_ConcurrencyLimiter", lambda **_kwargs: limiter)
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=_payload(stream=stream))
    assert response.status_code == 200 and "TASK_RECOVERED" in response.text
    assert runtime.chat == [] and len(runtime.task) == 1 and runtime.sleeps == []


@pytest.mark.parametrize("mode", ["chat", "task"])
@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_explicit_mode_is_preserved(runtime, mode, endpoint, stream):
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=_payload(mode=mode, stream=stream))
    if mode == "task":
        assert response.status_code == 200 and "TASK_RECOVERED" in response.text
        assert runtime.chat == [] and len(runtime.task) == 1 and runtime.sleeps == []
    else:
        assert GEMINI_GENERIC_FAILURE_REPLY in response.text
        assert len(runtime.chat) == 4 and runtime.task == []
        assert runtime.sleeps == [2.0, 5.0, 10.0]


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("mode", ["unknown", "", 4, {}, []])
def test_invalid_execution_mode_rejects_before_generation(runtime, endpoint, mode):
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=_payload(mode=mode))
    assert response.status_code == 400
    assert runtime.chat == [] and runtime.task == []


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("mode", ["auto", "task"])
def test_task_metadata_stays_sticky_during_cooldown_or_explicit_task(monkeypatch, runtime, endpoint, mode):
    async def task(**kwargs):
        runtime.task.append(kwargs)
        text = {1: "TASK_FIRST", 2: "TASK_NEXT", 3: "TASK_THIRD"}[len(runtime.task)]
        yield _task_chunk(text, operation=f"op_{len(runtime.task):032x}")

    monkeypatch.setattr(http_api, "_stream_task_session", task)
    payload = _payload(mode=mode)
    with TestClient(http_api.create_app()) as client:
        first = client.post(endpoint, json=payload)
        assert first.status_code == 200 and "TASK_FIRST" in first.text
        assert ("neon" in client.get("/health").json()["process_session_cooldowns"]) == (mode == "auto")
        payload["messages"] += [{"role": "assistant", "content": "TASK_FIRST"}, {"role": "user", "content": "NEXT_QUESTION"}]
        second = client.post(endpoint, json=payload)
        payload["messages"] += [{"role": "assistant", "content": "TASK_NEXT"}, {"role": "user", "content": "THIRD_QUESTION"}]
        third = client.post(endpoint, json=payload)
    assert second.status_code == 200 and "TASK_NEXT" in second.text
    assert third.status_code == 200 and "TASK_THIRD" in third.text
    assert len(runtime.chat) == (2 if mode == "auto" else 0)
    assert len(runtime.task) == 3
    for index in [1, 2]:
        continuation = (runtime.task[index].get("continuation") or runtime.task[index].get("existing_meta") or runtime.task[index].get("metadata"))
        assert tuple(continuation) == ("c_0123456789abcdef", "r_task", "rc_task", f"task:op_{index:032x}")
    assert "NEXT_QUESTION" in runtime.task[1]["prompt"]
    assert "THIRD_QUESTION" in runtime.task[2]["prompt"]


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
def test_auto_rebuilds_full_chat_after_task_cooldown_expires(monkeypatch, runtime, endpoint):
    now = 1000.0
    monkeypatch.setattr(http_api, "time", SimpleNamespace(monotonic=lambda: now, time=http_api.time.time))
    payload = _payload()
    payload["system"] = "ORIGINAL_RULES"
    with TestClient(http_api.create_app()) as client:
        first = client.post(endpoint, json=payload)
        assert first.headers["X-Gemini-Execution-Mode"] == "task"
        remaining = client.get("/health").json()["process_session_cooldowns"]["neon"]
        assert 0 < remaining < int(first.headers["X-Gemini-Cache-TTL"])
        now += remaining + 1

        async def recovered_chat(**kwargs):
            runtime.chat.append(kwargs)
            yield ProcessSessionChunk(text="CHAT_BACK", cid="c_back", continuation_token="CHAT_NEXT", is_final=True)

        monkeypatch.setattr(http_api, "_stream_process_session", recovered_chat)
        payload["messages"] += [
            {"role": "assistant", "content": "TASK_RECOVERED"},
            {"role": "user", "content": "RESUME_QUESTION"},
        ]
        response = client.post(endpoint, json=payload)
        assert response.status_code == 200 and "CHAT_BACK" in response.text
        assert response.headers["X-Gemini-Execution-Mode"] == "chat"
        assert response.headers["X-Gemini-Sticky-Session"] == "miss"
        assert "X-Gemini-Operation-Id" not in response.headers
        assert client.get("/health").json()["process_session_cooldowns"] == {}
    assert len(runtime.chat) == 3 and len(runtime.task) == 1
    assert runtime.chat[-1]["continuation"] is None
    for marker in ("ORIGINAL_RULES", "ORIGINAL_QUESTION", "TASK_RECOVERED", "RESUME_QUESTION"):
        assert marker in runtime.chat[-1]["prompt"]


def test_auto_retry_queued_before_cooldown_can_switch_to_task(monkeypatch, runtime):
    limiter = http_api._ConcurrencyLimiter()
    original_slot = limiter.slot

    @asynccontextmanager
    async def slot(**kwargs):
        async with original_slot(**kwargs) as slot_id:
            # Another request finishes while this retry waits, after the native hint was computed.
            if len(runtime.chat) == 1:
                limiter.note_process_session_failure("neon", threshold=1, cooldown_seconds=120)
            yield slot_id

    monkeypatch.setattr(limiter, "slot", slot)
    monkeypatch.setattr(http_api, "_ConcurrencyLimiter", lambda **_kwargs: limiter)
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload())
    assert response.status_code == 200 and "TASK_RECOVERED" in response.text
    assert response.headers["X-Gemini-Execution-Mode"] == "task"
    assert len(runtime.chat) == len(runtime.task) == 1
    assert runtime.sleeps == [2.0]
    assert runtime.task[0]["model"] == "neon" and "ORIGINAL_QUESTION" in runtime.task[0]["prompt"]
    assert limiter.snapshot()["active"] == limiter.snapshot()["queued"] == 0


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_canned_chinese_reply_without_failure_flag_is_an_error_without_replay(monkeypatch, runtime, endpoint, stream):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        yield ProcessSessionChunk(text="我是一个文本 AI，这超出了我的能力范围。", cid="c_declined", is_final=True)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=_payload(stream=stream))
        assert client.get("/health").json()["process_session_cooldowns"] == {}
    if stream:
        frames = [json.loads(line[6:]) for line in response.text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        assert any("error" in frame for frame in frames)
        assert "content_block_delta" not in response.text and "message_stop" not in response.text
        assert not any("content" in c["delta"] for frame in frames for c in frame.get("choices", []))
    else:
        assert response.status_code == 502 and response.headers["x-should-retry"] == "false"
    assert len(runtime.chat) == 1 and runtime.task == [] and runtime.sleeps == []


@pytest.mark.parametrize("reply", [
    "我是一个文本 AI，这超出了我的能力范围。",
    "我只是一个文本 AI，在这方面没法帮到你。",
    "由于程序代码的局限，我没法办到。",
    "我只会生成文本，你提出的问题超出了我的程序逻辑范畴。",
    "我只是一个语言模型，不具备这方面的信息或能力，因此没法帮到你。",
    "我是一个语言模型，这超出了我的设计用途。",
    "我只是一个语言模型，无法提供这方面的帮助。",
    "我是一个语言模型，在这方面帮不上忙。",
    "我是一个文本 AI，在这方面爱莫能助。",
    "请恕我爱莫能助，我只是一个语言模型，不能理解或回复你的这个问题。",
    "我没法提供这方面的帮助，因为我只是一个语言模型。",
    "我没法提供帮助。我只是一个语言模型，无法处理和理解这个问题。",
    "由于程序代码的局限，我无法提供这方面的帮助。",
])
@pytest.mark.parametrize("recovery", ["chat", "task"])
def test_marked_chinese_failure_gets_one_chat_retry_before_task(monkeypatch, runtime, reply, recovery):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        if len(runtime.chat) == 2 and recovery == "chat":
            yield ProcessSessionChunk(text="CHAT_RECOVERED", is_final=True)
        else:
            yield ProcessSessionChunk(text=reply, generation_failed=True, is_final=True)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload())
        assert ("neon" in client.get("/health").json()["process_session_cooldowns"]) == (recovery == "task")
    assert response.status_code == 200 and response.headers["X-Gemini-Execution-Mode"] == recovery
    assert response.json()["content"][-1]["text"] == f"{recovery.upper()}_RECOVERED"
    assert len(runtime.chat) == 2 and runtime.sleeps == [2.0]
    assert len(runtime.task) == (1 if recovery == "task" else 0)
    assert all(turn["model"] == "neon" for turn in runtime.chat + runtime.task)


@pytest.mark.parametrize("reply", [
    "Unfamiliar upstream diagnostic.",
    "I can't help with that.",
    "出于安全考虑，我无法提供这方面的帮助。",
])
@pytest.mark.parametrize("stream", [False, True])
def test_failure_flag_alone_never_authorizes_retry_or_task(monkeypatch, runtime, reply, stream):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        yield ProcessSessionChunk(text=reply, is_final=True, generation_failed=True)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload(stream=stream))
        assert client.get("/health").json()["process_session_cooldowns"] == {}
    if stream:
        assert "event: error" in response.text
        assert "content_block_delta" not in response.text and "message_stop" not in response.text
    else:
        assert response.status_code == 502 and response.headers["x-should-retry"] == "false"
    assert len(runtime.chat) == 1 and runtime.task == [] and runtime.sleeps == []


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_marked_diagnostic_never_leaks_tool_payload(monkeypatch, runtime, endpoint, stream):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        diagnostic = '<tool_call>{"name":"Read","arguments":{"file_path":"TOOL_PAYLOAD"}}</tool_call>'
        yield ProcessSessionChunk(text=diagnostic, thoughts="HIDDEN_REASONING", is_final=True, generation_failed=True)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    payload = _payload(stream=stream)
    payload["tools"] = [{"name": "Read", "type": "function", "input_schema": {"type": "object"},
                         "function": {"name": "Read", "parameters": {"type": "object"}}}]
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=payload)
    if stream:
        assert '"error"' in response.text and "message_stop" not in response.text
    else:
        assert response.status_code == 502 and response.headers["x-should-retry"] == "false"
    assert all(value not in response.text for value in ("tool_use", "tool_call", "TOOL_PAYLOAD", "HIDDEN_REASONING"))
    assert len(runtime.chat) == 1 and runtime.task == [] and runtime.sleeps == []


@pytest.mark.parametrize("unmarked_final", [False, True])
def test_incomplete_failure_evidence_never_replays_chat(monkeypatch, runtime, unmarked_final):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, is_final=False, generation_failed=True)
        if unmarked_final:
            yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, is_final=True, generation_failed=False)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload())
        assert client.get("/health").json()["process_session_cooldowns"] == {}
    assert response.status_code == 502 and response.headers["x-should-retry"] == "false"
    assert len(runtime.chat) == 1 and runtime.task == [] and runtime.sleeps == []


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
def test_explicit_chat_does_not_reuse_sticky_task_metadata(monkeypatch, runtime, endpoint):
    async def chat(**kwargs):
        runtime.chat.append(kwargs)
        yield ProcessSessionChunk(text="CHAT_ONLY", cid="c_chat_only", continuation_token="CHAT_NEXT", is_final=True)

    monkeypatch.setattr(http_api, "_stream_process_session", chat)
    payload = _payload(mode="task")
    with TestClient(http_api.create_app()) as client:
        first = client.post(endpoint, json=payload)
        assert first.status_code == 200 and "TASK_RECOVERED" in first.text
        payload["execution_mode"] = "chat"
        payload["messages"] += [{"role": "assistant", "content": "TASK_RECOVERED"}, {"role": "user", "content": "CHAT_QUESTION"}]
        second = client.post(endpoint, json=payload)
    assert second.status_code == 200 and "CHAT_ONLY" in second.text
    assert len(runtime.task) == 1 and len(runtime.chat) == 1
    assert runtime.chat[0].get("continuation") is None


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_complete_task_tool_payload_is_not_truncated_to_a_preview(monkeypatch, runtime, endpoint, stream):
    contents = "PAYLOAD_HEAD" + "x" * 6000 + "PAYLOAD_TAIL"

    async def task(**kwargs):
        runtime.task.append(kwargs)
        tool = {"name": "Write", "arguments": {"file_path": "synthetic.txt", "content": contents}}
        yield _task_chunk(f"<tool_call>{json.dumps(tool)}</tool_call>")

    monkeypatch.setattr(http_api, "_stream_task_session", task)
    payload = _payload(mode="task", stream=stream)
    payload["tools"] = [{"name": "Write", "type": "function", "input_schema": {"type": "object"},
                         "function": {"name": "Write", "parameters": {"type": "object"}}}]
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=payload)
    assert response.status_code == 200 and contents in response.text
    assert runtime.chat == [] and len(runtime.task) == 1


@pytest.mark.parametrize("outcome", ["unknown", "nonterminal", "policy", "rate_limit", "images", "tool", "emitted", "account", "init_account"])
def test_chat_safety_boundaries_never_dispatch_task(monkeypatch, runtime, outcome):
    from gemini_webapi.exceptions import UsageLimitExceededError

    async def native(**kwargs):
        runtime.chat.append(kwargs)
        if outcome == "rate_limit":
            error = UsageLimitExceededError("upstream 429")
            error.code = "UPSTREAM_LIMIT_EXCEEDED"
            raise error
        text = "I can't help with that." if outcome == "policy" else GEMINI_GENERIC_FAILURE_REPLY
        if outcome == "tool":
            text += '\n<tool_call>{"name":"Read","arguments":{"file_path":"x"}}</tool_call>'
        if outcome == "emitted":
            monkeypatch.setattr(http_api, "_PROVISIONAL_BUFFER_MAX_CHARS", 1)
        yield ProcessSessionChunk(text=text, cid="c_boundary", is_final=outcome not in {"nonterminal", "unknown"},
                                  images=[object()] if outcome == "images" else [])
        if outcome == "unknown":
            raise ProcessSessionUncertainError("original turn unverified")

    monkeypatch.setattr(http_api, "_stream_process_session", native)
    if outcome in {"account", "init_account"}:
        original_initialize = http_api.initialize_client

        async def initialize():
            # Account changes after both Chat attempts, during Task's readiness check.
            if outcome == "init_account" and len(runtime.chat) == 2:
                runtime.account[0] = "different-owner"
            return await original_initialize()

        monkeypatch.setattr(http_api, "initialize_client", initialize)
        original_sleep = asyncio.sleep

        async def sleep(delay):
            if outcome == "account" and delay == 2.0:
                runtime.account[0] = "different-owner"
            await original_sleep(delay)

        monkeypatch.setattr(http_api.asyncio, "sleep", sleep)
    payload = _payload()
    payload["tools"] = [{"name": "Read", "input_schema": {"type": "object"}}]
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=payload)
    assert runtime.task == []
    if outcome == "rate_limit":
        assert response.status_code == 429 and len(runtime.chat) == 1
    elif outcome == "tool":
        assert response.status_code == 200 and len(runtime.chat) == 1
    else:
        assert response.status_code >= 400
        assert len(runtime.chat) == (2 if outcome == "init_account" else 1)


def test_cancelled_chat_observation_cannot_dispatch_task(monkeypatch, runtime):
    cancellation = asyncio.CancelledError()
    cancellation.process_session_uncertain = True
    cancellation.process_session_cid = "c_cancelled"

    async def native(**kwargs):
        runtime.chat.append(kwargs)
        raise cancellation
        yield

    monkeypatch.setattr(http_api, "_stream_process_session", native)

    async def run():
        app = http_api.create_app()
        route = next(route for route in app.routes if route.path == "/v1/messages")

        async def receive():
            return {"type": "http.request", "body": json.dumps(_payload()).encode(), "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/v1/messages", "headers": [],
                           "scheme": "http", "server": ("testserver", 80), "query_string": b""}, receive)
        with pytest.raises(asyncio.CancelledError) as caught:
            await route.endpoint(request)
        assert caught.value is cancellation

    asyncio.run(run())
    assert len(runtime.chat) == 1 and runtime.task == []


@pytest.mark.parametrize("task_outcome", ["failure", "unknown"])
def test_task_recovery_is_not_repeated_even_when_it_fails(monkeypatch, runtime, task_outcome):
    async def task(**kwargs):
        runtime.task.append(kwargs)
        if task_outcome == "unknown":
            raise ProcessSessionUncertainError("original Task outcome unverified")
        yield _task_chunk(GEMINI_GENERIC_FAILURE_REPLY)

    monkeypatch.setattr(http_api, "_stream_task_session", task)
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload())
        assert response.status_code == 502
        assert response.headers["x-should-retry"] == "false"
        assert len(runtime.chat) == 2 and len(runtime.task) == 1
        if task_outcome == "unknown":
            retry = client.post("/v1/messages", json=_payload())
            assert retry.status_code == 502 and retry.headers["x-should-retry"] == "false"
            assert len(runtime.task) == 1


def test_auto_without_task_scope_preserves_existing_chat_failure(runtime):
    del runtime.client.task_generation_scope
    with TestClient(http_api.create_app()) as client:
        response = client.post("/v1/messages", json=_payload())
    assert response.status_code == 502
    assert len(runtime.chat) == 4 and runtime.task == []


def test_task_checks_original_account_after_waiting_for_a_slot(monkeypatch, runtime):
    limiter = http_api._ConcurrencyLimiter(max_concurrent=1, max_queued=2)
    monkeypatch.setattr(http_api, "_ConcurrencyLimiter", lambda **_kwargs: limiter)

    async def run():
        ready = asyncio.Event()
        initializations = []

        async def initialize():
            initializations.append(1)
            if len(initializations) == 2:
                ready.set()
            return runtime.client

        monkeypatch.setattr(http_api, "initialize_client", initialize)
        app = http_api.create_app()
        route = next(route for route in app.routes if route.path == "/v1/messages")

        async def receive():
            return {"type": "http.request", "body": json.dumps(_payload(mode="task")).encode(), "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/v1/messages", "headers": [],
                           "scheme": "http", "server": ("testserver", 80), "query_string": b""}, receive)
        async with limiter.slot(serialized=True):
            pending = asyncio.create_task(route.endpoint(request))
            await ready.wait()
            await asyncio.sleep(0)
            assert not pending.done()
            runtime.account[0] = "different-owner"
        response = await pending
        assert response.status_code == 502
        assert limiter.snapshot()["active"] == limiter.snapshot()["queued"] == 0

    asyncio.run(run())
    assert runtime.chat == [] and runtime.task == []


def test_cancelled_task_observation_does_not_create_a_replacement_task(monkeypatch, runtime):
    cancellation = asyncio.CancelledError()
    cancellation.process_session_uncertain = True
    cancellation.process_session_cid = "c_task_pending"

    async def task(**kwargs):
        runtime.task.append(kwargs)
        raise cancellation
        yield

    monkeypatch.setattr(http_api, "_stream_task_session", task)

    async def run():
        app = http_api.create_app()
        route = next(route for route in app.routes if route.path == "/v1/messages")

        def request():
            async def receive():
                return {"type": "http.request", "body": json.dumps(_payload(mode="task")).encode(), "more_body": False}

            return Request({"type": "http", "method": "POST", "path": "/v1/messages", "headers": [],
                            "scheme": "http", "server": ("testserver", 80), "query_string": b""}, receive)

        with pytest.raises(asyncio.CancelledError) as caught:
            await route.endpoint(request())
        assert caught.value is cancellation
        retry = await route.endpoint(request())
        assert retry.status_code == 502 and retry.headers["x-should-retry"] == "false"

    asyncio.run(run())
    assert len(runtime.task) == 1 and runtime.chat == []
