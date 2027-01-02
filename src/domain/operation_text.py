"""Same-read evidence and projection for saved Research/Task/Notebook text.

The storage services already re-read and verify the original output. Only those
producers may bind their bounded text preview to the returned full artifact.
Projection never opens an arbitrary path, contacts a client, or treats the
mere presence of a report locator as evidence for any answer.
"""
from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field, replace
import hashlib
from pathlib import Path
import re
from typing import Literal

from gemini_web_core.domain.artifacts import ArtifactKind, ArtifactState, ArtifactVerificationStatus
from gemini_web_core.domain.operations import OperationReadData
from gemini_web_core.domain.results import DomainResult, DomainWarning, OperationState

TextField = Literal["report", "task_response", "answer"]
_TEXT_FIELDS: tuple[TextField, ...] = ("task_response", "answer", "report")
_OPERATION_FIELD: dict[str, TextField] = {
    "gemini_research": "report",
    "gemini_deep_research": "report",
    "gemini_run_task": "task_response",
    "gemini_notebook_chat": "answer",
}
_WARNING_CODES = {"report": "report_preview_truncated", "task_response": "task_answer_truncated",
                  "answer": "task_answer_truncated"}
_RECEIPT_KEY = "saved_text_preview"
_SHA256 = re.compile(r"[0-9a-f]{64}")
OPERATION_TEXT_PREVIEW_CHARS = 4000


@dataclass(frozen=True)
class _SavedTextPreview:
    """In-process, same-observation receipt; serialized as useful public metadata.

    A deserialized dictionary is not a fresh storage observation. The typed
    receipt is checked again against the exact current result before elision.
    """

    # A previous read of identical bytes is not a receipt from this invocation.
    request_id: str = dataclass_field(metadata={"domain_exclude": True})
    observed_at: str = dataclass_field(metadata={"domain_exclude": True})
    operation_id: str
    operation: str
    field: TextField
    source_chat_id: str
    artifact_id: str
    local_path: str = dataclass_field(metadata={"domain_exclude": True})
    artifact_size_bytes: int
    artifact_sha256: str
    preview_size_bytes: int
    preview_sha256: str
    truncated: bool
    delivery: Literal["inline", "text_content", "local_artifact"] = "inline"


def selected_text(data: OperationReadData) -> tuple[TextField | None, str | None]:
    """Choose the workflow's own text before legacy aliases, without dropping any field."""
    canonical = _OPERATION_FIELD.get(data.operation)
    order = (canonical, *(_field for _field in _TEXT_FIELDS if _field != canonical)) if canonical else _TEXT_FIELDS
    for field in order:
        value = getattr(data, field)
        if isinstance(value, str) and value:
            return field, value
    return None, None


def _preview_receipt(result: DomainResult[OperationReadData]) -> _SavedTextPreview | None:
    data = result.data
    if (not result.ok or data is None or data.state not in {OperationState.COMPLETED, OperationState.PARTIAL}
            or result.meta.operation_state is not data.state or data.artifact_state is not ArtifactState.LOCAL
            or data.input_required or data.setup_required or data.needs_attention):
        return None
    field = _OPERATION_FIELD.get(data.operation)
    if field is None or data.report_available is not (field == "report"):
        return None
    preview = getattr(data, field)
    # Never erase an independently populated field, even an equal string.
    if (not isinstance(preview, str) or not 0 < len(preview) <= OPERATION_TEXT_PREVIEW_CHARS
            or any(getattr(data, other) for other in _TEXT_FIELDS if other != field)):
        return None
    reports = tuple(item for item in data.artifacts if item.kind is ArtifactKind.REPORT)
    if len(reports) != 1:
        return None
    artifact = reports[0]
    if (artifact.state is not ArtifactState.LOCAL or artifact.verification.status is not ArtifactVerificationStatus.VERIFIED
            or "sha256_checked" not in artifact.verification.methods or artifact.mime_type != "text/markdown"
            or not isinstance(artifact.local_path, str) or not artifact.local_path or "\0" in artifact.local_path
            or not isinstance(artifact.id, str) or not artifact.id
            or type(artifact.size_bytes) is not int or artifact.size_bytes <= 0
            or not isinstance(data.upstream_chat_id, str) or not data.upstream_chat_id
            or artifact.source_chat_id != data.upstream_chat_id):
        return None
    if any(item is not artifact and (item.id == artifact.id or item.local_path == artifact.local_path)
           for item in data.artifacts):
        return None
    if not isinstance(artifact.verification.details, dict):
        return None
    path = Path(artifact.local_path)
    if (not path.is_absolute() or ".." in path.parts or path.parent.name != data.operation_id
            or path.parent.parent.name != "artifacts" or path.name != ("research-report.md" if field == "report" else "task-result.md")):
        return None
    artifact_digest = artifact.verification.details.get("sha256")
    if not isinstance(artifact_digest, str) or not _SHA256.fullmatch(artifact_digest):
        return None
    try:
        encoded = preview.encode("utf-8")
    except UnicodeError:
        return None
    size, digest = len(encoded), hashlib.sha256(encoded).hexdigest()
    warning_code = _WARNING_CODES[field]
    truncation_warnings = [warning.code for warning in result.warnings if warning.code in _WARNING_CODES.values()]
    if len(truncation_warnings) > 1 or any(code != warning_code for code in truncation_warnings):
        return None
    truncated = bool(truncation_warnings)
    if size > artifact.size_bytes or (truncated and (len(preview) != OPERATION_TEXT_PREVIEW_CHARS or size >= artifact.size_bytes)):
        return None
    if field == "report":
        # Research's inline descriptor describes the preview, not the file.
        inline = data.artifact
        if (inline is None or inline.kind != "report" or inline.mime_type != "text/markdown"
                or inline.delivery != "inline" or inline.verification != "research_document_readback"
                or type(inline.size_bytes) is not int or inline.size_bytes != size or inline.sha256 != digest
                or inline.id != "artifact_" + hashlib.sha256((artifact.id + preview).encode()).hexdigest()[:24]):
            return None
        if not truncated and (size != artifact.size_bytes or digest != artifact_digest):
            return None
    elif data.artifact is not None:
        return None
    # Task/Notebook previews normalize line endings after the verified byte
    # read. Their UTF-8 digest can legitimately differ even when not truncated.
    return _SavedTextPreview(result.meta.request_id, result.meta.observed_at,
                             data.operation_id, data.operation, field, data.upstream_chat_id,
                             artifact.id, artifact.local_path, artifact.size_bytes, artifact_digest,
                             size, digest, truncated)


