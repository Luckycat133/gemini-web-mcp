"""Deep Research report readback, saving, and progress observation for OperationService."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from gemini_web_core.domain.artifacts import ArtifactState
from gemini_web_core.domain.conversations import CleanupObservation, CleanupState
from gemini_web_core.domain.operations import InlineReportArtifact, OperationReadData
from gemini_web_core.domain.results import DomainErrorCode, DomainResult, DomainWarning, OperationState, result_from_exception
from gemini_web_core.infrastructure.operation_store import OperationRecord, OperationStore
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.services.deadlines import await_before_deadline
from .research_result_storage import (
    RESEARCH_REPORT_PREVIEW_CHARS,
    ResearchResultUnavailable,
    load_research_result,
)

logger = logging.getLogger(__name__)


def _account_mismatch() -> DomainResult[Any]:
    return DomainResult.failure(
        DomainErrorCode.CAPABILITY_UNAVAILABLE,
        "Operation account could not be verified.",
        verification_status="account_mismatch_or_unbound",
    )


def _has_report(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", "")
    return bool(getattr(document, "ready", False)) and isinstance(content, str) and bool(content.strip())


async def _research_running_observed(client: Any, chat_id: str) -> bool:
    if not callable(getattr(client, "_batch_execute", None)):
        return False
    try:
        contract = get_contract("research.chat_progress")
        response = await execute_contract(client, contract.key, chat_id=chat_id)
        envelope = parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
        if envelope.reject_code is not None:
            return False
        for body in envelope.bodies:
            result = parse_contract_body(contract, body)
            if result.status == "success" and result.value is True:
                return True
    except Exception:
        return False
    return False


class _OperationResearchMixin:
    store: OperationStore
    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    finalize_chat_cleanup: Callable[..., Awaitable[CleanupObservation]] | None

    if TYPE_CHECKING:
        def _research_access(self, record: OperationRecord) -> bool: ...
        async def save_report(
            self,
            record: OperationRecord,
            document: Any,
            *,
            include_report: bool = True,
            read_limit: int = 0,
        ) -> DomainResult[OperationReadData]: ...

    async def _read_research_status(self, record: OperationRecord) -> DomainResult[OperationReadData]:
        """Use only the evidenced progress projection; never fetch a report body."""
        try:
            await self.client_initializer()
            if not self._research_access(record):
                return _account_mismatch()
            running = await _research_running_observed(self.client_provider(), record.upstream_chat_id or "")
            if not self._research_access(record):
                return _account_mismatch()
            state = OperationState.RUNNING if running else OperationState.PARTIAL
            verification = "upstream_running_observed" if running else "progress_unverified"
            if running:
                self.store.update(
                    record.operation_id,
                    state="running",
                    phase="research_running_observed",
                    verification_status=verification,
                )
            from .background import worker_active

            data = OperationReadData(
                record.operation_id,
                record.operation,
                state,
                True,
                False,
                verification,
                worker_active=worker_active(record, now=self.store.clock()),
                upstream_chat_id=record.upstream_chat_id,
                upstream_operation_id=record.upstream_operation_id,
            )
            warnings = (
                ()
                if running
                else (
                    DomainWarning(
                        code="progress_unverified",
                        message="Research progress was not independently observed. Read the same operation result to recover a report; no generation was repeated.",
                    ),
                )
            )
            return DomainResult.success(data, operation_state=state, verification_status=verification, warnings=warnings)
        except Exception as error:
            if not self._research_access(record):
                return _account_mismatch()
            return result_from_exception(error, logger=logger, operation="research_status")

    def _report_partial(self, record: OperationRecord, reason: str) -> DomainResult[OperationReadData]:
        cleanup = (
            CleanupObservation(state=CleanupState(record.cleanup_state), upstream_chat_id=record.upstream_chat_id)
            if record.cleanup_state in {state.value for state in CleanupState}
            else None
        )
        data = OperationReadData(
            record.operation_id,
            record.operation,
            OperationState.PARTIAL,
            False,
            False,
            reason,
            cleanup=cleanup,
            upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id,
        )
        return DomainResult.success(
            data,
            operation_state=OperationState.PARTIAL,
            verification_status=reason,
            warnings=(
                DomainWarning(
                    code=reason,
                    message="The original saved report is unavailable or changed; no research was regenerated.",
                ),
            ),
        )

    async def _saved_report(
        self,
        record: OperationRecord,
        saved: tuple[Any, str | None],
        *,
        include_report: bool,
        read_limit: int = 0,
        client_ready: bool = False,
    ) -> DomainResult[OperationReadData]:
        artifact, full_text = saved
        warnings: list[DomainWarning] = []
        cleanup = (
            CleanupObservation(state=CleanupState(record.cleanup_state), upstream_chat_id=record.upstream_chat_id)
            if record.cleanup_state in {state.value for state in CleanupState}
            else None
        )
        removed = record.cleanup_state in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}
        reread_after_cleanup = False
        if include_report and not removed:
            if record.retain_chat:
                cleanup = CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=record.upstream_chat_id)
                self.store.update_cleanup(record.operation_id, cleanup.state.value)
                reread_after_cleanup = True
            elif self.finalize_chat_cleanup is None:
                warnings.append(DomainWarning(code="cleanup_unverified", message="Cleanup callback unavailable."))
            else:
                reread_after_cleanup = True
                try:
                    if not client_ready:
                        await await_before_deadline(self.client_initializer(), timeout=60)
                    if not self._research_access(record):
                        return _account_mismatch()
                    try:
                        verified = load_research_result(self.store, record, include_text=False)
                    except (ResearchResultUnavailable, OSError, UnicodeError):
                        if not self._research_access(record):
                            return _account_mismatch()
                        return self._report_partial(record, "research_artifact_unverified")
                    if verified is None:
                        return self._report_partial(record, "research_artifact_unverified")
                    self.store.release_cleanup(record.operation_id)
                    cleanup = await self.finalize_chat_cleanup(
                        record.upstream_chat_id,
                        retain_chat=False,
                        delete_after_seconds=record.delete_after_seconds,
                        source=record.operation,
                    )
                    if not self._research_access(record):
                        return _account_mismatch()
                    self.store.update_cleanup(record.operation_id, cleanup.state.value)
                    if cleanup.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.PENDING}:
                        warnings.append(
                            DomainWarning(
                                code="cleanup_pending" if cleanup.state is CleanupState.PENDING else "cleanup_failed",
                                message="Research chat cleanup has not been verified.",
                            )
                        )
                except Exception as error:
                    logger.warning("Research cleanup remains unverified error_type=%s", type(error).__name__)
                    warnings.append(
                        DomainWarning(code="cleanup_unverified", message="Research chat cleanup was not verified.")
                    )
        if not self._research_access(record):
            return _account_mismatch()
        if reread_after_cleanup:
            try:
                current = load_research_result(self.store, record, include_text=include_report)
                if current is None:
                    raise ResearchResultUnavailable("The saved report was not available.")
                artifact, full_text = current
            except (ResearchResultUnavailable, OSError, UnicodeError):
                if not self._research_access(record):
                    return _account_mismatch()
                return self._report_partial(record, "research_artifact_unverified")
        preview = full_text[:RESEARCH_REPORT_PREVIEW_CHARS] if full_text is not None and include_report else None
        inline = None
        if preview is not None:
            encoded = preview.encode("utf-8")
            inline = InlineReportArtifact(
                id="artifact_" + hashlib.sha256((artifact.id + preview).encode()).hexdigest()[:24],
                kind="report",
                mime_type="text/markdown",
                size_bytes=len(encoded),
                sha256=hashlib.sha256(encoded).hexdigest(),
            )
            if len(full_text or "") > len(preview):
                warnings.append(
                    DomainWarning(
                        code="report_preview_truncated",
                        message=f"The preview is limited to {RESEARCH_REPORT_PREVIEW_CHARS} characters; the full report is in its verified local artifact.",
                    )
                )
        data = OperationReadData(
            record.operation_id,
            record.operation,
            OperationState.COMPLETED,
            False,
            True,
            "research_artifact_verified",
            report=preview,
            artifact=inline,
            artifacts=(artifact,) if include_report else (),
            artifact_state=ArtifactState.LOCAL,
            read_window_limit=read_limit,
            cleanup=cleanup,
            upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id,
        )
        return DomainResult.success(data, verification_status=data.verification_status, warnings=tuple(warnings))

    async def _read_report(
        self,
        record: OperationRecord,
        *,
        include_report: bool,
    ) -> DomainResult[OperationReadData]:
        try:
            await self.client_initializer()
            if not self._research_access(record):
                return _account_mismatch()
            client = self.client_provider()
            response = await client.fetch_latest_chat_response(
                record.upstream_chat_id,
                limit=10,
                match=_has_report,
            )
            if not self._research_access(record):
                return _account_mismatch()
            read_limit = 10
            if not _has_report(response):
                read_limit = 100
                if not self._research_access(record):
                    return _account_mismatch()
                response = await client.fetch_latest_chat_response(
                    record.upstream_chat_id,
                    limit=read_limit,
                    match=_has_report,
                )
                if not self._research_access(record):
                    return _account_mismatch()
            document = getattr(response, "deep_research_document", None)
            available = _has_report(response)
            running = False
            if not available and record.state != OperationState.COMPLETED.value and record.upstream_chat_id:
                if not self._research_access(record):
                    return _account_mismatch()
                running = await _research_running_observed(client, record.upstream_chat_id)
                if not self._research_access(record):
                    return _account_mismatch()
            if available:
                if not include_report:
                    data = OperationReadData(
                        record.operation_id,
                        record.operation,
                        OperationState.COMPLETED,
                        True,
                        True,
                        "research_document_readback",
                        read_window_limit=read_limit,
                        upstream_chat_id=record.upstream_chat_id,
                        upstream_operation_id=record.upstream_operation_id,
                    )
                    return DomainResult.success(data, verification_status=data.verification_status)
                return await self.save_report(record, document, include_report=include_report, read_limit=read_limit)
            state = OperationState.RUNNING if running else OperationState.PARTIAL
            verification = (
                "report_observed"
                if available
                else "upstream_running_observed"
                if running
                else "readback_unverified"
                if response is None
                else "report_not_observed"
            )
            warnings: tuple[DomainWarning, ...] = ()
            if not available and not running:
                warnings = (
                    DomainWarning(
                        code="readback_unverified" if response is None else "report_not_in_read_window",
                        message=(
                            "The upstream client returned no verifiable response; this can mean empty history or a read failure."
                            if response is None
                            else "No ready report was found in the bounded recent-history window."
                        ),
                        suggested_action="Retry the same operation handle; do not start duplicate research.",
                    ),
                )
            if running:
                self.store.update(
                    record.operation_id,
                    state=state.value,
                    phase="report_observed" if available else "research_running_observed",
                    verification_status=verification,
                )
            if not self._research_access(record):
                return _account_mismatch()
            data = OperationReadData(
                operation_id=record.operation_id,
                operation=record.operation,
                state=state,
                continuation_possible=True,
                report_available=available,
                verification_status=verification,
                read_window_limit=read_limit,
                worker_active=bool(
                    record.worker_token
                    and record.heartbeat_at is not None
                    and self.store.clock() - record.heartbeat_at < 60
                ),
            )
            return DomainResult.success(data, operation_state=state, verification_status=verification, warnings=warnings)
        except Exception as error:
            if not self._research_access(record):
                return _account_mismatch()
            return result_from_exception(error, logger=logger, operation="operation_read")
