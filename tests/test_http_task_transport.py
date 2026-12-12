"""HTTP Task turns keep original operations and consume complete verified artifacts."""

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.domain import DomainResult, OperationState
from src.domain.operations import LongOperationData, OperationReadData
from src.infrastructure.operation_store import OperationStore
from src.services import http_task_transport as transport
from src.services.task_result_storage import save_task_result


CID, RID, RCID = "c_0123456789abcdef", "r_0123456789abcdef", "rc_0123456789abcdef"


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-http-task-owner")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite3"))
    monkeypatch.setenv("GEMINI_CLEANUP_DB_PATH", str(tmp_path / "cleanup.sqlite3"))
    store = OperationStore()
    calls = []
    text = ["complete response " + "x" * 6000]
    terminal_state = ["completed"]

    def finish(handle, request, state="completed", text_value=None):
        store.create(handle, "gemini_run_task", retain_chat=True,
                     requested_model=request["model"], thinking_level=request["thinking_level"])
        assert store.claim_worker(handle, "worker")
        assert store.checkpoint_media(handle, worker_token="worker", chat_id=CID,
                                      response_id=RID, candidate_id=RCID)
        record = store.get(handle)
        save_task_result(store, record, text[0] if text_value is None else text_value)
        store.commit_task_files(handle, response_id=RID, candidate_id=RCID, artifacts=())
        assert store.checkpoint_task_result_state(handle, terminal_state=state)
        store.update_cleanup(handle, "retained")
        return store.get(handle)

    async def submit(request, *, operation_id):
        calls.append((operation_id, request))
        finish(operation_id, request, state=terminal_state[0])
        return DomainResult.success(LongOperationData(
            operation="gemini_run_task", operation_id=operation_id, state=OperationState.ACCEPTED,
        ))

    async def result(handle, *, wait_seconds):
        assert 0 <= wait_seconds <= 30
        record = store.get(handle)
        return DomainResult.success(OperationReadData(
            operation_id=handle, operation="gemini_run_task", state=OperationState(record.state),
            continuation_possible=False, report_available=False, verification_status="task_artifact_verified",
            task_response="preview only", upstream_chat_id=record.upstream_chat_id,
        ))

    reader = SimpleNamespace(get_result=AsyncMock(side_effect=result))
    monkeypatch.setattr(transport, "submit_task", submit)
    monkeypatch.setattr(transport, "OperationService", lambda *args, **kwargs: reader)
    return SimpleNamespace(store=store, calls=calls, text=text, finish=finish, reader=reader,
                           terminal_state=terminal_state, tmp=tmp_path)


def collect(**kwargs):
    async def run():
        return [chunk async for chunk in transport.stream_task_session(
            client=object(), prompt="perform exactly once", model="neon", thinking_level="medium", **kwargs,
        )]
    return asyncio.run(run())


def test_full_answer_comes_from_verified_artifact_not_the_preview(setup):
    f = setup
    chunks = collect(temporary=True)
    assert len(f.calls) == 1 and len(chunks) == 1
    assert chunks[0].text == f.text[0] and len(chunks[0].text) > 4000
    assert chunks[0].is_final and chunks[0].metadata[:3] == [CID, RID, RCID]
    assert chunks[0].metadata[3] == "task:" + f.calls[0][0]
    assert f.calls[0][1]["retain_chat"] is True
    assert transport.is_task_session_metadata(chunks[0].metadata)


def test_auto_is_not_silently_replaced_with_hydrogen_by_the_task_adapter(setup):
    async def run():
        with pytest.raises(ValueError, match="Unsupported HTTP Task model"):
            _ = [chunk async for chunk in transport.stream_task_session(
                client=object(), prompt="keep the requested auto model", model="auto", thinking_level="medium",
            )]

    asyncio.run(run())
    assert not setup.calls


def test_current_sdk_task_policy_rejects_discovered_auto_before_any_generation(setup, monkeypatch):
    from gemini_webapi import GeminiClient
    from src.services.model_policy import ModelPolicyError, model_policy_scope
    from tests.test_model_policy import client_for_models

    client = client_for_models("auto")  # Real policy with a discovered Auto model and verified ULTRA tier.
    calls = []

    async def generate(*args, **kwargs):
        calls.append(kwargs)
        yield None

    monkeypatch.setattr(GeminiClient, "_generate", generate)

    async def run():
        with model_policy_scope("task", allow_fallback=False):
            with pytest.raises(ModelPolicyError):
                _ = [chunk async for chunk in client._generate(prompt="one task", model="auto")]

    asyncio.run(run())
    assert not calls


