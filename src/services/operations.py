"""Explicit long-operation recovery without replaying remote work."""

from __future__ import annotations

import logging
import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from gemini_web_core.domain.artifacts import ArtifactState
from gemini_web_core.domain.conversations import CleanupObservation, CleanupState
from gemini_web_core.domain.operations import InlineReportArtifact, OperationReadData, operation_failure_code
from gemini_web_core.domain.results import DomainErrorCode, DomainResult, DomainWarning, OperationState, result_from_exception
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS, OperationRecord, OperationStore
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from ..domain.operation_text import bind_saved_text_preview
from .media_cleanup import has_verified_owned_cleanup
from .media_storage import media_artifact_signature, read_verified_media_artifacts
from .research_result_storage import (
    RESEARCH_OPERATIONS, RESEARCH_REPORT_PREVIEW_CHARS, ResearchResultUnavailable, load_research_result,
    recover_research_result, save_research_result,
)
from gemini_web_core.services.deadlines import await_before_deadline

logger = logging.getLogger(__name__)
MAX_RESULT_WAIT_SECONDS = 300
_TASK_INPUT_PHASES = frozenset({
    "task_input_required", "task_plan_review_required", "task_setup_required", "task_setup_input_required",
})


def _next_wait_poll_seconds(elapsed: float) -> float:
    """Poll local SQLite faster for early finishes/fast-fails, then taper smoothly."""
    if elapsed < 10.0:
        return 0.5
    if elapsed < 30.0:
        return 1.0
    return 2.0


def _account_mismatch() -> DomainResult[Any]:
    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                verification_status="account_mismatch_or_unbound")


def _observe_owned_cleanup(record: OperationRecord) -> OperationRecord:
    """Read the verified cleanup ledger when a separate process deleted the chat."""
    if (record.cleanup_state not in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}
            and has_verified_owned_cleanup(record)):
        return replace(record, cleanup_state=CleanupState.COMPLETED.value)
    return record


