"""Synthetic adversarial regression for assistance input and answer evidence."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from gemini_webapi.types import Candidate, Citation, ModelOutput
from gemini_web_core.infrastructure.rpc_parsers import CandidateSourceEvidence
from mcp import Client

from src.domain import DomainErrorCode, DomainResult, DomainWarning, OperationState
from src.onboarding import domain_result_from_call
from src.services.chat import ChatOperationData
from src.services.search import (
    GroundingState,
    SearchRequest,
    SearchService,
    observed_sources_from_frames,
    observed_sources_from_response,
    response_evidence,
)
from src.services.understanding import (
    UnderstandInput,
    UnderstandInputKind,
    UnderstandRequest,
    UnderstandService,
    UnderstandingOutcome,
)
from src.surfaces import assist, function


def _frame(text="answer", *, citations=(), cid="c_synthetic", rid="r_synthetic",
           rcid="rc_synthetic", **extra):
    return SimpleNamespace(text=text, citations=citations, metadata=[cid, rid], rcid=rcid,
                           images=[], videos=[], media=[], **extra)


def _chat_result(response, *, frames=(), stream_text="", state=OperationState.COMPLETED, warnings=()):
    result = DomainResult.success(
        ChatOperationData("flash", "flash", "gemini-flash", response=response,
                          responses=tuple(frames), stream_text=stream_text),
        operation_state=state, warnings=warnings, request_id="req_synthetic",
        requested_backend="flash", effective_backend="gemini-flash",
    )
    return replace(result, meta=replace(result.meta, observed_at="2026-01-01T00:00:00+00:00"))


def _stub(response=None, *, result=None):
    chat = SimpleNamespace(generate=AsyncMock(), generate_stream=AsyncMock())
    result = result if result is not None else _chat_result(response)
    chat.generate.return_value = result
    chat.generate_stream.return_value = result
    return chat


def _understand(chat, *inputs):
    return asyncio.run(UnderstandService(chat).understand(UnderstandRequest(task="Inspect synthetic inputs.", inputs=inputs)))


def _search(chat, max_results=8):
    return asyncio.run(SearchService(chat).search(SearchRequest(query="Synthetic query", max_results=max_results)))


def _input(id="item", kind=UnderstandInputKind.IMAGE, **fields):
    return UnderstandInput(id=id, kind=kind, **fields)


@pytest.mark.parametrize("url", [
    "https://user:fixture-secret@example.invalid/x",
    "https://example.invalid:bad/x",
    "https://example.invalid:99999/x",
    "https://example.invalid/x\nother",
    "https://example.invalid/has space",
    "https://example.invalid\\fake",
    "https://example.invalid/\x00x",
])
def test_unsafe_source_url_is_not_grounding(url):
    frame = _frame(citations=[{"url": url, "title": "Fixture"}])
    evidence = response_evidence((frame,), frame)
    assert evidence.sources == ()
    assert evidence.grounding_state is GroundingState.ANSWER_ONLY


@pytest.mark.parametrize("citations", [True, 42, {"url": "https://example.invalid/x"}, "garbage", object()])
def test_bad_citation_container_is_unobserved_not_an_exception(citations):
    frame = _frame(citations=citations)
    assert observed_sources_from_response(frame) == ()


def test_bad_retrieved_container_is_unobserved_not_an_exception():
    candidate = Candidate(rcid="candidate", text="answer")
    object.__setattr__(candidate, "_retrieved_sources", 123)
    reply = ModelOutput(metadata=["c_synthetic", "r_synthetic"], candidates=[candidate])
    assert observed_sources_from_response(reply) == ()


@pytest.mark.parametrize("chosen", [-1, 99, True])
def test_invalid_candidate_selection_cannot_publish_other_sources(chosen):
    reply = ModelOutput(metadata=["c_synthetic", "r_synthetic"], candidates=[
        Candidate(rcid="one", text="first"),
        Candidate(rcid="two", text="foreign", citations=[Citation(id=1, url="https://example.invalid/foreign")]),
    ])
    object.__setattr__(reply, "chosen", chosen)
    assert observed_sources_from_response(reply) == ()


def test_conflicting_explicit_chat_identity_discards_evidence():
    frame = _frame(citations=[{"url": "https://example.invalid/foreign"}])
    frame.cid = "c_foreign"
    assert observed_sources_from_frames((frame,), frame) == ()


def test_same_reply_rewritten_answer_does_not_inherit_early_citation_support():
    first = _frame("The value is 1.", citations=[{"url": "https://example.invalid/first"}])
    final = _frame("The value is 2.")
    evidence = response_evidence((first, final), final)
    assert evidence.grounding_state is GroundingState.ANSWER_ONLY
    assert len(evidence.sources) == 1
    assert evidence.sources[0].role == "retrieved_only"


def test_stale_citation_stays_supported_for_unchanged_prefix():
    early = _frame("An observed fact.", citations=[{"url": "https://example.invalid/first"}])
    final = _frame("An observed fact. Additional context.")
    evidence = response_evidence((early, final), final)
    assert evidence.grounding_state is GroundingState.GROUNDED
    assert evidence.sources[0].role == "citation"


def test_whitespace_only_terminal_frame_uses_accumulated_answer_consistently():
    early = _frame("A supported answer.", citations=[{"url": "https://example.invalid/first"}])
    final = _frame("   ")
    evidence = response_evidence((early, final), final, stream_text="A supported answer.")
    assert evidence.answer == "A supported answer."
    assert evidence.grounding_state is GroundingState.GROUNDED


def test_attribution_span_matches_rendered_stream_answer_not_empty_terminal_frame():
    candidate = Candidate(rcid="rc_synthetic", text="Python release")
    object.__setattr__(candidate, "_retrieved_sources", (
        CandidateSourceEvidence("https://example.invalid/python", "Release", "Python", ((0, 6),)),
    ))
    early = ModelOutput(metadata=["c_synthetic", "r_synthetic"], candidates=[candidate])
    final = ModelOutput(metadata=["c_synthetic", "r_synthetic"],
                        candidates=[Candidate(rcid="rc_synthetic", text="")])
    evidence = response_evidence((early, final), final, stream_text="Python release")
    assert evidence.answer == "Python release"
    assert evidence.grounding_state is GroundingState.GROUNDED
    assert evidence.sources[0].role == "source_attribution"


def test_strongest_same_source_evidence_and_truncation_do_not_hide_grounding():
    weak = _frame("answer", citations=[{"url": "https://example.invalid/weak"}])
    final = _frame("different answer", citations=[{"url": "https://example.invalid/strong"}])
    result = _search(_stub(result=_chat_result(final, frames=(weak, final))), max_results=1)
    assert result.ok and result.data.grounding_state is GroundingState.GROUNDED
    assert result.data.sources[0].url == "https://example.invalid/strong"
    assert result.data.observed_source_count == 2
    assert any(w.code == "sources_truncated" for w in result.warnings)


def test_duplicate_retrieved_role_upgrades_to_final_citation_once():
    weak = _frame("old", citations=[{"url": "https://example.invalid/one", "title": "Old"}])
    final = _frame("new", citations=[{"url": "https://example.invalid/one", "title": "New"}])
    sources = observed_sources_from_frames((weak, final), final)
    assert len(sources) == 1 and sources[0].role == "citation" and sources[0].title == "New"


@pytest.mark.parametrize("maximum", [True, 1.5, "2", None])
def test_invalid_result_limit_is_rejected_without_submission(maximum):
    chat = _stub(_frame())
    result = _search(chat, maximum)
    assert not result.ok and result.error.code is DomainErrorCode.INVALID_ARGUMENT
    chat.generate_stream.assert_not_awaited()


@pytest.mark.parametrize("kind", [UnderstandInputKind.IMAGE, UnderstandInputKind.FILE])
def test_url_field_can_never_be_interpreted_as_a_local_upload(tmp_path, kind):
    local = tmp_path / "fixture.png"
    local.write_bytes(b"synthetic-private")
    chat = _stub(_frame())
    result = _understand(chat, _input(kind=kind, url=str(local)))
    assert not result.ok and result.error.code is DomainErrorCode.INVALID_ARGUMENT
    assert result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("kind, fields", [
    (UnderstandInputKind.IMAGE, {"path": "image.png", "url": "https://example.invalid/other.png"}),
    (UnderstandInputKind.TEXT, {"text": "fixture", "url": "https://example.invalid/other"}),
    (UnderstandInputKind.URL, {"url": "https://example.invalid/other", "text": "fixture"}),
    (UnderstandInputKind.FILE, {"path": "some.txt", "text": "fixture"}),
])
def test_conflicting_fields_are_never_silently_discarded(kind, fields):
    chat = _stub(_frame())
    result = _understand(chat, _input(kind=kind, **fields))
    assert not result.ok
    assert result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    assert "conflict" in result.data.inputs[0].detail.lower()
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("identifier", ["x] [other", "x\ny", "x\x00y", "x"*257])
def test_unsafe_id_cannot_spoof_input_acknowledgment(identifier):
    chat = _stub(_frame())
    result = _understand(chat, _input(id=identifier, kind=UnderstandInputKind.TEXT, text="fixture"))
    assert not result.ok
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("url", [
    "https://user:fixture-secret@example.invalid/x",
    "https://example.invalid:bad/path",
    "https://example.invalid/a\nb",
    "https://example.invalid/space here",
])
def test_bad_remote_input_never_enters_prompt_or_diagnostics(url):
    chat = _stub(_frame())
    result = _understand(chat, _input(kind=UnderstandInputKind.URL, url=url))
    assert not result.ok
    assert url not in repr(result.to_dict())
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("kind", [UnderstandInputKind.URL, UnderstandInputKind.IMAGE, UnderstandInputKind.FILE])
def test_remote_uri_reference_without_matching_source_does_not_prove_analysis(kind):
    chat = _stub(_frame("I reviewed [item].", citations=[{"url": "https://other.invalid/x"}]))
    result = _understand(chat, _input(kind=kind, url="https://example.invalid/item"))
    assert result.ok and result.data.inputs[0].outcome is UnderstandingOutcome.ACCEPTED
    assert any(w.code == "input_remote_access_unverified" for w in result.warnings)
    assert result.data.inputs[0].artifact.verification.status.value == "unverified"


def test_remote_input_with_exact_observed_source_and_acknowledgment_is_analyzed():
    url = "https://example.invalid/item"
    chat = _stub(_frame("Observed [item].", citations=[{"url": url}]))
    result = _understand(chat, _input(kind=UnderstandInputKind.URL, url=url))
    assert result.ok and result.data.inputs[0].outcome is UnderstandingOutcome.ANALYZED
    assert not any(w.code == "input_remote_access_unverified" for w in result.warnings)
    assert result.data.sources[0].url == url


def test_remote_input_model_written_link_does_not_prove_access():
    url = "https://example.invalid/item"
    result = _understand(_stub(_frame(f"[item]: {url}")), _input(kind=UnderstandInputKind.URL, url=url))
    assert result.data.inputs[0].outcome is UnderstandingOutcome.ACCEPTED


def test_attachment_ordinals_and_names_distinguish_same_named_local_files(tmp_path):
    first, second = tmp_path / "a" / "same.txt", tmp_path / "b" / "same.txt"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("first synthetic")
    second.write_text("second synthetic")
    chat = _stub(_frame("[first] and [second] differ."))
    result = _understand(chat, _input("first", UnderstandInputKind.FILE, path=str(first)),
                         _input("second", UnderstandInputKind.FILE, path=str(second)))
    assert result.ok
    request = chat.generate.await_args.args[0]
    assert request.files == (str(first), str(second))
    assert '[first] file attached to this message (attachment #1: "same.txt")' in request.message
    assert '[second] file attached to this message (attachment #2: "same.txt")' in request.message


def test_shorthand_ids_do_not_collide_with_explicit_ids():
    normalized = assist._normalize_understand_inputs([
        "first synthetic text", _input("input_1", UnderstandInputKind.TEXT, text="explicit"),
        "third synthetic text",
    ])
    assert [item.id for item in normalized] == ["input_1_2", "input_1", "input_3"]


def test_shorthand_handles_http_case_and_slash_prose_and_bad_home():
    uri, prose, home = assist._normalize_understand_inputs([
        "HTTPS://example.invalid/test", "CI/CD is useful", "~unknown-fixture-user/input.txt",
    ])
    assert uri.kind is UnderstandInputKind.URL and uri.url == "HTTPS://example.invalid/test"
    assert prose.kind is UnderstandInputKind.TEXT and prose.text == "CI/CD is useful"
    assert home.kind is UnderstandInputKind.FILE


@pytest.mark.parametrize("bad", [
    {"id": "bad", "kind": "text", "text": ""},
    {"id": "bad", "kind": "url", "url": "https://example.invalid/page"},
    {"id": "note", "kind": "text", "text": "duplicate"},
    {"id": "bad", "kind": "image", "path": "not-existing.txt"},
])
def test_session_invalid_input_rejects_entire_turn_without_dispatch(monkeypatch, bad):
    answer = AsyncMock(return_value=assist._reject_ask("fixture dispatch"))
    monkeypatch.setattr(assist, "_ask_session", answer)
    result = _lean_call(monkeypatch, prompt="Inspect.", start_session=True,
                        inputs=[{"id": "note", "kind": "text", "text": "synthetic"}, bad])
    assert result.is_error and domain_result_from_call(result)["error"]["code"] == "INVALID_ARGUMENT"
    answer.assert_not_awaited()


def _lean_call(monkeypatch, **arguments):
    from gemini_web_core import client_wrapper
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_maintenance_hooks", [])
    monkeypatch.setattr(client_wrapper, "_shutdown_hooks", [])

    async def run():
        async with Client(function.mcp, mode="auto", cache=None) as client:
            return await client.call_tool("ask-gemini", arguments)

    return asyncio.run(run())


def test_session_image_type_and_empty_file_share_validation(monkeypatch, tmp_path):
    plain = tmp_path / "fixture.txt"
    plain.write_text("synthetic")
    empty = tmp_path / "empty.txt"
    empty.touch()
    answer = AsyncMock(return_value=assist._reject_ask("fixture dispatch"))
    monkeypatch.setattr(assist, "_ask_session", answer)
    for item in ({"id": "bad", "kind": "image", "path": str(plain)},
                 {"id": "empty", "kind": "file", "path": str(empty)}):
        result = _lean_call(monkeypatch, prompt="Inspect.", start_session=True, inputs=[item])
        assert result.is_error
    answer.assert_not_awaited()


def test_session_valid_attachments_keep_explicit_label_order(monkeypatch, tmp_path):
    path = tmp_path / "fixture.txt"
    path.write_text("synthetic")
    answer = AsyncMock(return_value=assist._reject_ask("fixture dispatch"))
    monkeypatch.setattr(assist, "_ask_session", answer)
    _lean_call(monkeypatch, prompt="Inspect.", start_session=True, inputs=[
        {"id": "attachment", "kind": "file", "path": str(path)},
        {"id": "note", "kind": "text", "text": "synthetic"},
    ])
    answer.assert_awaited_once()
    assert answer.await_args.kwargs["files"] == (str(path),)
    assert '[attachment] file attached to this message (attachment #1: "fixture.txt")' in answer.await_args.args[0]
    assert "[note]" in answer.await_args.args[0]


def test_visible_compact_answer_labels_retrieved_only_sources(monkeypatch):
    early = _frame("Old answer.", citations=[{"url": "https://example.invalid/old"}])
    final = _frame("New answer.")
    generate = AsyncMock(return_value=_chat_result(final, frames=(early, final)))
    monkeypatch.setattr(assist._chat_service, "generate_stream", generate)
    result = _lean_call(monkeypatch, prompt="Inspect.")
    assert not result.is_error
    data = domain_result_from_call(result)["data"]
    assert data["grounding_state"] == "answer_only"
    assert data["sources"][0]["role"] == "retrieved_only"
    assert "support unverified" in result.content[0].text


def test_visible_compact_answer_uses_same_stream_text_as_evidence(monkeypatch):
    early = _frame("A real answer.")
    final = _frame("   ")
    generate = AsyncMock(return_value=_chat_result(final, frames=(early, final), stream_text=early.text))
    monkeypatch.setattr(assist._chat_service, "generate_stream", generate)
    result = _lean_call(monkeypatch, prompt="Inspect.")
    assert not result.is_error
    assert "A real answer." in result.content[0].text
    assert domain_result_from_call(result)["data"]["grounding_state"] == "answer_only"


@pytest.mark.parametrize("service", ["search", "understand"])
def test_analysis_preserves_original_operation_state_warnings_and_observation_time(service):
    source = _chat_result(_frame(), state=OperationState.PARTIAL,
                          warnings=(DomainWarning("fixture_warning", "Synthetic warning."),))
    chat = _stub(result=source)
    result = _search(chat) if service == "search" else _understand(
        chat, _input(kind=UnderstandInputKind.TEXT, text="fixture"))
    assert result.ok and result.meta.operation_state is OperationState.PARTIAL
    assert result.meta.request_id == source.meta.request_id
    assert result.meta.observed_at == source.meta.observed_at
    assert any(w.code == "fixture_warning" for w in result.warnings)
    if service == "understand":
        assert result.data.inputs[0].outcome is UnderstandingOutcome.ACCEPTED


@pytest.mark.parametrize("service", ["search", "understand"])
def test_analysis_preserves_failure_warnings_and_backend_evidence(service):
    fail = DomainResult.failure(DomainErrorCode.TIMED_OUT, "Synthetic timeout.",
                                operation_state=OperationState.TIMED_OUT,
                                warnings=(DomainWarning("fixture_warning", "Synthetic warning."),),
                                requested_backend="flash", effective_backend="gemini-flash")
    chat = _stub(result=fail)
    result = _search(chat) if service == "search" else _understand(
        chat, _input(kind=UnderstandInputKind.TEXT, text="fixture"))
    assert not result.ok and result.meta.operation_state is OperationState.TIMED_OUT
    assert result.meta.request_id == fail.meta.request_id
    assert result.meta.observed_at == fail.meta.observed_at
    assert result.meta.effective_backend == "gemini-flash"
    assert any(w.code == "fixture_warning" for w in result.warnings)


def test_citation_prefix_inside_rewritten_number_is_not_support():
    early = _frame("Value is 1", citations=[{"url": "https://example.invalid/data"}])
    final = _frame("Value is 100")
    evidence = response_evidence((early, final), final)
    assert evidence.grounding_state is GroundingState.ANSWER_ONLY
    assert evidence.sources[0].role == "retrieved_only"


@pytest.mark.parametrize("mode", ["search", "understand", "ask"])
def test_inconsistent_selected_candidate_cannot_leak_reply_text_or_artifacts(monkeypatch, mode):
    reply = ModelOutput(metadata=["c_synthetic", "r_synthetic"], candidates=[
        Candidate(rcid="one", text="first"), Candidate(rcid="two", text="foreign-private-answer"),
    ])
    object.__setattr__(reply, "chosen", -1)
    chat = _stub(reply)
    if mode == "search":
        result = _search(chat)
        domain = result.to_dict()
    elif mode == "understand":
        result = _understand(chat, _input(kind=UnderstandInputKind.TEXT, text="fixture"))
        domain = result.to_dict()
    else:
        monkeypatch.setattr(assist._chat_service, "generate_stream", chat.generate_stream)
        result = _lean_call(monkeypatch, prompt="Inspect.")
        domain = domain_result_from_call(result)
    assert not domain["ok"] and domain["error"]["code"] == "UPSTREAM_CHANGED"
    assert "foreign-private-answer" not in str(domain)


def test_understanding_file_replaced_during_generation_is_not_verified_for_returned_answer(tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_text("original synthetic")
    chat = _stub(_frame("Reviewed the file."))

    async def generate(_request):
        source.unlink()
        source.write_text("replacement synthetic")
        return _chat_result(_frame("Reviewed the file."))

    chat.generate.side_effect = generate
    result = _understand(chat, _input(kind=UnderstandInputKind.FILE, path=str(source)))
    assert not result.ok and result.error.code is DomainErrorCode.VERIFICATION_FAILED
    assert result.data.inputs[0].outcome is UnderstandingOutcome.FAILED
    assert result.data.inputs[0].artifact.verification.status.value == "failed"


def test_understanding_input_changed_during_initializer_does_not_upload(monkeypatch, tmp_path):
    from tests.test_assist_surface import _FakeUnderstandClient, _patch_ask_client_env, _call_tool
    source = tmp_path / "fixture.txt"
    source.write_text("original synthetic")
    fake = _FakeUnderstandClient()
    _patch_ask_client_env(monkeypatch, fake)

    async def initialize():
        source.unlink()
        source.write_text("replacement synthetic")

    monkeypatch.setattr(assist, "initialize_client", initialize)
    response = asyncio.run(_call_tool("gemini_understand", task="Inspect.", inputs=[
        {"id": "file", "kind": "file", "path": str(source)},
    ]))
    domain = response[0].meta["domain_result"]
    assert not domain["ok"] and domain["error"]["code"] == "VERIFICATION_FAILED"
    assert fake.captured_generate_kwargs is None
