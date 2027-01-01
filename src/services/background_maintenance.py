"""Background operation recovery, maintenance sweeps, and stale-cleanup repair."""

from __future__ import annotations

from dataclasses import replace
import os
import sys
import time
from typing import Any

from ..domain import CleanupState
from gemini_web_core.domain.operations import LongOperationData
from gemini_web_core.domain.results import DomainErrorCode, DomainResult, DomainWarning
from gemini_web_core.infrastructure.account_identity import current_account_key, operation_account_matches
from gemini_web_core.infrastructure.operation_store import OperationRecord, OperationStore
from .media_cleanup import reconcile_owned_media_cleanup


def _resolve_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


TASK_UNCOLLECTED_RELEASE_SECONDS = 30 * 60
MEDIA_UNCOLLECTED_RELEASE_SECONDS = _resolve_positive_int_env(
    "GEMINI_MEDIA_UNCOLLECTED_RELEASE_SECONDS", 30 * 60
)
_UNCOLLECTED_TERMINAL_STATES = frozenset({"completed", "failed", "partial", "timed_out", "cancelled", "unavailable"})
_UNCOLLECTED_RELEASABLE_OPERATIONS = frozenset({
    "gemini_research",
    "gemini_deep_research",
    "gemini_run_task",
    "gemini_notebook_chat",
})


def _bg_facade() -> Any:
    return sys.modules.get("src.services.background")


def worker_active(record: OperationRecord, *, now: float) -> bool:
    return bool(record.worker_token and record.heartbeat_at is not None and now - record.heartbeat_at < 60)


async def _resume_media_worker_step(
    store: OperationStore, record: OperationRecord
) -> tuple[DomainResult[LongOperationData], bool]:
    """Resume observation only; return (result, dispatched_worker)."""
    facade = _bg_facade()
    cleaned = reconcile_owned_media_cleanup(store, record)
    if cleaned:
        record = store.get(record.operation_id) or record
    if not operation_account_matches(record):
        return (
            DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            ),
            False,
        )
    web_cleanup_complete = (
        not record.cleanup_protected
        and not record.retain_chat
        and record.cleanup_state in {"completed", "already_completed"}
    )
    accepted_fn = facade._accepted
    if cleaned or web_cleanup_complete or worker_active(record, now=store.clock()):
        return accepted_fn(record), False
    if not record.upstream_chat_id:
        return accepted_fn(record), False
    native_pending = (
        record.phase == "native_media_submitted"
        and record.media_type in {"music", "video"}
        and record.upstream_response_id is None
        and record.upstream_candidate_id is None
    )
    if (
        record.state != "completed"
        and not native_pending
        and (record.upstream_response_id is None or record.upstream_candidate_id is None)
    ):
        result = accepted_fn(record)
        return (
            replace(
                result,
                warnings=(
                    *result.warnings,
                    DomainWarning(
                        code="generation_identity_incomplete",
                        message="The original generation turn was not fully observed; it will not be repeated.",
                    ),
                ),
            ),
            False,
        )
    return (await facade._dispatch(store, record, "media_resume")), True


async def resume_media_worker(store: OperationStore, record: OperationRecord) -> DomainResult[LongOperationData]:
    """Resume observation only; no saved prompt exists and generation cannot be replayed."""
    result, _ = await _resume_media_worker_step(store, record)
    return result


async def maintain_background_operations() -> None:
    """Restart at most one due read-back/finalization worker when not rate-limited."""
    from gemini_web_core.client_wrapper import _client_manager

    if getattr(_client_manager, "is_rate_limited", lambda: False)():
        return
    facade = _bg_facade()
    store_cls = getattr(facade, "OperationStore", OperationStore) if facade is not None else OperationStore
    store = store_cls()
    media_rows = store.recoverable_media()
    workflow_rows = store.recoverable_web_workflows()
    research_rows = store.recoverable_research()
    clock = getattr(store, "clock", time.time)
    now = clock()
    if getattr(store, "has_active_worker", lambda **_kwargs: False)(now=now) or any(
        worker_active(record, now=now) for record in (*media_rows, *workflow_rows, *research_rows)
    ):
        return
    for record in media_rows:
        _, dispatched = await _resume_media_worker_step(store, record)
        if dispatched or worker_active(store.get(record.operation_id) or record, now=store.clock()):
            return
    for record in workflow_rows:
        if operation_account_matches(record) and not worker_active(record, now=store.clock()):
            await facade._dispatch(store, record, "task_resume")
            return
    for record in research_rows:
        if operation_account_matches(record) and not worker_active(record, now=store.clock()):
            await facade._dispatch(store, record, "research_observe")
            return


