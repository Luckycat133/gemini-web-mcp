"""Ordinary operation output must retain the exact observed text and its file evidence.

All files, turns, handles, and SDK observations are local synthetic fixtures.
The service's existing storage readback is used; no remote client is available.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.domain.artifacts import (
    Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus,
)
from gemini_web_core.domain.operations import OperationReadData
from gemini_web_core.infrastructure.operation_store import OperationStore
from src.adapters.artifacts import append_artifact_block, format_artifact_block, omit_saved_preview
from src.adapters.mcp_sdk import MCPServer, TextContent
from src.domain import CleanupState, DomainErrorCode, DomainResult, DomainWarning, OperationState
from src.services.operations import OperationService
from src.services.research_result_storage import save_research_result
from src.services.task_result_storage import save_task_result
from src.tools import operations


_FIELDS = {
    "gemini_research": "report", "gemini_deep_research": "report",
    "gemini_run_task": "task_response", "gemini_notebook_chat": "answer",
}
_BODY = "Synthetic verified section 🌧.\r\n"
_NOTICE = DomainWarning("independent_warning", "An independent observation remains uncertain.")


def _no_client():
    raise AssertionError("cached projection must not request a client")


def _cached(tmp_path, monkeypatch, operation="gemini_research", *, long=True, partial=False, failed=False,
            original=None, with_file=False):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-r33-result-owner")
    store = OperationStore(tmp_path / "ops.sqlite3")
    handle = "op_" + "q" * 32
    text = original if original is not None else _BODY * (400 if long else 1)
    store.create(handle, operation, retain_chat=False)
    if operation in {"gemini_research", "gemini_deep_research"}:
        store.update(handle, state="running", phase="plan_created", upstream_chat_id="c_fixture")
        record = store.get(handle)
        assert store.bind_research_turn(handle, account_key=record.account_key, chat_id="c_fixture",
                                        response_id="r_fixture", candidate_id="rc_fixture")
        store.update(handle, state="running", phase="start_returned")
        save_research_result(store, store.get(handle), SimpleNamespace(ready=True, content=text, markdown=text))
        store.release_cleanup(handle)
    else:
        assert store.claim_worker(handle, "synthetic-worker")
        assert store.checkpoint_media(handle, worker_token="synthetic-worker",
                                      chat_id="c_fixture", response_id="r_fixture", candidate_id="rc_fixture")
        record = store.get(handle)
        save_task_result(store, record, text)
        if operation == "gemini_run_task" and not partial:
            files = ()
            if with_file:
                path = store.path.parent / "artifacts" / handle / "task-file-synthetic.txt"
                path.write_bytes(b"Local synthetic attachment.")
                files = (Artifact("fixture-file", ArtifactKind.FILE, ArtifactState.LOCAL,
                                  local_path=str(path), mime_type="text/plain", size_bytes=path.stat().st_size,
                                  source_chat_id="c_fixture", verification=ArtifactVerification(
                                      ArtifactVerificationStatus.VERIFIED,
                                      methods=("exact_candidate_file_card", "sha256_checked"),
                                      details={"sha256": hashlib.sha256(path.read_bytes()).hexdigest()})),)
            store.commit_task_files(handle, response_id="r_fixture", candidate_id="rc_fixture", artifacts=files)
        if partial:
            store.release_cleanup(handle)
        else:
            terminal = "failed" if failed else "completed"
            assert store.checkpoint_task_result_state(handle, terminal_state=terminal)
            assert store.release_task_result_cleanup(handle, terminal_state=terminal)
    store.update_cleanup(handle, CleanupState.COMPLETED.value)
    initialize = AsyncMock(side_effect=AssertionError("cached result must stay local"))
    finalize = AsyncMock(side_effect=AssertionError("cached result must not repeat cleanup"))
    service = OperationService(OperationStore(store.path), _no_client, initialize, finalize)
    result = asyncio.run(service.get_result(handle))
    initialize.assert_not_awaited()
    finalize.assert_not_awaited()
    assert result.data is not None
    assert Path(result.data.artifacts[0].local_path).read_bytes() == text.encode()
    assert result.data.artifacts[0].verification.details["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    return result, service, text


def _payload(block):
    return block.meta["domain_result"]


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    return _cached(tmp_path, monkeypatch)[0]


@pytest.mark.parametrize("operation", list(_FIELDS))
@pytest.mark.parametrize("long", [False, True])
def test_saved_result_receipt_covers_exact_preview_and_original_file(tmp_path, monkeypatch, operation, long):
    result, service, original = _cached(tmp_path, monkeypatch, operation, long=long)
    field = _FIELDS[operation]
    preview = getattr(result.data, field)
    expected = original if field == "report" else original.replace("\r\n", "\n").replace("\r", "\n")
    assert preview == expected[:4000]
    result = replace(result, warnings=(*result.warnings, _NOTICE))
    receipt = result.to_dict()["meta"]["details"].get("saved_text_preview")
    assert receipt is not None
    assert receipt["field"] == field and receipt["operation_id"] == result.data.operation_id
    assert receipt["artifact_id"] == result.data.artifacts[0].id
    assert receipt["artifact_sha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert receipt["preview_sha256"] == hashlib.sha256(preview.encode()).hexdigest()
    assert receipt["preview_size_bytes"] == len(preview.encode())
    assert receipt["truncated"] is long and receipt["delivery"] == "inline"
    for compact in (False, True):
        shown = operations._present(result, compact=compact)[0]
        assert preview in shown.text
        assert ("preview is limited" in shown.text) is long
        assert _NOTICE.message in shown.text
        payload = _payload(shown)
        if compact:
            assert field not in payload["data"]
            assert payload["meta"]["details"]["saved_text_preview"]["delivery"] == "text_content"
        else:
            assert payload["data"][field] == preview
        omitted = operations._present(result, include_text=False, compact=compact)[0]
        payload = _payload(omitted)
        assert preview not in omitted.text
        assert payload["data"].get(field) is None
        assert payload["data"]["artifacts"][0]["id"] == receipt["artifact_id"]
        assert payload["meta"]["details"]["saved_text_preview"]["delivery"] == "local_artifact"
        assert payload["data"]["artifact"] is None
        assert [w["code"] for w in payload["warnings"]] == [_NOTICE.code]
        assert _NOTICE.message in omitted.text and "verified local artifact" in omitted.text
    # Status is an independent observation and cannot claim an inline text receipt.
    status = asyncio.run(service.get_status(result.data.operation_id))
    assert status.ok and getattr(status.data, field) is None
    assert "saved_text_preview" not in status.to_dict()["meta"]["details"]


def _bad_snapshot(result, mode):
    data = result.data
    artifact = data.artifacts[0]
    if mode == "wrong_operation":
        return replace(result, data=replace(data, operation="gemini_deep_research" if data.operation == "gemini_research" else "gemini_research"))
    if mode == "other_handle":
        return replace(result, data=replace(data, operation_id="op_foreign"))
    if mode == "different_read":
        return replace(result, meta=replace(result.meta, request_id="req_other_read"))
    if mode == "different_observation_time":
        return replace(result, meta=replace(result.meta, observed_at="2000-01-01T00:00:00Z"))
    if mode == "other_chat":
        return replace(result, data=replace(data, upstream_chat_id="c_foreign"))
    if mode == "another_field":
        return replace(result, data=replace(data, answer="An unrelated observation."))
    if mode == "duplicate_alias":
        return replace(result, data=replace(data, answer=data.report))
    if mode == "different_text":
        return replace(result, data=replace(data, report="!" + data.report[1:]))
    if mode == "missing_receipt":
        return replace(result, meta=replace(result.meta, details={}))
    if mode == "serialized_receipt":
        return replace(result, meta=replace(result.meta, details=result.to_dict()["meta"]["details"]))
    if mode == "unrelated_inline_receipt":
        return replace(result, data=replace(data, artifact=replace(data.artifact, sha256="0" * 64)))
    if mode == "extra_report":
        return replace(result, data=replace(data, artifacts=(artifact, replace(artifact, id="other"))))
    if mode == "duplicate_report":
        return replace(result, data=replace(data, artifacts=(artifact, artifact)))
    if mode == "state_mismatch":
        return replace(result, data=replace(data, artifact_state=ArtifactState.FAILED))
    if mode == "no_report_available":
        return replace(result, data=replace(data, report_available=False))
    if mode == "lost_truncation":
        return replace(result, warnings=(_NOTICE,))
    if mode == "wrong_warning":
        return replace(result, warnings=(*result.warnings, DomainWarning("task_answer_truncated", "unrelated")))
    if mode == "detached_aggregate_state":
        return replace(result, data=replace(data, state=OperationState.RUNNING))
    if mode == "missing_sha":
        replacement = replace(artifact, verification=replace(artifact.verification, details={}))
    elif mode == "wrong_sha":
        replacement = replace(artifact, verification=replace(artifact.verification, details={"sha256": "a" * 64}))
    elif mode == "no_digest_method":
        replacement = replace(artifact, verification=replace(artifact.verification, methods=()))
    elif mode == "wrong_id":
        replacement = replace(artifact, id="other")
    elif mode == "mismatched_size":
        replacement = replace(artifact, size_bytes=artifact.size_bytes + 1)
    elif mode == "wrong_type":
        replacement = replace(artifact, mime_type="application/pdf")
    elif mode == "wrong_chat_on_artifact":
        replacement = replace(artifact, source_chat_id="c_foreign")
    elif mode == "other_path":
        replacement = replace(artifact, local_path=str(Path(artifact.local_path).parent.parent / "op_other" / "research-report.md"))
    elif mode == "alias_path":
        replacement = replace(artifact, local_path=str(Path(artifact.local_path).parent / ".." / data.operation_id / "research-report.md"))
    elif mode == "wrong_state":
        replacement = replace(artifact, state=ArtifactState.FAILED)
    elif mode in {"duplicate_file_id", "duplicate_file_path"}:
        other = replace(artifact, kind=ArtifactKind.FILE,
                        id=artifact.id if mode == "duplicate_file_id" else "other",
                        local_path=artifact.local_path if mode == "duplicate_file_path" else "/synthetic/other")
        return replace(result, data=replace(data, artifacts=(artifact, other)))
    else:
        raise AssertionError(mode)
    return replace(result, data=replace(data, artifacts=(replacement,)))


@pytest.mark.parametrize("mode", [
    "wrong_operation", "other_handle", "different_read", "different_observation_time",
    "other_chat", "another_field", "duplicate_alias", "different_text",
    "missing_receipt", "serialized_receipt", "unrelated_inline_receipt", "extra_report", "duplicate_report",
    "state_mismatch", "no_report_available", "lost_truncation", "wrong_warning", "detached_aggregate_state",
    "missing_sha", "wrong_sha", "no_digest_method", "wrong_id", "mismatched_size", "wrong_type",
    "wrong_chat_on_artifact", "other_path", "alias_path", "wrong_state", "duplicate_file_id", "duplicate_file_path",
])
def test_file_only_never_erases_text_when_receipt_and_read_disagree(snapshot, mode):
    invalid = _bad_snapshot(snapshot, mode)
    shown, omitted = omit_saved_preview(invalid)
    assert not omitted and shown is invalid


@pytest.mark.parametrize("surface", ["function", "unified", "assist", "session"])
@pytest.mark.parametrize("include_text", [True, False])
def test_notebook_answer_is_visible_on_every_recovery_surface(tmp_path, monkeypatch, surface, include_text):
    result, _, _ = _cached(tmp_path, monkeypatch, "gemini_notebook_chat")
    preview = result.data.answer
    from src.services import operations as service_module

    class Service:
        async def get_result(self, operation_id):
            assert operation_id == result.data.operation_id
            return result

    monkeypatch.setattr(operations, "_service", Service)
    monkeypatch.setattr(service_module, "OperationService", lambda *args: Service())
    if surface in {"function", "unified"}:
        mcp = MCPServer("synthetic-presentation")
        if surface == "function":
            operations.register_operation_tools(mcp)
            name = "gemini_get_operation_result"
        else:
            operations.register_lean_operation_tool(mcp)
            name = "get-operation"
        content = asyncio.run(mcp.call_tool(name, {"operation_id": result.data.operation_id, "include_text": include_text})).content[0]
    elif surface == "assist":
        from src.surfaces.assist import gemini_research
        content = asyncio.run(gemini_research(action="result", operation_id=result.data.operation_id, include_text=include_text))[0]
    else:
        from src.skill_server import session
        content = asyncio.run(session(action="operation_result", session_id=result.data.operation_id, include_text=include_text))[0]
    assert (preview in content.text) is include_text
    assert ("preview is limited" in content.text) is include_text
    if not include_text:
        assert "verified local artifact" in content.text
    data = _payload(content)["data"]
    assert data["artifacts"][0]["id"] == result.data.artifacts[0].id
    assert _payload(content)["meta"]["details"]["saved_text_preview"]["field"] == "answer"


@pytest.mark.parametrize("operation,field", [("gemini_run_task", "task_response"), ("gemini_notebook_chat", "answer"),
                                             ("gemini_research", "report")])
def test_compact_uses_operation_field_and_drops_only_what_it_actually_rendered(operation, field):
    bodies = {"task_response": "Task answer.", "answer": "Notebook answer.", "report": "Research report."}
    data = OperationReadData("op_fixture", operation, OperationState.COMPLETED, False, operation == "gemini_research",
                             "observed", **bodies)
    content = operations._present(DomainResult.success(data), compact=True)[0]
    assert bodies[field] in content.text
    payload = _payload(content)["data"]
    assert field not in payload
    assert _payload(content)["meta"]["details"]["text_content_field"] == field
    for key, value in bodies.items():
        if key != field:
            assert payload[key] == value and value not in content.text


def test_compact_keeps_other_semantic_field_even_if_text_matches():
    data = OperationReadData("op_fixture", "gemini_run_task", OperationState.COMPLETED, False, False, "observed",
                             task_response="same", answer="same")
    payload = _payload(operations._present(DomainResult.success(data), compact=True)[0])["data"]
    assert "task_response" not in payload and payload["answer"] == "same"
    assert payload["report"] is None


def test_partial_task_keeps_its_report_and_unrelated_warning(tmp_path, monkeypatch):
    result, _, _ = _cached(tmp_path, monkeypatch, "gemini_run_task", partial=True)
    assert result.ok and result.data.state is OperationState.PARTIAL
    content = operations._present(result, include_text=False)[0]
    assert "Task file evidence is incomplete" in content.text
    assert "Full answer in verified local artifact." in content.text
    assert _payload(content)["data"]["state"] == "partial"
    assert _payload(content)["meta"]["details"]["saved_text_preview"]["delivery"] == "local_artifact"


def test_failed_result_never_omits_explanatory_text(tmp_path, monkeypatch):
    result, _, _ = _cached(tmp_path, monkeypatch, "gemini_run_task", failed=True)
    assert not result.ok
    content = operations._present(result, include_text=False, compact=True)[0]
    assert result.data.task_response in content.text and "UPSTREAM_REJECTED" in content.text
    assert not _payload(content)["ok"]
    assert "saved_text_preview" not in _payload(content)["meta"]["details"]


@pytest.mark.parametrize("state,status,path,uri", [
    (ArtifactState.REMOTE, ArtifactVerificationStatus.VERIFIED, None, "https://example.invalid/report"),
    (ArtifactState.FAILED, ArtifactVerificationStatus.VERIFIED, "/synthetic/missing", None),
    (ArtifactState.QUEUED, ArtifactVerificationStatus.VERIFIED, "/synthetic/not-ready", None),
    (ArtifactState.LOCAL, ArtifactVerificationStatus.VERIFIED, None, "https://example.invalid/remote-only"),
    (ArtifactState.LOCAL, ArtifactVerificationStatus.UNVERIFIED, "/synthetic/unverified", None),
])
def test_compact_artifact_state_is_explicit_when_locator_is_not_verified_local(state, status, path, uri):
    artifact = Artifact("art_test", ArtifactKind.REPORT, state, local_path=path, uri=uri,
                        verification=ArtifactVerification(status))
    block = format_artifact_block((artifact,), compact=True)
    assert f"({state.value}, {status.value})" in block


def test_append_artifact_blocks_copy_first_text_and_handle_empty_content():
    original = TextContent(type="text", text="Observed", _meta={"marker": "unchanged"})
    artifact = Artifact("art_test", ArtifactKind.FILE, ArtifactState.LOCAL, local_path="/synthetic/file")
    content = [original, TextContent(type="text", text="second")]
    first = append_artifact_block(content, (artifact,), compact=True)
    second = append_artifact_block(content, (artifact,), compact=True)
    assert original.text == "Observed" and first[0] is not original
    assert first[0].text == second[0].text and first[0].text.count("Artifacts:") == 1
    assert first[0].meta == original.meta and first[1] is content[1]
    blank = append_artifact_block([], (artifact,), compact=True)
    assert "[file]" in blank[0].text


def test_failure_with_observed_artifacts_does_not_hide_locator():
    artifact = Artifact("art_test", ArtifactKind.FILE, ArtifactState.LOCAL, local_path="/synthetic/partial-file",
                        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED))
    data = OperationReadData("op_fixture", "gemini_generate_media", OperationState.FAILED, False, False,
                             "partial_output", artifacts=(artifact,))
    result = DomainResult.failure(DomainErrorCode.ARTIFACT_SAVE_FAILED, "A separate artifact failed.", data=data)
    content = operations._present(result)[0]
    assert "ARTIFACT_SAVE_FAILED" in content.text and artifact.local_path in content.text
    assert not _payload(content)["ok"]


@pytest.mark.parametrize("compact", [False, True])
def test_stale_receipt_does_not_leave_an_unsubstantiated_delivery_claim(snapshot, compact):
    changed = _bad_snapshot(snapshot, "different_text")
    preview = changed.data.report
    content = operations._present(changed, include_text=False, compact=compact)[0]
    assert preview in content.text and "Preview kept because no matching" in content.text
    payload = _payload(content)
    assert "saved_text_preview" not in payload["meta"]["details"]
    assert any(row["code"] == "saved_preview_not_omitted" for row in payload["warnings"])
    if compact:
        assert payload["meta"]["details"]["text_content_field"] == "report"
    else:
        assert payload["data"]["report"] == preview


def test_exact_task_answer_elision_keeps_separate_file_attachments(tmp_path, monkeypatch):
    result, _, _ = _cached(tmp_path, monkeypatch, "gemini_run_task", with_file=True)
    content = operations._present(result, include_text=False, compact=True)[0]
    payload = _payload(content)
    assert result.data.task_response not in content.text
    assert payload["meta"]["details"]["saved_text_preview"]["delivery"] == "local_artifact"
    assert len(payload["data"]["artifacts"]) == 2
    assert all(artifact.local_path in content.text for artifact in result.data.artifacts)
    assert Path(result.data.artifacts[1].local_path).read_bytes() == b"Local synthetic attachment."


@pytest.mark.parametrize("operation", ["gemini_run_task", "gemini_notebook_chat"])
@pytest.mark.parametrize("original", ["short text\rwith CR\n", "正文🌧\r\n" * 1600])
def test_fresh_and_cached_task_text_receipts_describe_identical_bytes(tmp_path, monkeypatch, operation, original):
    from src.services import task_jobs
    from tests.test_task_jobs import TaskClient, _history, _metadata, _model_turn, _notebook_record, _read_record

    monkeypatch.setenv("GEMINI_PSID", "synthetic-r33-fresh-owner")
    store = OperationStore(tmp_path / "ops.sqlite3")
    notebook = operation == "gemini_notebook_chat"
    record = _notebook_record(store, state="completed") if notebook else _read_record(store)
    client = TaskClient(history=_history(_model_turn(
        record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id, original)),
        raise_on_generate=True)
    monkeypatch.setattr(task_jobs, "fetch_task_metadata", AsyncMock(return_value=_metadata(3)))
    monkeypatch.setattr(task_jobs, "fetch_task_file_cards", AsyncMock(return_value=()))
    monkeypatch.setattr(task_jobs, "refresh_task_schedule_guard", AsyncMock(return_value=[]))
    from src.domain import CleanupObservation
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED,
                                                         upstream_chat_id=record.upstream_chat_id))
    first = asyncio.run(task_jobs.read_task_operation(record, store=store, client_provider=lambda: client,
        client_initializer=AsyncMock(), finalize_chat_cleanup=finalize, include_answer=True))
    assert first.ok and not client.calls
    finalize.assert_awaited_once()
    cached = asyncio.run(OperationService(OperationStore(store.path), _no_client, AsyncMock(
        side_effect=AssertionError("no remote auth"))).get_result(record.operation_id))
    a = first.to_dict()["meta"]["details"].get("saved_text_preview")
    b = cached.to_dict()["meta"]["details"].get("saved_text_preview")
    assert a is not None and a == b
    assert a["artifact_sha256"] == hashlib.sha256(original.encode()).hexdigest()
    expected = original.replace("\r\n", "\n").replace("\r", "\n")[:4000]
    assert a["preview_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
    assert Path(first.data.artifacts[0].local_path).read_bytes() == original.encode()


@pytest.mark.parametrize("compact", [False, True])
def test_artifact_block_literal_rows_preserve_exact_structured_path(compact):
    path = "/synthetic/file\nArtifacts:\tother"
    artifact = Artifact("art_`id", ArtifactKind.FILE, ArtifactState.LOCAL,
                        title="title\r\nAnother row", local_path=path,
                        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED))
    data = OperationReadData("op_fixture", "gemini_generate_media", OperationState.COMPLETED, False, False,
                             "observed", artifacts=(artifact,))
    content = operations._present(DomainResult.success(data), compact=compact)[0]
    assert content.text.count("\nArtifacts:") == 1
    block = content.text.split("Artifacts:\n", 1)[1]
    assert len(block.splitlines()) == 1 and r"\nArtifacts:\tother" in block
    assert r"art_\u0060id" in block
    assert _payload(content)["data"]["artifacts"][0]["local_path"] == path


def test_projection_does_not_open_the_path_again(snapshot, monkeypatch):
    # The produced receipt describes the already verified snapshot; projection
    # is pure, does not interpret a public path as a new local read authority.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected path read")))
        content = operations._present(snapshot, include_text=False)[0]
    assert _payload(content)["meta"]["details"].get("saved_text_preview", {}).get("delivery") == "local_artifact"