def test_a_new_turn_uses_a_new_operation_in_the_original_task(setup):
    first = collect()[0]
    second = collect(continuation=first.metadata)[0]
    assert len(set(handle for handle, _ in setup.calls)) == 2
    assert setup.calls[1][1]["chat_context"] == [CID, RID, RCID]
    assert setup.calls[1][1]["http_previous_operation_id"] == setup.calls[0][0]
    assert second.cid == CID and second.metadata[3] != first.metadata[3]


@pytest.mark.parametrize("field", ["model", "thinking", "account", "candidate"])
def test_continuation_must_match_the_saved_account_model_level_and_turn(setup, monkeypatch, field):
    first = collect()[0]
    record = setup.store.get(setup.calls[0][0])
    if field == "model":
        model, level = "carbon", "medium"
    elif field == "thinking":
        model, level = "neon", "high"
    else:
        model, level = "neon", "medium"
    metadata = list(first.metadata)
    if field == "account":
        monkeypatch.setenv("GEMINI_PSID", "another-account")
    elif field == "candidate":
        metadata[2] = "different-candidate"

    async def run():
        with pytest.raises((ValueError, transport.HttpTaskUncertainError)):
            _ = [chunk async for chunk in transport.stream_task_session(
                client=object(), prompt="next legitimate turn", model=model, thinking_level=level,
                continuation=metadata,
            )]

    asyncio.run(run())
    assert len(setup.calls) == 1 and record.operation_id == setup.calls[0][0]


def test_tampered_answer_cannot_be_returned_as_a_success(setup):
    original = setup.reader.get_result.side_effect

    async def result(handle, **kwargs):
        response = await original(handle, **kwargs)
        path = Path(setup.store.get_media_artifacts(handle)[0]["local_path"])
        path.write_text("changed answer")
        return response

    setup.reader.get_result.side_effect = result
    with pytest.raises(transport.HttpTaskUncertainError) as caught:
        collect()
    assert caught.value.operation_id == setup.calls[0][0]
    assert caught.value.process_session_cid == CID
    assert len(setup.calls) == 1


def test_completed_goal_without_a_saved_answer_is_observed_again_under_same_id(setup):
    original = setup.reader.get_result.side_effect
    reads = []

    async def result(handle, **kwargs):
        reads.append(handle)
        if len(reads) == 1:
            with setup.store._connect() as db:
                db.execute("DELETE FROM operation_artifacts WHERE operation_id=?", (handle,))
            return DomainResult.success(OperationReadData(
                operation_id=handle, operation="gemini_run_task", state=OperationState.COMPLETED,
                continuation_possible=True, report_available=False, verification_status="task_answer_not_observed",
                upstream_chat_id=CID,
            ))
        save_task_result(setup.store, setup.store.get(handle), setup.text[0])
        return await original(handle, **kwargs)

    setup.reader.get_result.side_effect = result
    assert collect(timeout=0.001, first_content_timeout=0.001)[0].text == setup.text[0]
    assert reads == [setup.calls[0][0]] * 2
    assert len(setup.calls) == 1


def test_account_drift_after_an_operation_read_never_emits_the_answer(setup, monkeypatch):
    original = setup.reader.get_result.side_effect

    async def result(handle, **kwargs):
        response = await original(handle, **kwargs)
        monkeypatch.setenv("GEMINI_PSID", "another-account")
        return response

    setup.reader.get_result.side_effect = result
    with pytest.raises(transport.HttpTaskUncertainError):
        collect()
    assert len(setup.calls) == 1


