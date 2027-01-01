"""Shared grounded-search application service for assistance surfaces."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

from ..domain import (
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    result_from_exception,
)
from gemini_web_core.infrastructure.rpc_parsers import CandidateSourceEvidence, attribution_matches_answer
from .artifacts import observed_backend_from_response
from .chat import ChatOperationData, ChatRequest, ChatService
from .web_urls import is_http_url
from gemini_web_core.services.model_policy import ModelSelection

logger = logging.getLogger(__name__)

SEARCH_CLEANUP_SOURCE = "gemini_search"
# Distinct from SEARCH_CLEANUP_SOURCE: this label identifies the failed search
# execution in exception logs instead of reusing the remote-cleanup source name.
SEARCH_EXCEPTION_OPERATION = "gemini_search_execution"
DEFAULT_MAX_RESULTS = 8

# Interactive suggestions are not part of the compact visible answer.
_TRAILING_FOLLOW_UPS = re.compile(r'(?:\s*<FollowUp label="[^"]*" query="[^"]*"\s*/>)+\s*$')


class GroundingState(str, Enum):
    """Truthful grounding classification for one search result.

    ``GROUNDED`` requires observed source evidence. A model answer without
    evidence is ``ANSWER_ONLY`` and must never be labeled grounded.
    """

    GROUNDED = "grounded"
    ANSWER_ONLY = "answer_only"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True)
class ObservedSource:
    """A source URL with its observed attribution or retrieval evidence role."""

    url: str
    title: str | None = None
    role: str = "citation"


@dataclass(frozen=True)
class SearchRequest:
    query: str
    recency: str | None = None
    domains: tuple[str, ...] = ()
    language: str | None = None
    max_results: int = DEFAULT_MAX_RESULTS
    model: str = "flash"
    thinking_level: str = "standard"


@dataclass(frozen=True)
class SearchOperationData:
    query: str
    grounding_state: GroundingState
    answer: str = ""
    sources: tuple[ObservedSource, ...] = ()
    observed_at: str | None = None
    observed_source_count: int | None = None
    requested_model: str | None = None
    effective_model: str | None = None
    observed_backend: str | None = None
    lifecycle: ConversationLifecycleMetadata | None = None
    model_selection: ModelSelection | None = None


@dataclass(frozen=True)
class ResponseEvidence:
    answer: str
    grounding_state: GroundingState
    sources: tuple[ObservedSource, ...]
    observed_source_count: int
    observed_at: str | None


def response_evidence(
    responses: Sequence[Any], response: Any, *, stream_text: str = "",
    observed_at: str | None = None, strip_followups: bool = False,
) -> ResponseEvidence:
    """Use the same selected reply for visible answer and source evidence."""
    if not reply_shape_valid(response):
        return ResponseEvidence("", GroundingState.UNAVAILABLE, (), 0, observed_at)
    final_text = _answer_text(response)
    answer = final_text if final_text.strip() else stream_text
    if strip_followups:
        answer = _TRAILING_FOLLOW_UPS.sub("", answer)
    sources = observed_sources_from_frames(responses, response, final_answer=answer)
    answer = answer.strip()
    return ResponseEvidence(answer, _classify_grounding(answer, sources), sources, len(sources), observed_at)


def source_warnings(sources: Sequence[ObservedSource]) -> tuple[DomainWarning, ...]:
    if any(source.role == "retrieved_only" for source in sources):
        return (DomainWarning(
            code="retrieved_sources_unverified",
            message="Retrieved sources were observed, but their support for the answer is unverified.",
        ),)
    return ()


class SearchService:
    """Own grounded-search composition below the MCP presentation layers.

    The service reuses the shared :class:`~src.services.chat.ChatService` for
    request construction, execution, and cleanup scheduling, then derives the
    grounding contract from what the upstream response actually observed:
    ``grounded`` only when at least one structured citation URL was observed.
    Links written in model prose are not retrieval evidence. Otherwise use
    ``answer_only`` for prose, ``unavailable`` for an empty answer, and
    ``failed`` when the attempted search errored.
    """

    def __init__(self, chat_service: ChatService):
        self._chat_service = chat_service

    async def search(self, request: SearchRequest) -> DomainResult[SearchOperationData]:
        query = request.query.strip()
        if not query:
            return _input_rejected("query must not be blank.")
        if type(request.max_results) is not int or request.max_results < 1:
            return _input_rejected("max_results must be a positive integer.")

        domains = _normalize_domains(request.domains)
        try:
            chat_result = await self._chat_service.generate_stream(
                ChatRequest(
                    message=_compose_search_message(query, request, domains),
                    model=request.model,
                    thinking_level=request.thinking_level,
                    cleanup_source=SEARCH_CLEANUP_SOURCE,
                    include_gem_argument=False,
                    include_temporary_argument=False,
                )
            )
        except Exception as error:
            return self._failed_from_exception(error, request)

        if not chat_result.ok:
            return _search_failure(request, chat_result)

        chat_data = chat_result.data
        assert chat_data is not None
        response = chat_data.response
        if not reply_shape_valid(response):
            return _search_failure(request, invalid_reply_result(chat_result))
        evidence = response_evidence(chat_data.responses, response, stream_text=chat_data.stream_text,
                                     observed_at=chat_result.meta.observed_at)
        # Keep upstream source order within each class. A short result must
        # not hide every supporting source behind earlier retrieved-only URLs.
        observed = evidence.sources
        ordered = tuple(source for source in observed if source.role != "retrieved_only") + tuple(
            source for source in observed if source.role == "retrieved_only"
        )
        sources = ordered[: request.max_results]
        warnings: list[DomainWarning] = list(chat_result.warnings)
        if len(observed) > len(sources):
            warnings.append(
                DomainWarning(
                    code="sources_truncated",
                    message=(
                        f"Observed {len(observed)} sources; returning {len(sources)} "
                        f"(max_results={request.max_results})."
                    ),
                    suggested_action="Increase max_results to see the remaining sources.",
                )
            )
        grounding_state = _classify_grounding(evidence.answer, sources)
        warnings.extend(source_warnings(sources))
        return DomainResult(
            ok=True,
            data=SearchOperationData(
                query=query,
                grounding_state=grounding_state,
                answer=evidence.answer,
                sources=sources,
                observed_at=evidence.observed_at,
                observed_source_count=evidence.observed_source_count,
                requested_model=chat_data.requested_model,
                effective_model=chat_data.effective_model,
                observed_backend=observed_backend_from_response(response),
                lifecycle=chat_data.lifecycle,
                model_selection=chat_data.model_selection,
            ),
            error=None,
            warnings=tuple(warnings),
            meta=replace(chat_result.meta, details={
                **{key: value for key, value in chat_result.meta.details.items() if key not in {"service", "lifecycle"}},
                "service": "search", "grounding_state": grounding_state.value,
            }),
        )

    def _failed_from_exception(
        self,
        error: BaseException,
        request: SearchRequest,
    ) -> DomainResult[SearchOperationData]:
        classified = result_from_exception(error, logger=logger, operation=SEARCH_EXCEPTION_OPERATION)
        return _search_failure(request, classified)


def _field(value: Any, name: str, default: Any = None) -> Any:
    """SDK selected-candidate properties may raise on changed DTO shapes."""
    try:
        return getattr(value, name, default)
    except (AttributeError, IndexError, TypeError, ValueError):
        return default


def _sequence(value: Any) -> Sequence[Any]:
    return value if isinstance(value, (tuple, list)) else ()


def _selected_candidate(response: Any) -> Any:
    candidates = _sequence(_field(response, "candidates"))
    chosen = _field(response, "chosen", 0)
    return candidates[chosen] if type(chosen) is int and 0 <= chosen < len(candidates) else None


def _canonical_id(value: Any) -> str | None:
    return value if (isinstance(value, str) and value
                     and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)) else None


def reply_shape_valid(response: Any) -> bool:
    """Reject an invalid selected candidate or contradictory conversation DTO."""
    if response is None:
        return False
    candidates = _field(response, "candidates")
    if candidates is not None:
        selected = _selected_candidate(response)
        if selected is None:
            return False
        explicit_rcid = _field(response, "rcid")
        if explicit_rcid is not None and explicit_rcid != _field(selected, "rcid"):
            return False
    metadata = _sequence(_field(response, "metadata"))
    explicit_cid = _field(response, "cid")
    if explicit_cid and metadata and metadata[0] and explicit_cid != metadata[0]:
        return False
    return True


_EVIDENCE_STRENGTH = {"retrieved_only": 0, "source_attribution": 1, "citation": 2}


def _merge_source(sources: dict[str, ObservedSource], source: ObservedSource) -> None:
    current = sources.get(source.url)
    if current is None or _EVIDENCE_STRENGTH[source.role] > _EVIDENCE_STRENGTH[current.role]:
        sources[source.url] = source


def observed_sources_from_response(response: Any, *, final_answer: str | None = None) -> tuple[ObservedSource, ...]:
    """Collect only valid selected-candidate sources, with truthful support."""
    if not reply_shape_valid(response):
        return ()
    sources: dict[str, ObservedSource] = {}
    current_answer = _answer_text(response)
    target_answer = current_answer if final_answer is None else final_answer
    # The SDK exposes ordinary citations without an answer span. An early
    # citation can support the unchanged text prefix, but not an answer that
    # has subsequently been rewritten. A source without text remains retrieval
    # evidence, not proof it supported the returned answer.
    prefix = _TRAILING_FOLLOW_UPS.sub("", current_answer).strip()
    target = _TRAILING_FOLLOW_UPS.sub("", target_answer).strip()
    unchanged = bool(prefix and (target == prefix or
        (target.startswith(prefix) and len(target) > len(prefix) and target[len(prefix)].isspace())))
    citation_role = "citation" if unchanged else "retrieved_only"
    selected = _selected_candidate(response)
    citation_owner = selected if selected is not None else response
    for citation in _sequence(_field(citation_owner, "citations")):
        raw_url = _citation_field(citation, "url")
        url = raw_url.strip(" ") if isinstance(raw_url, str) else ""
        if not is_http_url(url):
            continue
        title = _citation_field(citation, "title")
        title_text = title.strip() if isinstance(title, str) else ""
        _merge_source(sources, ObservedSource(url=url, title=title_text or None, role=citation_role))

    if selected is not None:
        for item in _sequence(_field(selected, "_retrieved_sources")):
            if not isinstance(item, CandidateSourceEvidence) or not is_http_url(item.url):
                continue
            verified = attribution_matches_answer(item, current_answer) and attribution_matches_answer(item, target_answer)
            role = "source_attribution" if verified else "retrieved_only"
            _merge_source(sources, ObservedSource(url=item.url, title=item.title, role=role))
    return tuple(sources.values())


def observed_sources_from_frames(
    responses: Sequence[Any], final_response: Any, *, final_answer: str | None = None,
) -> tuple[ObservedSource, ...]:
    """Preserve sources only from the exact selected conversation/turn/candidate."""
    answer = _answer_text(final_response) if final_answer is None else final_answer
    if not reply_shape_valid(final_response):
        return ()
    anchor = _reply_identity(final_response)
    if anchor is None:
        return observed_sources_from_response(final_response, final_answer=answer)
    sources: dict[str, ObservedSource] = {}
    for frame in (*responses, final_response):
        if _reply_identity(frame) != anchor:
            continue
        for source in observed_sources_from_response(frame, final_answer=answer):
            _merge_source(sources, source)
    return tuple(sources.values())


def _reply_identity(response: Any) -> tuple[str, str, str] | None:
    if not reply_shape_valid(response):
        return None
    metadata = _sequence(_field(response, "metadata"))
    if len(metadata) < 2:
        return None
    cid, rid = (_canonical_id(value) for value in metadata[:2])
    selected = _selected_candidate(response)
    rcid = _canonical_id(_field(selected, "rcid") if selected is not None else _field(response, "rcid"))
    return (cid, rid, rcid) if cid and rid and rcid else None


def _classify_grounding(answer: str, sources: Sequence[ObservedSource]) -> GroundingState:
    if not answer.strip():
        return GroundingState.UNAVAILABLE
    if any(source.role in {"citation", "source_attribution"} for source in sources):
        return GroundingState.GROUNDED
    return GroundingState.ANSWER_ONLY


def _compose_search_message(query: str, request: SearchRequest, domains: Sequence[str]) -> str:
    lines = [
        "Search the web for current information and answer the question below.",
        "Cite every source you relied on so each claim can be checked.",
        "",
        f"Question: {query}",
    ]
    constraints: list[str] = []
    recency = (request.recency or "").strip()
    if recency:
        constraints.append(f"Recency: prefer sources from the last {recency}.")
    if domains:
        constraints.append(f"Preferred source domains: {', '.join(domains)}.")
    language = (request.language or "").strip()
    if language:
        constraints.append(f"Answer language: {language}.")
    if constraints:
        lines.append("")
        lines.extend(constraints)
    return "\n".join(lines)


def _normalize_domains(domains: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for domain in domains:
        value = str(domain).strip().lower()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return tuple(normalized)


def _answer_text(response: Any) -> str:
    if not reply_shape_valid(response):
        return ""
    selected = _selected_candidate(response)
    text = _field(selected if selected is not None else response, "text", "")
    return text if isinstance(text, str) else ""


def _citation_field(citation: Any, name: str) -> Any:
    if isinstance(citation, Mapping):
        return citation.get(name)
    return _field(citation, name)


def invalid_reply_result(original: DomainResult[ChatOperationData]) -> DomainResult[ChatOperationData]:
    """No content or backend artifacts may escape an inconsistent selected reply."""
    failed: DomainResult[ChatOperationData] = DomainResult.failure(
        DomainErrorCode.UPSTREAM_CHANGED, "Gemini returned an inconsistent selected reply.",
        request_id=original.meta.request_id, requested_backend=original.meta.requested_backend,
        effective_backend=original.meta.effective_backend, warnings=original.warnings,
        verification_status="upstream_response_identity_mismatch",
    )
    return replace(failed, meta=replace(failed.meta, observed_at=original.meta.observed_at))


def _input_rejected(message: str) -> DomainResult[SearchOperationData]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
        details={"service": "search"},
    )


def _search_failure(request: SearchRequest, original: DomainResult[ChatOperationData] | DomainResult[Any]) -> DomainResult[SearchOperationData]:
    """Project the failure without discarding its original timing or warnings."""
    assert original.error is not None
    chat_data = original.data if isinstance(original.data, ChatOperationData) else None
    return DomainResult(
        ok=False,
        data=SearchOperationData(
            query=request.query.strip(), grounding_state=GroundingState.FAILED,
            requested_model=original.meta.requested_backend or request.model,
            effective_model=original.meta.effective_backend,
            lifecycle=chat_data.lifecycle if chat_data is not None else None,
            model_selection=chat_data.model_selection if chat_data is not None else None,
        ),
        error=original.error,
        warnings=original.warnings,
        meta=replace(original.meta, details={
            **original.meta.details, "service": "search", "grounding_state": GroundingState.FAILED.value,
        }),
    )
