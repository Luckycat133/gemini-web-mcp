"""Synthetic SDK / MCP regression for collected selected-reply publication."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from gemini_webapi.types import Candidate, Citation, ModelOutput, WebImage
from gemini_web_core.services.process_session_protocol import ProcessSessionChunk
from gemini_web_core.services.cleanup_scope import observe_upstream_identity
from gemini_web_core.session_manager import SessionOperationResult

from src.adapters.mcp_sdk import MCPServer
from src.domain import CleanupObservation, CleanupState, DomainErrorCode
from src.services.chat import ChatRequest, SessionMessageRequest
from src.services.search import (
    GroundingState, SearchRequest, SearchService, response_evidence, reply_shape_valid,
)
from src.surfaces import assist
from src.tools.chat import _register_conversation_tools, _register_streaming_tools
from tests.test_chat_lifecycle_consistency import build, Client, CID, SID, session_state

RID = "r_synthetic_reply"
RCID = "rc_synthetic_reply"
OLD = "The synthetic observed count is 19 items."
NEW = "The synthetic observed count is 27 items."
SOURCE = "https://example.invalid/synthetic-report"
FOREIGN = "SYNTHETIC_LATE_UNRELATED_REPLY"
FOREIGN_URI = "https://example.invalid/unrelated-late-result"


def typed(text, *, rcid=RCID, cid=CID, rid=RID, citations=(), images=(), delta=None):
    return ModelOutput(metadata=[cid, rid], candidates=[
        Candidate(rcid=rcid, text=text, text_delta=delta, citations=list(citations), web_images=list(images)),
    ])


def process(text, *, rcid=RCID, final=False):
    return ProcessSessionChunk(text=text, cid=CID, rid=RID, rcid=rcid, is_final=final)


def source(url=SOURCE):
    return Citation(id=1, url=url, title="Synthetic report")


def stream_client(*frames):
    client = Client()

    async def stream(**_kwargs):
        for frame in frames:
            yield frame

    client.generate_content_stream = stream
    return client


def generate(service, *, stream=True):
    method = service.generate_stream if stream else service.generate
    return asyncio.run(method(ChatRequest(message="Synthetic question")))


@pytest.mark.parametrize("factory", [typed, process])
@pytest.mark.parametrize("replacement", [NEW, "A wholly rewritten synthetic answer.", ""])
def test_sdk_cumulative_revisions_never_concatenate_obsolete_content(factory, replacement):
    # SDK Candidate.text and ProcessSessionChunk.text are cumulative snapshots,
    # not append-only text. An empty trailing heartbeat retains the preceding
    # nonempty observed answer (historically supported by assistance tools).
    current = NEW if replacement == "" else replacement
    frames = [factory(OLD), factory(current)]
    if replacement == "":
        frames.append(factory(""))
    result = generate(build(client=stream_client(*frames)))
    assert result.ok and result.data.stream_text == current
    assert result.data.stream.text_length == len(current)
    assert result.data.stream.chunk_count == len(frames)


@pytest.mark.parametrize("service_kind", ["legacy_chat", "ask", "search"])
def test_delta_text_projection_is_the_same_across_public_surfaces(service_kind):
    frames = [SimpleNamespace(text="First ", text_delta="First "),
              SimpleNamespace(text="second.", text_delta="second.")]
    service = build(client=stream_client(*frames))

    async def run():
        if service_kind == "search":
            result = await SearchService(service).search(SearchRequest(query="Synthetic question"))
            assert result.ok
            return result.data.answer
        if service_kind == "ask":
            result = await service.generate_stream(ChatRequest(message="Synthetic question"))
            content = assist._render_ask_response(result, "flash", compact=True)
            return content[0].text
        server = MCPServer("synthetic-reply-stream")
        _register_streaming_tools(server, service)
        result = await server.call_tool("gemini_chat_stream", {"message": "Synthetic question"})
        assert not result.is_error
        return result.content[0].text

    assert asyncio.run(run()) == "First second."


def test_sdk_cleared_terminal_metadata_does_not_discard_earlier_same_reply_source():
    first = typed(OLD, citations=[source()])
    final = typed(OLD)
    client = Client()

    async def stream(**_kwargs):
        yield first
        yield final
        # Native generate_content_stream replaces final ModelOutput.metadata
        # with mutable chat metadata after yielding the last frame.
        final.metadata = []

    client.generate_content_stream = stream
    result = asyncio.run(SearchService(build(client=client)).search(SearchRequest(query="Synthetic data")))
    assert result.ok and result.data.answer == OLD
    assert result.data.grounding_state is GroundingState.GROUNDED
    assert [item.url for item in result.data.sources] == [SOURCE]


@pytest.mark.parametrize("surface", ["search", "ask", "legacy_single", "legacy_stream"])
def test_cleanup_await_cannot_replace_the_observed_answer_or_artifact(surface):
    reply = typed(OLD, citations=[source()], images=[WebImage(url=SOURCE + ".png")])
    client = stream_client(reply)
    client.generate_content.return_value = reply

    async def finalize(_response, **_kwargs):
        await asyncio.sleep(0)
        reply.candidates[0].text = FOREIGN
        reply.candidates[0].citations[:] = [source(FOREIGN_URI)]
        reply.candidates[0].web_images[:] = [WebImage(url=FOREIGN_URI + ".png")]
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)

    service = build(client=client, finalize=finalize)

    async def run():
        if surface == "search":
            result = await SearchService(service).search(SearchRequest(query="Synthetic data"))
            assert result.ok
            return repr(result.to_dict())
        if surface == "ask":
            result = await service.generate_stream(ChatRequest(message="Synthetic question"))
            return repr(assist._render_ask_response(result, "flash"))
        server = MCPServer("synthetic-reply-cleanup")
        _register_conversation_tools(server, service)
        _register_streaming_tools(server, service)
        name = "gemini_chat" if surface == "legacy_single" else "gemini_chat_stream"
        result = await server.call_tool(name, {"message": "Synthetic question"})
        assert not result.is_error
        return repr(result.content)

    published = asyncio.run(run())
    assert OLD in published and SOURCE in published
    assert FOREIGN not in published and FOREIGN_URI not in published


@pytest.mark.parametrize("chosen", [-1, 99, True])
@pytest.mark.parametrize("stream", [False, True])
def test_primary_chat_rejects_inconsistent_selected_candidate_without_publishing_other_text(chosen, stream):
    reply = typed(OLD)
    reply.candidates.append(Candidate(rcid="rc_other", text=FOREIGN))
    object.__setattr__(reply, "chosen", chosen)
    client = stream_client(reply)
    client.generate_content.return_value = reply
    result = generate(build(client=client), stream=stream)
    assert not result.ok and result.error_code == DomainErrorCode.UPSTREAM_CHANGED
    assert FOREIGN not in repr(result.to_dict())


@pytest.mark.parametrize("kind", ["explicit_rid", "duplicate_candidate", "empty_typed_rcid"])
def test_contradictory_reply_identity_is_not_grounding(kind):
    reply = typed(OLD, citations=[source()])
    if kind == "explicit_rid":
        object.__setattr__(reply, "rid", "r_conflicting")
    elif kind == "duplicate_candidate":
        reply.candidates.append(Candidate(rcid=RCID, text=FOREIGN))
    else:
        reply.candidates[0].rcid = ""
    assert not reply_shape_valid(reply)
    assert response_evidence((reply,), reply).sources == ()


def test_stream_candidate_uses_observed_identity_not_late_mutated_rcid():
    first = typed(OLD, citations=[source()])
    terminal = typed(NEW, rcid="rc_other")
    client = Client()

    async def stream(**_kwargs):
        yield first
        # A mutable frame cannot be silently reassigned to the other candidate.
        first.candidates[0].rcid = "rc_other"
        yield terminal

    client.generate_content_stream = stream
    result = asyncio.run(SearchService(build(client=client)).search(SearchRequest(query="Synthetic data")))
    assert result.ok and result.data.answer == NEW
    assert result.data.sources == () and result.data.grounding_state is GroundingState.ANSWER_ONLY


def test_session_stream_uses_final_cumulative_snapshot_instead_of_revision_suffix():
    state = session_state()
    first, final = typed(OLD), typed(NEW)
    async def send(*_args, **_kwargs):
        observe_upstream_identity(final)
        return SessionOperationResult.success(state, [first, final])

    service = build(state=state, send=send)
    result = asyncio.run(service.send_session_stream(SessionMessageRequest(session_id=SID, message="Synthetic question")))
    assert result.ok and result.data.stream_text == NEW
    assert result.data.stream.text_length == len(NEW)


def test_session_rejected_selected_candidate_keeps_pending_read_only(monkeypatch):
    state = session_state()
    reply = typed(OLD)
    reply.candidates.append(Candidate(rcid="rc_unrelated", text=FOREIGN))
    object.__setattr__(reply, "chosen", -1)
    send = AsyncMock(return_value=SessionOperationResult.success(state, reply))
    read = AsyncMock(return_value=None)
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    service = build(state=state, send=send)
    request = SessionMessageRequest(session_id=SID, message="Synthetic question")
    result = asyncio.run(service.send_session(request))
    assert not result.ok and FOREIGN not in repr(result.to_dict())
    assert state.pending_turn is not None
    # A subsequent ordinary message never replays an unverified turn.
    second = asyncio.run(service.send_session(request))
    assert not second.ok
    send.assert_awaited_once()


def test_malformed_attribution_span_does_not_crash_answer_projection():
    from gemini_web_core.infrastructure.rpc_parsers import CandidateSourceEvidence

    reply = typed(OLD)
    object.__setattr__(reply.candidates[0], "_retrieved_sources", (
        CandidateSourceEvidence(SOURCE, "Fixture", "synthetic", ((1,),)),
    ))
    evidence = response_evidence((reply,), reply)
    assert evidence.answer == OLD and evidence.grounding_state is GroundingState.ANSWER_ONLY
    assert evidence.sources[0].role == "retrieved_only"


@pytest.mark.parametrize("surface", ["primary", "compact", "understanding", "url", "file"])
def test_rich_dto_selected_values_are_the_only_public_analysis_evidence(monkeypatch, tmp_path, surface):
    from src import skill_server
    from src.services.understanding import UnderstandInput, UnderstandInputKind, UnderstandRequest, UnderstandService
    from src.tools import file as file_tools
    from tests.test_file_tools import _patch_file_client_env

    selected = Candidate(rcid=RCID, text=OLD, citations=[source()], web_images=[WebImage(url=SOURCE + ".png")])
    # Some compatible adapters expose both a candidate list and top-level
    # convenience attributes. Only the selected candidate may be presented.
    reply = SimpleNamespace(metadata=[CID, RID], rcid=RCID, chosen=0, candidates=[selected],
                            text=FOREIGN, images=[WebImage(url=FOREIGN_URI + ".png")],
                            citations=[source(FOREIGN_URI)])
    client = stream_client(reply)
    client.generate_content.return_value = reply
    service = build(client=client)

    async def run():
        if surface == "understanding":
            result = await UnderstandService(service).understand(UnderstandRequest(
                task="Synthetic inspection", inputs=(UnderstandInput(id="item", kind=UnderstandInputKind.URL, url=SOURCE),)))
            assert result.ok and result.data.analysis == OLD
            return repr(result.to_dict())
        if surface == "compact":
            monkeypatch.setattr(skill_server, "_chat_service", service)
            content = await skill_server.chat(message="Synthetic question")
            return repr(content)
        if surface in {"url", "file"}:
            _patch_file_client_env(monkeypatch, client)
            monkeypatch.setattr(file_tools, "current_account_key", lambda: "synthetic-owner")
            monkeypatch.setattr(file_tools, "schedule_remote_chat_cleanup",
                                lambda cid, **_kwargs: CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=cid))
            server = MCPServer("synthetic-file-reply")
            file_tools.register_file_tools(server)
            path = tmp_path / "synthetic.txt"
            path.write_text("Synthetic source")
            name = "gemini_analyze_url" if surface == "url" else "gemini_upload_file"
            args = {"url": SOURCE} if surface == "url" else {"file_path": str(path)}
            result = await server.call_tool(name, args)
            assert not result.is_error
            return repr(result.content)
        server = MCPServer("synthetic-primary-chat")
        _register_conversation_tools(server, service)
        result = await server.call_tool("gemini_chat", {"message": "Synthetic question"})
        assert not result.is_error
        return repr(result.content)

    published = asyncio.run(run())
    assert OLD in published and SOURCE in published
    assert FOREIGN not in published and FOREIGN_URI not in published


@pytest.mark.parametrize("stream", [False, True])
def test_sdk_callback_remains_exact_when_delivered_session_metadata_is_erased(monkeypatch, stream):
    state = session_state()
    read = AsyncMock(return_value=None)
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    reply = typed(OLD, citations=[source()])

    async def send(*_args, **_kwargs):
        observe_upstream_identity(reply)
        reply.metadata = []
        return SessionOperationResult.success(state, [reply] if stream else reply)

    service = build(state=state, send=send)
    method = service.send_session_stream if stream else service.send_session
    result = asyncio.run(method(SessionMessageRequest(session_id=SID, message="Synthetic question")))
    assert result.ok and result.data.response.text == OLD
    assert state.pending_turn is None
    read.assert_not_awaited()
    content = assist._render_ask_response(result, "flash")
    assert content[0].meta["domain_result"]["data"]["sources"][0]["url"] == SOURCE


def test_foreign_turn_in_legacy_stream_without_terminal_identity_is_not_mixed(monkeypatch):
    state = session_state()
    read = AsyncMock(return_value=None)
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    # No prior RID, so the old adapter is allowed to return identity-less
    # terminal prose. That never authorizes adding a different chat's frame.
    state.session.metadata = [CID]
    first = SimpleNamespace(text="Foreign ", text_delta="Foreign ", metadata=["c_other", "r_other", "rc_other"])
    last = SimpleNamespace(text="answer", text_delta="answer")
    send = AsyncMock(return_value=SessionOperationResult.success(state, [first, last]))
    result = asyncio.run(build(state=state, send=send).send_session_stream(
        SessionMessageRequest(session_id=SID, message="Synthetic question")))
    assert result.ok and result.data.stream_text == "answer"
    read.assert_not_awaited()


def test_legacy_final_delta_which_mentions_a_failure_does_not_resubmit():
    from gemini_web_core.constants import GEMINI_GENERIC_FAILURE_REPLY
    client = Client()
    calls = []

    async def chunks(**_kwargs):
        calls.append(1)
        yield SimpleNamespace(text="The quoted sentence is: ", text_delta="The quoted sentence is: ")
        yield SimpleNamespace(text=GEMINI_GENERIC_FAILURE_REPLY, text_delta=GEMINI_GENERIC_FAILURE_REPLY)

    client.generate_content_stream = chunks
    result = generate(build(client=client))
    assert result.ok and result.data.stream_text.endswith(GEMINI_GENERIC_FAILURE_REPLY)
    assert calls == [1]


def test_invalid_terminal_reply_is_recovered_only_from_independently_observed_exact_turn(monkeypatch):
    state = session_state()
    expected = typed(OLD)
    wrong = typed(FOREIGN, rcid="rc_unrelated")
    wrong.candidates.append(Candidate(rcid="rc_another", text=FOREIGN))
    object.__setattr__(wrong, "chosen", -1)
    async def send(*_args, **_kwargs):
        observe_upstream_identity(expected)
        return SessionOperationResult.success(state, wrong)
    read = AsyncMock(return_value={"chat_id": CID, "rid": RID, "rcid": RCID,
                                     "completed": True, "text": OLD})
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    result = asyncio.run(build(state=state, send=send).send_session(
        SessionMessageRequest(session_id=SID, message="Synthetic question")))
    assert result.ok and result.data.response.text == OLD
    assert result.meta.verification_status == "original_session_reply_verified"
    read.assert_awaited_once()
    assert read.await_args.args[1:] == (CID, RID, RCID)


def test_reused_session_sdk_object_with_different_observed_content_requires_readback(monkeypatch):
    state = session_state()
    reply = typed(OLD)
    async def send(*_args, **_kwargs):
        observe_upstream_identity(reply)
        reply.candidates[0].text = NEW
        observe_upstream_identity(reply)
        return SessionOperationResult.success(state, [reply, reply])
    # Do not run the real readback; both callback observations concern the
    # same ID but the core's list no longer represents two distinct frames.
    read = AsyncMock(return_value=None)
    monkeypatch.setattr("gemini_web_core.services.web_context_transport.fetch_workflow_turn", read)
    result = asyncio.run(build(state=state, send=send).send_session_stream(
        SessionMessageRequest(session_id=SID, message="Synthetic question")))
    assert not result.ok and state.pending_turn == (CID, RID, RCID)
    read.assert_awaited_once()
    assert read.await_args.args[1:] == (CID, RID, RCID)


def test_opaque_legacy_source_identity_does_not_authorize_remote_chat_cleanup():
    first = typed(OLD, cid="opaque_conversation", citations=[source()])
    final = typed(OLD, cid="opaque_conversation")
    schedules = []
    finalizer = AsyncMock(return_value=CleanupObservation())
    service = build(client=stream_client(first, final),
                    schedule=lambda cid, **_kwargs: schedules.append(cid), finalize=finalizer)
    result = generate(service)
    assert result.ok and result.data.remote_chat_id is None
    assert result.data.lifecycle.upstream_chat_id is None
    assert schedules == []
    evidence = response_evidence(result.data.responses, result.data.response)
    assert evidence.grounding_state is GroundingState.GROUNDED
    content = assist._render_ask_response(result, "flash")
    assert "Remote chat ID:" not in content[0].text
    assert content[0].meta["domain_result"]["data"]["sources"][0]["url"] == SOURCE


@pytest.mark.parametrize("surface", ["chat", "url"])
def test_opaque_reply_id_cannot_replace_independently_observed_remote_chat(monkeypatch, surface):
    from src.tools import file as file_tools
    from tests.test_file_tools import _patch_file_client_env

    client = Client()
    foreign_reply = typed(FOREIGN, cid="opaque_unrelated", citations=[source(FOREIGN_URI)])

    async def reply(*_args, **_kwargs):
        observe_upstream_identity(SimpleNamespace(metadata=[CID, RID]))
        return foreign_reply

    client.generate_content.side_effect = reply

    async def run():
        if surface == "chat":
            result = await build(client=client).generate(ChatRequest(message="Synthetic question"))
            return result.to_dict()
        _patch_file_client_env(monkeypatch, client)
        monkeypatch.setattr(file_tools, "current_account_key", lambda: "synthetic-owner")
        monkeypatch.setattr(file_tools, "schedule_remote_chat_cleanup",
                            lambda cid, **_kwargs: CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=cid))
        server = MCPServer("synthetic-file-reply")
        file_tools.register_file_tools(server)
        result = await server.call_tool("gemini_analyze_url", {"url": SOURCE})
        return result.content[0].meta["domain_result"]

    result = asyncio.run(run())
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_CHANGED"
    assert FOREIGN not in repr(result) and FOREIGN_URI not in repr(result)