@pytest.mark.parametrize("attention", ["input_required", "setup_required", "needs_attention"])
def test_task_attention_returns_a_recoverable_handle_instead_of_answer_or_tool_calls(setup, attention):
    async def result(handle, **kwargs):
        return DomainResult.success(OperationReadData(
            operation_id=handle, operation="gemini_run_task", state=OperationState.PARTIAL,
            continuation_possible=True, report_available=False, verification_status="task_input_required",
            upstream_chat_id=CID, **{attention: True},
        ))

    setup.reader.get_result.side_effect = result
    with pytest.raises(transport.HttpTaskUncertainError) as caught:
        collect()
    assert caught.value.operation_id == setup.calls[0][0] and caught.value.process_session_cid == CID
    assert len(setup.calls) == 1


def test_unobserved_task_identity_does_not_cause_a_second_submission(setup, monkeypatch):
    async def submit(request, *, operation_id):
        setup.calls.append((operation_id, request))
        setup.store.create(operation_id, "gemini_run_task", requested_model="neon", thinking_level="medium", retain_chat=True)
        assert setup.store.claim_worker(operation_id, "worker")
        setup.store.finish_worker(operation_id, worker_token="worker", state="partial", phase="task_identity_incomplete",
                                 verification_status="not_observed")
        setup.store.retire_worker(operation_id, "worker")
        return DomainResult.success(LongOperationData(
            operation="gemini_run_task", operation_id=operation_id, state=OperationState.ACCEPTED,
        ))

    monkeypatch.setattr(transport, "submit_task", submit)
    with pytest.raises(transport.HttpTaskUncertainError) as caught:
        collect()
    assert caught.value.operation_id == setup.calls[0][0]
    assert setup.store.get(caught.value.operation_id).cleanup_protected
    assert len(setup.calls) == 1


def test_cancellation_keeps_the_original_submission_and_owned_attachment_bytes(setup, monkeypatch):
    f = setup
    source = f.tmp / "message.txt"
    content = b"private complete context\x00\xff" + b"x" * 140000
    source.write_bytes(content)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        pending = []

        async def submit(request, *, operation_id):
            pending.append((operation_id, request))
            entered.set()
            await release.wait()
            f.finish(operation_id, request)
            return DomainResult.success(LongOperationData(
                operation="gemini_run_task", operation_id=operation_id, state=OperationState.ACCEPTED,
            ))

        monkeypatch.setattr(transport, "submit_task", submit)

        async def consume():
            return [chunk async for chunk in transport.stream_task_session(
                client=object(), prompt="use every attachment byte", model="neon", thinking_level="medium",
                files=[str(source)],
            )]

        task = asyncio.create_task(consume())
        await entered.wait()
        source.unlink()
        task.cancel()
        try:
            with pytest.raises(transport.HttpTaskUncertainError) as caught:
                await task
            assert caught.value.operation_id == pending[0][0]
            assert len(pending) == 1
            encoded = pending[0][1]["http_files"][0]
            assert encoded["filename"] == "message.txt"
            assert base64.b64decode(encoded["data_base64"]) == content
        finally:
            release.set()
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert b"private complete context" not in f.store.path.read_bytes()


@pytest.mark.parametrize("answer", [
    "I'm having a hard time fulfilling your request.",
    "Task failed: no result was produced.",
    '<tool_call>{"name":"must_not_run","arguments":{}}</tool_call>',
])
def test_verified_task_failure_is_returned_verbatim_without_a_success_chunk_or_new_task(setup, answer):
    setup.text[0] = answer
    setup.terminal_state[0] = "failed"
    with pytest.raises(transport.HttpTaskTerminalError) as caught:
        collect()
    assert str(caught.value) == answer and caught.value.answer == answer
    assert caught.value.completed_failure is True
    assert len(setup.calls) == 1


def test_background_continuation_binds_the_original_cid_before_worker_dispatch(setup, monkeypatch):
    from src.services import background

    previous = collect()[0]
    dispatched = []

    def launch(payload, store):
        record = store.get(payload["operation_id"])
        assert record.upstream_chat_id == CID
        assert record.upstream_response_id is None and record.upstream_candidate_id is None
        dispatched.append(payload)
        return 12345

    monkeypatch.setattr(background, "_launch_detached_worker", launch)
    result = asyncio.run(background.submit_task({
        "prompt": "one new turn", "model": "neon", "thinking_level": "medium", "retain_chat": True,
        "chat_context": previous.metadata[:3], "http_previous_operation_id": setup.calls[0][0],
    }))
    assert result.ok and len(dispatched) == 1
    assert dispatched[0]["request"]["chat_context"] == [CID, RID, RCID]


