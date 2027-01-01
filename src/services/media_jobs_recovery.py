"""Identity-bound media recovery and rejection checkpointing."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import sys
from types import SimpleNamespace
from typing import Any

from gemini_web_core.infrastructure.account_identity import operation_account_matches as _default_operation_account_matches
from gemini_web_core.services.deadlines import await_before_deadline as _default_await_before_deadline
from .media_cleanup import reconcile_owned_media_cleanup as _default_reconcile_owned_media_cleanup
from .media_jobs_helpers import (
    _REJECTIONS,
    _checkpoint_impl as _default_checkpoint,
    _matching_response_impl as _default_matching_response,
    _rate_limited_read_impl as _default_rate_limited_read,
    _recover_exact_chat_response_impl as _default_recover_exact_chat_response,
    _unknown_impl as _default_unknown,
)
from .native_media_generation import read_native_media_response as _default_read_native_media_response

_DEFAULT_READBACK_TIMEOUT_SECONDS = 60.0
_DEFAULT_READBACK_MAX_ATTEMPTS = 3
_DEFAULT_READBACK_RETRY_DELAYS = (1.0, 2.0)


def _facade() -> Any:
    return sys.modules.get("src.services.media_jobs")


def _resolve(name: str, default: Any) -> Any:
    mod = _facade()
    return getattr(mod, name, default) if mod is not None else default


async def _finish_media_rejection(
    client: Any, response: Any, record: Any, *, store: Any, token: str, code: str,
    verification_status: str | None = None,
) -> None:
    """Checkpoint the exact observed rejection before releasing cleanup protection."""
    account_matches = _resolve("operation_account_matches", _default_operation_account_matches)
    if not account_matches(record):
        return
    verification = ("upstream_media_failure_reply_observed"
                    if code == "UPSTREAM_REJECTED" and record.media_type == "image" else _REJECTIONS[code])
    if (code == "ARTIFACT_NOT_RETURNED" and record.media_type == "music"
            and verification_status == "completed_music_notation_without_artifact_observed"):
        verification = verification_status
    if not store.finish_worker(record.operation_id, worker_token=token, state="partial", phase="media_rejected",
                               verification_status=verification, error_code=code):
        return
    if not account_matches(record) or not store.release_failed_media_cleanup(record.operation_id, worker_token=token):
        return
    from gemini_web_core.client_wrapper import finalize_remote_chat_cleanup_from_response

    try:
        cleanup = await finalize_remote_chat_cleanup_from_response(
            response, retain_chat=record.retain_chat, delete_after_seconds=record.delete_after_seconds,
            source=f"{record.operation}:rejected", client=client,
        )
        if store.is_worker_owner(record.operation_id, token) and account_matches(record):
            store.update_cleanup(record.operation_id, cleanup.state.value)
    except Exception:
        pass  # The rejection checkpoint and durable cleanup queue remain available.
    if not account_matches(record):
        return
    store.finish_worker(record.operation_id, worker_token=token, state="failed", phase="media_rejected",
                        verification_status=verification, error_code=code)


async def _finalize_saved_media_cleanup(
    client: Any, response: Any, record: Any, *, store: Any, token: str,
) -> None:
    """Finalize remote chat cleanup after local artifacts are durably saved."""
    from gemini_web_core.client_wrapper import (
        finalize_remote_chat_cleanup_from_response,
        schedule_remote_chat_cleanup_from_response,
    )

    account_matches = _resolve("operation_account_matches", _default_operation_account_matches)
    try:
        cleanup = await finalize_remote_chat_cleanup_from_response(
            response, retain_chat=record.retain_chat, delete_after_seconds=record.delete_after_seconds,
            source=f"{record.operation}:completed", client=client,
        )
    except Exception:
        # Local metadata is already durable; schedule deferred cleanup and mark completed.
        with suppress(Exception):
            schedule_remote_chat_cleanup_from_response(
                response,
                retain_chat=record.retain_chat,
                delete_after_seconds=0 if not record.retain_chat else record.delete_after_seconds,
                source=f"{record.operation}:completed_deferred",
            )
        if store.is_worker_owner(record.operation_id, token) and account_matches(record):
            store.finish_worker(record.operation_id, worker_token=token, state="completed", phase="completed",
                                verification_status="local_artifact_verified")
        return
    if store.is_worker_owner(record.operation_id, token) and account_matches(record):
        store.update_cleanup(record.operation_id, cleanup.state.value)
        store.finish_worker(record.operation_id, worker_token=token, state="completed", phase="completed",
                            verification_status="local_artifact_verified")


async def recover_media_job(record: Any, *, store: Any, worker_token: str) -> None:
    """Read one exact turn and candidate; never send a generation request again."""
    from gemini_web_core.client_wrapper import get_gemini_client, initialize_client

    account_matches = _resolve("operation_account_matches", _default_operation_account_matches)
    reconcile_cleanup = _resolve("reconcile_owned_media_cleanup", _default_reconcile_owned_media_cleanup)
    unknown = _resolve("_unknown", _default_unknown)
    await_deadline = _resolve("await_before_deadline", _default_await_before_deadline)
    rate_limited_read = _resolve("_rate_limited_read", _default_rate_limited_read)
    recover_exact = _resolve("_recover_exact_chat_response", _default_recover_exact_chat_response)
    checkpoint = _resolve("_checkpoint", _default_checkpoint)
    matching_response = _resolve("_matching_response", _default_matching_response)
    read_native = _resolve("read_native_media_response", _default_read_native_media_response)
    finish_rejection = _resolve("_finish_media_rejection", _finish_media_rejection)
    readback_timeout = _resolve("MEDIA_READBACK_TIMEOUT_SECONDS", _DEFAULT_READBACK_TIMEOUT_SECONDS)
    max_attempts = _resolve("MEDIA_READBACK_MAX_ATTEMPTS", _DEFAULT_READBACK_MAX_ATTEMPTS)
    retry_delays = _resolve("MEDIA_READBACK_RETRY_DELAYS", _DEFAULT_READBACK_RETRY_DELAYS)

    facade = _facade()
    if facade is None or not hasattr(facade, "_save_response"):
        from . import media_jobs as facade
    save_response = facade._save_response

    if not account_matches(record):
        return
    if reconcile_cleanup(store, record):
        return
    if not store.is_worker_owner(record.operation_id, worker_token) or not account_matches(record):
        return
    cid, rid, rcid = record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id
    rejection_checkpointed = (getattr(record, "phase", None) == "media_rejected"
                              and getattr(record, "error_code", None) in _REJECTIONS)
    native_identity_pending = (getattr(record, "phase", None) == "native_media_submitted"
                               and record.media_type in {"video", "music"} and not rid and not rcid)
    if not cid:
        unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
        return
    if not rejection_checkpointed and not native_identity_pending and (not rid or not rcid):
        try:
            client = get_gemini_client()
            await await_deadline(initialize_client(), timeout=readback_timeout)
            if not store.is_worker_owner(record.operation_id, worker_token) or not account_matches(record):
                return
            read_history = getattr(client, "read_chat_for_media", client.read_chat)
            history = await await_deadline(
                read_history(cid, limit=10), timeout=readback_timeout,
            )
        except Exception as error:
            if rate_limited_read(error, record, store=store, token=worker_token):
                return
            if account_matches(record):
                unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
            return
        if not account_matches(record):
            return
        recovered = recover_exact(history, cid, rid) if history is not None else None
        if recovered is None:
            unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
            return
        checkpoint(store, record.operation_id, worker_token, recovered)
        current = store.get(record.operation_id)
        if current is not None and store.is_worker_owner(record.operation_id, worker_token):
            await save_response(client, recovered, current, store=store, token=worker_token,
                                readback_timeout=readback_timeout)
        return
    try:
        client = get_gemini_client()
        try:
            await await_deadline(initialize_client(), timeout=readback_timeout)
        except asyncio.TimeoutError:
            if account_matches(record):
                unknown(store, record.operation_id, worker_token, phase="media_initialize_timeout", code="TIMED_OUT")
            return
        if not store.is_worker_owner(record.operation_id, worker_token) or not account_matches(record):
            return
        if rejection_checkpointed:
            await finish_rejection(client, SimpleNamespace(cid=cid), record, store=store, token=worker_token,
                                   code=record.error_code,
                                   verification_status=getattr(record, "verification_status", None))
            return
        if native_identity_pending:
            try:
                response = await read_native(
                    client, cid, record.media_type, timeout=readback_timeout,
                )
            except Exception as error:
                if rate_limited_read(error, record, store=store, token=worker_token):
                    return
                response = None
            if not account_matches(record):
                return
            if response is None:
                unknown(store, record.operation_id, worker_token, phase="native_media_submitted",
                        code="READBACK_UNVERIFIED")
                return
            checkpoint(store, record.operation_id, worker_token, response)
            current = store.get(record.operation_id)
            if current is not None and store.is_worker_owner(record.operation_id, worker_token):
                await save_response(client, response, current, store=store, token=worker_token,
                                    readback_timeout=readback_timeout)
            return
        read_history = getattr(client, "read_chat_for_media", client.read_chat)
        matched: Any | None = None
        for attempt in range(max_attempts):
            if not store.is_worker_owner(record.operation_id, worker_token) or not account_matches(record):
                return
            if reconcile_cleanup(store, record):
                return
            try:
                history = await await_deadline(
                    read_history(cid, limit=10), timeout=readback_timeout,
                )
            except asyncio.TimeoutError:
                if account_matches(record):
                    unknown(store, record.operation_id, worker_token, phase="media_readback_timeout", code="TIMED_OUT")
                return
            except (OSError, ConnectionError):
                # Transient network/connection error: bounded retry only.
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(retry_delays[attempt])
                    continue
                if account_matches(record):
                    unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
                return
            if not account_matches(record):
                return
            if history is None:
                # Upstream index is still lagging; report readback unverified
                # without fabricating a match. Maintenance re-runs this job on
                # subsequent ticks when history is None.
                unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
                return
            matched = matching_response(history, cid, rid, rcid)
            if matched is not None:
                break
            # Wrong turn / no exact (cid, rid, rcid) match: identity is
            # unverified; never retry on a mismatched history.
            unknown(store, record.operation_id, worker_token, phase="media_identity_unverified")
            return
        if matched is None:
            unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
            return
        if store.is_worker_owner(record.operation_id, worker_token):
            await save_response(client, matched, record, store=store, token=worker_token,
                                readback_timeout=readback_timeout)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if rate_limited_read(error, record, store=store, token=worker_token):
            return
        if account_matches(record):
            unknown(store, record.operation_id, worker_token, phase="media_readback_error", code="READBACK_UNVERIFIED")