def _with_receipt(
    result: DomainResult[OperationReadData], receipt: _SavedTextPreview,
) -> DomainResult[OperationReadData]:
    return replace(result, meta=replace(result.meta, details={**result.meta.details, _RECEIPT_KEY: receipt}))


def bind_saved_text_preview(result: DomainResult[OperationReadData]) -> DomainResult[OperationReadData]:
    """Called only at the verified storage producer's result-construction boundary."""
    receipt = _preview_receipt(result)
    return _with_receipt(result, receipt) if receipt is not None else result


def _matching_receipt(result: DomainResult[OperationReadData]) -> _SavedTextPreview | None:
    observed = result.meta.details.get(_RECEIPT_KEY)
    if not isinstance(observed, _SavedTextPreview):
        return None
    return observed if observed == _preview_receipt(result) else None


def without_saved_preview(result: DomainResult[OperationReadData]) -> tuple[DomainResult[OperationReadData], bool]:
    """Use only the exact verified full artifact as a substitute for this preview."""
    receipt = _matching_receipt(result)
    if receipt is None or result.data is None:
        return result, False
    if receipt.field == "report":
        data = replace(result.data, report=None, artifact=None)
    elif receipt.field == "task_response":
        data = replace(result.data, task_response=None)
    else:
        data = replace(result.data, answer=None)
    warnings = tuple(warning for warning in result.warnings if warning.code != _WARNING_CODES[receipt.field])
    projected = replace(result, data=data, warnings=warnings)
    return _with_receipt(projected, replace(receipt, delivery="local_artifact")), True


def prepare_text_projection(
    result: DomainResult[OperationReadData], *, include_text: bool,
) -> tuple[DomainResult[OperationReadData], bool]:
    """Keep unbound text and don't publish stale or serialized receipts."""
    if _RECEIPT_KEY in result.meta.details and _matching_receipt(result) is None:
        details = {key: value for key, value in result.meta.details.items() if key != _RECEIPT_KEY}
        result = replace(result, meta=replace(result.meta, details=details))
    if include_text:
        return result, False
    projected, omitted = without_saved_preview(result)
    data = result.data
    if (not omitted and result.ok and data is not None and selected_text(data)[0] is not None
            and not (data.input_required or data.setup_required or data.needs_attention)):
        warning = DomainWarning("saved_preview_not_omitted",
                                "Preview kept because no matching verified full-text artifact receipt was returned.")
        projected = replace(projected, warnings=(*projected.warnings, warning))
    return projected, omitted


def preview_delivered_in_text(
    result: DomainResult[OperationReadData], field: TextField,
) -> DomainResult[OperationReadData]:
    """The compact adapter moves only its actually displayed field to TextContent."""
    receipt = _matching_receipt(result)
    details = {**result.meta.details, "text_content_field": field}
    result = replace(result, meta=replace(result.meta, details=details))
    if receipt is None or receipt.field != field:
        return result
    return _with_receipt(result, replace(receipt, delivery="text_content"))
