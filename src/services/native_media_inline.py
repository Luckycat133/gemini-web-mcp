"""Wait for one protected native media job through its original operation handle."""

from __future__ import annotations

import logging
import re
from typing import Any

from ..domain import (
    ArtifactState, DomainErrorCode, DomainResult, InlineMediaArtifactData, OperationState, result_from_exception,
)
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.domain.operations import LongOperationData, OperationReadData
from gemini_web_core.infrastructure.operation_store import OperationStore
from .operations import MAX_RESULT_WAIT_SECONDS, OperationService

logger = logging.getLogger(__name__)


InlineMediaData = InlineMediaArtifactData | LongOperationData | OperationReadData


def _with_data(result: DomainResult[Any], data: InlineMediaData | None) -> DomainResult[InlineMediaData]:
    return DomainResult(ok=result.ok, data=data, error=result.error, warnings=result.warnings, meta=result.meta)


async def submit_and_wait_native_media(
    request: dict[str, Any], *, operation: str,
) -> DomainResult[InlineMediaData]:
    from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
    from .background import submit_media

    owner = current_account_key()
    submission = await submit_media({
        **request,
        "output_dir": request.get("output_dir") or "generated_media",
        "web_media_transport": "native",
    }, operation=operation)
    accepted = submission.data
    if accepted is not None and not isinstance(accepted, LongOperationData):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The media acceptance could not be verified.")
    if not submission.ok or accepted is None or accepted.operation_id is None:
        return _with_data(submission, accepted)

    handle = accepted.operation_id
    if not isinstance(handle, str) or re.fullmatch(r"op_[0-9a-f]{32}", handle) is None:
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The media handle could not be verified.")

    def unverified() -> DomainResult[InlineMediaData]:
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED, "The original media operation could not be verified.",
            data=OperationReadData(handle, operation, OperationState.PARTIAL, accepted.continuation_possible,
                                   False, "native_result_unverified", media_type=accepted.media_type),
            operation_state=OperationState.PARTIAL, verification_status="native_result_unverified",
        )

    def same_account() -> bool:
        nonlocal owner
        current = current_account_key()
        if owner is None:
            owner = current
        return current == owner

    if (not same_account() or accepted.operation != operation or
            accepted.media_type is not None and accepted.media_type != request.get("media_type")):
        return unverified()
    try:
        # The worker owns cleanup. Observation windows do not limit generation.
        service = OperationService(OperationStore(), get_gemini_client, initialize_client)
        while True:
            if not same_account():
                return unverified()
            result = await service.get_result(handle, wait_seconds=MAX_RESULT_WAIT_SECONDS)
            data = result.data
            if not same_account():
                return unverified()
            if data is not None and (
                not isinstance(data, OperationReadData) or data.operation_id != handle
                or data.media_type is not None and accepted.media_type is not None and data.media_type != accepted.media_type
            ):
                return unverified()
            if data is None or not result.ok or data.verification_status != "wait_elapsed":
                break
    except Exception as error:
        result = result_from_exception(error, logger=logger, operation=operation)
        data = None

    if data is None:
        data = OperationReadData(handle, operation, result.meta.operation_state, accepted.continuation_possible,
                                 False, result.meta.verification_status, media_type=accepted.media_type)
    if not same_account():
        return unverified()
    if result.ok and data.artifact_state == ArtifactState.LOCAL and data.artifacts:
        if any(item.state != ArtifactState.LOCAL or (data.upstream_chat_id and item.source_chat_id
                and item.source_chat_id != data.upstream_chat_id) for item in data.artifacts):
            return unverified()
        artifact = data.artifacts[0]
        return _with_data(result, InlineMediaArtifactData(
            state=ArtifactState.LOCAL, artifacts=data.artifacts, requested_model=artifact.requested_backend,
            request_model=artifact.request_model, effective_backend=artifact.effective_backend,
            observed_backend=artifact.observed_backend, source_chat_id=artifact.source_chat_id,
            media_type=data.media_type, operation_id=handle, cleanup=data.cleanup,
        ))
    return _with_data(result, data)
