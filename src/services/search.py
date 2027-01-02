"""Shared grounded-search application service for assistance surfaces."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..domain import (
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    result_from_exception,
)
from .reply_collection import maybe_snapshot
# Re-export the existing in-process evidence names; callers continue importing
# them from search while the pure source/visible-answer contract has one owner.
from .source_evidence import (
    GroundingState as GroundingState, ObservedSource as ObservedSource, ResponseEvidence as ResponseEvidence,
    _classify_grounding as _classify_grounding, observed_sources_from_frames as observed_sources_from_frames,
    observed_sources_from_response as observed_sources_from_response,
    response_evidence as response_evidence, source_warnings as source_warnings,
)
from .artifacts import observed_backend_from_response
from .chat import ChatOperationData, ChatRequest, ChatService
from gemini_web_core.services.model_policy import ModelSelection

logger = logging.getLogger(__name__)

SEARCH_CLEANUP_SOURCE = "gemini_search"
# Distinct from SEARCH_CLEANUP_SOURCE: this label identifies the failed search
# execution in exception logs instead of reusing the remote-cleanup source name.
SEARCH_EXCEPTION_OPERATION = "gemini_search_execution"
DEFAULT_MAX_RESULTS = 8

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
    observed_retrieved_only_count: int | None = None


class SearchService:
    """Own grounded-search composition below the MCP presentation layers.

    The service reuses the shared :class:`~src.services.chat.ChatService` for
    request construction, execution, and cleanup scheduling, then derives the
    grounding contract from what the upstream response actually observed:
    ``grounded`` only for a selected visible answer with a supporting observed
    citation or exact attribution. Links written in model prose are not retrieval
    evidence. Otherwise use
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
        response = chat_data.reply
        if response is None:
            return _search_failure(request, invalid_reply_result(chat_result))
        evidence = response_evidence(chat_data.reply_frames, response, answer_override=chat_data.answer_text,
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
        warnings.extend(source_warnings(observed))
        return DomainResult(
            ok=True,
            data=SearchOperationData(
                query=query,
                grounding_state=grounding_state,
                answer=evidence.answer,
                sources=sources,
                observed_at=evidence.observed_at,
                observed_source_count=evidence.observed_source_count,
                observed_retrieved_only_count=evidence.observed_retrieved_only_count,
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


def reply_shape_valid(response: Any) -> bool:
    """Check the same exact selected reply used for answers and sources."""
    return maybe_snapshot(response) is not None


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
