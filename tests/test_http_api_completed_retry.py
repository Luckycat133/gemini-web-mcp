"""Only confirmed, unexposed native generation failures can be retried."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from src import http_api
from src.constants import GEMINI_GENERIC_FAILURE_REPLY
from src.services.process_session_transport import ProcessSessionChunk, ProcessSessionUncertainError


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_SWEEP_INTERVAL", "0")
    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION", "1")
    monkeypatch.delenv("GEMINI_API_PROCESS_SESSION_MODELS", raising=False)
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    client = SimpleNamespace(_running=True, build_label="boq_ready")
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=client))
    monkeypatch.setattr(http_api, "schedule_remote_chat_cleanup", lambda *args, **kwargs: None)
    monkeypatch.setattr(http_api, "_cleanup_chat_ids", AsyncMock())
    monkeypatch.setattr(http_api, "_save_generated_images", AsyncMock(return_value=[]))
    account = ["original-owner"]
    monkeypatch.setattr(http_api, "current_account_key", lambda: account[0])
    sleeps = []
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay in {2.0, 5.0, 10.0}:
            sleeps.append(delay)
            await original_sleep(0)
        else:
            await original_sleep(delay)

    monkeypatch.setattr(http_api.asyncio, "sleep", sleep)
    return client, account, sleeps


@pytest.mark.parametrize("model", ["hydrogen", "neon", "carbon"])
@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failed_attempts", [1, 3])
def test_verified_failure_retries_with_same_model_and_full_context(monkeypatch, runtime, model, endpoint, stream, failed_attempts):
    _, _, sleeps = runtime
    monkeypatch.setenv("GEMINI_API_CONTEXT_FILE_BYTES", "100")
    calls = []

    async def native(**kwargs):
        files = tuple(Path(p).read_bytes() for p in kwargs.get("files") or [])
        calls.append((kwargs, files))
        yield ProcessSessionChunk(
            text=GEMINI_GENERIC_FAILURE_REPLY if len(calls) <= failed_attempts else "RETRY_OK",
            thoughts="unexposed thinking" if len(calls) <= failed_attempts else "",
            cid=f"c_completed_{len(calls)}", continuation_token="done", is_final=True,
        )

    monkeypatch.setattr(http_api, "_stream_process_session", native)
    payload = {"model": f"gemini-4-{model}", "stream": stream, "system": "RULES " + "A" * 300,
               "messages": [{"role": "user", "content": "ORIGINAL_QUESTION"}]}
    with TestClient(http_api.create_app()) as client:
        response = client.post(endpoint, json=payload)
    assert response.status_code == 200
    assert "RETRY_OK" in response.text and GEMINI_GENERIC_FAILURE_REPLY not in response.text
    assert "unexposed thinking" not in response.text
    assert len(calls) == failed_attempts + 1 and sleeps == [2.0, 5.0, 10.0][:failed_attempts]
    assert all(call[0]["model"] == model and call[0]["thinking_level"] == "medium" for call in calls)
    assert all(call[1] == calls[0][1] for call in calls)
    assert all(b"ORIGINAL_QUESTION" in b"".join(call[1]) for call in calls)
    assert all(not Path(p).exists() for call, _ in calls for p in call.get("files") or [])


@pytest.mark.parametrize("outcome", ["exhausted", "nonterminal", "unknown", "policy", "images", "tool", "emitted", "account", "init_account", "transport"])
@pytest.mark.parametrize("failures_before_boundary", [0, 2])
def test_retry_boundaries(monkeypatch, runtime, outcome, failures_before_boundary):
    client, account, sleeps = runtime
    calls = []
    sdk = AsyncMock()
    client.generate_content_stream = sdk
    if outcome == "init_account":
        initializations = []

        async def initialize():
            initializations.append(1)
            if len(initializations) == failures_before_boundary + 3:
                account[0] = "different-owner"
            return client

        monkeypatch.setattr(http_api, "initialize_client", initialize)

    async def native(**kwargs):
        calls.append(kwargs)
        if len(calls) <= failures_before_boundary:
            yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, cid=f"c_prefix_{len(calls)}", is_final=True)
            return
        if outcome == "unknown":
            yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, cid="c_unknown")
            raise ProcessSessionUncertainError("original result unknown")
        text = "I can't help with that." if outcome == "policy" else GEMINI_GENERIC_FAILURE_REPLY
        if outcome == "tool":
            text += '\n<tool_call>{"name":"Read","arguments":{"file_path":"x"}}</tool_call>'
        if outcome == "emitted":
            monkeypatch.setattr(http_api, "_PROVISIONAL_BUFFER_MAX_CHARS", 1)
        yield ProcessSessionChunk(text=text, cid=f"c_boundary_{len(calls)}", is_final=outcome != "nonterminal",
                                  images=[object()] if outcome == "images" else [])

    monkeypatch.setattr(http_api, "_stream_process_session", native)
    original_sleep = asyncio.sleep

    async def change_during_backoff(delay):
        if delay in {2.0, 5.0, 10.0} and len(calls) > failures_before_boundary:
            if outcome == "account":
                account[0] = "different-owner"
            elif outcome == "transport":
                monkeypatch.setenv("GEMINI_API_PROCESS_SESSION", "0")
        await original_sleep(delay)

    if outcome in {"account", "transport"}:
        monkeypatch.setattr(http_api.asyncio, "sleep", change_during_backoff)
    with TestClient(http_api.create_app()) as tc:
        response = tc.post("/v1/messages", json={"model": "gemini-4-neon", "messages": [{"role": "user", "content": "once"}],
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}]})
    assert response.status_code == (200 if outcome == "tool" else 502)
    assert len(calls) == (4 if outcome == "exhausted" else failures_before_boundary + 1)
    sdk.assert_not_called()
    if outcome == "exhausted":
        assert sleeps == [2.0, 5.0, 10.0]
        assert response.json()["error"]["message"] == GEMINI_GENERIC_FAILURE_REPLY
        assert response.headers["x-should-retry"] == "false"
    elif outcome not in {"account", "init_account", "transport"}:
        assert sleeps == [2.0, 5.0, 10.0][:failures_before_boundary]


def test_sdk_eof_without_exact_native_completion_is_not_retried(monkeypatch, runtime):
    client, _, sleeps = runtime
    client.build_label = None
    client.start_chat = lambda **kwargs: SimpleNamespace(metadata=[])
    calls = []

    async def sdk(**kwargs):
        calls.append(kwargs)
        yield SimpleNamespace(text=GEMINI_GENERIC_FAILURE_REPLY, thoughts="", images=[], is_final=True)

    client.generate_content_stream = sdk
    with TestClient(http_api.create_app()) as tc:
        response = tc.post("/v1/messages", json={"model": "gemini-4-neon", "messages": [{"role": "user", "content": "once"}]})
    assert response.status_code == 502
    assert len(calls) == 1 and not sleeps


def test_completed_failure_in_sticky_chat_rebuilds_entire_history(monkeypatch, runtime):
    calls = []

    async def native(**kwargs):
        calls.append(kwargs)
        text = {1: "FIRST_ANSWER", 2: GEMINI_GENERIC_FAILURE_REPLY}.get(len(calls), "RECOVERED")
        yield ProcessSessionChunk(text=text, cid=f"c_sticky_{len(calls)}", continuation_token="continue", is_final=True)

    monkeypatch.setattr(http_api, "_stream_process_session", native)
    messages = [{"role": "user", "content": "FIRST_QUESTION"}]
    with TestClient(http_api.create_app()) as tc:
        first = tc.post("/v1/messages", json={"model": "gemini-4-neon", "system": "ORIGINAL_RULES", "messages": messages})
        assert first.status_code == 200
        messages += [{"role": "assistant", "content": "FIRST_ANSWER"}, {"role": "user", "content": "NEXT_QUESTION"}]
        second = tc.post("/v1/messages", json={"model": "gemini-4-neon", "system": "ORIGINAL_RULES", "messages": messages})
    assert second.status_code == 200 and "RECOVERED" in second.text
    assert len(calls) == 3
    assert calls[1]["continuation"] is not None and calls[2]["continuation"] is None
    assert all(marker in calls[2]["prompt"] for marker in ["ORIGINAL_RULES", "FIRST_QUESTION", "FIRST_ANSWER", "NEXT_QUESTION"])


@pytest.mark.parametrize("endpoint", ["/v1/messages", "/v1/chat/completions"])
def test_exhaustion_suppresses_retries_but_not_new_calls_and_recovers(monkeypatch, runtime, endpoint):
    _, _, sleeps = runtime
    failure = "I seem to be encountering an error. Can I try something else for you?"
    calls = []
    recovered = False

    async def native(**kwargs):
        calls.append(kwargs["model"])
        healthy = recovered or kwargs["model"] == "hydrogen"
        yield ProcessSessionChunk(text="ok" if healthy else failure, is_final=True)

    monkeypatch.setattr(http_api, "_stream_process_session", native)
    with TestClient(http_api.create_app()) as tc:
        def ask(model, stream=False):
            return tc.post(endpoint, json={"model": model, "stream": stream, "messages": [{"role": "user", "content": "ping"}]})

        response = ask("neon")
        assert response.status_code == 502 and response.json()["error"]["message"] == failure
        assert response.headers["x-should-retry"] == "false"
        details = response.json()["error"]
        assert details["model"] == "gemini-4-neon" and details["attempts"] == 4
        assert details["should_retry"] is False and "paused" in details["hint"]
        assert 0 < details["retry_cooldown_seconds"] <= 120
        assert calls == ["neon"] * 4
        assert 0 < tc.get("/health").json()["process_session_cooldowns"]["neon"] <= 120
        assert ask("hydrogen").status_code == 200
        stream = ask("neon", stream=True)
        error = next(json.loads(line[6:])["error"] for line in stream.text.splitlines()
                     if line.startswith("data: ") and '"error"' in line)
        assert error["attempts"] == 1 and error["message"] == failure
        assert error["model"] == "gemini-4-neon" and error["should_retry"] is False
        assert 0 < error["retry_cooldown_seconds"] <= 120
        assert sleeps == [2.0, 5.0, 10.0]
        assert calls == ["neon"] * 4 + ["hydrogen", "neon"]
        recovered = True
        assert ask("neon").status_code == 200
        assert tc.get("/health").json()["process_session_cooldowns"] == {}


def test_retry_stops_if_another_turn_exhausts_during_backoff(monkeypatch, runtime):
    limiter = http_api._ConcurrencyLimiter()
    monkeypatch.setattr(http_api, "_ConcurrencyLimiter", lambda **kwargs: limiter)
    calls = []

    async def native(**kwargs):
        calls.append(kwargs["model"])
        yield ProcessSessionChunk(text=GEMINI_GENERIC_FAILURE_REPLY, is_final=True)

    original_sleep = asyncio.sleep

    async def concurrent_failure(delay):
        if delay == 2.0:
            limiter.note_process_session_failure("neon", threshold=1)
        await original_sleep(delay)

    monkeypatch.setattr(http_api.asyncio, "sleep", concurrent_failure)
    monkeypatch.setattr(http_api, "_stream_process_session", native)
    with TestClient(http_api.create_app()) as tc:
        resp = tc.post("/v1/messages", json={"model": "neon", "messages": [{"role": "user", "content": "ping"}]})
        assert resp.status_code == 502
        assert resp.json()["error"]["message"] == GEMINI_GENERIC_FAILURE_REPLY
        assert resp.json()["error"]["attempts"] == 1
        assert calls == ["neon"]
        assert limiter.snapshot()["active"] == limiter.snapshot()["queued"] == 0