def test_account_change_before_scheduled_submission_cannot_dispatch_for_another_owner(setup, monkeypatch):
    from src.infrastructure.account_identity import current_account_key
    from src.services import background

    expected_owner = current_account_key()
    dispatched, requests = [], []
    original_submit = background.submit_task
    monkeypatch.setattr(background, "_launch_detached_worker", lambda payload, store: dispatched.append(payload) or 12345)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def submit(request, *, operation_id):
            requests.append((operation_id, request))
            entered.set()
            await release.wait()
            return await original_submit(request, operation_id=operation_id)

        monkeypatch.setattr(transport, "submit_task", submit)

        async def consume():
            return [chunk async for chunk in transport.stream_task_session(
                client=object(), prompt="one authorized turn", model="neon", thinking_level="medium",
            )]

        task = asyncio.create_task(consume())
        await entered.wait()
        monkeypatch.setenv("GEMINI_PSID", "another-account-before-dispatch")
        release.set()
        with pytest.raises((transport.HttpTaskTerminalError, transport.HttpTaskUncertainError)):
            await task

    asyncio.run(run())
    assert not dispatched
    assert len(requests) == 1 and setup.store.get(requests[0][0]) is None
    assert requests[0][1]["http_expected_account_key"] == expected_owner


def test_worker_owns_byte_exact_private_input_files_until_its_single_generation_returns(setup, monkeypatch):
    import stat
    import src.client_wrapper as wrapper
    from src.services import task_jobs
    from tests.test_task_jobs import TaskClient, _response

    source = setup.tmp / "完整上下文.txt"
    content = b"verbatim input\x00\xff" + b"x" * 170000
    source.write_bytes(content)
    encoded = transport._attachment_snapshot([str(source)])
    source.unlink()
    handle = "op_" + "a" * 32
    setup.store.create(handle, "gemini_run_task", requested_model="neon", thinking_level="medium", retain_chat=True)
    assert setup.store.claim_worker(handle, "worker")
    client = TaskClient()
    paths = []

    async def generate(**kwargs):
        paths.extend(Path(value) for value in kwargs["files"])
        assert [path.name for path in paths] == ["完整上下文.txt"]
        assert paths[0].read_bytes() == content
        assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600
        assert stat.S_IMODE(paths[0].parent.stat().st_mode) == 0o700
        client.calls.append(kwargs)
        return _response(CID, RID, RCID)

    client.generate_content = generate
    monkeypatch.setattr(wrapper, "get_gemini_client", lambda: client)
    monkeypatch.setattr(wrapper, "initialize_client", AsyncMock())
    monkeypatch.setattr(task_jobs, "recover_task_job", AsyncMock())
    asyncio.run(task_jobs.execute_task_job({
        "prompt": "use every input byte", "model": "neon", "thinking_level": "medium", "http_files": encoded,
    }, operation_id=handle, store=setup.store, worker_token="worker"))
    assert len(client.calls) == 1 and paths and all(not path.exists() for path in paths)
    assert content[:20] not in setup.store.path.read_bytes()


def test_worker_refuses_an_attachment_with_changed_encoded_bytes(setup, monkeypatch):
    import src.client_wrapper as wrapper
    from src.services import task_jobs
    from tests.test_task_jobs import TaskClient

    source = setup.tmp / "message.txt"
    source.write_text("complete input")
    encoded = transport._attachment_snapshot([str(source)])
    encoded[0]["data_base64"] = base64.b64encode(b"changed input").decode()
    handle = "op_" + "b" * 32
    setup.store.create(handle, "gemini_run_task", requested_model="neon", thinking_level="medium", retain_chat=True)
    assert setup.store.claim_worker(handle, "worker")
    client = TaskClient()
    monkeypatch.setattr(wrapper, "get_gemini_client", lambda: client)
    monkeypatch.setattr(wrapper, "initialize_client", AsyncMock())
    asyncio.run(task_jobs.execute_task_job({
        "prompt": "use every input byte", "model": "neon", "thinking_level": "medium", "http_files": encoded,
    }, operation_id=handle, store=setup.store, worker_token="worker"))
    assert not client.calls
    assert setup.store.get(handle).phase == "input_rejected"
