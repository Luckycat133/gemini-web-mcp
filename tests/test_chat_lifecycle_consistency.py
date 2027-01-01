"""Synthetic account, stream, turn, and cleanup lifecycle regressions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.services.cleanup_scope import observe_upstream_identity
from gemini_web_core.session_manager import SessionData, SessionOperationResult, SessionService
from src.domain import CleanupObservation, CleanupState, DomainErrorCode
from src.services.chat import ChatRequest, ChatService, ChatServiceDependencies, SessionMessageRequest, StartSessionRequest


OWNER = "synthetic-original-owner"
FOREIGN = "synthetic-foreign-owner"
CID = "c_owned_turn"
SID = "sess_owned_synthetic"
SECRET = "SYNTHETIC_OTHER_ACCOUNT_PRIVATE_REPLY"


def frame(text=SECRET, *, cid=CID, rid="r_new", rcid="rc_new", **kwargs):
    return SimpleNamespace(text=text, metadata=[cid, rid, rcid], **kwargs)


def proof(cid, *, retain_chat=False, **kwargs):
    return CleanupObservation(state=CleanupState.RETAINED if retain_chat else CleanupState.PENDING,
                              upstream_chat_id=cid)


class Client:
    def __init__(self):
        self.generate_content = AsyncMock(return_value=frame())
        self.start_calls = []
        self.stream_calls = 0

    async def generate_content_stream(self, **kwargs):
        self.stream_calls += 1
        yield await self.generate_content(**kwargs)

    def start_chat(self, **kwargs):
        self.start_calls.append(kwargs)
        return SimpleNamespace(cid="", metadata=[])


def build(*, account=None, client=None, provider=None, init=None, due=None, schedule=None,
          finalize=None, state=None, send=None, create=None, lookup=None, response_schedule=None):
    owner = account if account is not None else [OWNER]
    client = client if client is not None else Client()
    sessions = SessionService(id_factory=lambda: SID)
    return ChatService(ChatServiceDependencies(
        client_provider=provider or (lambda: client),
        client_initializer=init or AsyncMock(),
        cleanup_due_remote_chats=due or AsyncMock(),
        create_session=create or sessions.create_session,
        lookup_session=lookup or (lambda _: SessionOperationResult.success(state)),
        send_session_message=send or AsyncMock(),
        send_session_message_stream=send or AsyncMock(),
        schedule_chat_cleanup=schedule or proof,
        schedule_response_cleanup=response_schedule or (lambda response, **kwargs: proof(response.metadata[0], **kwargs)),
        finalize_response_cleanup=finalize,
        normalize_model=lambda model: model, resolve_model=lambda model: model,
        account_key_provider=lambda: owner[0],
    ))


def invoke(service, surface):
    if surface == "start":
        return asyncio.run(service.start_session(StartSessionRequest()))
    method = service.generate_stream if surface == "stream" else service.generate
    return asyncio.run(method(ChatRequest(message="synthetic")))


@pytest.mark.parametrize("surface", ["single", "stream", "start"])
def test_authentication_replaces_client_before_cleanup_and_dispatch(surface):
    old, new = Client(), Client()
    selected = [old]

    async def init():
        selected[0] = new

    due = AsyncMock()
    service = build(provider=lambda: selected[0], init=init, due=due)
    result = invoke(service, surface)
    assert result.ok
    due.assert_awaited_once_with(new)
    old.generate_content.assert_not_awaited()
    assert not old.start_calls and old.stream_calls == 0
    if surface == "start":
        assert len(new.start_calls) == 1
    else:
        new.generate_content.assert_awaited_once()


@pytest.mark.parametrize("surface", ["single", "stream", "start"])
@pytest.mark.parametrize("boundary", ["init", "provider", "cleanup"])
def test_account_switch_before_dispatch_never_uses_foreign_client(surface, boundary):
    account = [OWNER]
    client = Client()

    async def init():
        if boundary == "init":
            account[0] = FOREIGN

    def provider():
        if boundary == "provider":
            account[0] = FOREIGN
        return client

    async def cleanup(_client):
        if boundary == "cleanup":
            account[0] = FOREIGN

    due = AsyncMock(side_effect=cleanup)
    service = build(account=account, provider=provider, init=init, due=due)
    result = invoke(service, surface)
    assert not result.ok and result.data is None and result.error_code == DomainErrorCode.AUTH_REQUIRED
    assert result.meta.verification_status == "account_mismatch_or_unbound"
    client.generate_content.assert_not_awaited()
    assert not client.start_calls and client.stream_calls == 0
    if boundary != "cleanup":
        due.assert_not_awaited()


@pytest.mark.parametrize("surface", ["single", "stream"])
@pytest.mark.parametrize("boundary", ["generation", "finalizer"])
def test_account_switch_scrubs_reply_and_keeps_cleanup_bound_to_original_owner(surface, boundary):
    account = [OWNER]
    client = Client()

    async def generate(**_kwargs):
        if boundary == "generation":
            account[0] = FOREIGN
        return frame()

    async def finalize(response, *, expected_account, **kwargs):
        assert expected_account == OWNER and response.metadata[0] == CID
        account[0] = FOREIGN
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)

    client.generate_content.side_effect = generate
    final = AsyncMock(side_effect=finalize)
    scheduled = []

    def schedule(cid, **kwargs):
        scheduled.append((cid, kwargs))
        return proof(cid, **kwargs)

    result = invoke(build(account=account, client=client, finalize=final, schedule=schedule), surface)
    assert not result.ok and result.data is None and result.error_code == DomainErrorCode.AUTH_REQUIRED
    assert SECRET not in str(result.to_dict()) and CID not in str(result.to_dict())
    assert scheduled and all(cid == CID and kwargs["_owner_account"] == OWNER for cid, kwargs in scheduled)
    if boundary == "generation":
        final.assert_not_awaited()


@pytest.mark.parametrize("surface", ["single", "stream"])
def test_cleanup_failure_after_early_identity_cannot_trigger_duplicate_generation(surface):
    client = Client()
    calls = []

    async def generate(**_kwargs):
        calls.append(1)
        observe_upstream_identity(frame(text=""))
        raise ConnectionError("synthetic transport drop after submission")

    client.generate_content.side_effect = generate
    def schedule(cid, **kwargs):
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
    service = build(client=client, schedule=schedule)
    with pytest.raises(ConnectionError):
        invoke(service, surface)
    assert len(calls) == 1


@pytest.mark.parametrize("wrong", ["cid", "rid", "candidate"])
def test_stream_does_not_mix_explicitly_different_reply_identities(wrong):
    client = Client()
    first = frame(text="original ", text_delta="original ")
    fields = dict(cid=CID, rid="r_new", rcid="rc_new")
    fields[{"cid": "cid", "rid": "rid", "candidate": "rcid"}[wrong]] = "c_foreign" if wrong == "cid" else "different"
    second = frame(text=SECRET, text_delta=SECRET, **fields)

    async def stream(**_kwargs):
        yield first
        yield second

    client.generate_content_stream = stream
    final = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    scheduled = []

    def schedule(cid, **kwargs):
        scheduled.append(cid)
        return proof(cid, **kwargs)

    result = invoke(build(client=client, schedule=schedule, finalize=final), "stream")
    if wrong == "candidate":
        assert result.ok and result.data.stream_text == SECRET
        assert result.data.responses == (second,)
        final.assert_awaited_once()
    else:
        assert not result.ok and result.data is None
        assert SECRET not in str(result.to_dict())
        final.assert_not_awaited()
    assert set(scheduled) <= {CID}


@pytest.mark.parametrize("surface", ["single", "stream"])
def test_wrong_cleanup_observation_cannot_replace_original_chat_identity(surface):
    client = Client()
    final = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_unrelated"))
    schedules = []

    def schedule(cid, **kwargs):
        schedules.append((cid, kwargs))
        return proof(cid, **kwargs)

    result = invoke(build(client=client, finalize=final, schedule=schedule), surface)
    assert result.data is not None and result.data.remote_chat_id == CID
    assert result.data.lifecycle.cleanup.upstream_chat_id == CID
    assert result.data.lifecycle.cleanup.state is not CleanupState.COMPLETED
    assert schedules[-1][1]["retain_chat"] is False


def session_state(client=None):
    return SessionData(session=SimpleNamespace(cid=CID, metadata=[CID, "r_previous", "rc_previous"],
                                                  geminiclient=client), session_id=SID,
                       upstream_chat_id=CID, account_key=OWNER)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("changed", ["previous", "foreign"])
def test_session_return_without_early_frame_never_accepts_previous_or_foreign_turn(monkeypatch, stream, changed):
    state = session_state()
    value = frame(cid=CID if changed == "previous" else "c_foreign",
                  rid="r_previous" if changed == "previous" else "r_foreign",
                  rcid="rc_previous" if changed == "previous" else "rc_foreign")
    send = AsyncMock(return_value=SessionOperationResult.success(state, [value] if stream else value))
    read = AsyncMock(side_effect=AssertionError("An unrelated or previous turn must not be read back"))
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    service = build(state=state, send=send)
    method = service.send_session_stream if stream else service.send_session
    result = asyncio.run(method(SessionMessageRequest(session_id=SID, message="next")))
    assert not result.ok and result.data is None
    assert state.pending_turn == (CID, "", None)
    read.assert_not_awaited()
    again = asyncio.run(method(SessionMessageRequest(session_id=SID, message="do not repeat")))
    assert not again.ok
    send.assert_awaited_once()


@pytest.mark.parametrize("stream", [False, True])
def test_session_reply_keeps_pending_on_account_switch_inside_cleanup(stream):
    account = [OWNER]
    state = session_state()

    async def send(*args, **kwargs):
        value = frame()
        observe_upstream_identity(value)
        return SessionOperationResult.success(state, [value] if stream else value)

    scheduled = []
    def schedule(cid, **kwargs):
        scheduled.append((cid, kwargs))
        if kwargs.get("delete_after_seconds") == 0:
            account[0] = FOREIGN
        return proof(cid, **kwargs)

    # No explicit per-request change. Completed-state policy is zero delay.
    state.delete_after_seconds = 0
    service = build(state=state, send=send, schedule=schedule, account=account)
    method = service.send_session_stream if stream else service.send_session
    result = asyncio.run(method(SessionMessageRequest(session_id=SID, message="next")))
    assert not result.ok and result.data is None and result.error_code == DomainErrorCode.AUTH_REQUIRED
    assert state.pending_turn == (CID, "r_new", "rc_new") and CID in state.unverified_chat_ids
    assert SECRET not in str(result.to_dict())
    assert scheduled[-1][0] == CID and scheduled[-1][1]["_owner_account"] == OWNER
    assert scheduled[-1][1]["delete_after_seconds"] >= 1800


def test_session_recovery_provider_switch_stops_read_before_dispatch(monkeypatch):
    account = [OWNER]
    state = session_state()
    state.pending_turn = (CID, "r_new", "rc_new")

    def provider():
        account[0] = FOREIGN
        return object()

    read = AsyncMock(return_value={"chat_id": CID, "rid": "r_new", "rcid": "rc_new",
                                     "completed": True, "text": SECRET})
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    result = asyncio.run(build(state=state, provider=provider, account=account).send_session(
        SessionMessageRequest(session_id=SID, message="", recover_only=True)))
    assert not result.ok and result.data is None
    read.assert_not_awaited()
    assert state.pending_turn == (CID, "r_new", "rc_new")


def test_session_stream_does_not_return_unrelated_candidate_frames(monkeypatch):
    state = session_state()
    owned = frame(text="answer", text_delta="answer")
    unrelated = frame(text=SECRET, rcid="rc_unrelated", citations=["unrelated synthetic source"])

    async def send(*args, **kwargs):
        observe_upstream_identity(owned)
        return SessionOperationResult.success(state, [unrelated, owned])

    result = asyncio.run(build(state=state, send=send).send_session_stream(
        SessionMessageRequest(session_id=SID, message="next")))
    assert result.ok and result.data.stream_text == "answer"
    assert result.data.responses == (owned,)


def _session_management_fixture(monkeypatch):
    from src.tools import chat as primary
    from src import skill_server as compact
    sessions = SessionService()
    monkeypatch.setenv("GEMINI_PSID", "synthetic-account-a")
    owned = sessions.store_session("sess_public_a", SimpleNamespace(cid="c_account_a"), model="flash")
    monkeypatch.setenv("GEMINI_PSID", "synthetic-account-b")
    foreign = sessions.store_session("sess_private_b", SimpleNamespace(cid="c_account_b"), model="pro")
    monkeypatch.setenv("GEMINI_PSID", "synthetic-account-a")

    def listing():
        return {sid: {"model": row.model, "retain_chat": row.retain_chat, "session": row.session}
                for sid, row in sessions.list_sessions().items()}

    delete = AsyncMock(return_value=SessionOperationResult.success(foreign))
    for adapter in (primary, compact):
        monkeypatch.setattr(adapter, "list_sessions", listing)
        monkeypatch.setattr(adapter, "lookup_session", sessions.lookup_session)
        monkeypatch.setattr(adapter, "reset_session", delete)
    return primary, compact, sessions, owned, foreign, delete


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_session_inventory_never_exposes_other_account_handles(monkeypatch, surface):
    from src.adapters.mcp_sdk import MCPServer
    primary, compact, _, owned, foreign, _ = _session_management_fixture(monkeypatch)
    if surface == "primary":
        server = MCPServer("session-inventory")
        primary.register_chat_tools(server)
        result = asyncio.run(server.call_tool("gemini_list_sessions", {})).content
    else:
        result = compact._session_list()
    assert owned.session_id in str(result)
    assert foreign.session_id not in str(result) and "c_account_b" not in str(result)


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_session_reset_never_detaches_another_account(monkeypatch, surface):
    from src.adapters.mcp_sdk import MCPServer
    primary, compact, sessions, _, foreign, delete = _session_management_fixture(monkeypatch)
    if surface == "primary":
        server = MCPServer("session-reset")
        primary.register_chat_tools(server)
        result = asyncio.run(server.call_tool("gemini_reset_session", {"session_id": foreign.session_id})).content
    else:
        result = asyncio.run(compact._session_reset(foreign.session_id))
    assert result[0].meta["domain_result"]["ok"] is False
    assert result[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    assert "c_account_b" not in str(result)
    delete.assert_not_awaited()
    assert sessions.lookup_session(foreign.session_id).session is foreign


def test_global_session_reset_cannot_silently_remove_hidden_foreign_sessions(monkeypatch):
    _, compact, _, _, _, _ = _session_management_fixture(monkeypatch)
    reset = AsyncMock()
    monkeypatch.setattr(compact, "reset_client_async", reset)
    result = asyncio.run(compact._session_reset(None, reset_all=True))
    assert result[0].meta["domain_result"]["ok"] is False
    assert result[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    reset.assert_not_awaited()


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_session_reset_scrubs_lifecycle_if_owner_changes_while_awaiting(monkeypatch, surface):
    from src.adapters.mcp_sdk import MCPServer
    primary, compact, _, owned, _, _ = _session_management_fixture(monkeypatch)

    async def reset(sid):
        assert sid == owned.session_id
        monkeypatch.setenv("GEMINI_PSID", "synthetic-account-b")
        return SessionOperationResult.success(owned)

    monkeypatch.setattr(primary, "reset_session", reset)
    monkeypatch.setattr(compact, "reset_session", reset)
    if surface == "primary":
        server = MCPServer("session-reset")
        primary.register_chat_tools(server)
        result = asyncio.run(server.call_tool("gemini_reset_session", {"session_id": owned.session_id})).content
    else:
        result = asyncio.run(compact._session_reset(owned.session_id))
    assert result[0].meta["domain_result"]["ok"] is False and "c_account_a" not in str(result)


@pytest.mark.parametrize("progress_boundary", [0.0, 1.0])
def test_lean_ask_progress_account_switch_never_dispenses_private_reply(monkeypatch, progress_boundary):
    from src.adapters.mcp_sdk import MCPServer, TextContent
    from src.surfaces import assist
    monkeypatch.setenv("GEMINI_PSID", "synthetic-account-a")

    async def progress(_ctx, current, *_args):
        if current == progress_boundary:
            monkeypatch.setenv("GEMINI_PSID", "synthetic-account-b")

    ask = AsyncMock(return_value=[TextContent(type="text", text=SECRET)])
    monkeypatch.setattr(assist, "report_tool_progress", progress)
    monkeypatch.setattr(assist, "_ask_text", ask)
    server = MCPServer("ask-progress")
    assist.register_lean_assist_tools(server)
    response = asyncio.run(server.call_tool("ask-gemini", {"prompt": "synthetic"})).content
    assert SECRET not in str(response)
    assert response[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    if progress_boundary == 0.0:
        ask.assert_not_awaited()


def test_session_inconsistent_sdk_state_is_rolled_back_to_original_binding(monkeypatch):
    state = session_state()
    original_output = frame(text="previous owned response", rid="r_previous", rcid="rc_previous")
    state.session.last_output = original_output

    async def send(*args, **kwargs):
        foreign = frame(cid="c_foreign", rid="r_foreign", rcid="rc_foreign")
        state.session.cid = foreign.metadata[0]
        state.session.metadata = foreign.metadata
        state.session.last_output = foreign
        state.upstream_chat_id = foreign.metadata[0]
        return SessionOperationResult.success(state, foreign)

    scheduled = []
    def schedule(cid, **kwargs):
        scheduled.append(cid)
        return proof(cid, **kwargs)

    result = asyncio.run(build(state=state, send=send, schedule=schedule).send_session(
        SessionMessageRequest(session_id=SID, message="next")))
    assert not result.ok and result.data is None
    assert state.upstream_chat_id == state.session.cid == CID
    assert state.session.metadata == [CID, "r_previous", "rc_previous"]
    assert state.session.last_output is original_output
    assert state.pending_turn == (CID, "", None) and scheduled == [CID]


@pytest.mark.parametrize("stream", [False, True])
def test_cancelled_session_recovers_late_response_without_early_transport_frame(monkeypatch, stream):
    state = session_state()
    entered, resume, late_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await resume.wait()
            late_done.set()
            response = frame(text="late exact response")
            return SessionOperationResult.success(state, [response] if stream else response)

    read = AsyncMock(return_value={"chat_id": CID, "rid": "r_new", "rcid": "rc_new",
                                     "completed": True, "text": "late exact response"})
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    service = build(state=state, send=send)
    method = service.send_session_stream if stream else service.send_session

    async def run():
        running = asyncio.create_task(method(SessionMessageRequest(session_id=SID, message="next")))
        await entered.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert state.pending_turn == (CID, "", None)
        resume.set()
        await asyncio.wait_for(late_done.wait(), timeout=1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert state.pending_turn == (CID, "r_new", "rc_new")
        result = await method(SessionMessageRequest(session_id=SID, message="", recover_only=True))
        assert result.ok and result.data.response.text == "late exact response"

    asyncio.run(run())
    read.assert_awaited_once()


def test_failed_early_cleanup_does_not_schedule_every_stream_heartbeat():
    client = Client()
    scheduled = []

    async def stream(**_kwargs):
        for _ in range(12):
            yield frame(text="heartbeat", text_delta="")

    client.generate_content_stream = stream
    def fail(cid, **kwargs):
        scheduled.append((cid, kwargs))
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)

    final = AsyncMock(return_value=CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=CID))
    with pytest.raises(RuntimeError, match="cleanup could not be persisted"):
        invoke(build(client=client, schedule=fail, finalize=final), "stream")
    assert len(scheduled) == 2
    assert [kw["retain_chat"] for _, kw in scheduled] == [True, False]
    final.assert_awaited_once()


def test_recovery_cannot_commit_original_reply_after_pending_identity_changes(monkeypatch):
    state = session_state()
    state.pending_turn = (CID, "r_new", "rc_new")
    async def read(*args, **kwargs):
        state.pending_turn = (CID, "r_different", "rc_different")
        return {"chat_id": CID, "rid": "r_new", "rcid": "rc_new", "completed": True, "text": SECRET}
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    result = asyncio.run(build(state=state).send_session(SessionMessageRequest(
        session_id=SID, message="", recover_only=True)))
    assert not result.ok and result.data is None
    assert state.pending_turn == (CID, "r_different", "rc_different")
    assert state.session.metadata == [CID, "r_previous", "rc_previous"]


@pytest.mark.parametrize("evidence", ["absent", "foreign"])
def test_session_explicit_policy_requires_exact_cleanup_proof(evidence):
    state = session_state()
    send = AsyncMock(return_value=SessionOperationResult.success(state, frame()))

    def schedule(cid, **kwargs):
        if evidence == "absent":
            return None
        return CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id="c_unrelated")

    result = asyncio.run(build(state=state, send=send, schedule=schedule).send_session(
        SessionMessageRequest(session_id=SID, message="next", retain_chat=True)))
    assert not result.ok and result.meta.verification_status == "cleanup_policy_not_saved"
    assert not state.retain_chat and state.pending_turn is None
    send.assert_not_awaited()


def test_mutable_sdk_output_cannot_erase_exact_observed_cleanup_cid():
    client = Client()
    value = frame(text="actual answer", text_delta="actual answer")

    async def stream(**kwargs):
        # The real SDK can replace yielded metadata using the mutable chat
        # session's empty metadata after learning the response identity.
        yield value
        value.metadata = []

    client.generate_content_stream = stream
    async def finalize(target, *, expected_account, **kwargs):
        assert expected_account == OWNER
        assert getattr(target, "cid", None) == CID or target.metadata[0] == CID
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)

    result = invoke(build(client=client, finalize=finalize), "stream")
    assert result.ok and result.data.remote_chat_id == CID
    assert result.data.lifecycle.cleanup.state is CleanupState.COMPLETED
    assert result.data.stream_text == "actual answer"


@pytest.mark.parametrize("stream", [False, True])
def test_session_revalidates_attachment_after_preparation_without_consuming_turn(tmp_path, stream):
    from src.services.attachment_observation import AttachmentObservation

    path = tmp_path / "fixture.txt"
    path.write_text("original synthetic")
    observation = AttachmentObservation.observe(str(path))
    state = session_state()
    send = AsyncMock()

    async def initialize():
        path.unlink()
        path.write_text("replacement synthetic")

    service = build(state=state, init=initialize, send=send)
    method = service.send_session_stream if stream else service.send_session
    result = asyncio.run(method(SessionMessageRequest(
        session_id=SID, message="Inspect.", files=(str(path),), attachment_observations=(observation,),
        prepare_client=True,
    )))
    assert not result.ok and result.error.code == DomainErrorCode.VERIFICATION_FAILED
    assert state.pending_turn is None
    assert state.session.metadata == [CID, "r_previous", "rc_previous"]
    send.assert_not_awaited()


def test_session_attachment_observation_cannot_substitute_another_path(tmp_path):
    from src.services.attachment_observation import AttachmentObservation

    original, other = tmp_path / "validated.txt", tmp_path / "other.txt"
    original.write_text("synthetic original")
    other.write_text("synthetic other")
    state = session_state()
    send = AsyncMock()
    service = build(state=state, send=send)
    result = asyncio.run(service.send_session(SessionMessageRequest(
        session_id=SID, message="Inspect.", files=(str(other),),
        attachment_observations=(AttachmentObservation.observe(str(original)),),
    )))
    assert not result.ok and result.error.code == DomainErrorCode.VERIFICATION_FAILED
    send.assert_not_awaited()