class OperationService:
    """Read one saved research operation using its opaque, explicit handle."""

    def __init__(
        self,
        store: OperationStore,
        client_provider: Callable[[], Any],
        client_initializer: Callable[[], Awaitable[Any]],
        finalize_chat_cleanup: Callable[..., Awaitable[CleanupObservation]] | None = None,
        *, worker_token: str | None = None,
    ):
        self.store = store
        self.client_provider = client_provider
        self.client_initializer = client_initializer
        self.finalize_chat_cleanup = finalize_chat_cleanup
        self.worker_token = worker_token

    def _research_access(self, record: OperationRecord) -> bool:
        from .research import research_scope_current
        return research_scope_current(self.store, record, self.worker_token)

    def _terminal_research_result(self, record: OperationRecord) -> DomainResult[OperationReadData] | None:
        """A definitive stop is not a reason to inspect private chat history."""
        if record.state not in {"failed", "cancelled", "unavailable"}:
            return None
        cleanup = (CleanupObservation(state=CleanupState(record.cleanup_state), upstream_chat_id=record.upstream_chat_id)
                   if record.cleanup_state in {state.value for state in CleanupState} else None)
        data = OperationReadData(
            operation_id=record.operation_id, operation=record.operation, state=OperationState(record.state),
            continuation_possible=False, report_available=False, verification_status=record.verification_status,
            cleanup=cleanup, error_code=record.error_code, upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id,
        )
        if record.phase == "plan_rejected" and record.error_code == "UPSTREAM_REJECTED":
            return DomainResult.failure(DomainErrorCode.UPSTREAM_REJECTED,
                "The original research request was rejected.", data=data, operation_state=data.state,
                verification_status=record.verification_status)
        return _operation_read_result(data)

    def _research_terminal_now(self, record: OperationRecord) -> DomainResult[OperationReadData] | None:
        if not self._research_access(record):
            return _account_mismatch()
        current = self.store.get(record.operation_id)
        return self._terminal_research_result(current) if current is not None else _account_mismatch()

    async def save_report(
        self, record: OperationRecord, document: Any, *, include_report: bool = True,
        read_limit: int = 0,
    ) -> DomainResult[OperationReadData]:
        """Save a ready full document before allowing its owned chat to be removed."""
        if not self._research_access(record):
            return _account_mismatch()
        try:
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            save_research_result(self.store, record, document, worker_token=self.worker_token)
            current = self.store.get(record.operation_id)
            if current is None or not self._research_access(record):
                return _account_mismatch()
            saved = load_research_result(self.store, current, include_text=include_report)
            if saved is None:
                raise ResearchResultUnavailable("The report was not saved.")
        except (ResearchResultUnavailable, OSError, UnicodeError, ValueError, TypeError, KeyError):
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            return self._report_partial(record, "research_artifact_not_saved")
        return await self._saved_report(current, saved, include_report=include_report,
                                        read_limit=read_limit, client_ready=True)

    async def get_status(self, operation_id: str) -> DomainResult[OperationReadData]:
        return await self._read(operation_id, include_report=False)

    async def get_result(
        self,
        operation_id: str,
        *,
        wait_seconds: int = 0,
        on_progress: Callable[[float, float, str], Awaitable[None]] | None = None,
    ) -> DomainResult[OperationReadData]:
        """Wait on the original worker's checkpoints without submitting new work."""
        from .background import worker_active

        if type(wait_seconds) is not int or not 0 <= wait_seconds <= MAX_RESULT_WAIT_SECONDS:
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT,
                                        f"wait_seconds must be an integer from 0 to {MAX_RESULT_WAIT_SECONDS}.")
        if wait_seconds == 0:
            return await self._read(operation_id, include_report=True)
        clock = asyncio.get_running_loop().time
        started = clock()
        deadline = started + wait_seconds
        last_read: tuple[object, ...] | None = None
        failure_states = {"failed", "unavailable", "timed_out", "cancelled"}
        while True:
            record, failure = self._load_operation(operation_id)
            if failure is not None:
                return failure
            assert record is not None
            active = worker_active(record, now=self.store.clock())
            remaining = deadline - clock()
            observation = (active, record.state, record.phase, record.upstream_response_id,
                           record.upstream_candidate_id, record.artifact_state, record.cleanup_state)
            saved = record.artifact_state == ArtifactState.LOCAL.value and record.cleanup_state != "not_scheduled"
            failed_answer_pending = record.phase in {"task_failed", "task_failure_saved"} and not saved
            ready = ((record.state in failure_states and not failed_answer_pending)
                     or (record.state == "completed" and saved) or record.phase in _TASK_INPUT_PHASES)
            if (ready or not active) and last_read != observation and remaining > 0:
                last_read = observation
                try:
                    result: DomainResult[OperationReadData] = await await_before_deadline(
                        self._read(operation_id, include_report=True), timeout=remaining,
                    )
                except TimeoutError:
                    pass
                else:
                    if not operation_account_matches(record):
                        return _account_mismatch()
                    data = result.data
                    if (not result.ok or data is None or data.state == OperationState.COMPLETED
                            or data.input_required or data.needs_attention or data.setup_required
                            or not (data.worker_active or active)):
                        if on_progress is not None:
                            try:
                                await on_progress(float(wait_seconds), float(wait_seconds), f"{record.operation}: finished")
                            except Exception:
                                pass
                        if not operation_account_matches(record):
                            return _account_mismatch()
                        if on_progress is not None and record.media_type and data is not None and data.artifacts:
                            try:
                                current = self.store.get(record.operation_id)
                                if current is None or not operation_account_matches(current):
                                    return _account_mismatch()
                                refreshed = read_verified_media_artifacts(self.store, current)
                                if media_artifact_signature(refreshed) != media_artifact_signature(data.artifacts):
                                    raise ValueError("saved media changed during progress callback")
                            except (OSError, ValueError, TypeError, KeyError):
                                return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                    "A saved media artifact is missing or no longer matches its verification.",
                                    verification_status="local_artifact_unavailable")
                        if (on_progress is not None and record.operation in RESEARCH_OPERATIONS
                                and data is not None and data.artifacts):
                            stopped = self._research_terminal_now(record)
                            if stopped is not None:
                                return stopped
                            try:
                                current = self.store.get(record.operation_id)
                                if current is None:
                                    return _account_mismatch()
                                refreshed_report = load_research_result(self.store, current, include_text=False)
                                if refreshed_report is None or refreshed_report[0] != data.artifacts[0]:
                                    raise ResearchResultUnavailable("The saved report changed during progress.")
                            except (ResearchResultUnavailable, OSError, UnicodeError, ValueError, TypeError, KeyError):
                                if not self._research_access(record):
                                    return _account_mismatch()
                                return self._report_partial(record, "research_artifact_unverified")
                        return result
            if not operation_account_matches(record):
                return _account_mismatch()
            now_mono = clock()
            remaining = deadline - now_mono
            if remaining <= 0:
                data = OperationReadData(
                    operation_id=record.operation_id, operation=record.operation, state=OperationState.PARTIAL,
                    continuation_possible=active or bool(record.upstream_chat_id or record.upstream_operation_id),
                    report_available=False, verification_status="wait_elapsed", worker_active=active,
                    media_type=record.media_type,
                    execution_mode={"gemini_run_task": "task", "gemini_notebook_chat": "chat"}.get(record.operation),
                )
                return DomainResult.success(data, operation_state=data.state, verification_status=data.verification_status)
            if on_progress is not None:
                try:
                    await on_progress(
                        max(0.0, now_mono - started),
                        float(wait_seconds),
                        f"{record.operation}: {record.phase or record.state}",
                    )
                except Exception:
                    pass
                if not operation_account_matches(record):
                    return _account_mismatch()
            await asyncio.sleep(min(_next_wait_poll_seconds(now_mono - started), remaining))

    def _load_operation(
        self, operation_id: str,
    ) -> tuple[OperationRecord | None, DomainResult[OperationReadData] | None]:
        if not operation_id.strip():
            return None, DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "operation_id must not be blank.")
        try:
            record = self.store.get(operation_id)
        except Exception as error:
            return None, result_from_exception(error, logger=logger, operation="operation_read")
        if record is None:
            return None, DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT, "The operation handle was not found.",
                verification_status="operation_not_found",
            )
        if not operation_account_matches(record):
            return None, DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        expired = self.store.clock() - record.created_at >= RETENTION_SECONDS
        expired_protected = expired and record.cleanup_protected and bool(record.upstream_chat_id)
        if expired and not expired_protected:
            self.store.delete_expired(operation_id)
            return None, DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT, "The operation handle has expired.",
                verification_status="operation_expired",
            )
        return record, None

    async def _read(self, operation_id: str, *, include_report: bool) -> DomainResult[OperationReadData]:
        record, failure = self._load_operation(operation_id)
        if failure is not None:
            return failure
        assert record is not None
        expired = self.store.clock() - record.created_at >= RETENTION_SECONDS
        expired_protected = expired and record.cleanup_protected and bool(record.upstream_chat_id)
        record = _observe_owned_cleanup(record)
        if not operation_account_matches(record):
            return _account_mismatch()
        if record.operation in {"gemini_run_task", "gemini_notebook_chat"}:
            from .task_jobs import read_task_operation
            return await read_task_operation(
                record, store=self.store, client_provider=self.client_provider,
                client_initializer=self.client_initializer, finalize_chat_cleanup=self.finalize_chat_cleanup,
                include_answer=include_report,
            )
        if record.media_type:
            return await self._read_media(record, include_artifacts=include_report)
        if not self._research_access(record):
            return _account_mismatch()
        stopped = self._terminal_research_result(record)
        if stopped is not None:
            return stopped
        try:
            saved_report = (load_research_result(self.store, record, include_text=include_report)
                            if record.operation in RESEARCH_OPERATIONS else None)
            if saved_report is None and include_report and record.operation in RESEARCH_OPERATIONS:
                saved_report = recover_research_result(self.store, record, include_text=True,
                                                       worker_token=self.worker_token)
                if saved_report is not None:
                    current = self.store.get(record.operation_id)
                    if current is None or not self._research_access(record):
                        return _account_mismatch()
                    record = current
        except (ResearchResultUnavailable, OSError, UnicodeError, ValueError, TypeError, KeyError):
            stopped = self._research_terminal_now(record)
            return stopped if stopped is not None else self._report_partial(record, "research_artifact_unverified")
        if saved_report is not None:
            return await self._saved_report(record, saved_report, include_report=include_report)
        if not record.upstream_chat_id:
            if record.worker_token or record.phase not in {"created", "start_returned"}:
                from .background import worker_active
                active = worker_active(record, now=self.store.clock())
                state = (OperationState(record.state) if active or record.state in {"failed", "unavailable"}
                         else OperationState.PARTIAL)
                data = OperationReadData(
                    operation_id=record.operation_id, operation=record.operation, state=state,
                    continuation_possible=active, report_available=False, worker_active=active,
                    verification_status="worker_dispatched" if active else "dispatch_outcome_unverified",
                    error_code=record.error_code,
                )
                return _operation_read_result(data)
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "This operation has no upstream chat ID and cannot be recovered.",
                verification_status="continuation_unavailable",
            )
        if record.cleanup_state in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}:
            return self._report_partial(record, "legacy_report_artifact_unavailable")
        result = (await self._read_report(record, include_report=True) if include_report
                  else await self._read_research_status(record))
        if expired_protected:
            result = replace(result, warnings=(*result.warnings, DomainWarning(
                code="expired_protected_operation",
                message="The normal retention period has elapsed; this handle remains available while cleanup is protected.",
            )))
        return result

    async def _read_research_status(self, record: OperationRecord) -> DomainResult[OperationReadData]:
        """Use only the evidenced progress projection; never fetch a report body."""
        try:
            await self.client_initializer()
            if not self._research_access(record):
                return _account_mismatch()
            client = self.client_provider()
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            running = await _research_running_observed(client, record.upstream_chat_id or "")
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            state = OperationState.RUNNING if running else OperationState.PARTIAL
            verification = "upstream_running_observed" if running else "progress_unverified"
            if running:
                self.store.update(record.operation_id, state="running", phase="research_running_observed",
                                  verification_status=verification)
            from .background import worker_active
            data = OperationReadData(record.operation_id, record.operation, state,
                True, False, verification, worker_active=worker_active(record, now=self.store.clock()),
                upstream_chat_id=record.upstream_chat_id, upstream_operation_id=record.upstream_operation_id)
            warnings = () if running else (DomainWarning(code="progress_unverified",
                message="Research progress was not independently observed. Read the same operation result to recover a report; no generation was repeated."),)
            return DomainResult.success(data, operation_state=state, verification_status=verification, warnings=warnings)
        except Exception as error:
            if not self._research_access(record):
                return _account_mismatch()
            return result_from_exception(error, logger=logger, operation="research_status")

    async def _read_media(self, record: OperationRecord, *, include_artifacts: bool) -> DomainResult[OperationReadData]:
        from .background import resume_media_worker, worker_active

        def unavailable() -> DomainResult[OperationReadData]:
            if not operation_account_matches(record):
                return _account_mismatch()
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE, "A saved media artifact is missing or no longer matches its verification.",
                verification_status="local_artifact_unavailable",
            )

        def verified() -> tuple:
            values = read_verified_media_artifacts(self.store, record, include_duration=False)
            if record.state == "completed" and not values:
                raise ValueError("completed operation has no saved artifacts")
            return values

        upstream_id = record.upstream_chat_id
        active = worker_active(record, now=self.store.clock())
        try:
            artifacts = verified()
        except (OSError, ValueError, TypeError, KeyError):
            return unavailable()
        if not operation_account_matches(record):
            return _account_mismatch()
        if upstream_id and not active and (
            record.state == "running"
            or (include_artifacts and not artifacts)
        ):
            await resume_media_worker(self.store, record)
            if not operation_account_matches(record):
                return _account_mismatch()
            current = self.store.get(record.operation_id)
            if current is None or not operation_account_matches(current):
                return _account_mismatch()
            record = current
            upstream_id = record.upstream_chat_id
            active = worker_active(record, now=self.store.clock())
            try:
                artifacts = verified()
            except (OSError, ValueError, TypeError, KeyError):
                return unavailable()
        saved_signature = media_artifact_signature(artifacts)

        def verified_same() -> tuple:
            current_artifacts = verified()
            if media_artifact_signature(current_artifacts) != saved_signature:
                raise ValueError("saved media manifest changed")
            return current_artifacts

        if include_artifacts and artifacts and record.state == "completed":
            try:
                from .media_checkpoint import read_pending_media_checkpoint, verify_media_checkpoint_ledger
                pending = read_pending_media_checkpoint(self.store, record)
                if pending is not None:
                    verify_media_checkpoint_ledger(self.store, record, pending, remove=True)
            except (OSError, ValueError, TypeError, KeyError):
                return unavailable()
        cleanup_state = (CleanupState.RETAINED if record.retain_chat else
                         CleanupState(record.cleanup_state) if record.cleanup_state in {s.value for s in CleanupState}
                         else CleanupState.PENDING if upstream_id else CleanupState.NOT_APPLICABLE)
        cleanup = CleanupObservation(state=cleanup_state, upstream_chat_id=record.upstream_chat_id)
        warnings: tuple[DomainWarning, ...] = ()
        if (include_artifacts and artifacts and record.state == "completed" and not record.retain_chat
                and cleanup_state not in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED}
                and (record.cleanup_protected or record.cleanup_state == "not_scheduled")
                and self.finalize_chat_cleanup is not None):
            if not operation_account_matches(record):
                return _account_mismatch()
            try:
                # Revalidate the complete local manifest immediately before
                # releasing the original upstream copy.
                artifacts = verified_same()
                released = self.store.release_completed_media_cleanup(record.operation_id)
                if not operation_account_matches(record):
                    return _account_mismatch()
                if released:
                    artifacts = verified_same()
            except (OSError, ValueError, TypeError, KeyError):
                return unavailable()
            if released:
                try:
                    observed_cleanup = await self.finalize_chat_cleanup(
                        record.upstream_chat_id, retain_chat=False, delete_after_seconds=record.delete_after_seconds,
                        source=record.operation, expected_account=record.account_key,
                    )
                    if not operation_account_matches(record):
                        return _account_mismatch()
                    if observed_cleanup.upstream_chat_id not in (None, record.upstream_chat_id):
                        raise ValueError("cleanup belongs to another media operation")
                    cleanup = observed_cleanup
                    self.store.update_cleanup(record.operation_id, cleanup.state.value)
                except Exception:
                    if not operation_account_matches(record):
                        return _account_mismatch()
                    warnings = (DomainWarning(code="cleanup_unverified", message="Media cleanup remains pending."),)
                # The finalizer awaits remote evidence; a user may meanwhile
                # have moved or replaced files. Persist truthful cleanup, but
                # never return stale artifact locators.
                try:
                    artifacts = verified_same()
                except (OSError, ValueError, TypeError, KeyError):
                    return unavailable()
        if not operation_account_matches(record):
            return _account_mismatch()
        state = OperationState(record.state)
        if not artifacts and not active and not upstream_id and state not in {OperationState.FAILED, OperationState.UNAVAILABLE}:
            state = OperationState.PARTIAL
        observable = upstream_id and cleanup.state not in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED}
        data = OperationReadData(
            operation_id=record.operation_id, operation=record.operation, state=state,
            continuation_possible=bool(artifacts or active or observable), report_available=False,
            verification_status="local_artifacts_verified" if artifacts else record.verification_status,
            media_type=record.media_type, artifacts=artifacts if include_artifacts else (),
            artifact_state=ArtifactState.LOCAL if artifacts else None, worker_active=active,
            error_code=record.error_code, cleanup=cleanup,
            upstream_operation_id=None,
            source_operation_id=record.source_operation_id, source_artifact_id=record.source_artifact_id,
        )
        return _operation_read_result(data, warnings=warnings)

    def _report_partial(self, record: OperationRecord, reason: str) -> DomainResult[OperationReadData]:
        cleanup = (CleanupObservation(state=CleanupState(record.cleanup_state), upstream_chat_id=record.upstream_chat_id)
                   if record.cleanup_state in {state.value for state in CleanupState} else None)
        data = OperationReadData(record.operation_id, record.operation, OperationState.PARTIAL,
            False, False, reason, cleanup=cleanup, upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id)
        return DomainResult.success(data, operation_state=OperationState.PARTIAL, verification_status=reason,
            warnings=(DomainWarning(code=reason,
                message="The original saved report is unavailable or changed; no research was regenerated."),))

    async def _saved_report(
        self, record: OperationRecord, saved: tuple[Any, str | None], *, include_report: bool,
        read_limit: int = 0, client_ready: bool = False,
    ) -> DomainResult[OperationReadData]:
        artifact, full_text = saved
        warnings: list[DomainWarning] = []
        cleanup = (CleanupObservation(state=CleanupState(record.cleanup_state), upstream_chat_id=record.upstream_chat_id)
                   if record.cleanup_state in {state.value for state in CleanupState} else None)
        removed = record.cleanup_state in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}
        awaiting_cleanup = (include_report and not removed and not record.retain_chat
            and (record.cleanup_protected or record.cleanup_state != CleanupState.PENDING.value)
            and self.finalize_chat_cleanup is not None)
        # A detached worker and two foreground reads must not each release
        # the same protection and reset an already applied deletion deadline.
        cleanup_lease_unavailable = False
        if awaiting_cleanup and self.worker_token is None and record.operation in RESEARCH_OPERATIONS:
            from .research import inline_research_lease
            result = None
            async with inline_research_lease(self.store, record.operation_id) as token:
                if token is not None:
                    current = self.store.get(record.operation_id)
                    if current is None or not self._research_access(record):
                        return _account_mismatch()
                    result = await OperationService(self.store, self.client_provider, self.client_initializer,
                        self.finalize_chat_cleanup, worker_token=token)._saved_report(
                            _observe_owned_cleanup(current), saved, include_report=include_report,
                            read_limit=read_limit, client_ready=client_ready)
                else:
                    cleanup_lease_unavailable = True
            if not self._research_access(record):
                return _account_mismatch()
            if result is not None:
                if result.data is not None and result.data.report_available:
                    try:
                        final = load_research_result(self.store, record, include_text=False)
                        if final is None or final[0] != artifact:
                            raise ResearchResultUnavailable("The report changed while retiring cleanup ownership.")
                    except (ResearchResultUnavailable, OSError, UnicodeError, ValueError, TypeError, KeyError):
                        if not self._research_access(record):
                            return _account_mismatch()
                        return self._report_partial(record, "research_artifact_unverified")
                return result

        def verified_same(*, with_text: bool = False) -> tuple[Any, str | None]:
            try:
                verified = load_research_result(self.store, record, include_text=with_text)
            except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
                raise ResearchResultUnavailable("The original saved report changed.") from error
            if verified is None or verified[0] != artifact:
                raise ResearchResultUnavailable("The original saved report changed.")
            return verified

        reread_after_cleanup = False
        if include_report and not removed:
            if record.retain_chat:
                cleanup = CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=record.upstream_chat_id)
                if record.cleanup_state != CleanupState.RETAINED.value:
                    if not self._research_access(record):
                        return _account_mismatch()
                    self.store.update_cleanup(record.operation_id, cleanup.state.value)
                reread_after_cleanup = True
            elif cleanup_lease_unavailable:
                warnings.append(DomainWarning(code="cleanup_pending", message="Another worker owns research cleanup."))
            elif record.cleanup_state == CleanupState.PENDING.value and not record.cleanup_protected:
                # Deadline already applied; another read must not postpone it.
                warnings.append(DomainWarning(code="cleanup_pending", message="Research chat cleanup remains pending."))
            elif self.finalize_chat_cleanup is None:
                warnings.append(DomainWarning(code="cleanup_unverified", message="Cleanup callback unavailable."))
            else:
                reread_after_cleanup = True
                try:
                    if not client_ready:
                        await await_before_deadline(self.client_initializer(), timeout=60)
                    stopped = self._research_terminal_now(record)
                    if stopped is not None:
                        return stopped
                    # Verify both before and after releasing the cleanup guard.
                    verified_same()
                    if not self._research_access(record):
                        return _account_mismatch()
                    self.store.release_cleanup(record.operation_id)
                    if not self._research_access(record):
                        return _account_mismatch()
                    verified_same()
                    observed = await self.finalize_chat_cleanup(record.upstream_chat_id, retain_chat=False,
                        delete_after_seconds=record.delete_after_seconds, source=record.operation,
                        expected_account=record.account_key)
                    if not self._research_access(record):
                        return _account_mismatch()
                    if not isinstance(observed, CleanupObservation) or observed.upstream_chat_id not in (None, record.upstream_chat_id):
                        raise ValueError("Cleanup observation belongs to another operation.")
                    self.store.update_cleanup(record.operation_id, observed.state.value)
                    cleanup = observed
                    if observed.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.PENDING}:
                        warnings.append(DomainWarning(
                            code="cleanup_pending" if observed.state is CleanupState.PENDING else "cleanup_failed",
                            message="Research chat cleanup has not been verified."))
                except ResearchResultUnavailable as error:
                    logger.warning("Research report no longer verified error_type=%s", type(error).__name__)
                    if not self._research_access(record):
                        return _account_mismatch()
                    return self._report_partial(record, "research_artifact_unverified")
                except Exception as error:
                    logger.warning("Research cleanup remains unverified error_type=%s", type(error).__name__)
                    if not self._research_access(record):
                        return _account_mismatch()
                    warnings.append(DomainWarning(code="cleanup_unverified", message="Research chat cleanup was not verified."))
        stopped = self._research_terminal_now(record)
        if stopped is not None:
            return stopped
        if reread_after_cleanup:
            try:
                artifact, full_text = verified_same(with_text=include_report)
            except (ResearchResultUnavailable, OSError, UnicodeError, ValueError, TypeError, KeyError):
                if not self._research_access(record):
                    return _account_mismatch()
                return self._report_partial(record, "research_artifact_unverified")
        if not self._research_access(record):
            return _account_mismatch()
        preview = full_text[:RESEARCH_REPORT_PREVIEW_CHARS] if full_text is not None and include_report else None
        inline = None
        if preview is not None:
            encoded = preview.encode("utf-8")
            inline = InlineReportArtifact(id="artifact_" + hashlib.sha256(
                (artifact.id + preview).encode()).hexdigest()[:24], kind="report", mime_type="text/markdown",
                size_bytes=len(encoded), sha256=hashlib.sha256(encoded).hexdigest())
            if len(full_text or "") > len(preview):
                warnings.append(DomainWarning(code="report_preview_truncated",
                    message=f"The preview is limited to {RESEARCH_REPORT_PREVIEW_CHARS} characters; the full report is in its verified local artifact."))
        data = OperationReadData(record.operation_id, record.operation, OperationState.COMPLETED,
            False, True, "research_artifact_verified", report=preview, artifact=inline,
            artifacts=(artifact,) if include_report else (), artifact_state=ArtifactState.LOCAL, read_window_limit=read_limit,
            cleanup=cleanup, upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id)
        return bind_saved_text_preview(DomainResult.success(
            data, verification_status=data.verification_status, warnings=tuple(warnings)))

    async def _read_report(
        self, record: OperationRecord, *, include_report: bool,
    ) -> DomainResult[OperationReadData]:
        try:
            await self.client_initializer()
            if not self._research_access(record):
                return _account_mismatch()
            # Authentication recovery may replace the shared client instance.
            client = self.client_provider()
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            from .research import research_response_matches_chat

            def matches(response: Any) -> bool:
                return _has_report(response) and research_response_matches_chat(response, record.upstream_chat_id or "")

            response = await client.fetch_latest_chat_response(
                record.upstream_chat_id, limit=10, match=matches,
            )
            stopped = self._research_terminal_now(record)
            if stopped is not None:
                return stopped
            read_limit = 10
            if not matches(response):
                # A later user turn must not hide a report just outside the
                # initial window. Keep this bounded rather than scanning all
                # private history.
                read_limit = 100
                if not self._research_access(record):
                    return _account_mismatch()
                response = await client.fetch_latest_chat_response(
                    record.upstream_chat_id, limit=read_limit, match=matches,
                )
                stopped = self._research_terminal_now(record)
                if stopped is not None:
                    return stopped
            document = getattr(response, "deep_research_document", None)
            available = matches(response)
            running = False
            if not available and record.state != OperationState.COMPLETED.value and record.upstream_chat_id:
                if not self._research_access(record):
                    return _account_mismatch()
                running = await _research_running_observed(client, record.upstream_chat_id)
                stopped = self._research_terminal_now(record)
                if stopped is not None:
                    return stopped
            if available:
                if not include_report:
                    data = OperationReadData(record.operation_id, record.operation, OperationState.COMPLETED,
                        True, True, "research_document_readback", read_window_limit=read_limit,
                        upstream_chat_id=record.upstream_chat_id, upstream_operation_id=record.upstream_operation_id)
                    return DomainResult.success(data, verification_status=data.verification_status)
                return await self.save_report(record, document, include_report=include_report, read_limit=read_limit)
            state = OperationState.RUNNING if running else OperationState.PARTIAL
            verification = (
                "report_observed" if available
                else "upstream_running_observed" if running
                else "readback_unverified" if response is None
                else "report_not_observed"
            )
            warnings: tuple[DomainWarning, ...] = ()
            if not available and not running:
                warnings = (DomainWarning(
                    code="readback_unverified" if response is None else "report_not_in_read_window",
                    message=(
                        "The upstream client returned no verifiable response; this can mean empty history or a read failure."
                        if response is None else
                        "No ready report was found in the bounded recent-history window."
                    ),
                    suggested_action="Retry the same operation handle; do not start duplicate research.",
                ),)
            if running:
                self.store.update(
                    record.operation_id, state=state.value,
                    phase="report_observed" if available else "research_running_observed",
                    verification_status=verification,
                )
            if not self._research_access(record):
                return _account_mismatch()
            data = OperationReadData(
                operation_id=record.operation_id, operation=record.operation, state=state,
                continuation_possible=True, report_available=available,
                verification_status=verification,
                read_window_limit=read_limit,
                upstream_chat_id=record.upstream_chat_id, upstream_operation_id=record.upstream_operation_id,
                worker_active=bool(record.worker_token and record.heartbeat_at is not None
                                   and self.store.clock() - record.heartbeat_at < 60),
            )
            return DomainResult.success(data, operation_state=state, verification_status=verification, warnings=warnings)
        except Exception as error:
            if not self._research_access(record):
                return _account_mismatch()
            return result_from_exception(error, logger=logger, operation="operation_read")
