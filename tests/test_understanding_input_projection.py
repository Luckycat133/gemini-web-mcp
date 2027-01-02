"""Synthetic mixed-input preparation and per-input reply evidence contracts.

All request clients are replaced. No URL is fetched, file uploaded or real
session opened; paths are newly created synthetic temp fixtures only.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src.domain import ArtifactState, DomainErrorCode, DomainResult, OperationState
from src.services import (
    ChatOperationData, UnderstandInput, UnderstandInputKind, UnderstandRequest,
    UnderstandService, UnderstandingOutcome,
)
from src.services.understanding import normalize_understand_inputs, prepare_understand_inputs
from src.surfaces import assist
from tests.test_assistance_evidence_consistency import _chat_result, _frame, _lean_call
from tests.test_understanding_service import _StubChatService, _response


def item(identifier, text="Synthetic data", *, kind=UnderstandInputKind.TEXT, **fields):
    if kind is UnderstandInputKind.TEXT and "text" not in fields:
        fields["text"] = text
    return UnderstandInput(id=identifier, kind=kind, **fields)


def run_understand(answer, inputs=None, *, stub=None, **request):
    stub = stub or _StubChatService(response=_response(answer))
    result = asyncio.run(UnderstandService(stub).understand(UnderstandRequest(
        task="Compare the synthetic records.",
        inputs=tuple(inputs if inputs is not None else (item("a"), item("b"))),
        **request,
    )))
    return result, stub


def outcomes(result):
    return {outcome.id: outcome for outcome in result.data.inputs}


@pytest.mark.parametrize("literal", [
    "`[b]` is an example.",
    "```text\n[b]\n```",
    "~~~text\n[b]\n~~~",
    "> [b] is quoted source text.",
    "> quoted source starts\n[b] continues the quotation",
    "    [b] is indented example code",
    "\\[b] is escaped.",
    "[b](https://fixture.invalid/label)",
    "![b](https://fixture.invalid/image.png)",
    "[unrelated](https://fixture.invalid/[b])",
    "[b][reference]",
    "[reference][b]",
    "[b]: https://fixture.invalid/reference",
    "[outer [b]] is a nested literal.",
    "[[b]] is a wiki-style literal.",
    "Observed a URI https://fixture.invalid/[b].",
    "The file locator /synthetic/[b] was printed.",
    "<code>[b]</code>",
    "<pre>\n[b]\n</pre>",
    "<!-- [b] -->",
    "Prose <!--\n[b]\nunterminated comment",
    '<span title="[b]">Observed metadata</span>',
    '<FollowUp label="More" query="Inspect [b]" />',
    "```text\n[b] inside open fence",
    "- ```text\n  [b]\n  ```",
])
def test_literal_marker_is_not_an_individual_analysis_acknowledgment(literal):
    answer = "Observed [a].\n\n" + literal
    result, _ = run_understand(answer)
    assert result.ok and result.data.analysis == answer
    observed = outcomes(result)
    assert observed["a"].outcome is UnderstandingOutcome.ANALYZED
    assert observed["b"].outcome is UnderstandingOutcome.ACCEPTED
    assert observed["b"].acknowledgment is None
    assert any(w.code == "input_acknowledgment_not_observed" and "[b]" in w.message for w in result.warnings)


@pytest.mark.parametrize("answer", [
    "[a] and [b] agree.",
    "Observed **[a]**.\n- [b]: second observation",
    "The [a] is clear.\n### [b]\nSecond observation.",
    "Use [a].\n```text\nignored marker\n```\n\n[b] is reviewed.",
    "[a] reviewed. The `literal` is irrelevant; [b] is reviewed.",
    "[a] reviewed. <!-- comment --> [b] is reviewed.",
    "[a] reviewed. <code>literal</code> [b] is reviewed.",
    "[a] [b] are distinct observations.",
    "关于[a] 的观察，和 [b] 的观察。",
])
def test_real_visible_markers_retain_exact_original_codepoint_receipts(answer):
    result, _ = run_understand(answer)
    assert result.ok
    for identifier, outcome in outcomes(result).items():
        assert outcome.outcome is UnderstandingOutcome.ANALYZED
        receipt = outcome.acknowledgment
        assert receipt.basis == "explicit_marker"
        start, end = receipt.marker_span
        assert result.data.analysis[start:end] == f"[{identifier}]"
        assert receipt.source_role is None


@pytest.mark.parametrize("answer", ["Observed [a], not a matching identifier [B].", "Observed [a] and [bb]."])
def test_no_case_or_prefix_expansion_of_caller_owned_markers(answer):
    result, _ = run_understand(answer)
    assert result.ok and outcomes(result)["b"].outcome is UnderstandingOutcome.ACCEPTED


def test_first_real_marker_is_used_not_an_earlier_literal_marker():
    answer = "Example `[a]`, then [a] was reviewed. [b] was reviewed."
    result, _ = run_understand(answer)
    start, end = outcomes(result)["a"].acknowledgment.marker_span
    assert start == answer.index("[a]", answer.index("`,") + 1)
    assert answer[start:end] == "[a]"


def test_sole_originally_submitted_input_receives_explicit_implicit_basis():
    result, _ = run_understand("A completed analysis.", (item("a"), item("skipped", "  ")))
    observed = outcomes(result)
    assert observed["a"].outcome is UnderstandingOutcome.ANALYZED
    assert observed["a"].acknowledgment.basis == "sole_submitted_input"
    assert observed["a"].acknowledgment.marker_span is None
    assert observed["skipped"].outcome is UnderstandingOutcome.SKIPPED


def test_sole_input_with_real_marker_uses_more_specific_receipt():
    result, _ = run_understand("[a] was reviewed.", (item("a"),))
    receipt = outcomes(result)["a"].acknowledgment
    assert receipt.basis == "explicit_marker" and receipt.marker_span == (0, 3)


def test_only_ui_suggestions_are_not_a_completed_analysis():
    answer = '<FollowUp label="More" query="Inspect [a]" />'
    result, _ = run_understand(answer, (item("a"),))
    assert result.ok and outcomes(result)["a"].outcome is UnderstandingOutcome.ACCEPTED
    assert any(w.code == "analysis_not_completed" for w in result.warnings)


def test_remote_acknowledgment_binds_exact_structured_source_role():
    url = "https://fixture.invalid/report"
    reply = _response("Observed [remote] and [note].")
    reply.citations = [{"url": url, "title": "Fixture"}]
    stub = _StubChatService(response=reply)
    result, _ = run_understand("", (
        item("remote", kind=UnderstandInputKind.URL, url=url), item("note"),
    ), stub=stub)
    remote = outcomes(result)["remote"]
    assert remote.outcome is UnderstandingOutcome.ANALYZED
    assert remote.acknowledgment.basis == "explicit_marker" and remote.acknowledgment.source_role == "citation"
    assert remote.artifact.verification.status.value == "unverified"


def test_remote_source_cannot_promote_literal_only_marker_in_mixed_request():
    url = "https://fixture.invalid/report"
    reply = _response("[note] observed; code example `[remote]`.")
    reply.citations = [{"url": url, "title": "Fixture"}]
    result, _ = run_understand("", (
        item("remote", kind=UnderstandInputKind.URL, url=url), item("note"),
    ), stub=_StubChatService(response=reply))
    assert outcomes(result)["remote"].outcome is UnderstandingOutcome.ACCEPTED
    assert outcomes(result)["remote"].acknowledgment is None


@pytest.mark.parametrize("explicit", [False, True])
def test_changed_attachment_cannot_retroactively_make_surviving_input_sole_submission(tmp_path, explicit):
    source = tmp_path / "original.txt"
    source.write_text("Original synthetic data")
    answer = "[file] was reviewed." + (" [note] was reviewed." if explicit else "")
    stub = _StubChatService(response=_response(answer))
    original = stub.generate

    async def changed(request):
        source.unlink()
        source.write_text("Changed synthetic replacement")
        return await original(request)

    stub.generate = changed
    result, _ = run_understand(answer, (
        item("file", kind=UnderstandInputKind.FILE, path=str(source)), item("note"),
    ), stub=stub)
    assert result.ok and result.meta.operation_state is OperationState.PARTIAL
    observed = outcomes(result)
    assert observed["file"].outcome is UnderstandingOutcome.FAILED
    assert observed["file"].artifact.state is ArtifactState.FAILED
    assert observed["file"].acknowledgment is None
    assert observed["note"].outcome is (UnderstandingOutcome.ANALYZED if explicit else UnderstandingOutcome.ACCEPTED)
    if explicit:
        assert observed["note"].acknowledgment.basis == "explicit_marker"


@pytest.mark.parametrize("value", ["  indentation  ", "\tline\nnext line\n", "\n[a]\nA literal label\n", "α\u2028β", "A\x00B"])
def test_exact_text_payload_is_preserved_and_ambiguous_multiline_is_literal_framed(value):
    prepared = prepare_understand_inputs((item("a", value), item("b", "ordinary")), requested_model="flash")
    assert prepared.contributions[0].inline_text == value
    message = prepared.message("Inspect.")
    marker = "[a]\nLiteral text (JSON string): "
    assert marker in message
    encoded = message.split(marker, 1)[1].split("\n", 1)[0]
    assert json.loads(encoded) == value
    assert "[b]\nordinary" in message


def test_plain_adjacent_text_inputs_keep_the_legacy_readable_message():
    prepared = prepare_understand_inputs((item("a", "first"), item("b", "second")), requested_model="flash")
    assert "[a]\nfirst\n\n[b]\nsecond" in prepared.message("Inspect.")
    assert prepared.files == ()


def test_shorthand_prose_is_not_an_implicit_upload_even_when_same_named_file_exists(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    prose = "CI CD is useful"
    (tmp_path / prose).write_text("Synthetic local fixture not requested for upload")
    normalized, = normalize_understand_inputs([prose])
    assert normalized.kind is UnderstandInputKind.TEXT and normalized.text == prose
    prepared = prepare_understand_inputs((normalized,), requested_model="flash")
    assert prepared.files == ()


def test_shorthand_keeps_exact_whitespace_and_explicit_path_with_spaces(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    relative = tmp_path / "my file.txt"
    relative.write_text("synthetic")
    text, explicit = normalize_understand_inputs(["  ordinary note  ", "./my file.txt"])
    assert text.kind is UnderstandInputKind.TEXT and text.text == "  ordinary note  "
    assert explicit.kind is UnderstandInputKind.FILE
    prepared = prepare_understand_inputs((text, explicit), requested_model="flash")
    assert prepared.files == (str(relative),)


def test_explicit_path_with_edge_space_never_switches_to_trimmed_sibling(tmp_path):
    exact = tmp_path / "fixture.txt "
    sibling = tmp_path / "fixture.txt"
    sibling.write_text("Different synthetic bytes")
    exact.write_text("Exact requested synthetic file")
    prepared = prepare_understand_inputs((item("file", kind=UnderstandInputKind.FILE, path=str(exact)),),
                                         requested_model="flash")
    assert prepared.files == (str(exact),)
    assert prepared.outcomes[0].artifact.local_path == str(exact)
    exact.unlink()
    prepared = prepare_understand_inputs((item("file", kind=UnderstandInputKind.FILE, path=str(exact)),),
                                         requested_model="flash")
    assert not prepared.contributions and prepared.outcomes[0].outcome is UnderstandingOutcome.SKIPPED


@pytest.mark.parametrize("value", [
    UnderstandInput("bad", UnderstandInputKind.TEXT, path="", text="note"),
    UnderstandInput("bad", UnderstandInputKind.TEXT, url=" ", text="note"),
    UnderstandInput("bad", UnderstandInputKind.URL, url="https://fixture.invalid/x", text=""),
    UnderstandInput("bad", UnderstandInputKind.IMAGE, path="fixture.png", url=""),
    UnderstandInput("bad", UnderstandInputKind.FILE, path="", url="https://fixture.invalid/x"),
])
def test_explicit_conflicting_empty_payload_fields_are_not_silently_dropped(value):
    result, stub = run_understand("Unused.", (value,))
    assert not result.ok and result.error.code is DomainErrorCode.INVALID_ARGUMENT
    assert result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    assert "conflict" in result.data.inputs[0].detail
    assert stub.captured_request is None


@pytest.mark.parametrize("identifier", ["a\u202eb", "a\u200bb", "a\u2028b", "\u2029a", "a\x85b", "a\ud800b"])
def test_invalid_unicode_identity_cannot_enter_prompt_or_visible_warning(identifier):
    result, stub = run_understand("Unused.", (item(identifier),))
    assert not result.ok and result.error.code is DomainErrorCode.INVALID_ARGUMENT
    assert result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    assert stub.captured_request is None
    rendered = assist._render_understand_response(result)[0]
    assert identifier not in rendered.text
    json.dumps(result.to_dict(), ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("bad", [
    UnderstandInput(123, UnderstandInputKind.TEXT, text="note"),
    UnderstandInput("invalid", UnderstandInputKind.TEXT, text=12),
    UnderstandInput("invalid", UnderstandInputKind.FILE, path=12),
    UnderstandInput("invalid", UnderstandInputKind.TEXT, text="bad\ud800"),
    UnderstandInput("invalid", UnderstandInputKind.URL, url="https://fixture.invalid/\ud800"),
])
def test_malformed_in_process_dto_is_individually_skipped_not_a_whole_request_crash(bad):
    result, stub = run_understand("Observed [good].", (bad, item("good")))
    assert result.ok
    assert result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    assert result.data.inputs[1].outcome is UnderstandingOutcome.ANALYZED
    assert stub.captured_request is not None
    assert "\ud800" not in stub.captured_request.message
    json.dumps(result.to_dict(), ensure_ascii=False).encode("utf-8")


def test_input_metadata_rows_are_literal_and_failure_rows_are_visible(tmp_path):
    source = tmp_path / "A\n2. fake row\u202e [label].txt"
    source.write_text("synthetic")
    result, _ = run_understand("Observed [file].", (
        item("file", kind=UnderstandInputKind.FILE, path=str(source)),
        item("other", kind=UnderstandInputKind.FILE, path=str(tmp_path / "missing\n3. fake row.txt")),
    ))
    text = assist._render_understand_response(result)[0].text
    assert "\n2. fake row" not in text and "\n3. fake row" not in text and "\u202e" not in text
    assert "- [file] file: analyzed" in text and "- [other] file: skipped" in text
    assert result.data.inputs[0].detail == str(source)
    failed, _ = run_understand("", (item("only", " "),))
    text = assist._render_understand_response(failed)[0].text
    assert "every input was skipped" in text and "- [only] text: skipped" in text


def test_primary_and_compact_display_the_same_acknowledgment_and_unobserved_reason():
    result, _ = run_understand("[a] was reviewed.")
    primary = assist._render_understand_response(result)[0]
    compact = assist._render_understand_response(result, compact=True)[0]
    assert primary.text == compact.text
    assert "[explicit marker]" in primary.text and "individual acknowledgment unobserved" in primary.text
    p, c = primary.meta["domain_result"]["data"], compact.meta["domain_result"]["data"]
    assert p["analysis"] == "[a] was reviewed." and "analysis" not in c and p["inputs"] == c["inputs"]


def test_lean_single_turn_uses_same_visible_answer_slice_for_acknowledgments(monkeypatch):
    reply = _frame('[a] reviewed.\n<FollowUp label="More" query="Inspect [b]" />')
    chat = AsyncMock(return_value=_chat_result(reply))
    monkeypatch.setattr(assist._chat_service, "generate", chat)
    monkeypatch.setenv("GEMINI_PSID", "synthetic-understand-projection")
    response = _lean_call(monkeypatch, prompt="Inspect.", inputs=[
        {"id": "a", "kind": "text", "text": "First"},
        {"id": "b", "kind": "text", "text": "Second"},
    ])
    result = response.content[0].meta["domain_result"]
    assert result["ok"] and "<FollowUp" not in response.content[0].text
    assert [outcome["outcome"] for outcome in result["data"]["inputs"]] == ["analyzed", "accepted"]
    assert result["data"]["inputs"][0]["acknowledgment"]["marker_span"] == [0, 3]
    chat.assert_awaited_once()


def patch_session(monkeypatch, reply, *, failure=None):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-understand-projection")
    opened = AsyncMock(return_value=DomainResult.success(
        ChatOperationData("helium", "helium", "fixture-model", session_id="sess_fixture"),
    ))
    sent = AsyncMock(return_value=failure if failure is not None else _chat_result(reply))
    monkeypatch.setattr(assist._chat_service, "start_session", opened)
    monkeypatch.setattr(assist._chat_service, "send_session_stream", sent)
    return opened, sent


@pytest.mark.parametrize("new", [False, True])
def test_session_turn_exposes_input_receipts_without_changing_session_handle(monkeypatch, new):
    opened, sent = patch_session(monkeypatch, _frame("[a] reviewed; `[b]` is sample code."))
    arguments = {"start_session": True} if new else {"session_id": "sess_fixture"}
    response = _lean_call(monkeypatch, prompt="Inspect.", **arguments, inputs=[
        {"id": "a", "kind": "text", "text": "First"},
        {"id": "b", "kind": "text", "text": "Second"},
    ])
    result = response.content[0].meta["domain_result"]
    assert result["ok"] and result["data"]["session_id"] == "sess_fixture"
    assert [(outcome["id"], outcome["outcome"]) for outcome in result["data"]["inputs"]] == [
        ("a", "analyzed"), ("b", "accepted"),
    ]
    assert "- [a] text: analyzed" in response.content[0].text
    assert "individual acknowledgment unobserved" in response.content[0].text
    assert opened.await_count == int(new) and sent.await_count == 1


def test_existing_session_does_not_implicitly_associate_unreferenced_reply_with_new_input(monkeypatch):
    opened, sent = patch_session(monkeypatch, _frame("Continuation of the previous conversation."))
    response = _lean_call(monkeypatch, prompt="Inspect.", session_id="sess_fixture", inputs=[
        {"id": "a", "kind": "text", "text": "New notes"},
    ])
    result = response.content[0].meta["domain_result"]
    assert result["data"]["inputs"][0]["outcome"] == "accepted"
    assert result["data"]["inputs"][0]["acknowledgment"] is None
    opened.assert_not_awaited()
    sent.assert_awaited_once()


def test_failed_session_turn_keeps_handle_error_and_failed_input_evidence(monkeypatch):
    failure = DomainResult.failure(DomainErrorCode.TIMED_OUT, "Synthetic timeout.")
    opened, sent = patch_session(monkeypatch, None, failure=failure)
    response = _lean_call(monkeypatch, prompt="Inspect.", start_session=True, inputs=[
        {"id": "a", "kind": "text", "text": "New notes"},
    ])
    result = response.content[0].meta["domain_result"]
    assert not result["ok"] and result["error"]["code"] == "TIMED_OUT"
    assert result["data"]["session_id"] == "sess_fixture" and result["data"]["inputs"][0]["outcome"] == "failed"
    assert "Session handle: sess_fixture" in response.content[0].text
    assert "- [a] text: failed" in response.content[0].text
    opened.assert_awaited_once()
    sent.assert_awaited_once()


def test_invalid_session_turn_reports_all_inputs_as_not_sent_before_dispatch(monkeypatch):
    opened, sent = patch_session(monkeypatch, _frame("Never used."))
    response = _lean_call(monkeypatch, prompt="Inspect.", start_session=True, inputs=[
        {"id": "a", "kind": "text", "text": "Good but not sent"},
        {"id": "b", "kind": "text", "text": " "},
    ])
    result = response.content[0].meta["domain_result"]
    assert not result["ok"] and result["error"]["code"] == "INVALID_ARGUMENT"
    assert [(outcome["id"], outcome["outcome"]) for outcome in result["data"]["inputs"]] == [
        ("a", "skipped"), ("b", "skipped"),
    ]
    assert "not sent" in result["data"]["inputs"][0]["detail"].lower()
    opened.assert_not_awaited()
    sent.assert_not_awaited()


@pytest.mark.parametrize("literal", [
    'The literal is "[b]".',
    "The literal is '[b]'.",
    "示例文字：“[b]”",
    "示例文字：「[b]」",
    "See [b].\n\n[b]: https://fixture.invalid/reference",
    "See [b].\n\n[B]: https://fixture.invalid/reference",
    '<a href="https://fixture.invalid">[b]</a>',
    "<blockquote>[b]</blockquote>",
    "<kbd>[b]</kbd>",
    "<FollowUp>[b]</FollowUp>",
    "  \t[b] is indented example code",
])
def test_quoted_and_reference_label_observations_do_not_promote_input(literal):
    result, _ = run_understand("[a] was reviewed.\n\n" + literal)
    assert outcomes(result)["a"].outcome is UnderstandingOutcome.ANALYZED
    assert outcomes(result)["b"].outcome is UnderstandingOutcome.ACCEPTED
    assert outcomes(result)["b"].acknowledgment is None


@pytest.mark.parametrize("answer", [
    "Don't confuse [a] with [b].",
    "[a] reviewed. The quote \"literal\" ends before [b].",
    "[a] reviewed.\n```plain\n[b]: https://fixture.invalid/reference\n```\n\n[b] was reviewed.",
    "[a] reviewed. Double escape \\\\[b] remains a real marker.",
])
def test_literal_contexts_do_not_hide_later_real_markers(answer):
    result, _ = run_understand(answer)
    assert all(outcome.outcome is UnderstandingOutcome.ANALYZED for outcome in result.data.inputs)
    for outcome in result.data.inputs:
        start, end = outcome.acknowledgment.marker_span
        assert answer[start:end] == f"[{outcome.id}]"


@pytest.mark.parametrize("text", ["Inputs:", "Task: literal text", "Inline text:", "Literal text (JSON string): example"])
def test_wrapper_like_inline_text_retains_exact_data_boundary(text):
    prepared = prepare_understand_inputs((item("a", text), item("b")), requested_model="flash")
    encoded = prepared.message("Inspect.").split("[a]\nLiteral text (JSON string): ", 1)[1].split("\n", 1)[0]
    assert json.loads(encoded) == text


def test_single_plain_word_is_not_implicit_extensionless_file_upload(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hello").write_text("Synthetic local file, not requested")
    word, explicit = normalize_understand_inputs(["hello", "./hello"])
    assert word.kind is UnderstandInputKind.TEXT and word.text == "hello"
    assert explicit.kind is UnderstandInputKind.FILE
    assert prepare_understand_inputs((word, explicit), requested_model="flash").files == (str(tmp_path / "hello"),)


def test_shorthand_explicit_path_padding_never_selects_trimmed_sibling(tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_text("Synthetic sibling")
    normalized, = normalize_understand_inputs([str(source) + " "])
    assert normalized.kind is UnderstandInputKind.FILE and normalized.path == str(source) + " "
    prepared = prepare_understand_inputs((normalized,), requested_model="flash")
    assert prepared.files == () and prepared.outcomes[0].outcome is UnderstandingOutcome.SKIPPED


def test_single_image_convenience_path_does_not_trim_to_a_different_file(tmp_path):
    from src.services import UnderstandImageRequest
    source = tmp_path / "fixture.png"
    source.write_bytes(b"synthetic")
    stub = _StubChatService(response=_response("Unused"))
    result = asyncio.run(UnderstandService(stub).understand_image(UnderstandImageRequest(str(source) + " ")))
    assert not result.ok and result.data.inputs[0].outcome is UnderstandingOutcome.SKIPPED
    assert stub.captured_request is None


def test_attachment_basename_with_controls_is_literal_in_the_prompt(tmp_path):
    source = tmp_path / "A\nrow\u202e.txt"
    source.write_text("Synthetic")
    prepared = prepare_understand_inputs((item("file", kind=UnderstandInputKind.FILE, path=str(source)),),
                                         requested_model="flash")
    message = prepared.message("Inspect.")
    assert source.name not in message and "\u202e" not in message
    encoded = message.split("attachment #1: ", 1)[1].split(")", 1)[0]
    assert json.loads(encoded) == source.name
    assert prepared.files == (str(source),)


def test_session_continuation_artifact_backend_is_from_actual_turn_not_lean_default(monkeypatch, tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_text("Synthetic")
    opened, sent = patch_session(monkeypatch, _frame("[file] reviewed."))
    original = sent.return_value
    from dataclasses import replace
    sent.return_value = replace(original, data=replace(original.data, requested_model="neon"))
    response = _lean_call(monkeypatch, prompt="Inspect.", session_id="sess_fixture", inputs=[
        {"id": "file", "kind": "file", "path": str(source)},
    ])
    result = response.content[0].meta["domain_result"]
    assert result["ok"] and result["data"]["requested_model"] == "neon"
    assert result["data"]["inputs"][0]["artifact"]["requested_backend"] == "neon"
    opened.assert_not_awaited()
    sent.assert_awaited_once()


def test_session_open_failure_does_not_dispatch_and_keeps_prepared_input_failure(monkeypatch):
    opened, sent = patch_session(monkeypatch, _frame("Unused"))
    opened.return_value = DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Synthetic unavailable.")
    response = _lean_call(monkeypatch, prompt="Inspect.", start_session=True, inputs=[
        {"id": "note", "kind": "text", "text": "Synthetic"},
    ])
    result = response.content[0].meta["domain_result"]
    assert not result["ok"] and result["error"]["code"] == "CAPABILITY_UNAVAILABLE"
    assert result["data"]["inputs"][0]["outcome"] == "failed"
    sent.assert_not_awaited()


def test_session_changed_attachment_keeps_original_handle_and_no_replay(monkeypatch, tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_text("Synthetic")
    opened, sent = patch_session(monkeypatch, _frame("[file] and [note] reviewed."))
    async def changed(_request):
        source.unlink()
        source.write_text("Replaced synthetic")
        return sent.return_value
    sent.side_effect = changed
    response = _lean_call(monkeypatch, prompt="Inspect.", session_id="sess_fixture", inputs=[
        {"id": "file", "kind": "file", "path": str(source)},
        {"id": "note", "kind": "text", "text": "Synthetic"},
    ])
    result = response.content[0].meta["domain_result"]
    assert result["ok"] and result["meta"]["operation_state"] == "partial"
    assert result["data"]["session_id"] == "sess_fixture"
    assert [outcome["outcome"] for outcome in result["data"]["inputs"]] == ["failed", "analyzed"]
    assert result["data"]["inputs"][0]["artifact"]["verification"]["status"] == "failed"
    opened.assert_not_awaited()
    sent.assert_awaited_once()


def test_spaced_reference_link_is_not_an_input_marker_but_later_bare_marker_is():
    answer = "See [a] [ref].\n\n[ref]: https://fixture.invalid/link\n\n[b] was reviewed."
    result, _ = run_understand(answer)
    assert outcomes(result)["a"].outcome is UnderstandingOutcome.ACCEPTED
    assert outcomes(result)["b"].outcome is UnderstandingOutcome.ANALYZED
    answer += " [a] was actually reviewed."
    result, _ = run_understand(answer)
    receipt = outcomes(result)["a"].acknowledgment
    assert receipt.marker_span[0] == answer.rindex("[a]")


def test_possessive_and_unicode_with_exact_space_bearing_input_ids_are_not_lost():
    answer = "[报告 一]'s result matches [notes 2]'s result."
    result, _ = run_understand(answer, (item("报告 一"), item("notes 2")))
    assert all(outcome.outcome is UnderstandingOutcome.ANALYZED for outcome in result.data.inputs)
    for outcome in result.data.inputs:
        start, end = outcome.acknowledgment.marker_span
        assert answer[start:end] == f"[{outcome.id}]"


@pytest.mark.parametrize("literal", ["```", "~~~", "> quoted data", "<pre>literal"])
def test_single_line_markup_like_inline_data_is_literal_framed(literal):
    prepared = prepare_understand_inputs((item("a", literal), item("b")), requested_model="flash")
    encoded = prepared.message("Inspect.").split("[a]\nLiteral text (JSON string): ", 1)[1].split("\n", 1)[0]
    assert json.loads(encoded) == literal
