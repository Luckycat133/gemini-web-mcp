"""Execution, scheduling, and deletion operations for RemoteChatCleanupManager."""

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from pathlib import Path

from .constants import DEFAULT_CHAT_RETENTION_SECONDS
from .infrastructure.response_fields import response_chat_id
from .infrastructure.cleanup_store import CleanupStore
from .infrastructure.account_identity import account_matches, current_account_key
from .domain import (
    CleanupObservation,
    CleanupState,
    is_valid_remote_chat_id,
    new_diagnostic_id,
)

logger = logging.getLogger(__name__)




@dataclass
class CleanupTask:
    """清理任务数据结构"""

    delete_at: float
    source: str = ""
    attempts: int = 0
    last_diagnostic_id: str | None = None


class _RemoteChatCleanupOpsMixin:
    @staticmethod
    def _is_known_task(account: str, cid: str, source: str) -> bool:
        from .infrastructure.operation_store import OperationStore

        return source.partition(":")[0] == "gemini_run_task" or OperationStore().has_owned_task_chat(account, cid)

    async def _task_is_present(self, client: Any, account: str, cid: str) -> bool:
        from .services.web_context_transport import fetch_task_metadata

        if self._account_key_provider() != account:
            raise PermissionError("Cleanup account changed before Task read-back")
        task = await fetch_task_metadata(client, cid)
        if self._account_key_provider() != account:
            raise PermissionError("Cleanup account changed during Task read-back")
        if task is None:
            return False  # The transport accepts only strict GetRemyGoal NOT_FOUND.
        if not isinstance(task, dict) or task.get("chat_id") != cid:
            raise RuntimeError("Cleanup Task identity could not be verified")
        return True

    def _check_cleanup_lease(self, account: str, cid: str, token: str, source: str) -> CleanupObservation | None:
        record = self._store.get(account, cid)
        if (record and record["state"] == "pending" and record["lease_token"] == token
                and (record["lease_until"] or 0) > time.time()):
            return None
        state = {"retained": CleanupState.RETAINED, "completed": CleanupState.ALREADY_COMPLETED}.get(
            record["state"] if record else "", CleanupState.PENDING,
        )
        return CleanupObservation(state=state, upstream_chat_id=cid, source=source)

    async def _execute_delete(
        self,
        cid: str,
        *,
        client: Any,
        client_initializer: Callable[[], Any] | None,
        account: str,
        force: bool = True,
    ) -> CleanupObservation:
        with self._lock:
            pending = self._pending_cleanup.get(cid)
            source = pending.source if pending is not None else ""
            attempts = (pending.attempts if pending is not None else 0) + 1

        record = self._store.get(account, cid)
        if not source and record is not None:
            source = record["source"] or ""
        if force:
            self._store.schedule(account, cid, time.time(), source, retain=False)
            self._store.expedite_pending(account, cid)
            record = self._store.get(account, cid)
        if record and record["state"] in {"retained", "completed"}:
            state = CleanupState.RETAINED if record["state"] == "retained" else CleanupState.ALREADY_COMPLETED
            return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)
        deferred = self._defer_if_protected(account, cid, source=source)
        if deferred is not None:
            return deferred
        token = self._store.claim(account, cid, force=force)
        if token is None:
            record = self._store.get(account, cid)
            state = {"completed": CleanupState.ALREADY_COMPLETED, "retained": CleanupState.RETAINED}.get(
                record["state"] if record else "", CleanupState.PENDING
            )
            return CleanupObservation(state=state, upstream_chat_id=cid, idempotent=True, source=source)

        claimed = self._store.get(account, cid)
        if claimed is not None:
            attempts = claimed["attempts"]
            source = claimed["source"]

        async def renew() -> None:
            while True:
                await asyncio.sleep(60)
                if not self._store.renew(account, cid, token):
                    return

        renew_task = asyncio.create_task(renew())
        try:
            if client is None:
                if client_initializer is not None:
                    client = client_initializer()
                    if inspect.isawaitable(client):
                        client = await client
                elif self._client_provider is not None:
                    client = self._client_provider()
            if self._account_key_provider() != account:
                raise RuntimeError("Cleanup account changed before execution")
            lost_lease = self._check_cleanup_lease(account, cid, token, source)
            if lost_lease is not None:
                return lost_lease
            # Import lazily to avoid service/client-manager import cycles.
            from .services.history import delete_chat_result as delete_with_readback
            from .services.history import observe_chat_absence
            from .services.web_context_transport import delete_task_metadata, refresh_task_schedule_guard

            known_task = self._is_known_task(account, cid, source)
            if known_task:
                task_present = await self._task_is_present(client, account, cid)
            elif source.startswith("http_api:"):
                try:
                    task_present = await self._task_is_present(client, account, cid)
                except Exception:
                    task_present = False
            else:
                task_present = False
            schedules = await refresh_task_schedule_guard(client, cid) if task_present else []
            already_absent = False
            if not task_present and (known_task or attempts > 1):
                absent, _details = await observe_chat_absence(
                    client, cid, expected_account=account, account_key_provider=self._account_key_provider,
                )
                if absent is None:
                    raise RuntimeError("Prior cleanup outcome cannot be verified")
                already_absent = absent
            # Revalidate the lease, retention and protection after fresh reads.
            lost_lease = self._check_cleanup_lease(account, cid, token, source)
            if lost_lease is not None:
                return lost_lease
            if self._account_key_provider() != account:
                raise RuntimeError("Cleanup account changed before execution")
            if schedules:
                self._store.defer_protected(account, cid, token=token)
                return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid, source=source)
            deferred = self._defer_if_protected(account, cid, source=source, token=token)
            if deferred is not None:
                return deferred
            if task_present:
                from .thinking_client import mutation_scope

                try:
                    with mutation_scope(owner=account, account_key_provider=self._account_key_provider):
                        await delete_task_metadata(client, cid)
                except Exception:
                    pass  # The native request may have been sent. Only read it back.
                if await self._task_is_present(client, account, cid):
                    raise RuntimeError("Cleanup Task goal is still present")
                absent, _details = await observe_chat_absence(
                    client, cid, expected_account=account, account_key_provider=self._account_key_provider,
                )
                if absent is False and source.startswith("http_api:"):
                    result = await delete_with_readback(
                        client, cid, expected_account=account, account_key_provider=self._account_key_provider,
                    )
                    if result.meta.verification_status != "verified_absent":
                        raise RuntimeError("Cleanup Task conversation absence could not be verified")
                elif absent is not True:
                    raise RuntimeError("Cleanup Task conversation absence could not be verified")
            elif not already_absent:
                result = await delete_with_readback(client, cid, expected_account=account,
                                                    account_key_provider=self._account_key_provider)
                if result.meta.verification_status != "verified_absent":
                    raise RuntimeError("Cleanup deletion was not verified")
                if known_task and await self._task_is_present(client, account, cid):
                    raise RuntimeError("Cleanup Task goal is still present")
            if self._account_key_provider() != account:
                raise RuntimeError("Cleanup account changed during read-back")
        except asyncio.CancelledError:
            self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
            raise
        except Exception as error:  # noqa: BLE001 - persist arbitrary upstream failure evidence
            failure = self._record_failure(
                cid,
                attempts=attempts,
                source=source,
                error=error,
                account=account,
            )
            self._store.finish(account, cid, token, verified=False, diagnostic_id=failure.diagnostic_id)
            return failure
        finally:
            renew_task.cancel()
            try:
                await renew_task
            except asyncio.CancelledError:
                pass

        if self._account_key_provider() != account:
            self._store.finish(account, cid, token, verified=False, diagnostic_id=None)
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        lost_lease = self._check_cleanup_lease(account, cid, token, source)
        if lost_lease is not None:
            return lost_lease
        self._store.finish(account, cid, token, verified=True, diagnostic_id=None)
        current = self._store.get(account, cid)
        if current is None or current["state"] != "completed":
            return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid, source=source)
        observation = CleanupObservation(
            state=CleanupState.COMPLETED,
            upstream_chat_id=cid,
            attempts=attempts,
            source=source,
        )
        with self._lock:
            if self._active_account == account and self._account_key_provider() == account:
                self._pending_cleanup.pop(cid, None)
                self._completed_cleanup[cid] = observation
                self._cleanup_observations[cid] = observation

        logger.info("已删除远端 Gemini 对话: %s", cid)
        return observation

    def _defer_if_protected(
        self, account: str, cid: str, *, source: str, token: str | None = None,
    ) -> CleanupObservation | None:
        try:
            protected = self._cleanup_guard(cid)
        except Exception as error:
            logger.warning("Cleanup protection could not be checked error_type=%s", type(error).__name__)
            protected = True
        if not protected:
            return None
        self._store.defer_protected(account, cid, token=token)
        record = self._store.get(account, cid)
        state = {"retained": CleanupState.RETAINED, "completed": CleanupState.ALREADY_COMPLETED}.get(
            record["state"] if record else "", CleanupState.PENDING
        )
        return CleanupObservation(
            state=state, upstream_chat_id=cid, source=source,
            attempts=record["attempts"] if record else 0,
            delete_at=record["delete_at"] if record else None,
        )

    def _record_failure(
        self,
        cid: str,
        *,
        attempts: int,
        source: str,
        error: BaseException,
        account: str | None = None,
    ) -> CleanupObservation:
        diagnostic_id = new_diagnostic_id()
        observation = CleanupObservation(
            state=CleanupState.FAILED,
            upstream_chat_id=cid,
            attempts=attempts,
            diagnostic_id=diagnostic_id,
            source=source,
        )
        with self._lock:
            if self._active_account == account and self._account_key_provider() == account:
                pending = self._pending_cleanup.get(cid)
                if pending is None:
                    pending = CleanupTask(delete_at=time.time(), source=source)
                    self._pending_cleanup[cid] = pending
                pending.attempts = attempts
                pending.last_diagnostic_id = diagnostic_id
                self._cleanup_observations[cid] = observation
        logger.warning(
            "删除远端 Gemini 对话失败 cid=%s diagnostic_id=%s error_type=%s",
            cid,
            diagnostic_id,
            type(error).__name__,
        )
        return observation

    def record_cleanup_failure(
        self,
        cid: str | None,
        error: BaseException,
        *,
        source: str = "",
        expected_account: str | None = None,
    ) -> CleanupObservation:
        """Persist a failure that occurred before the upstream delete call."""
        if cid is None:
            return CleanupObservation(source=source)
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(
                state=CleanupState.INVALID_ID,
                source=source,
            )
        account = self._account()
        if expected_account is not None and not account_matches(expected_account, account):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        with self._lock:
            pending = self._pending_cleanup.get(cid)
            attempts = (pending.attempts if pending is not None else 0) + 1
        failure = self._record_failure(
            cid,
            attempts=attempts,
            source=source,
            error=error,
            account=account,
        )
        if account:
            self._store.schedule(account, cid, time.time(), source, retain=False)
            assert failure.diagnostic_id is not None
            self._store.record_failure(account, cid, failure.diagnostic_id)
        return failure

    async def cleanup_due_chats(
        self,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
    ) -> int:
        """清理已经到期的远端 Gemini chat。"""
        results = await self.cleanup_due_chat_results(
            client=client,
            client_initializer=client_initializer,
        )
        return sum(result.state is CleanupState.COMPLETED for result in results)

    async def cleanup_due_chat_results(
        self,
        client: Any = None,
        client_initializer: Callable[[], Any] | None = None,
    ) -> tuple[CleanupObservation, ...]:
        """Clean due chats and retain a diagnosable result for every attempt."""
        account = self._account()
        if not account:
            return ()
        now = time.time()
        due_cids = [cid for cid, data in self.list_pending_cleanup().items() if data.delete_at <= now]

        if not due_cids:
            return ()

        if client is None:
            if client_initializer is not None:
                client = client_initializer()
                if inspect.isawaitable(client):
                    client = await client
            elif self._client_provider is not None:
                client = self._client_provider()

        results = []
        for cid in due_cids:
            if self._account_key_provider() != account:
                break
            results.append(await self.delete_chat_result(cid, client=client, _expected_account=account))
        return tuple(results)

    def list_pending_cleanup(self) -> dict[str, CleanupTask]:
        """返回待自动删除的远端 chat。"""
        account = self._account()
        if not account:
            return {}
        return {
            row["chat_id"]: CleanupTask(
                delete_at=row["delete_at"], source=row["source"], attempts=row["attempts"],
                last_diagnostic_id=row["diagnostic_id"],
            )
            for row in self._store.pending(account)
        }

    def get_cleanup_observation(
        self,
        cid: str | None,
    ) -> CleanupObservation | None:
        """Return the latest observable result without exposing raw failures."""
        if not is_valid_remote_chat_id(cid):
            return None
        account = self._account()
        if not account:
            return None
        record = self._store.get(account, cid)
        if record:
            states = {"pending": CleanupState.FAILED if record["diagnostic_id"] else CleanupState.PENDING,
                      "retained": CleanupState.RETAINED,
                      "completed": CleanupState.COMPLETED}
            return CleanupObservation(
                state=states[record["state"]], upstream_chat_id=cid, attempts=record["attempts"],
                diagnostic_id=record["diagnostic_id"], source=record["source"], delete_at=record["delete_at"],
            )
        with self._lock:
            return self._cleanup_observations.get(cid)

    def list_cleanup_observations(self) -> dict[str, CleanupObservation]:
        """Return a snapshot of pending, completed, retained, and failed states."""
        account = self._account()
        if not account:
            return {}
        result: dict[str, CleanupObservation] = {}
        for row in self._store.all_records(account):
            observation = self.get_cleanup_observation(row["chat_id"])
            if observation is not None:
                result[row["chat_id"]] = observation
        return result

__all__ = ['CleanupTask', '_RemoteChatCleanupOpsMixin']