def _unattached_protected_candidates(store: OperationStore) -> tuple[OperationRecord, ...]:
    """Find protected, non-retained operations that never acquired an upstream chat id."""
    direct = getattr(store, "unattached_cleanup_repair_candidates", None)
    if callable(direct):
        try:
            return tuple(direct())
        except Exception:
            return ()
    connect = getattr(store, "_connect", None)
    get_record = getattr(store, "get", None)
    if not callable(connect) or not callable(get_record):
        return ()
    try:
        with connect(read_only=True) as db:
            rows = db.execute(
                """SELECT operation_id FROM operations
                   WHERE upstream_chat_id IS NULL
                     AND cleanup_protected = 1
                     AND retain_chat = 0"""
            ).fetchall()
    except Exception:
        return ()
    records: list[OperationRecord] = []
    for row in rows:
        op_id = row[0] if row else None
        if isinstance(op_id, str):
            record = get_record(op_id)
            if record is not None:
                records.append(record)
    return tuple(records)


def repair_operation_cleanup(store: OperationStore, get_observation: Any, schedule: Any) -> int:
    """Repair cleanup scheduling and release stale uncollected non-retained operations."""
    facade = _bg_facade()
    account_fn = getattr(facade, "current_account_key", current_account_key) if facade else current_account_key
    account_matches_fn = (
        getattr(facade, "operation_account_matches", operation_account_matches)
        if facade
        else operation_account_matches
    )
    account = account_fn()
    if not account:
        return 0
    task_ttl = getattr(facade, "TASK_UNCOLLECTED_RELEASE_SECONDS", TASK_UNCOLLECTED_RELEASE_SECONDS) if facade else TASK_UNCOLLECTED_RELEASE_SECONDS
    media_ttl = getattr(facade, "MEDIA_UNCOLLECTED_RELEASE_SECONDS", MEDIA_UNCOLLECTED_RELEASE_SECONDS) if facade else MEDIA_UNCOLLECTED_RELEASE_SECONDS
    clock = getattr(store, "clock", time.time)
    now = clock()
    repaired = 0
    seen_ids: set[str] = set()
    candidates = (*store.cleanup_repair_candidates(account), *_unattached_protected_candidates(store))
    for record in candidates:
        if record.operation_id in seen_ids:
            continue
        seen_ids.add(record.operation_id)
        if not account_matches_fn(record):
            continue
        cid = record.upstream_chat_id
        age = now - (record.updated_at or record.created_at)
        if (
            not record.retain_chat
            and record.cleanup_protected
            and not worker_active(record, now=now)
            and record.state in _UNCOLLECTED_TERMINAL_STATES
            and (bool(record.media_type) or record.operation in _UNCOLLECTED_RELEASABLE_OPERATIONS)
            and record.phase not in {"media_readback_error", "media_identity_incomplete", "media_readback_unverified"}
        ):
            ttl = media_ttl if record.media_type else task_ttl
            if age >= ttl:
                store.release_cleanup(record.operation_id)
                if cid:
                    schedule(
                        cid,
                        retain_chat=False,
                        delete_after_seconds=0,
                        reschedule_pending=True,
                        source=f"{record.operation}:uncollected_expired",
                    )
                repaired += 1
                continue
        if not cid:
            continue
        try:
            if record.media_type and (record.cleanup_protected or store.is_cleanup_protected(cid)):
                continue
            obs = get_observation(cid)
        except Exception:
            continue
        if obs is None and (not record.media_type or not record.cleanup_protected):
            delay = max(1800, record.delete_after_seconds or 0) if record.cleanup_protected else record.delete_after_seconds
            schedule(
                cid,
                retain_chat=record.retain_chat,
                delete_after_seconds=delay,
                reschedule_pending=True,
                source=f"{record.operation}:repaired",
            )
            repaired += 1
            continue
        if (
            not record.cleanup_protected
            and obs is not None
            and obs.state == CleanupState.PENDING
            and record.state in {"completed", "failed", "partial", "unavailable", "cancelled"}
        ):
            schedule(
                cid,
                retain_chat=False,
                delete_after_seconds=0,
                reschedule_pending=True,
                source=f"{record.operation}:repaired",
            )
            repaired += 1
    return repaired
