"""Pure legacy file/URL analysis state and visible-answer evidence.

A locator (even a verified local filename) is not proof of content access.
Only the selected immutable reply can substantiate an answer. No I/O, account
selection, request dispatch, or lifecycle action belongs to this projection.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from typing import Literal

from gemini_web_core.constants import is_generation_failure_reply

from ..domain import (
    Artifact, ArtifactResultData, ArtifactState, DomainErrorCode, DomainResult,
    DomainWarning, OperationState,
)
from .artifacts import artifact_result, is_response_queued
from .reply_collection import ReplySnapshot
from .source_evidence import (
    GroundingState, ResponseEvidence, response_evidence, source_warnings, substantive_answer_text,
)
from .understanding_evidence import is_utf8_text

AnalysisState = Literal[
    "answer_observed", "output_only", "queued", "upstream_rejected",
    "upstream_cancelled", "upstream_timed_out", "missing", "unverified",
    "input_rejected", "request_failed",
]
InputEvidence = Literal[
    "local_location_verified", "remote_uri_provided", "matching_reply_source_observed",
    "input_identity_changed", "input_rejected",
]


class AnalysisPresentationChanged(RuntimeError):
    """Selected answer cannot be represented faithfully in the visible result."""


@dataclass(frozen=True)
class AnalysisObservation:
    state: AnalysisState
    input_evidence: InputEvidence
    reply_text_observed: bool = False
    answer_delivered: bool = False
    answer_span: tuple[int, int] | None = None
    answer_size_bytes: int | None = None
    answer_sha256: str | None = None
    source_role: str | None = None
    content_access_verified: bool = False
    output_artifact_count: int = 0
    upstream_status: str | None = None

    def bind_visible_answer(self, text: str, answer: str, start: int) -> AnalysisObservation:
        end = start + len(answer)
        if (self.state != "answer_observed" or not answer or start < 0
                or text[start:end] != answer or not is_utf8_text(text)):
            raise AnalysisPresentationChanged("Selected answer is not the visible answer")
        encoded = answer.encode("utf-8")
        return replace(self, answer_delivered=True, answer_span=(start, end),
                       answer_size_bytes=len(encoded), answer_sha256=hashlib.sha256(encoded).hexdigest())


@dataclass(frozen=True)
class AnalysisProjection:
    result: DomainResult[ArtifactResultData]
    observation: AnalysisObservation
    evidence: ResponseEvidence

    @property
    def answer(self) -> str:
        return self.evidence.answer if self.observation.state == "answer_observed" else ""

    def bind_visible_answer(self, text: str, start: int) -> DomainResult[ArtifactResultData]:
        if not is_utf8_text(text):
            raise AnalysisPresentationChanged("Non-UTF-8 analysis display")
        observed = self.observation.bind_visible_answer(text, self.answer, start) if self.answer else self.observation
        return with_analysis_observation(self.result, observed)


_TERMINAL = {
    "failed": "upstream_rejected", "rejected": "upstream_rejected",
    "cancelled": "upstream_cancelled", "canceled": "upstream_cancelled",
    "timed_out": "upstream_timed_out",
}
_PENDING = {"accepted", "pending", "processing", "queued", "running"}
_COMPLETED = {"completed"}
_TERMINAL_FAILURE: dict[AnalysisState, tuple[DomainErrorCode, OperationState, str]] = {
    "upstream_rejected": (DomainErrorCode.UPSTREAM_REJECTED, OperationState.FAILED,
                          "Gemini returned an analysis failure notice."),
    "upstream_cancelled": (DomainErrorCode.CANCELLED, OperationState.CANCELLED,
                           "Gemini reported that the analysis was cancelled."),
    "upstream_timed_out": (DomainErrorCode.TIMED_OUT, OperationState.TIMED_OUT,
                           "Gemini reported that the analysis timed out."),
}


def _known_statuses(reply: ReplySnapshot) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value.strip().lower() for value in
                              (reply.operation_state, reply.status, reply.state)
                              if isinstance(value, str) and value.strip().lower() in (_PENDING | _COMPLETED | _TERMINAL.keys())))


def input_evidence(artifact: Artifact | None) -> InputEvidence:
    if artifact is None:
        return "input_rejected"
    if artifact.state is ArtifactState.FAILED:
        return "input_identity_changed"
    return "local_location_verified" if artifact.local_path else "remote_uri_provided"


def with_analysis_observation(result: DomainResult[ArtifactResultData],
                              observation: AnalysisObservation) -> DomainResult[ArtifactResultData]:
    return replace(result, meta=replace(result.meta, details={
        **result.meta.details, "analysis_observation": observation,
    }))


def _without_delivered_answer(evidence: ResponseEvidence) -> ResponseEvidence:
    sources = tuple(replace(source, role="retrieved_only") for source in evidence.sources)
    return replace(evidence, answer="", sources=sources, grounding_state=GroundingState.UNAVAILABLE,
                   observed_retrieved_only_count=len(sources))


def project_analysis(reply: ReplySnapshot, evidence: ResponseEvidence,
                     data: ArtifactResultData) -> AnalysisProjection:
    if not is_utf8_text(evidence.answer):
        raise AnalysisPresentationChanged("Selected reply is not UTF-8")
    substantive = substantive_answer_text(evidence.answer)
    exact_failure = is_generation_failure_reply(substantive)
    usable_text = any(ch.isprintable() and not ch.isspace() for ch in substantive)
    statuses = _known_statuses(reply)
    terminal = next((status for status in statuses if status in _TERMINAL), None)
    conflicting_terminal = len({_TERMINAL[status] for status in statuses if status in _TERMINAL}) > 1
    usable_outputs = tuple(a for a in data.artifacts if a.state in {ArtifactState.LOCAL, ArtifactState.REMOTE})
    source = data.input_artifacts[0]
    state: AnalysisState
    warnings: list[DomainWarning] = []
    if is_response_queued(reply):
        # A pending chat must not enter the completed-reply lifecycle merely
        # because it exposes a preview locator or partial text.
        state = "queued"
        data = replace(data, state=ArtifactState.QUEUED)
        result = artifact_result(data)
        if terminal or exact_failure or _COMPLETED.intersection(statuses):
            warnings.append(DomainWarning("analysis_status_conflicted",
                                          "Queued and terminal analysis observations conflict; completion is not verified."))
    elif conflicting_terminal:
        state = "unverified"
        data = replace(data, state=ArtifactState.FAILED)
        result = DomainResult.failure(
            DomainErrorCode.UPSTREAM_CHANGED, "Gemini reported conflicting terminal analysis states.",
            data=data, requested_backend=data.requested_model, effective_backend=data.effective_backend,
            verification_status="upstream_analysis_status_conflicted",
        )
        warnings.append(DomainWarning("analysis_status_conflicted",
                                      "Terminal analysis observations conflict; the outcome is not verified."))
    elif terminal or exact_failure:
        terminal_state = _TERMINAL.get(terminal or "", "upstream_rejected")
        state = ("upstream_cancelled" if terminal_state == "upstream_cancelled" else
                 "upstream_timed_out" if terminal_state == "upstream_timed_out" else "upstream_rejected")
        data = replace(data, state=ArtifactState.FAILED)
        code, operation_state, message = _TERMINAL_FAILURE[state]
        result = DomainResult.failure(
            code, message, data=data, operation_state=operation_state,
            requested_backend=data.requested_model, effective_backend=data.effective_backend,
            verification_status="upstream_analysis_failure_observed",
        )
    elif usable_text:
        state = "answer_observed"
        # Retain the established typed artifact state for text-only replies;
        # the receipt records stronger, independent evidence of the answer.
        output_state = (ArtifactState.LOCAL if any(a.state is ArtifactState.LOCAL for a in usable_outputs)
                        else ArtifactState.REMOTE if usable_outputs else source.state)
        data = replace(data, state=output_state)
        result = artifact_result(data)
    elif usable_outputs:
        state = "output_only"
        output_state = (ArtifactState.LOCAL if any(a.state is ArtifactState.LOCAL for a in usable_outputs)
                        else ArtifactState.REMOTE)
        data = replace(data, state=output_state)
        result = artifact_result(data)
        result = replace(result, meta=replace(result.meta, operation_state=OperationState.PARTIAL,
                                               verification_status="analysis_output_only"))
        warnings.append(DomainWarning("analysis_text_not_observed",
                                      "Media output observed; no textual analysis was returned."))
    else:
        state = "missing"
        data = replace(data, state=ArtifactState.EMPTY)
        result = DomainResult.failure(
            DomainErrorCode.UPSTREAM_CHANGED, "Gemini returned no usable analysis.", data=data,
            requested_backend=data.requested_model, effective_backend=data.effective_backend,
            verification_status="upstream_analysis_missing",
        )

    if state != "answer_observed":
        evidence = _without_delivered_answer(evidence)
    elif evidence.answer != substantive:
        # Legacy text is still delivered in full, but a precise attribution
        # attached only to a UI suggestion is not evidence of its analysis.
        # Reuse the existing exact selected-candidate span projection.
        support = response_evidence((), reply, strip_followups=True)
        evidence = replace(support, answer=evidence.answer, observed_at=evidence.observed_at)
    role = next((s.role for s in evidence.sources
                 if source.uri == s.url and s.role in {"citation", "source_attribution"}), None)
    input_state = "matching_reply_source_observed" if role else input_evidence(source)
    if result.ok and source.uri and not role:
        warnings.append(DomainWarning(
            "input_remote_access_unverified",
            "Remote source access unverified; the input URI was provided but matching reply-source evidence was not observed.",
        ))
    observed = AnalysisObservation(
        state=state, input_evidence=input_state, reply_text_observed=bool(substantive),
        source_role=role, output_artifact_count=len(data.artifacts),
        upstream_status=(None if conflicting_terminal else
                         terminal or next(iter(statuses), None) or ("queued" if reply.queued else None)),
    )
    warnings.extend(source_warnings(evidence.sources))
    result = replace(result, warnings=(*result.warnings, *warnings), meta=replace(result.meta, details={
        **result.meta.details, "grounding_state": evidence.grounding_state.value,
        "sources": evidence.sources, "observed_source_count": evidence.observed_source_count,
        "observed_retrieved_only_count": evidence.observed_retrieved_only_count,
    }))
    return AnalysisProjection(with_analysis_observation(result, observed), observed, evidence)
