"""Artifact state classification and DomainResult builders."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from ..domain import (
    Artifact,
    ArtifactResultData,
    ArtifactState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    result_from_exception,
)


def classify_artifact_state(
    response: Any,
    artifacts: Sequence[Artifact],
) -> ArtifactState:
    if any(artifact.state == ArtifactState.LOCAL for artifact in artifacts):
        return ArtifactState.LOCAL
    if any(artifact.state == ArtifactState.REMOTE for artifact in artifacts):
        return ArtifactState.REMOTE
    if is_response_queued(response):
        return ArtifactState.QUEUED
    if artifacts and all(artifact.state == ArtifactState.FAILED for artifact in artifacts):
        return ArtifactState.FAILED
    return ArtifactState.EMPTY


def is_response_queued(response: Any) -> bool:
    if getattr(response, "queued", False) is True:
        return True
    for name in ("operation_state", "status", "state"):
        value = getattr(response, name, None)
        if isinstance(value, str) and value.strip().lower() in {
            "accepted",
            "pending",
            "processing",
            "queued",
            "running",
        }:
            return True
    return False


def artifact_result(
    data: ArtifactResultData,
    *,
    save_failures: Sequence[str] = (),
    empty_suggested_action: str | None = None,
    empty_retryable: bool = True,
) -> DomainResult[ArtifactResultData]:
    details = {
        "artifact_state": data.state.value,
        "artifact_count": len(data.artifacts),
        "input_artifact_count": len(data.input_artifacts),
        "save_failure_count": len(save_failures),
        "request_model": data.request_model,
        "observed_backend": data.observed_backend,
    }
    if data.state == ArtifactState.EMPTY:
        return DomainResult.failure(
            DomainErrorCode.ARTIFACT_NOT_RETURNED,
            "The upstream response did not include a usable artifact.",
            data=data,
            retryable=empty_retryable,
            suggested_action=empty_suggested_action or "Retry with a clearer prompt or inspect the upstream chat later.",
            requested_backend=data.requested_model,
            effective_backend=data.effective_backend,
            verification_status="artifact_absent",
            details=details,
        )
    if data.state == ArtifactState.FAILED:
        code = DomainErrorCode.ARTIFACT_SAVE_FAILED if save_failures else DomainErrorCode.VERIFICATION_FAILED
        return DomainResult.failure(
            code,
            "The artifact could not be saved or verified.",
            data=data,
            retryable=True,
            suggested_action="Retry with another output directory and inspect server diagnostics.",
            requested_backend=data.requested_model,
            effective_backend=data.effective_backend,
            verification_status="artifact_verification_failed",
            details=details,
        )
    if data.state == ArtifactState.QUEUED:
        return DomainResult.success(
            data,
            operation_state=OperationState.QUEUED,
            requested_backend=data.requested_model,
            effective_backend=data.effective_backend,
            verification_status="upstream_queued",
            details=details,
        )

    failed_count = sum(artifact.state == ArtifactState.FAILED for artifact in (*data.input_artifacts, *data.artifacts))
    warnings: tuple[DomainWarning, ...] = ()
    operation_state = OperationState.COMPLETED
    if failed_count or save_failures:
        operation_state = OperationState.PARTIAL
        warnings = (
            DomainWarning(
                code="ARTIFACT_SAVE_PARTIAL",
                message="At least one artifact location could not be saved or verified.",
                suggested_action="Use a verified remote URI or retry the local save.",
            ),
        )
    if any(artifact.state == ArtifactState.LOCAL for artifact in data.artifacts):
        verification_status = "artifact_saved_and_verified"
    elif any(artifact.state == ArtifactState.LOCAL for artifact in data.input_artifacts):
        verification_status = "input_artifact_verified"
    else:
        verification_status = "remote_uri_observed_unverified"
    return DomainResult.success(
        data,
        operation_state=operation_state,
        warnings=warnings,
        requested_backend=data.requested_model,
        effective_backend=data.effective_backend,
        verification_status=verification_status,
        details=details,
    )


def artifact_exception_result(
    error: BaseException,
    data: ArtifactResultData,
    *,
    logger: logging.Logger,
    operation: str,
) -> DomainResult[ArtifactResultData]:
    classified = result_from_exception(error, logger=logger, operation=operation)
    return DomainResult(
        ok=False,
        data=data,
        error=classified.error,
        warnings=classified.warnings,
        meta=replace(
            classified.meta,
            requested_backend=data.requested_model,
            effective_backend=data.effective_backend,
            details={
                **classified.meta.details,
                "artifact_state": data.state.value,
                "artifact_count": len(data.artifacts),
                "input_artifact_count": len(data.input_artifacts),
                "request_model": data.request_model,
                "observed_backend": data.observed_backend,
            },
        ),
    )


def artifact_save_failure_result(
    error: BaseException,
    data: ArtifactResultData,
    *,
    logger: logging.Logger,
    operation: str,
) -> DomainResult[ArtifactResultData]:
    """Log a write exception while exposing a stable artifact-specific error."""
    classified = result_from_exception(error, logger=logger, operation=operation)
    diagnostic_id = classified.meta.diagnostic_id
    return DomainResult.failure(
        DomainErrorCode.ARTIFACT_SAVE_FAILED,
        "The artifact could not be written to local storage.",
        data=data,
        retryable=True,
        suggested_action="Check the output directory permissions and available space, then retry.",
        request_id=classified.meta.request_id,
        diagnostic_id=diagnostic_id,
        requested_backend=data.requested_model,
        effective_backend=data.effective_backend,
        verification_status="artifact_write_failed",
        details={
            **classified.meta.details,
            "artifact_state": data.state.value,
            "artifact_count": len(data.artifacts),
            "input_artifact_count": len(data.input_artifacts),
            "save_failure_count": 1,
            "request_model": data.request_model,
            "observed_backend": data.observed_backend,
        },
    )


def _state_rank(state: ArtifactState) -> int:
    return {
        ArtifactState.FAILED: 0,
        ArtifactState.EMPTY: 0,
        ArtifactState.QUEUED: 1,
        ArtifactState.REMOTE: 2,
        ArtifactState.LOCAL: 3,
    }[state]
