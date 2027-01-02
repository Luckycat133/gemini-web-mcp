"""Synthetic legacy file/URL analysis evidence and display contracts.

Every upstream client, initialization, cleanup and reply is substituted. No
actual file upload, account access, URL fetch, or browser is performed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.constants import GEMINI_GENERIC_FAILURE_REPLY
from src.domain import CleanupObservation, CleanupState
from src.tools import file as file_tools
from tests.test_file_tools import _call_tool, _make_mcp, _patch_file_client_env

ROUTES = ("gemini_upload_file", "gemini_analyze_url")
URL = "https://fixture.invalid/document"
IMAGE = "https://fixture.invalid/chart.png"


@pytest.fixture(autouse=True)
def synthetic_owner(monkeypatch):
    monkeypatch.setattr(file_tools, "current_account_key", lambda: "synthetic-file-observation-r39")
    monkeypatch.setattr(file_tools, "schedule_remote_chat_cleanup", lambda cid, **kwargs: CleanupObservation(
        state=CleanupState.RETAINED if kwargs.get("retain_chat") else CleanupState.PENDING,
        upstream_chat_id=cid,
    ))


def reply(text="Observed answer.", **fields):
    return NS(**{"text": text, "images": [], "videos": [], "media": [],
                 "metadata": ["c_fixture", "r_fixture"], **fields})


def call_result(monkeypatch, tmp_path, route, response=None, *, error=None, path=None, url=URL, finalizer=None,
                **arguments):
    client = NS(generate_content=AsyncMock(return_value=response, side_effect=error))
    _patch_file_client_env(monkeypatch, client)
    finalizer = finalizer or AsyncMock(return_value=CleanupObservation(
        state=CleanupState.PENDING, upstream_chat_id="c_fixture"))
    monkeypatch.setattr(file_tools, "finalize_remote_chat_cleanup_from_response", finalizer)
    if route == "gemini_upload_file":
        if path is None:
            path = tmp_path / "fixture.txt"
            path.write_text("Synthetic local input")
        arguments["file_path"] = str(path)
    else:
        arguments["url"] = url
    content = asyncio.run(_call_tool(_make_mcp(), route, **arguments))
    block = content[0]
    return block.meta["domain_result"], block.text, client, finalizer


def observation(result):
    return result["meta"]["details"]["analysis_observation"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("status", [
    {"queued": True},
    {"status": "processing"},
    {"operation_state": "running"},
    {"state": "pending"},
])
def test_queued_reply_with_text_and_media_is_not_completed_or_finalized(monkeypatch, tmp_path, route, status):
    result, text, client, finalizer = call_result(monkeypatch, tmp_path, route, reply(
        "Partial upstream text, not a completed answer.",
        images=[NS(url=IMAGE, title="Observed preview")],
        citations=[{"url": URL, "title": "Observed retrieval"}], **status,
    ))
    assert result["ok"] and result["data"]["state"] == "queued"
    assert result["meta"]["operation_state"] == "queued"
    observed = observation(result)
    assert observed["state"] == "queued" and observed["reply_text_observed"] is True
    assert observed["answer_delivered"] is False and observed["answer_span"] is None
    assert observed["answer_sha256"] is None and observed["output_artifact_count"] == 1
    assert observed["content_access_verified"] is False and observed["source_role"] is None
    assert result["data"]["artifacts"][0]["uri"] == IMAGE
    assert all(source["role"] == "retrieved_only" for source in result["meta"]["details"]["sources"])
    assert result["meta"]["details"]["grounding_state"] == "unavailable"
    assert "queued" in text.lower() and "Successfully analyzed" not in text
    assert "Partial upstream text" not in text and "Sources:" not in text
    assert IMAGE in text and "Remote chat ID: c_fixture" in text
    finalizer.assert_not_awaited()
    client.generate_content.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
def test_conflicting_queued_flag_and_failure_notice_never_finalize_original_pending_chat(monkeypatch, tmp_path, route):
    result, text, client, finalizer = call_result(monkeypatch, tmp_path, route, reply(
        GEMINI_GENERIC_FAILURE_REPLY, queued=True, status="failed",
    ))
    assert result["ok"] and result["data"]["state"] == "queued"
    assert observation(result)["state"] == "queued"
    assert "analysis_status_conflicted" in {warning["code"] for warning in result["warnings"]}
    assert "conflict" in text.lower() and "Successfully analyzed" not in text
    finalizer.assert_not_awaited()
    client.generate_content.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("upstream", [
    GEMINI_GENERIC_FAILURE_REPLY,
    GEMINI_GENERIC_FAILURE_REPLY + '\n<FollowUp label="More" query="Try another explanation" />',
])
def test_exact_failure_notice_with_real_output_uri_does_not_become_success(monkeypatch, tmp_path, route, upstream):
    result, text, client, finalizer = call_result(monkeypatch, tmp_path, route, reply(
        upstream, images=[NS(url=IMAGE, title="Unverified observed output")],
        citations=[{"url": URL}],
    ))
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_REJECTED"
    assert result["data"]["state"] == "failed" and result["data"]["artifacts"][0]["uri"] == IMAGE
    observed = observation(result)
    assert observed["state"] == "upstream_rejected" and observed["answer_delivered"] is False
    assert observed["reply_text_observed"] is True and observed["answer_sha256"] is None
    assert "Successfully analyzed" not in text and IMAGE in text
    assert "completed analysis" in text.lower()
    assert all(source["role"] == "retrieved_only" for source in result["meta"]["details"]["sources"])
    client.generate_content.assert_awaited_once()
    finalizer.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("status,code,state", [
    ("failed", "UPSTREAM_REJECTED", "upstream_rejected"),
    ("rejected", "UPSTREAM_REJECTED", "upstream_rejected"),
    ("cancelled", "CANCELLED", "upstream_cancelled"),
    ("timed_out", "TIMED_OUT", "upstream_timed_out"),
])
def test_explicit_terminal_status_is_not_overridden_by_an_unverified_draft(monkeypatch, tmp_path, route, status, code, state):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply("Draft, not a verified analysis", status=status))
    assert not result["ok"] and result["error"]["code"] == code
    assert observation(result)["state"] == state and observation(result)["upstream_status"] == status
    assert code in text and result["error"]["message"] in text
    assert observation(result)["answer_delivered"] is False
    assert "Draft, not a verified analysis" not in text and "Successfully analyzed" not in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("text_value", ["", "  ", '<FollowUp label="More" query="Inspect" />'])
def test_media_only_output_is_retained_but_not_claimed_as_textual_analysis(monkeypatch, tmp_path, route, text_value):
    result, text, _, finalizer = call_result(monkeypatch, tmp_path, route, reply(
        text_value, images=[NS(url=IMAGE, title="Chart")], citations=[{"url": URL}],
    ))
    assert result["ok"] and result["data"]["state"] == "remote"
    assert result["meta"]["operation_state"] == "partial"
    assert result["meta"]["verification_status"] == "analysis_output_only"
    observed = observation(result)
    assert observed["state"] == "output_only" and observed["output_artifact_count"] == 1
    assert observed["answer_delivered"] is False and observed["answer_sha256"] is None
    assert observed["source_role"] is None and observed["content_access_verified"] is False
    assert "no textual analysis" in text.lower() and "Successfully analyzed" not in text
    assert IMAGE in text and "<FollowUp" not in text
    assert result["meta"]["details"]["grounding_state"] == "unavailable"
    finalizer.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("answer", ["", "   ", '<FollowUp label="More" query="Inspect" />'])
def test_no_substantive_answer_or_usable_output_cannot_become_success_from_input_locator(monkeypatch, tmp_path, route, answer):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(
        answer, images=[NS(url="blob:https://fixture.invalid/temporary", title="Metadata only")],
    ))
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_CHANGED"
    assert result["data"]["state"] == "empty" and result["data"]["artifacts"] == []
    assert observation(result)["state"] == "missing" and observation(result)["answer_delivered"] is False
    assert "Successfully analyzed" not in text and "blob:" not in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("matching_source", [False, True])
def test_visible_answer_receipt_binds_exact_utf8_span_and_separates_input_access(monkeypatch, tmp_path, route, matching_source):
    raw = "  α😀 selected answer\n第二行 [literal].  "
    visible = raw.strip()
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(
        raw, citations=[{"url": URL if matching_source else "https://fixture.invalid/other", "title": "Fixture"}],
    ))
    assert result["ok"]
    observed = observation(result)
    assert observed["state"] == "answer_observed" and observed["answer_delivered"] is True
    start, stop = observed["answer_span"]
    assert text[start:stop] == visible
    assert observed["answer_size_bytes"] == len(visible.encode("utf-8"))
    assert observed["answer_sha256"] == hashlib.sha256(visible.encode("utf-8")).hexdigest()
    assert observed["content_access_verified"] is False
    if route == "gemini_upload_file":
        assert observed["input_evidence"] == "local_location_verified"
        assert observed["source_role"] is None
        assert result["data"]["input_artifacts"][0]["verification"]["status"] == "verified"
        assert "content access not independently verified" in text.lower()
    elif matching_source:
        assert observed["input_evidence"] == "matching_reply_source_observed"
        assert observed["source_role"] == "citation"
        assert "matching structured source" in text.lower()
    else:
        assert observed["input_evidence"] == "remote_uri_provided"
        assert observed["source_role"] is None
        assert "remote source access unverified" in text.lower()
    assert "Sources:" in text


@pytest.mark.parametrize("route", ROUTES)
def test_selected_formatter_drift_cannot_publish_a_receipt_for_an_unrelated_answer(monkeypatch, tmp_path, route):
    monkeypatch.setattr(file_tools, "_response_result_text", lambda _response: "Different visible body")
    result, text, client, finalizer = call_result(monkeypatch, tmp_path, route, reply("Real selected body",
                                                                                      citations=[{"url": URL}]))
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_CHANGED"
    assert observation(result)["state"] == "unverified" and observation(result)["answer_delivered"] is False
    assert "Different visible body" not in text and "Real selected body" not in text
    finalizer.assert_not_awaited()
    client.generate_content.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
def test_malformed_utf8_selected_answer_is_unverified_without_output_or_cleanup_finalization(monkeypatch, tmp_path, route):
    result, text, _, finalizer = call_result(monkeypatch, tmp_path, route, reply(
        "malformed \ud800 reply", images=[NS(url=IMAGE)],
    ))
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_CHANGED"
    assert observation(result)["state"] == "unverified" and not observation(result)["answer_delivered"]
    assert result["data"]["artifacts"] == [] and IMAGE not in text
    json.dumps(result, ensure_ascii=False).encode("utf-8")
    finalizer.assert_not_awaited()


@pytest.mark.parametrize("route", ROUTES)
def test_loss_of_cleanup_confirmation_does_not_hide_verified_answer_or_warn_only_in_metadata(monkeypatch, tmp_path, route):
    finalizer = AsyncMock(return_value=CleanupObservation(
        state=CleanupState.COMPLETED, upstream_chat_id="c_unrelated"))
    result, text, client, _ = call_result(monkeypatch, tmp_path, route, reply("Observed exact answer."),
                                           finalizer=finalizer)
    assert result["ok"] and observation(result)["answer_delivered"] is True
    assert "Observed exact answer." in text and "Cleanup finalization was not verified." in text
    assert "c_unrelated" not in text and "c_unrelated" not in str(result)
    assert result["meta"]["details"]["cleanup"]["state"] == "failed"
    start, stop = observation(result)["answer_span"]
    assert text[start:stop] == "Observed exact answer."
    client.generate_content.assert_awaited_once()
    finalizer.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("error", [OSError("synthetic cleanup storage failure"), RuntimeError("synthetic cleanup fault")])
def test_non_auth_cleanup_exception_preserves_observed_reply_and_interrupted_policy(monkeypatch, tmp_path, route, error):
    calls = []
    def schedule(cid, **kwargs):
        calls.append((cid, kwargs))
        return CleanupObservation(state=CleanupState.RETAINED if kwargs.get("retain_chat") else CleanupState.PENDING,
                                  upstream_chat_id=cid)
    monkeypatch.setattr(file_tools, "schedule_remote_chat_cleanup", schedule)
    finalizer = AsyncMock(side_effect=error)
    result, text, client, _ = call_result(monkeypatch, tmp_path, route, reply("Answer already observed."),
                                           finalizer=finalizer)
    assert result["ok"] and observation(result)["answer_delivered"] is True
    assert result["meta"]["details"]["cleanup"]["state"] == "failed"
    assert any(w["code"] == "cleanup_finalization_unverified" for w in result["warnings"])
    assert "Answer already observed." in text and "Cleanup finalization was not verified." in text
    assert str(error) not in text and str(error) not in str(result)
    assert [record[1]["source"] for record in calls] == [f"{route}:in_progress", f"{route}:interrupted"]
    client.generate_content.assert_awaited_once()
    finalizer.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
def test_auth_cleanup_failure_still_uses_existing_failed_account_boundary(monkeypatch, tmp_path, route):
    finalizer = AsyncMock(side_effect=PermissionError("synthetic private account marker"))
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply("Must not publish this answer."),
                                      finalizer=finalizer)
    assert not result["ok"] and result["error"]["code"] == "AUTH_REQUIRED"
    assert "Must not publish this answer." not in text and "synthetic private account marker" not in text


@pytest.mark.parametrize("route", ROUTES)
def test_valid_pending_cleanup_is_described_as_scheduled_not_verified_deletion(monkeypatch, tmp_path, route):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply("Observed answer."))
    assert result["ok"] and result["meta"]["details"]["cleanup"]["state"] == "pending"
    assert "cleanup scheduled" in text.lower() and "deletion not yet verified" in text.lower()


@pytest.mark.parametrize("route", ROUTES)
def test_transport_failure_exposes_input_observation_and_literal_visible_warning(monkeypatch, tmp_path, route):
    result, text, _, finalizer = call_result(monkeypatch, tmp_path, route, error=RuntimeError("synthetic transport marker"))
    assert not result["ok"] and observation(result)["state"] == "request_failed"
    assert observation(result)["answer_delivered"] is False and observation(result)["content_access_verified"] is False
    assert "Input artifacts:" in text and "synthetic transport marker" not in text
    assert result["error"]["code"] in text and result["error"]["message"] in text
    finalizer.assert_not_awaited()


def test_legacy_file_path_is_exact_and_never_selects_trimmed_sibling(monkeypatch, tmp_path):
    sibling = tmp_path / "fixture.txt"
    exact = tmp_path / "fixture.txt "
    sibling.write_text("Different synthetic sibling")
    exact.write_text("Exact requested synthetic file")
    result, _, client, _ = call_result(monkeypatch, tmp_path, "gemini_upload_file", reply(), path=exact)
    assert result["ok"] and client.generate_content.await_args.kwargs["files"] == [str(exact)]
    assert result["data"]["input_artifacts"][0]["local_path"] == str(exact)
    exact.unlink()
    result, _, client, _ = call_result(monkeypatch, tmp_path, "gemini_upload_file", reply(), path=exact)
    assert not result["ok"] and result["error"]["code"] == "INVALID_ARGUMENT"
    assert observation(result)["state"] == "input_rejected"
    client.generate_content.assert_not_awaited()


@pytest.mark.parametrize("route", ROUTES)
def test_whitespace_only_custom_prompt_uses_legacy_default_not_a_blank_request(monkeypatch, tmp_path, route):
    result, _, client, _ = call_result(monkeypatch, tmp_path, route, reply(), analysis_prompt=" \t\n ")
    assert result["ok"]
    expected = ("Please analyze this file and tell me what you see." if route == "gemini_upload_file"
                else f"Please analyze the content at this URL: {URL}")
    assert client.generate_content.await_args.args == (expected,)


@pytest.mark.parametrize("route", ROUTES)
def test_meaningful_custom_prompt_whitespace_is_preserved_exactly(monkeypatch, tmp_path, route):
    prompt = "  Analyze this.\nExact user formatting.  "
    result, _, client, _ = call_result(monkeypatch, tmp_path, route, reply(), analysis_prompt=prompt)
    assert result["ok"]
    actual = client.generate_content.await_args.args[0]
    assert actual == (prompt if route == "gemini_upload_file" else prompt + f"\n\nURL: {URL}\nUse the URL above as the content source for your answer.")


def test_file_metadata_filename_and_artifact_title_are_literal_bounded_rows(monkeypatch, tmp_path):
    source = tmp_path / "A\n2. Pretend artifact\u202e | [label] <tag>.txt"
    source.write_text("Synthetic")
    result, text, _, _ = call_result(monkeypatch, tmp_path, "gemini_upload_file", reply(), path=source)
    assert result["ok"]
    assert result["data"]["input_artifacts"][0]["title"] == source.name
    assert "\n2. Pretend artifact" not in text and "\u202e" not in text and "<tag>" not in text
    assert r"\|" in text


def test_remote_input_locator_observation_is_retained_but_invalid_display_link_is_not_offered(monkeypatch, tmp_path):
    malformed = "https://fixture.invalid/<raw>"
    result, text, _, _ = call_result(monkeypatch, tmp_path, "gemini_analyze_url", reply(), url=malformed)
    assert result["ok"] and result["data"]["input_artifacts"][0]["uri"] == malformed
    assert malformed not in text and "URI unavailable" in text
    assert observation(result)["input_evidence"] == "remote_uri_provided"


def test_invalid_utf8_url_is_rejected_by_local_validator_without_echoing_raw_value():
    ok, message = file_tools._validate_url("https://fixture.invalid/\ud800")
    assert not ok and "\ud800" not in message
    message.encode("utf-8")


@pytest.mark.parametrize("route", ROUTES)
def test_invalid_analysis_prompt_is_typed_rejection_before_dispatch(monkeypatch, tmp_path, route):
    result, text, client, finalizer = call_result(monkeypatch, tmp_path, route, reply(), analysis_prompt="bad\ud800prompt")
    assert not result["ok"] and result["error"]["code"] == "INVALID_ARGUMENT"
    assert observation(result)["state"] == "input_rejected"
    assert "\ud800" not in text
    client.generate_content.assert_not_awaited()
    finalizer.assert_not_awaited()


def test_local_attachment_changed_during_finalize_never_keeps_positive_answer_receipt(monkeypatch, tmp_path):
    path = tmp_path / "fixture.txt"
    path.write_text("Original synthetic")
    async def changed(*_args, **_kwargs):
        path.unlink()
        path.write_text("Replacement synthetic")
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_fixture")
    result, text, _, _ = call_result(monkeypatch, tmp_path, "gemini_upload_file", reply("Observed earlier answer."),
                                      path=path, finalizer=AsyncMock(side_effect=changed))
    assert not result["ok"] and result["error"]["code"] == "VERIFICATION_FAILED"
    assert observation(result)["input_evidence"] == "input_identity_changed"
    assert observation(result)["answer_delivered"] is False and observation(result)["answer_sha256"] is None
    assert "Observed earlier answer." not in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("scope", ["answer", "suggestion"])
def test_exact_source_span_support_must_survive_in_substantive_analysis(monkeypatch, tmp_path, route, scope):
    from tests.test_source_projection import attribution, frame
    answer = "Synthetic analyzed fact."
    suggestion = '<FollowUp label="More" query="Inspect" />'
    raw = answer + "\n\n" + suggestion
    upstream = frame(raw, evidence=(attribution(raw, answer if scope == "answer" else suggestion, url=URL),))
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, upstream)
    observed = observation(result)
    start, stop = observed["answer_span"]
    assert text[start:stop] == raw  # legacy display keeps its interactive tail
    role = "source_attribution" if scope == "answer" else "retrieved_only"
    assert result["meta"]["details"]["sources"][0]["role"] == role
    assert result["meta"]["details"]["grounding_state"] == ("grounded" if scope == "answer" else "answer_only")
    if route == "gemini_analyze_url":
        assert observed["source_role"] == ("source_attribution" if scope == "answer" else None)
        assert observed["input_evidence"] == ("matching_reply_source_observed" if scope == "answer" else "remote_uri_provided")


@pytest.mark.parametrize("route", ROUTES)
def test_literal_followup_example_inside_code_is_real_selected_answer(monkeypatch, tmp_path, route):
    raw = 'Example:\n```text\n<FollowUp label="More" query="Inspect" />\n```'
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(raw))
    observed = observation(result)
    assert result["ok"] and observed["state"] == "answer_observed"
    start, stop = observed["answer_span"]
    assert text[start:stop] == raw


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("statuses", [
    {"operation_state": "cancelled", "status": "failed"},
    {"operation_state": "timed_out", "state": "rejected"},
])
def test_conflicting_terminal_states_are_unverified_not_arbitrarily_chosen(monkeypatch, tmp_path, route, statuses):
    result, text, _, finalizer = call_result(monkeypatch, tmp_path, route, reply("Unverified draft.", **statuses))
    observed = observation(result)
    assert not result["ok"] and result["error"]["code"] == "UPSTREAM_CHANGED"
    assert observed["state"] == "unverified" and observed["upstream_status"] is None
    assert not observed["answer_delivered"] and "Unverified draft." not in text
    assert any(w["code"] == "analysis_status_conflicted" for w in result["warnings"])
    assert "conflict" in text.lower()
    finalizer.assert_awaited_once()


@pytest.mark.parametrize("route", ROUTES)
def test_terminal_aliases_agree_without_conflict(monkeypatch, tmp_path, route):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(
        "Unverified draft.", operation_state="cancelled", state="canceled"))
    observed = observation(result)
    assert result["error"]["code"] == "CANCELLED"
    assert observed["state"] == "upstream_cancelled" and observed["upstream_status"] == "cancelled"
    assert "Unverified draft." not in text and not any(w["code"] == "analysis_status_conflicted" for w in result["warnings"])


@pytest.mark.parametrize("route", ROUTES)
def test_unrecognized_status_is_not_republished_or_promoted_to_evidence(monkeypatch, tmp_path, route):
    marker = "synthetic arbitrary status"
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(status=marker))
    observed = observation(result)
    assert result["ok"] and observed["state"] == "answer_observed"
    assert observed["upstream_status"] is None
    assert marker not in str(result) and marker not in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("answer", ["\u200b", "\x00\u202e"])
def test_control_only_reply_is_not_a_substantive_analysis(monkeypatch, tmp_path, route, answer):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(answer))
    assert not result["ok"] and observation(result)["state"] == "missing"
    assert "Successfully analyzed" not in text and answer not in text


@pytest.mark.parametrize("route", ROUTES)
def test_cleanup_warning_has_independent_visible_row_even_if_answer_contains_same_sentence(monkeypatch, tmp_path, route):
    sentence = "Cleanup finalization was not verified."
    raw = "The document contains this literal sentence:\n" + sentence
    finalizer = AsyncMock(return_value=CleanupObservation(state=CleanupState.FAILED, upstream_chat_id="c_fixture"))
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(raw), finalizer=finalizer)
    observed = observation(result)
    start, stop = observed["answer_span"]
    assert text[start:stop] == raw
    assert text.count(sentence) == 2 and "Analysis notes:" in text[stop:]


@pytest.mark.parametrize("route", ROUTES)
def test_cleanup_registration_failure_visible_when_finalization_is_also_unconfirmed(monkeypatch, tmp_path, route):
    monkeypatch.setattr(file_tools, "schedule_remote_chat_cleanup", lambda cid, **_kwargs:
                        CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid))
    finalizer = AsyncMock(return_value=CleanupObservation(state=CleanupState.FAILED, upstream_chat_id="c_fixture"))
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(), finalizer=finalizer)
    assert result["ok"] and observation(result)["answer_delivered"]
    assert "A request-owned chat could not be registered for cleanup." in text
    assert "Cleanup finalization was not verified." in text
    assert {"cleanup_registration_unverified", "cleanup_finalization_unverified"} <= {w["code"] for w in result["warnings"]}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("with_media", [False, True])
def test_completed_upstream_status_is_observation_not_proof_of_textual_analysis(monkeypatch, tmp_path, route, with_media):
    result, text, _, _ = call_result(monkeypatch, tmp_path, route, reply(
        "", status="completed", images=[NS(url=IMAGE)] if with_media else [],
    ))
    observed = observation(result)
    assert result["ok"] is with_media
    assert observed["state"] == ("output_only" if with_media else "missing")
    assert observed["upstream_status"] == "completed" and not observed["answer_delivered"]
    assert "Successfully analyzed" not in text


@pytest.mark.parametrize("route", ROUTES)
def test_explicit_pending_and_completed_observations_never_finalize_as_complete(monkeypatch, tmp_path, route):
    result, text, _, finalizer = call_result(monkeypatch, tmp_path, route,
        reply("Draft.", queued=True, status="completed", images=[NS(url=IMAGE)]))
    observed = observation(result)
    assert result["ok"] and observed["state"] == "queued" and not observed["answer_delivered"]
    assert "conflict" in text.lower() and "Draft." not in text
    finalizer.assert_not_awaited()
