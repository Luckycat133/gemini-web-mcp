"""Input preparation, prompt composition, and outcome helpers for UnderstandService."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..domain import (
    Artifact,
    ArtifactKind,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
)

MAX_UNDERSTAND_INPUTS = 16


class UnderstandingOutcome(str, Enum):
    """Truthful per-input outcome for one understanding request."""

    ACCEPTED = "accepted"
    ANALYZED = "analyzed"
    SKIPPED = "skipped"
    FAILED = "failed"


class UnderstandInputKind(str, Enum):
    """Typed input kinds accepted by one mixed-input understanding request."""

    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    URL = "url"


@dataclass(frozen=True)
class UnderstandInput:
    """One typed understanding input with a caller-owned stable identity."""

    id: str
    kind: UnderstandInputKind
    path: str | None = None
    url: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class UnderstandInputOutcome:
    """Per-input outcome that keeps the caller-supplied identity stable."""

    id: str
    kind: str
    outcome: UnderstandingOutcome
    detail: str = ""
    artifact: Artifact | None = None


@dataclass(frozen=True)
class UnderstandOperationData:
    task: str
    analysis: str = ""
    inputs: tuple[UnderstandInputOutcome, ...] = ()
    requested_model: str | None = None
    effective_model: str | None = None
    observed_backend: str | None = None
    lifecycle: ConversationLifecycleMetadata | None = None


@dataclass(frozen=True)
class _PreparedInput:
    """One accepted input resolved into its chat-request contribution."""

    input_id: str
    reference: str
    file_path: str | None = None
    inline_text: str | None = None


def _compose_understand_message(task: str, prepared: Sequence[_PreparedInput]) -> str:
    lines = [
        "Analyze the inputs below and complete the task.",
        "",
        f"Task: {task}",
        "",
        "Inputs:",
    ]
    lines.extend(f"- {item.reference}" for item in prepared)
    has_inline = any(item.inline_text for item in prepared)
    if has_inline:
        lines.append("")
        lines.append("Inline text:")
        block_index = 0
        for item in prepared:
            inline_text = item.inline_text
            if not inline_text:
                continue
            if block_index:
                lines.append("")
            lines.append(f"[{item.input_id}]")
            lines.append(inline_text)
            block_index += 1
    lines.append("")
    lines.append("Refer to every input by its [id] so each observation stays tied to its source.")
    return "\n".join(lines)


def _accepted_outcome(
    raw_input: UnderstandInput,
    input_id: str,
    kind_label: str,
    *,
    detail: str,
    artifact: Artifact | None = None,
) -> UnderstandInputOutcome:
    return UnderstandInputOutcome(
        id=input_id,
        kind=kind_label,
        outcome=UnderstandingOutcome.ACCEPTED,
        detail=detail,
        artifact=artifact,
    )


def _skipped_outcome(raw_input: UnderstandInput, reason: str) -> UnderstandInputOutcome:
    return UnderstandInputOutcome(
        id=(raw_input.id or "").strip(),
        kind=_kind_label(raw_input.kind),
        outcome=UnderstandingOutcome.SKIPPED,
        detail=reason,
    )


def _with_final_outcomes(
    outcomes: Sequence[UnderstandInputOutcome],
    *,
    analysis: str,
) -> tuple[UnderstandInputOutcome, ...]:
    if not analysis:
        return tuple(outcomes)
    accepted = [outcome for outcome in outcomes if outcome.outcome is UnderstandingOutcome.ACCEPTED]
    if not accepted:
        return tuple(outcomes)
    sole_accepted = len(accepted) == 1
    return tuple(
        replace(outcome, outcome=UnderstandingOutcome.ANALYZED)
        if outcome.outcome is UnderstandingOutcome.ACCEPTED and (sole_accepted or f"[{outcome.id}]" in analysis)
        else outcome
        for outcome in outcomes
    )


def _with_failed_outcomes(outcomes: Sequence[UnderstandInputOutcome]) -> tuple[UnderstandInputOutcome, ...]:
    return tuple(
        replace(outcome, outcome=UnderstandingOutcome.FAILED)
        if outcome.outcome is UnderstandingOutcome.ACCEPTED
        else outcome
        for outcome in outcomes
    )


def _skip_warnings(outcomes: Sequence[UnderstandInputOutcome]) -> tuple[DomainWarning, ...]:
    return tuple(
        DomainWarning(
            code="input_skipped",
            message=f"Input [{outcome.id or '(missing id)'}] was skipped: {outcome.detail}",
            suggested_action="Fix or remove the skipped input and retry.",
        )
        for outcome in outcomes
        if outcome.outcome is UnderstandingOutcome.SKIPPED
    )


def _acknowledgment_warnings(outcomes: Sequence[UnderstandInputOutcome]) -> tuple[DomainWarning, ...]:
    return tuple(
        DomainWarning(
            code="input_acknowledgment_not_observed",
            message=(
                f"Input [{outcome.id or '(missing id)'}] was included in the completed request; "
                "individual acknowledgment not observed in the analysis."
            ),
            suggested_action="Re-run the task and ask for observations that reference every input by its [id].",
        )
        for outcome in outcomes
        if outcome.outcome is UnderstandingOutcome.ACCEPTED
    )


def _operation_details(outcomes: Sequence[UnderstandInputOutcome]) -> dict[str, Any]:
    return {
        "service": "understanding",
        "accepted": sum(outcome.outcome is UnderstandingOutcome.ACCEPTED for outcome in outcomes),
        "analyzed": sum(outcome.outcome is UnderstandingOutcome.ANALYZED for outcome in outcomes),
        "skipped": sum(outcome.outcome is UnderstandingOutcome.SKIPPED for outcome in outcomes),
        "failed": sum(outcome.outcome is UnderstandingOutcome.FAILED for outcome in outcomes),
    }


def _understand_failure(
    task: str,
    outcomes: Sequence[UnderstandInputOutcome],
    code: DomainErrorCode,
    message: str,
    *,
    requested_model: str | None = None,
    retryable: bool = False,
    suggested_action: str | None = None,
    operation_state: OperationState = OperationState.FAILED,
    request_id: str | None = None,
    diagnostic_id: str | None = None,
    verification_status: str = "not_applicable",
    lifecycle: ConversationLifecycleMetadata | None = None,
) -> DomainResult[UnderstandOperationData]:
    failed = _with_failed_outcomes(outcomes)
    return DomainResult.failure(
        code,
        message,
        data=UnderstandOperationData(
            task=task,
            analysis="",
            inputs=failed,
            requested_model=requested_model,
            lifecycle=lifecycle,
        ),
        retryable=retryable,
        suggested_action=suggested_action,
        operation_state=operation_state,
        request_id=request_id,
        diagnostic_id=diagnostic_id,
        requested_backend=requested_model,
        verification_status=verification_status,
        details=_operation_details(failed),
    )


def _input_rejected(message: str) -> DomainResult[UnderstandOperationData]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
        details={"service": "understanding"},
    )


def _kind_label(kind: UnderstandInputKind | str) -> str:
    return kind.value if isinstance(kind, UnderstandInputKind) else str(kind)


def _artifact_kind(kind: UnderstandInputKind) -> ArtifactKind:
    return ArtifactKind.IMAGE if kind is UnderstandInputKind.IMAGE else ArtifactKind.FILE


def _response_text(response: Any) -> str:
    text = getattr(response, "text", "")
    return text if isinstance(text, str) else ""


def _is_empty_local_file(path: str) -> bool:
    try:
        return Path(path).stat().st_size == 0
    except OSError:
        return False


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)
