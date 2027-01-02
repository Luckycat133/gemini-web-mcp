"""Shared mixed-input understanding application service for assistance surfaces."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from gemini_web_core.constants import is_generation_failure_reply
from ..adapters.literal_text import literal_observed_label
from ..domain import (
    Artifact,
    ArtifactKind,
    ArtifactState,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    result_from_exception,
)
from ..tools.utils import (
    IMAGE_ATTACHMENT_EXTENSIONS,
    MAX_IMAGE_ATTACHMENT_BYTES,
    validate_local_file_path,
)
from .artifacts import artifact_from_local_path, artifact_from_remote, observed_backend_from_response
from .attachment_observation import AttachmentObservation, invalidate_attachment_artifact
from .chat import ChatOperationData, ChatRequest, ChatService
from .search import (
    GroundingState, ObservedSource, ResponseEvidence, invalid_reply_result,
    response_evidence, source_warnings,
)
from .web_urls import is_http_url, looks_like_http_uri
from .source_evidence import _suggestion_suffix_start
from .understanding_evidence import (
    InputAcknowledgment, contains_label_controls, frame_inline_text, is_utf8_text,
    observed_input_markers, reportable_text,
)

logger = logging.getLogger(__name__)

UNDERSTAND_CLEANUP_SOURCE = "gemini_understand"
UNDERSTAND_IMAGE_CLEANUP_SOURCE = "gemini_understand_image"
DEFAULT_UNDERSTAND_IMAGE_TASK = "Describe what this image shows and call out anything noteworthy."
DEFAULT_IMAGE_INPUT_ID = "image"
MAX_UNDERSTAND_INPUTS = 16
MAX_INPUT_ID_LENGTH = 256
_IMAGE_URI_EXTENSIONS = IMAGE_ATTACHMENT_EXTENSIONS | {".avif", ".svg"}


class UnderstandingOutcome(str, Enum):
    """Truthful per-input outcome for one understanding request.

    ``SKIPPED`` inputs never reached the upstream request. ``ACCEPTED`` inputs
    were validated and included in the request, ``ANALYZED`` inputs additionally
    have a completed analysis acknowledging them — implicitly when they are the
    sole accepted input, otherwise only when the analysis references their
    ``[id]``. Remote locators also require observed matching source evidence;
    ``FAILED`` inputs were prepared for a request that errored.
    """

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
class UnderstandImageRequest:
    image: str
    task: str | None = None
    model: str = "flash"
    thinking_level: str = "standard"


@dataclass(frozen=True)
class UnderstandRequest:
    task: str
    inputs: tuple[UnderstandInput, ...] = ()
    model: str = "flash"
    thinking_level: str = "standard"
    cleanup_source: str = UNDERSTAND_CLEANUP_SOURCE
    retain_chat: bool = False
    delete_after_seconds: int | None = None
    compact_answer: bool = False


@dataclass(frozen=True)
class UnderstandInputOutcome:
    """Per-input outcome that keeps the caller-supplied identity stable."""

    id: str
    kind: str
    outcome: UnderstandingOutcome
    detail: str = ""
    artifact: Artifact | None = None
    acknowledgment: InputAcknowledgment | None = None


@dataclass(frozen=True)
class UnderstandOperationData:
    task: str
    analysis: str = ""
    inputs: tuple[UnderstandInputOutcome, ...] = ()
    requested_model: str | None = None
    effective_model: str | None = None
    observed_backend: str | None = None
    lifecycle: ConversationLifecycleMetadata | None = None
    grounding_state: GroundingState = GroundingState.UNAVAILABLE
    sources: tuple[ObservedSource, ...] = ()
    observed_source_count: int = 0
    observed_at: str | None = None
    observed_retrieved_only_count: int = 0


@dataclass(frozen=True)
class _PreparedInput:
    """One accepted input resolved into its chat-request contribution."""

    input_id: str
    reference: str
    file_path: str | None = None
    inline_text: str | None = None
    observation: AttachmentObservation | None = None


@dataclass(frozen=True)
class PreparedUnderstandInputs:
    """The same typed preparation is used for one-shot and session requests."""

    outcomes: tuple[UnderstandInputOutcome, ...]
    contributions: tuple[_PreparedInput, ...]

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(item.file_path for item in self.contributions if item.file_path is not None)

    @property
    def observations(self) -> tuple[AttachmentObservation, ...]:
        return tuple(item.observation for item in self.contributions if item.observation is not None)

    def revalidated_outcomes(self) -> tuple[tuple[UnderstandInputOutcome, ...], bool]:
        changed = {item.input_id for item in self.contributions
                   if item.observation is not None and not item.observation.matches()}
        return tuple(
            replace(outcome, outcome=UnderstandingOutcome.FAILED,
                    detail="Local attachment changed; association with this analysis is unverified.",
                    artifact=invalidate_attachment_artifact(outcome.artifact))
            if outcome.id in changed and outcome.outcome is UnderstandingOutcome.ACCEPTED and outcome.artifact is not None
            else outcome
            for outcome in self.outcomes
        ), bool(changed)

    def message(self, task: str) -> str:
        return _compose_understand_message(task, self.contributions)


def normalize_understand_inputs(items: Sequence[str | UnderstandInput]) -> tuple[UnderstandInput, ...]:
    """Normalize shorthand without stealing an explicit ID or opening a URL."""
    reserved = {item.id.strip() for item in items if isinstance(item, UnderstandInput) and isinstance(item.id, str)}
    normalized: list[UnderstandInput] = []
    for idx, item in enumerate(items, 1):
        if isinstance(item, UnderstandInput):
            normalized.append(item)
            continue
        raw = item.strip(" ")
        base = f"input_{idx}"
        input_id = base
        count = 2
        while input_id in reserved:
            input_id = f"{base}_{count}"
            count += 1
        reserved.add(input_id)
        if looks_like_http_uri(raw):
            try:
                suffix = Path(urlsplit(raw).path).suffix.lower()
            except ValueError:
                suffix = ""
            kind = UnderstandInputKind.IMAGE if suffix in _IMAGE_URI_EXTENSIONS else UnderstandInputKind.URL
            normalized.append(UnderstandInput(id=input_id, kind=kind, url=raw))
            continue
        # Relative shorthand remains compatible for simple path-like strings,
        # but ordinary prose such as "CI/CD is useful" must stay text. Explicit
        # typed inputs can disambiguate paths with spaces and literal filenames.
        path_like = bool(raw and (
            raw.startswith(("/", "\\", "./", "../", "~/", ".\\", "..\\"))
            or re.match(r"^(?:[A-Za-z]:[\\/]|~[^/\\\s]+[\\/])", raw)
        ))
        simple = bool(raw and raw == item and not any(ch.isspace() for ch in raw) and not contains_label_controls(raw))
        suffix = Path(raw).suffix.lower() if raw else ""
        try:
            # Only a simple filename with an extension participates in the
            # existing-file shorthand. A plain word/prose is data even if a
            # same-named local file exists; explicit paths still work.
            exists = Path(raw).expanduser().exists() if simple and suffix and is_utf8_text(raw) else False
        except (OSError, RuntimeError, ValueError):
            exists = False
        if simple:
            path_like = path_like or bool("/" in raw or "\\" in raw or suffix in _IMAGE_URI_EXTENSIONS)
        if path_like or exists:
            kind = UnderstandInputKind.IMAGE if suffix in _IMAGE_URI_EXTENSIONS else UnderstandInputKind.FILE
            normalized.append(UnderstandInput(id=input_id, kind=kind, path=item))
        else:
            normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.TEXT, text=item))
    return tuple(normalized)


def prepare_understand_inputs(
    inputs: Sequence[UnderstandInput], *, requested_model: str | None, local_session: bool = False,
) -> PreparedUnderstandInputs:
    """Validate each input and bind upload order to its caller-visible label."""
    outcomes: list[UnderstandInputOutcome] = []
    prepared: list[_PreparedInput] = []
    seen_ids: set[str] = set()
    attachment_number = 0
    for index, raw_input in enumerate(inputs):
        outcome, contribution = _prepare_input(raw_input, ordinal=index, seen_ids=seen_ids,
                                               requested_model=requested_model, local_session=local_session)
        outcomes.append(outcome)
        if contribution is not None:
            if contribution.file_path is not None:
                attachment_number += 1
                basename = Path(contribution.file_path).name
                name = json.dumps(basename, ensure_ascii=contains_label_controls(basename))
                contribution = replace(contribution, reference=(
                    f"{contribution.reference} (attachment #{attachment_number}: {name})"
                ))
            prepared.append(contribution)
    return PreparedUnderstandInputs(tuple(outcomes), tuple(prepared))


class UnderstandService:
    """Own mixed-input understanding composition below the MCP presentation layers.

    The service reuses the shared :class:`~src.services.chat.ChatService` for
    request construction, execution, and cleanup scheduling: local image and
    file inputs ride the existing chat ``files`` upload workflow, remote
    image/file URIs and web URLs are referenced as content sources in the
    prompt, and inline text is embedded in the message. Every input keeps its
    caller-supplied ``id`` and gets one recorded outcome — ``accepted``,
    ``analyzed``, ``skipped``, or ``failed`` — so inputs are never silently
    dropped.
    """

    def __init__(self, chat_service: ChatService):
        self._chat_service = chat_service

    async def understand_image(self, request: UnderstandImageRequest) -> DomainResult[UnderstandOperationData]:
        if not is_utf8_text(request.image):
            return _input_rejected("image must be valid UTF-8 text.")
        image = request.image
        if not image.strip():
            return _input_rejected("image must not be blank.")
        remote = image.strip(" ")
        single_input = (
            UnderstandInput(id=DEFAULT_IMAGE_INPUT_ID, kind=UnderstandInputKind.IMAGE, url=remote)
            if looks_like_http_uri(remote)
            else UnderstandInput(id=DEFAULT_IMAGE_INPUT_ID, kind=UnderstandInputKind.IMAGE, path=image)
        )
        task = (request.task or "").strip() or DEFAULT_UNDERSTAND_IMAGE_TASK
        return await self.understand(
            UnderstandRequest(
                task=task,
                inputs=(single_input,),
                model=request.model,
                thinking_level=request.thinking_level,
                cleanup_source=UNDERSTAND_IMAGE_CLEANUP_SOURCE,
            )
        )

    async def understand(self, request: UnderstandRequest) -> DomainResult[UnderstandOperationData]:
        if not is_utf8_text(request.task):
            return _input_rejected("task must be valid UTF-8 text.")
        task = request.task.strip()
        if not task:
            return _input_rejected("task must not be blank.")
        if not request.inputs:
            return _input_rejected("inputs must not be empty.")

        prepared = prepare_understand_inputs(request.inputs, requested_model=request.model)
        outcomes = prepared.outcomes

        if not prepared.contributions:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "No usable inputs were provided; every input was skipped.",
                data=UnderstandOperationData(task=task, inputs=tuple(outcomes), requested_model=request.model),
                suggested_action="Fix the reported inputs (paths, URLs, or text) and retry.",
                verification_status="input_rejected",
                warnings=_skip_warnings(outcomes),
                details=_operation_details(outcomes),
            )

        try:
            chat_result = await self._chat_service.generate(
                ChatRequest(
                    message=prepared.message(task),
                    model=request.model,
                    thinking_level=request.thinking_level,
                    files=prepared.files,
                    attachment_observations=prepared.observations,
                    cleanup_source=request.cleanup_source,
                    retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    include_gem_argument=False,
                    include_temporary_argument=False,
                )
            )
        except Exception as error:
            outcomes, _ = prepared.revalidated_outcomes()
            return self._failed_from_exception(error, request, task, outcomes)

        outcomes, files_changed = prepared.revalidated_outcomes()
        if not chat_result.ok:
            return _understand_failure(task, outcomes, chat_result, requested_model=request.model)

        chat_data = chat_result.data
        assert chat_data is not None
        if files_changed and not any(outcome.outcome is UnderstandingOutcome.ACCEPTED for outcome in outcomes):
            failure = DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED, "Local attachment identity changed; the returned analysis cannot be verified against it.",
                data=chat_data, warnings=chat_result.warnings, request_id=chat_result.meta.request_id,
                requested_backend=chat_data.requested_model, effective_backend=chat_data.effective_model,
                verification_status="input_file_identity_changed", details=chat_result.meta.details,
            )
            failure = replace(failure, meta=replace(failure.meta, observed_at=chat_result.meta.observed_at))
            return _understand_failure(task, outcomes, failure, requested_model=request.model)
        reply = chat_data.reply
        if reply is None:
            return _understand_failure(task, outcomes, invalid_reply_result(chat_result), requested_model=request.model)
        evidence = response_evidence(
            chat_data.reply_frames, reply, answer_override=chat_data.answer_text,
            observed_at=chat_result.meta.observed_at, strip_followups=request.compact_answer,
        )
        analysis = evidence.answer
        if not is_utf8_text(analysis):
            return _understand_failure(task, outcomes, invalid_reply_result(chat_result), requested_model=request.model)
        if is_generation_failure_reply(analysis):
            failed = DomainResult.failure(
                DomainErrorCode.UPSTREAM_REJECTED, "Gemini did not analyze the submitted inputs.",
                data=chat_data, request_id=chat_result.meta.request_id, warnings=chat_result.warnings,
                requested_backend=chat_data.requested_model, effective_backend=chat_data.effective_model,
                verification_status="upstream_analysis_failure_observed",
                details=chat_result.meta.details,
            )
            failed = replace(failed, meta=replace(failed.meta, observed_at=chat_result.meta.observed_at))
            return _understand_failure(task, outcomes, failed, requested_model=request.model)
        complete = chat_result.meta.operation_state is OperationState.COMPLETED
        final_outcomes, acknowledgment_warnings = project_input_acknowledgments(
            prepared, outcomes, evidence=evidence, complete=complete,
        )
        warnings = (*chat_result.warnings, *_skip_warnings(final_outcomes), *source_warnings(evidence.sources),
                    *acknowledgment_warnings)
        if files_changed:
            warnings = (*warnings, DomainWarning(
                code="input_local_changed", message="A local attachment changed; its association with the analysis is unverified.",
            ))
        return DomainResult(
            ok=True,
            data=UnderstandOperationData(
                task=task,
                analysis=analysis,
                inputs=final_outcomes,
                requested_model=chat_data.requested_model,
                effective_model=chat_data.effective_model,
                observed_backend=observed_backend_from_response(reply),
                lifecycle=chat_data.lifecycle,
                grounding_state=evidence.grounding_state,
                sources=evidence.sources,
                observed_source_count=evidence.observed_source_count,
                observed_retrieved_only_count=evidence.observed_retrieved_only_count,
                observed_at=evidence.observed_at,
            ),
            error=None,
            warnings=warnings,
            meta=replace(chat_result.meta,
                         operation_state=OperationState.PARTIAL if files_changed and complete else chat_result.meta.operation_state,
                         verification_status="input_file_identity_changed" if files_changed else chat_result.meta.verification_status,
                         details={
                **{key: value for key, value in chat_result.meta.details.items() if key not in {"service", "lifecycle"}},
                **_operation_details(final_outcomes),
            }),
        )

    def _failed_from_exception(
        self,
        error: BaseException,
        request: UnderstandRequest,
        task: str,
        outcomes: Sequence[UnderstandInputOutcome],
    ) -> DomainResult[UnderstandOperationData]:
        classified = result_from_exception(error, logger=logger, operation=request.cleanup_source)
        return _understand_failure(task, outcomes, classified, requested_model=request.model)


def _prepare_input(
    raw_input: UnderstandInput,
    *,
    ordinal: int,
    seen_ids: set[str],
    requested_model: str | None,
    local_session: bool = False,
) -> tuple[UnderstandInputOutcome, _PreparedInput | None]:
    """Validate one typed input into an outcome plus its chat contribution."""

    kind_label = _kind_label(raw_input.kind)
    if not isinstance(raw_input.id, str):
        return _skipped_outcome(raw_input, "input id must be text."), None
    input_id = raw_input.id.strip()
    if not input_id:
        return _skipped_outcome(raw_input, "input id must not be blank."), None
    if not _valid_input_id(input_id) or contains_label_controls(raw_input.id):
        return _skipped_outcome(raw_input, "input id must be a bounded bracket-free UTF-8 label without controls."), None
    if input_id in seen_ids:
        return (
            _skipped_outcome(
                raw_input,
                f"duplicate input id {input_id!r}; ids must stay unique so outcomes keep one identity per input.",
            ),
            None,
        )
    if ordinal >= MAX_UNDERSTAND_INPUTS:
        return _skipped_outcome(raw_input, f"input limit exceeded (max {MAX_UNDERSTAND_INPUTS} inputs)."), None
    seen_ids.add(input_id)

    try:
        kind = UnderstandInputKind(raw_input.kind)
    except (TypeError, ValueError):
        return _skipped_outcome(raw_input, f"unsupported input kind {kind_label!r}."), None

    # Exactly one kind-appropriate supplied field. None, not a silently
    # discarded explicitly empty field, represents absence.
    if ((kind is UnderstandInputKind.TEXT and (raw_input.path is not None or raw_input.url is not None))
            or (kind is UnderstandInputKind.URL and (raw_input.path is not None or raw_input.text is not None))
            or (kind in {UnderstandInputKind.IMAGE, UnderstandInputKind.FILE} and (
                raw_input.text is not None or (raw_input.path is not None and raw_input.url is not None)))):
        return _skipped_outcome(raw_input, "conflicting payload fields for this input kind."), None
    if any(value is not None and not is_utf8_text(value) for value in (raw_input.path, raw_input.url, raw_input.text)):
        return _skipped_outcome(raw_input, "input payload must be valid UTF-8 text."), None
    path = raw_input.path or ""
    url = (raw_input.url or "").strip(" ")
    text = raw_input.text or ""

    if kind is UnderstandInputKind.TEXT:
        if not text.strip():
            return _skipped_outcome(raw_input, "text input must not be blank."), None
        return (
            _accepted_outcome(raw_input, input_id, kind_label, detail=""),
            _PreparedInput(
                input_id=input_id,
                reference=f"[{input_id}] text provided inline below",
                inline_text=text,
            ),
        )

    path_is_uri = looks_like_http_uri(path.strip(" "))
    if kind is UnderstandInputKind.URL or raw_input.url is not None or path_is_uri:
        location = url if kind is UnderstandInputKind.URL or raw_input.url is not None else path.strip(" ")
        if not is_http_url(location):
            return _skipped_outcome(raw_input, "remote input must be a credential-free absolute http(s) URL."), None
        if local_session:
            return _skipped_outcome(raw_input, "Remote URL inputs require single-turn ask-gemini; omit start_session and session_id."), None
        artifact_kind = ArtifactKind.WEBPAGE if kind is UnderstandInputKind.URL else _artifact_kind(kind)
        reference = (f"[{input_id}] url {location}" if kind is UnderstandInputKind.URL
                     else f"[{input_id}] {kind.value} at {location}")
        return (
            _accepted_outcome(raw_input, input_id, kind_label, detail=location,
                artifact=artifact_from_remote(
                    artifact_kind, location, title=urlsplit(location).netloc or None,
                    requested_backend=requested_model, verification_method="input_uri_provided",
                )),
            _PreparedInput(input_id=input_id, reference=f"{reference} (use the URL as the content source)"),
        )
    location = path
    if not location.strip():
        return _skipped_outcome(raw_input, f"{kind.value} input requires a path or url."), None

    try:
        valid, value = validate_local_file_path(
            location,
            allowed_extensions=IMAGE_ATTACHMENT_EXTENSIONS if kind is UnderstandInputKind.IMAGE else None,
            max_bytes=MAX_IMAGE_ATTACHMENT_BYTES if local_session or kind is UnderstandInputKind.IMAGE else None,
            preserve_whitespace=True,
        )
        if not valid:
            return _skipped_outcome(raw_input, f"local {kind.value} rejected: {value}"), None
        if _is_empty_local_file(value):
            return _skipped_outcome(raw_input, f"local {kind.value} is empty (0 bytes); provide a non-empty file."), None
        observation = AttachmentObservation.observe(value)
        artifact = artifact_from_local_path(
            _artifact_kind(kind), value, title=Path(value).name, requested_backend=requested_model,
        )
    except (OSError, ValueError, RuntimeError):
        return _skipped_outcome(raw_input, f"local {kind.value} could not be verified."), None
    if artifact.state is not ArtifactState.LOCAL or artifact.size_bytes != observation.size or not observation.matches():
        return _skipped_outcome(raw_input, f"local {kind.value} could not be verified as non-empty."), None
    return (
        _accepted_outcome(raw_input, input_id, kind_label, detail=value, artifact=artifact),
        _PreparedInput(
            input_id=input_id,
            reference=f"[{input_id}] {kind.value} attached to this message",
            file_path=value, observation=observation,
        ),
    )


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
    framed_inline = False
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
            framed = frame_inline_text(inline_text)
            framed_inline = framed_inline or framed != inline_text
            lines.append(framed)
            block_index += 1
    lines.append("")
    if framed_inline:
        lines.append("Decode each Literal text (JSON string) as the exact data for its marked input.")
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
        id=reportable_text(raw_input.id if raw_input.id.strip() and contains_label_controls(raw_input.id)
                           else raw_input.id.strip()) if isinstance(raw_input.id, str) else "",
        kind=_kind_label(raw_input.kind),
        outcome=UnderstandingOutcome.SKIPPED,
        detail=reportable_text(reason),
    )


def _valid_input_id(value: str) -> bool:
    return bool(value and len(value) <= MAX_INPUT_ID_LENGTH and "[" not in value and "]" not in value
                and not contains_label_controls(value))


_PLAIN_INPUT_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")


def input_id_label(value: str) -> str:
    """Keep exact ordinary labels copyable, invalid/formatting syntax literal."""
    if not _valid_input_id(value):
        return "(invalid id)" if value else "(missing id)"
    if _PLAIN_INPUT_LABEL.fullmatch(value):
        return value
    return literal_observed_label(value, limit=MAX_INPUT_ID_LENGTH, shortened=" … [id shortened]")


def input_detail_label(value: str) -> str:
    return literal_observed_label(value, limit=1024, shortened=" … [detail shortened]")


def _remote_source_role(outcome: UnderstandInputOutcome, evidence: ResponseEvidence) -> str | None:
    artifact = outcome.artifact
    if artifact is None or artifact.state is not ArtifactState.REMOTE:
        return None
    return next((source.role for source in evidence.sources
                 if source.url == artifact.uri and source.role in {"citation", "source_attribution"}), None)


def _remote_support(outcome: UnderstandInputOutcome, evidence: ResponseEvidence) -> bool:
    artifact = outcome.artifact
    return artifact is None or artifact.state is not ArtifactState.REMOTE or _remote_source_role(outcome, evidence) is not None


def _analysis_present(answer: str) -> bool:
    suffix = _suggestion_suffix_start(answer)
    return bool((answer if suffix is None else answer[:suffix]).strip())


def _with_final_outcomes(
    outcomes: Sequence[UnderstandInputOutcome], *, evidence: ResponseEvidence, complete: bool,
    submitted_count: int, allow_implicit: bool = True,
) -> tuple[UnderstandInputOutcome, ...]:
    """Bind observed markers only to identities included in the original request."""
    if not complete or not _analysis_present(evidence.answer):
        return tuple(outcomes)
    markers = observed_input_markers(evidence.answer, (
        outcome.id for outcome in outcomes if outcome.outcome is UnderstandingOutcome.ACCEPTED
    ))
    projected = []
    for outcome in outcomes:
        if outcome.outcome is not UnderstandingOutcome.ACCEPTED or not _remote_support(outcome, evidence):
            projected.append(outcome)
            continue
        span = markers.get(outcome.id)
        if span is not None:
            receipt = InputAcknowledgment("explicit_marker", span, _remote_source_role(outcome, evidence))
        elif submitted_count == 1 and allow_implicit:
            receipt = InputAcknowledgment("sole_submitted_input", source_role=_remote_source_role(outcome, evidence))
        else:
            projected.append(outcome)
            continue
        projected.append(replace(outcome, outcome=UnderstandingOutcome.ANALYZED, acknowledgment=receipt))
    return tuple(projected)


def project_input_acknowledgments(
    prepared: PreparedUnderstandInputs, outcomes: Sequence[UnderstandInputOutcome], *,
    evidence: ResponseEvidence, complete: bool, allow_implicit: bool = True,
) -> tuple[tuple[UnderstandInputOutcome, ...], tuple[DomainWarning, ...]]:
    final = _with_final_outcomes(outcomes, evidence=evidence, complete=complete,
                                 submitted_count=len(prepared.contributions), allow_implicit=allow_implicit)
    return final, _acknowledgment_warnings(final, evidence=evidence, complete=complete)


def _with_failed_outcomes(
    outcomes: Sequence[UnderstandInputOutcome],
) -> tuple[UnderstandInputOutcome, ...]:
    return tuple(
        replace(outcome, outcome=UnderstandingOutcome.FAILED, acknowledgment=None)
        if outcome.outcome is UnderstandingOutcome.ACCEPTED
        else outcome
        for outcome in outcomes
    )


def _skip_warnings(outcomes: Sequence[UnderstandInputOutcome]) -> tuple[DomainWarning, ...]:
    return tuple(
        DomainWarning(
            code="input_skipped",
            message=f"Input [{input_id_label(outcome.id)}] was skipped: {input_detail_label(outcome.detail)}",
            suggested_action="Fix or remove the skipped input and retry.",
        )
        for outcome in outcomes
        if outcome.outcome is UnderstandingOutcome.SKIPPED
    )


def _acknowledgment_warnings(
    outcomes: Sequence[UnderstandInputOutcome], *, evidence: ResponseEvidence, complete: bool,
) -> tuple[DomainWarning, ...]:
    warnings: list[DomainWarning] = []
    analysis_present = _analysis_present(evidence.answer)
    for outcome in outcomes:
        if outcome.outcome is not UnderstandingOutcome.ACCEPTED:
            continue
        label = input_id_label(outcome.id)
        if not _remote_support(outcome, evidence):
            warnings.append(DomainWarning(
                code="input_remote_access_unverified",
                message=f"Input [{label}] was referenced by URI, but matching reply-source evidence was not observed.",
                suggested_action="Provide the actual content or a local attachment if access matters.",
            ))
        elif complete and analysis_present:
            warnings.append(DomainWarning(
                code="input_acknowledgment_not_observed",
                message=f"Input [{label}] was included in the completed request; individual acknowledgment not observed in the analysis.",
                suggested_action="Ask for observations referencing each input by its [id]; do not infer individual analysis from literal labels.",
            ))
    if not complete or not analysis_present:
        warnings.append(DomainWarning(
            code="analysis_not_completed",
            message="A completed nonempty analysis was not observed; submitted inputs remain accepted.",
        ))
    return tuple(warnings)


def _operation_details(outcomes: Sequence[UnderstandInputOutcome]) -> dict[str, Any]:
    return {
        "service": "understanding",
        "accepted": sum(outcome.outcome is UnderstandingOutcome.ACCEPTED for outcome in outcomes),
        "analyzed": sum(outcome.outcome is UnderstandingOutcome.ANALYZED for outcome in outcomes),
        "skipped": sum(outcome.outcome is UnderstandingOutcome.SKIPPED for outcome in outcomes),
        "failed": sum(outcome.outcome is UnderstandingOutcome.FAILED for outcome in outcomes),
    }


def _understand_failure(
    task: str, outcomes: Sequence[UnderstandInputOutcome], original: DomainResult[Any],
    *, requested_model: str | None = None,
) -> DomainResult[UnderstandOperationData]:
    assert original.error is not None
    failed = _with_failed_outcomes(outcomes)
    chat_data = original.data if isinstance(original.data, ChatOperationData) else None
    return DomainResult(
        ok=False,
        data=UnderstandOperationData(
            task=task, inputs=failed, requested_model=original.meta.requested_backend or requested_model,
            effective_model=original.meta.effective_backend,
            lifecycle=chat_data.lifecycle if chat_data is not None else None,
            grounding_state=GroundingState.FAILED,
            observed_at=original.meta.observed_at,
        ),
        error=original.error,
        warnings=(*original.warnings, *_skip_warnings(failed)),
        meta=replace(original.meta, details={**original.meta.details, **_operation_details(failed)}),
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
    return kind.value if isinstance(kind, UnderstandInputKind) else reportable_text(kind) if isinstance(kind, str) else type(kind).__name__


def _artifact_kind(kind: UnderstandInputKind) -> ArtifactKind:
    if kind is UnderstandInputKind.IMAGE:
        return ArtifactKind.IMAGE
    return ArtifactKind.FILE


def _is_empty_local_file(path: str) -> bool:
    try:
        return Path(path).stat().st_size == 0
    except OSError:
        return False


@dataclass(frozen=True)
class SessionInputProjection:
    outcomes: tuple[UnderstandInputOutcome, ...]
    warnings: tuple[DomainWarning, ...]
    files_changed: bool = False

    @property
    def counts(self) -> dict[str, Any]:
        return {key: value for key, value in _operation_details(self.outcomes).items() if key != "service"}


def project_session_rejection(prepared: PreparedUnderstandInputs) -> SessionInputProjection:
    """A rejected whole turn did not submit any of its otherwise valid inputs."""
    outcomes = tuple(
        replace(outcome, outcome=UnderstandingOutcome.SKIPPED,
                detail="Session turn rejected before dispatch; input not sent.")
        if outcome.outcome is UnderstandingOutcome.ACCEPTED else outcome
        for outcome in prepared.outcomes
    )
    return SessionInputProjection(outcomes, _skip_warnings(outcomes))


def project_session_inputs(
    prepared: PreparedUnderstandInputs, *, evidence: ResponseEvidence | None,
    complete: bool = False, requested_model: str | None = None,
) -> SessionInputProjection:
    """Project only this turn's already prepared inputs; never dispatch/replay."""
    outcomes, changed = prepared.revalidated_outcomes()
    if requested_model is not None:
        outcomes = tuple(replace(outcome, artifact=replace(outcome.artifact, requested_backend=requested_model))
                         if outcome.artifact is not None else outcome for outcome in outcomes)
    if evidence is None:
        failed = _with_failed_outcomes(outcomes)
        return SessionInputProjection(failed, _skip_warnings(failed), changed)
    # A session reply can discuss prior turns. Require an explicit current
    # marker even when this turned request had one input.
    final, warnings = project_input_acknowledgments(
        prepared, outcomes, evidence=evidence, complete=complete, allow_implicit=False,
    )
    return SessionInputProjection(final, (*_skip_warnings(final), *warnings), changed)