def _has_report(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", "")
    return getattr(document, "ready", False) is True and isinstance(content, str) and bool(content.strip())


def _operation_failure_message(data: OperationReadData) -> str:
    if data.error_code == "UPSTREAM_LIMIT_EXCEEDED" or data.verification_status == "upstream_limit_message_observed":
        return "Gemini Web limited this generation request."
    if data.error_code == "ARTIFACT_NOT_RETURNED" or data.verification_status in {
        "model_media_refusal_observed",
        "completed_music_notation_without_artifact_observed",
    }:
        if data.media_type == "music" or data.operation == "gemini_generate_music":
            return (
                "Gemini Web replied without a media file (text only) for this music request. "
                "Retry with a concise natural-language musical description (mood, instruments, genre, "
                "tempo words) and avoid technical DAW/MIDI or bar-by-bar notation specs."
            )
        return "Gemini Web replied without a media file and reported that direct media generation is unavailable for this turn."
    if data.verification_status in {"upstream_media_error_card_observed", "upstream_media_failure_reply_observed"}:
        return "Gemini Web returned an upstream media generation error card for this request."
    return "The background operation failed; no verified artifact was produced."


def _operation_read_result(data: OperationReadData, *, warnings: tuple[DomainWarning, ...] = ()) -> DomainResult[OperationReadData]:
    if data.state in {OperationState.FAILED, OperationState.UNAVAILABLE, OperationState.TIMED_OUT, OperationState.CANCELLED}:
        code = operation_failure_code(data.error_code)
        message = _operation_failure_message(data)
        suggested_action: str | None = None
        details: dict[str, Any] = {}
        if code == DomainErrorCode.RATE_LIMITED or data.error_code in {"RATE_LIMITED", "UPSTREAM_LIMIT_EXCEEDED"}:
            try:
                from gemini_web_core.services.resilience import format_rate_limit_guidance, resolve_rate_limit_reset

                reset_info = resolve_rate_limit_reset()
                details.update({k: v for k, v in reset_info.items() if v is not None})
                message, suggested_action = format_rate_limit_guidance(
                    reset_info,
                    generation_limited=data.error_code == "UPSTREAM_LIMIT_EXCEEDED",
                )
            except Exception:
                pass
        return DomainResult.failure(
            code, message,
            data=data, suggested_action=suggested_action, operation_state=data.state,
            verification_status=data.verification_status, warnings=warnings,
            details=details or None,
        )
    return DomainResult.success(data, operation_state=data.state, verification_status=data.verification_status, warnings=warnings)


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
        # Failure to inspect progress must not hide a report or imply running.
        return False
    return False
