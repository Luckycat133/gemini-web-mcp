"""Shared mixed-input understanding application service for assistance surfaces."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from gemini_web_core.constants import is_generation_failure_reply
from ..domain import (
    DomainErrorCode,
    DomainResult,
    result_from_exception,
)
from .artifacts import observed_backend_from_response
from .chat import ChatRequest, ChatService
from .understanding_inputs import (
    MAX_UNDERSTAND_INPUTS as MAX_UNDERSTAND_INPUTS,
    UnderstandInput as UnderstandInput,
    UnderstandInputKind as UnderstandInputKind,
    UnderstandInputOutcome as UnderstandInputOutcome,
    UnderstandOperationData as UnderstandOperationData,
    UnderstandingOutcome as UnderstandingOutcome,
    _PreparedInput as _PreparedInput,
    _accepted_outcome as _accepted_outcome,
    _acknowledgment_warnings as _acknowledgment_warnings,
    _artifact_kind as _artifact_kind,
    _compose_understand_message as _compose_understand_message,
    _input_rejected as _input_rejected,
    _is_empty_local_file as _is_empty_local_file,
    _is_http_url as _is_http_url,
    _kind_label as _kind_label,
    _operation_details as _operation_details,
    _prepare_input as _prepare_input,
    _response_text as _response_text,
    _skip_warnings as _skip_warnings,
    _skipped_outcome as _skipped_outcome,
    _understand_failure as _understand_failure,
    _with_failed_outcomes as _with_failed_outcomes,
    _with_final_outcomes as _with_final_outcomes,
)

logger = logging.getLogger(__name__)

UNDERSTAND_CLEANUP_SOURCE = "gemini_understand"
UNDERSTAND_IMAGE_CLEANUP_SOURCE = "gemini_understand_image"
DEFAULT_UNDERSTAND_IMAGE_TASK = "Describe what this image shows and call out anything noteworthy."
DEFAULT_IMAGE_INPUT_ID = "image"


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


class UnderstandService:
    """Own mixed-input understanding composition below the MCP presentation layers."""

    def __init__(self, chat_service: ChatService):
        self._chat_service = chat_service

    async def understand_image(self, request: UnderstandImageRequest) -> DomainResult[UnderstandOperationData]:
        image = request.image.strip()
        if not image:
            return _input_rejected("image must not be blank.")
        single_input = (
            UnderstandInput(id=DEFAULT_IMAGE_INPUT_ID, kind=UnderstandInputKind.IMAGE, url=image)
            if _is_http_url(image)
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
        task = request.task.strip()
        if not task:
            return _input_rejected("task must not be blank.")
        if not request.inputs:
            return _input_rejected("inputs must not be empty.")

        outcomes: list[UnderstandInputOutcome] = []
        prepared: list[_PreparedInput] = []
        seen_ids: set[str] = set()
        for index, raw_input in enumerate(request.inputs):
            outcome, contribution = _prepare_input(
                raw_input,
                ordinal=index,
                seen_ids=seen_ids,
                requested_model=request.model,
            )
            outcomes.append(outcome)
            if contribution is not None:
                prepared.append(contribution)

        if not prepared:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "No usable inputs were provided; every input was skipped.",
                data=UnderstandOperationData(task=task, inputs=tuple(outcomes), requested_model=request.model),
                suggested_action="Fix the reported inputs (paths, URLs, or text) and retry.",
                verification_status="input_rejected",
                details=_operation_details(outcomes),
            )

        try:
            chat_result = await self._chat_service.generate(
                ChatRequest(
                    message=_compose_understand_message(task, prepared),
                    model=request.model,
                    thinking_level=request.thinking_level,
                    files=tuple(item.file_path for item in prepared if item.file_path is not None),
                    cleanup_source=request.cleanup_source,
                    retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    include_gem_argument=False,
                    include_temporary_argument=False,
                )
            )
        except Exception as error:
            return self._failed_from_exception(error, request, task, outcomes)

        if not chat_result.ok:
            failure = chat_result.error
            assert failure is not None
            return _understand_failure(
                task,
                outcomes,
                failure.code,
                failure.message,
                requested_model=request.model,
                retryable=failure.retryable,
                suggested_action=failure.suggested_action,
                operation_state=chat_result.meta.operation_state,
                request_id=chat_result.meta.request_id,
                diagnostic_id=chat_result.meta.diagnostic_id,
                verification_status=chat_result.meta.verification_status,
                lifecycle=chat_result.data.lifecycle if chat_result.data is not None else None,
            )

        chat_data = chat_result.data
        assert chat_data is not None
        analysis = _response_text(chat_data.response).strip()
        if is_generation_failure_reply(analysis):
            return _understand_failure(
                task,
                outcomes,
                DomainErrorCode.UPSTREAM_REJECTED,
                "Gemini did not analyze the submitted inputs.",
                requested_model=chat_data.requested_model,
                request_id=chat_result.meta.request_id,
                verification_status="upstream_analysis_failure_observed",
                lifecycle=chat_data.lifecycle,
            )
        final_outcomes = _with_final_outcomes(outcomes, analysis=analysis)
        warnings = _skip_warnings(final_outcomes)
        if analysis:
            warnings += _acknowledgment_warnings(final_outcomes)
        return DomainResult.success(
            UnderstandOperationData(
                task=task,
                analysis=analysis,
                inputs=final_outcomes,
                requested_model=chat_data.requested_model,
                effective_model=chat_data.effective_model,
                observed_backend=observed_backend_from_response(chat_data.response),
                lifecycle=chat_data.lifecycle,
            ),
            warnings=warnings,
            request_id=chat_result.meta.request_id,
            requested_backend=chat_data.requested_model,
            effective_backend=chat_data.effective_model,
            verification_status=chat_result.meta.verification_status,
            details=_operation_details(final_outcomes),
        )

    def _failed_from_exception(
        self,
        error: BaseException,
        request: UnderstandRequest,
        task: str,
        outcomes: Sequence[UnderstandInputOutcome],
    ) -> DomainResult[UnderstandOperationData]:
        classified = result_from_exception(error, logger=logger, operation=request.cleanup_source)
        failure = classified.error
        assert failure is not None
        return _understand_failure(
            task,
            outcomes,
            failure.code,
            failure.message,
            requested_model=request.model,
            retryable=failure.retryable,
            suggested_action=failure.suggested_action,
            operation_state=classified.meta.operation_state,
            request_id=classified.meta.request_id,
            diagnostic_id=classified.meta.diagnostic_id,
            verification_status=classified.meta.verification_status,
        )
