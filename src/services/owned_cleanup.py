"""Explicit maintenance of exact, currently owned cleanup records.

No target discovery, remote mutation protocol, retry budget or lease policy is
introduced here. The core cleanup manager still performs the entire deletion
and its exact Task/chat read-back. MCP validates the local plan, client scope
and durable result at the boundaries at which its callers can trust them.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import inspect
import re
import time
from typing import Any

from gemini_web_core.infrastructure.account_identity import account_matches
from gemini_web_core.infrastructure.rpc_contracts import get_contract

from ..domain import CleanupObservation, CleanupState, DomainErrorCode, DomainResult, DomainWarning, OperationState
from .cleanup_ledger import (
    CleanupLedger, CleanupLedgerError, LedgerEntry, LedgerFile, check_cleanup_ledger_file,
    read_cleanup_ledger, valid_cleanup_id,
)

_DIAGNOSTIC = re.compile(r"diag_[0-9a-f]{32}\Z")


class _AccountChanged(PermissionError):
    """The original request's account can no longer be trusted."""


class _ClientUnverified(PermissionError):
    """The initialized transport cannot prove compatibility with that account."""


def _check_account(manager: Any, owner: str) -> None:
    try:
        current = manager._account_key_provider()
    except Exception:
        raise _AccountChanged("Cleanup account unavailable.") from None
    if current != owner:
        raise _AccountChanged("Cleanup account changed.")
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


@dataclass(frozen=True)
class CleanupReceipt(CleanupObservation):
    """An exact public decision; never echo a raw, unrelated core observation."""

    verification: str = "unverified"
    reason: str | None = None


def _receipt(entry: LedgerEntry, state: CleanupState, *, verification: str = "unverified",
             reason: str | None = None, diagnostic: str | None = None,
             idempotent: bool = False) -> CleanupReceipt:
    row = entry.row
    return CleanupReceipt(
        state=state, upstream_chat_id=entry.chat_id, attempts=row.attempts if row else 0,
        diagnostic_id=diagnostic, idempotent=idempotent, verification=verification, reason=reason,
    )


def _guard(manager: Any, owner: str, cid: str) -> tuple[bool, bool]:
    _check_account(manager, owner)
    try:
        protected = manager._cleanup_guard(cid)
    except Exception:
        _check_account(manager, owner)
        return True, False
    _check_account(manager, owner)
    return (protected, True) if type(protected) is bool else (True, False)


def _fresh_entry(manager: Any, owner: str, file: LedgerFile, planned: LedgerEntry) -> LedgerEntry:
    _check_account(manager, owner)
    check_cleanup_ledger_file(manager._store, file)
    snapshot = read_cleanup_ledger(manager._store, owner, cid=planned.chat_id)
    _check_account(manager, owner)
    if snapshot.file != file:
        raise CleanupLedgerError("Cleanup ledger was replaced.")
    current = snapshot.exact(planned.chat_id)
    if current is None:
        raise CleanupLedgerError("The original owned cleanup row disappeared.")
    if planned.row is None or current.row is None or current.row.account_key != planned.row.account_key:
        raise CleanupLedgerError("The original owned cleanup row is ambiguous.")
    return current


def _preflight(entry: LedgerEntry, *, action: str, manager: Any, owner: str) -> CleanupReceipt | None:
    row = entry.row
    if row is None:
        return _receipt(entry, CleanupState.FAILED, reason=entry.verification)
    if row.state == "retained":
        return _receipt(entry, CleanupState.RETAINED, verification="ledger_only", reason="retained")
    if action == "retry" and row.verified_absence:
        # Another cooperating worker may have completed it since planning.
        # This is durable ledger absence evidence, not a new remote read.
        return _receipt(entry, CleanupState.ALREADY_COMPLETED, verification="ledger_only",
                        reason="already_completed", idempotent=True)
    now = time.time()
    if row.leased(now):
        return _receipt(entry, CleanupState.PENDING, verification="deferred", reason="lease_active")
    if action == "retry" and row.state == "pending" and row.delete_at > now:
        return _receipt(entry, CleanupState.PENDING, verification="deferred", reason="not_due")
    protected, verified = _guard(manager, owner, entry.chat_id)
    if protected:
        return _receipt(entry, CleanupState.PENDING, verification="deferred",
                        reason="protected" if verified else "protection_unverified")
    return None


class _OwnedCleanupClient:
    """A request-local fence around the actual initialized SDK transport.

    Core 0.1.30's recheck entrypoint has no expected-account argument. Keep
    the original owner and exact ledger row at each exposed SDK call, without
    replacing any core request parser, mutation scope or lease decision.
    """

    def __init__(self, client: Any, manager: Any, owner: str, file: LedgerFile, target: LedgerEntry):
        self.client, self.manager, self.owner, self.file = client, manager, owner, file
        self.target = target
        self.active = True
        self.exact_history_read = False

    def check(self) -> None:
        if not self.active:
            raise _ClientUnverified("Cleanup observation is no longer active.")
        _check_account(self.manager, self.owner)
        try:
            missing = object()
            cookies: Any = getattr(self.client, "cookies", missing)
            if cookies is not missing:
                psid = cookies.get("__Secure-1PSID")
                if (not isinstance(psid, str) or not psid or not account_matches(
                        hashlib.sha256(psid.encode()).hexdigest(), self.owner)):
                    raise _ClientUnverified("Cleanup client identity cannot be verified.")
            if self.client is None or getattr(self.client, "_running", True) is False:
                raise _ClientUnverified("Cleanup client is unavailable.")
        except Exception:
            _check_account(self.manager, self.owner)
            raise _ClientUnverified("Cleanup client identity cannot be verified.") from None
        _check_account(self.manager, self.owner)
        check_cleanup_ledger_file(self.manager._store, self.file)

    def _check_target(self) -> LedgerEntry:
        self.check()
        current = _fresh_entry(self.manager, self.owner, self.file, self.target)
        self.check()
        return current

    def _authorize_call(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
        current = self._check_target()
        cid = self.target.chat_id
        history_read = False
        # Compare with the actual core registry rather than duplicating its
        # serializer or mutation contract. No other conversation may be read.
        if name == "delete_chat":
            if args != (cid,) or kwargs:
                raise CleanupLedgerError("Cleanup dispatch did not identify the owned chat.")
            mutation = True
        else:
            if len(args) != 1 or not isinstance(args[0], (list, tuple)) or len(args[0]) != 1:
                raise CleanupLedgerError("Cleanup RPC did not identify an exact owned chat.")
            request = args[0][0]
            mutation = False
            for key in ("history.exact", "tasks.get", "tasks.schedule_refs", "tasks.delete"):
                try:
                    contract = get_contract(key)
                except KeyError:
                    continue  # This core version does not expose that contract.
                arguments: dict[str, Any] = {"chat_id": cid}
                if key == "history.exact":
                    arguments["limit"] = 1
                if (request.rpcid == contract.rpc_id and request.payload == contract.build_payload(**arguments)):
                    mutation = contract.mode == "mutation"
                    history_read = key == "history.exact"
                    break
            else:
                raise CleanupLedgerError("Cleanup RPC did not identify the owned chat.")
        if mutation:
            protected, known = _guard(self.manager, self.owner, cid)
            latest = self._check_target()
            row = latest.row
            if (current.row is None or row is None or row.state != "pending" or not row.leased(time.time())
                    or row.lease_token != current.row.lease_token or protected or not known):
                raise CleanupLedgerError("Cleanup mutation does not have current durable authority.")
        self.check()
        return history_read

    def __getattr__(self, name: str) -> Any:
        if name not in {"delete_chat", "_batch_execute"}:
            raise AttributeError(name)
        self.check()
        value = getattr(self.client, name)
        if not callable(value):
            raise AttributeError(name)

        async def guarded(*args: Any, **kwargs: Any) -> Any:
            history_read = self._authorize_call(name, args, kwargs)
            try:
                result = value(*args, **kwargs)
                result = await result if inspect.isawaitable(result) else result
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception:
                self._check_target()
                raise
            self._check_target()
            self.exact_history_read |= history_read
            return result

        return guarded


def _verified_receipt(entry: LedgerEntry, observation: Any, *, action: str,
                      exact_history_read: bool) -> CleanupReceipt:
    """Trust the core result only for its exact, freshly re-read ledger row."""
    if (not isinstance(observation, CleanupObservation) or observation.upstream_chat_id != entry.chat_id
            or type(observation.state) is not CleanupState or type(observation.attempts) is not int
            or not 0 <= observation.attempts <= 2**53 - 1 or type(observation.idempotent) is not bool):
        return _receipt(entry, CleanupState.FAILED, reason="invalid_cleanup_receipt")
    state = observation.state
    if state in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED}:
        if (entry.row is None or not entry.row.verified_absence or observation.diagnostic_id is not None):
            return _receipt(entry, CleanupState.FAILED, reason="completion_not_verified")
        # The core may join another worker or see an already-completed row.
        # Preserve its exact evidence without claiming a fresh retry read.
        verification = ("core_recheck" if exact_history_read and action == "recheck" else
                        "core_completion" if exact_history_read and state is CleanupState.COMPLETED else "ledger_only")
        return _receipt(entry, state, verification=verification, idempotent=observation.idempotent)
    if state is CleanupState.RETAINED:
        if entry.row is not None and entry.row.state == "retained":
            return _receipt(entry, state, verification="ledger_only", reason="retained", idempotent=observation.idempotent)
        return _receipt(entry, CleanupState.FAILED, reason="retention_not_verified")
    if state is CleanupState.PENDING:
        return _receipt(entry, state, verification="deferred", reason="core_deferred", idempotent=observation.idempotent)
    diagnostic = observation.diagnostic_id
    safe_diagnostic = diagnostic if isinstance(diagnostic, str) and _DIAGNOSTIC.fullmatch(diagnostic) else None
    return _receipt(entry, CleanupState.FAILED, reason="cleanup_unverified", diagnostic=safe_diagnostic,
                    idempotent=observation.idempotent)


def _account_changed_cleanup(total: int, attempted: int, *, verification: str = "account_changed_cleanup_unverified") -> DomainResult[dict]:
    # Keep only aggregate uncertainty; previous-account observations cannot
    # be returned to a new account or an unverifiable initialized transport.
    return DomainResult.success({
        "items": [], "count": 0, "verified_absent_count": 0, "target_count": total,
        "attempted_count": attempted, "unprocessed_count": total - attempted, "unverified_count": total,
    }, operation_state=OperationState.PARTIAL, verification_status=verification)


def _account_changed_read() -> DomainResult[dict]:
    return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "The cleanup account changed.",
                                verification_status="account_mismatch")


def _ledger_failure() -> DomainResult[dict]:
    return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The cleanup ledger could not be verified.",
                                verification_status="cleanup_ledger_unverified")


def _ledger_warnings(invalid_count: int) -> tuple[DomainWarning, ...]:
    return (DomainWarning(code="cleanup_ledger_unverified",
                          message="Some cleanup records could not be identified safely."),) if invalid_count else ()


def _list_cleanup(manager: Any, owner: str, snapshot: CleanupLedger, *, limit: int, offset: int,
                  include_completed: bool) -> DomainResult[dict]:
    entries = [entry for entry in snapshot.entries if include_completed or entry.row is None or entry.row.state != "completed"]
    page = entries[offset:offset + limit]
    items: list[dict[str, Any]] = []
    uncertain = snapshot.invalid_count > 0 or any(entry.row is None for entry in entries)
    for entry in page:
        _check_account(manager, owner)
        row = entry.row
        if row is None:
            items.append({"chat_id": entry.chat_id, "cleanup_state": "ambiguous" if entry.verification == "ledger_conflict" else "unverified",
                          "verification": entry.verification, "attempts": None,
                          "cleanup_protected": True, "protection_verified": False})
            continue
        protected, guard_verified = _guard(manager, owner, entry.chat_id)
        uncertain |= not guard_verified
        items.append({"chat_id": row.chat_id, "cleanup_state": row.state,
                      "verification": "ledger_only", "attempts": row.attempts,
                      "cleanup_protected": protected, "protection_verified": guard_verified})
    check_cleanup_ledger_file(manager._store, snapshot.file)
    _check_account(manager, owner)
    return DomainResult.success({
        "items": items, "total_count": len(entries), "offset": offset, "limit": limit,
        "has_more": offset + len(page) < len(entries), "invalid_record_count": snapshot.invalid_count,
        "ambiguous_count": sum(entry.verification == "ledger_conflict" for entry in entries),
        "unverified_record_count": sum(entry.verification == "ledger_unverified" for entry in entries),
    }, operation_state=OperationState.PARTIAL if uncertain else OperationState.COMPLETED,
        verification_status="ownership_ledger_partial" if uncertain else "ownership_ledger_observed",
        warnings=_ledger_warnings(snapshot.invalid_count))


def _batch_result(receipts: list[CleanupReceipt], *, target_count: int, attempted: int,
                  invalid_count: int, stopped: bool) -> DomainResult[dict]:
    verified = sum(item.state in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED} for item in receipts)
    core_proof = sum(item.verification in {"core_completion", "core_recheck"} for item in receipts)
    unprocessed = target_count - len(receipts)
    partial = verified != target_count or invalid_count > 0 or stopped
    warnings = list(_ledger_warnings(invalid_count))
    if stopped:
        warnings.append(DomainWarning(code="cleanup_batch_stopped",
                                      message="Cleanup stopped on an unverified outcome. Inspect the original target before retrying."))
    status = ("cleanup_batch_unverified" if stopped else
              "cleanup_readback_observed" if core_proof else
              "cleanup_ledger_observed" if target_count else "no_pending_owned_cleanup")
    if invalid_count and not target_count:
        status = "cleanup_ledger_unverified"
    return DomainResult.success({
        "items": receipts, "count": len(receipts), "verified_absent_count": verified,
        "target_count": target_count, "attempted_count": attempted, "unprocessed_count": unprocessed,
        "unverified_count": target_count - verified, "invalid_record_count": invalid_count,
        "core_receipt_count": core_proof,
    }, operation_state=OperationState.PARTIAL if partial else OperationState.COMPLETED,
        verification_status=status, warnings=tuple(warnings))


async def owned_cleanup_result(action: str, *, chat_id: str | None = None, limit: int = 50,
                               offset: int = 0, include_completed: bool = False,
                               manager: Any = None, client_provider: Any = None, initializer: Any = None) -> DomainResult[dict]:
    from gemini_web_core.client_wrapper import _cleanup_manager, get_gemini_client, initialize_client

    if (not isinstance(action, str) or action not in {"list", "retry", "recheck"}
            or type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0
            or type(include_completed) is not bool or (chat_id is not None and not valid_cleanup_id(chat_id))
            or (action == "recheck" and (not chat_id or offset))):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid cleanup action, chat identity or pagination.",
                                    verification_status="input_rejected")
    manager = _cleanup_manager if manager is None else manager
    client_provider = get_gemini_client if client_provider is None else client_provider
    initializer = initialize_client if initializer is None else initializer
    try:
        account = manager._account()
    except Exception:
        return _account_changed_read()
    if not isinstance(account, str) or not account:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "A Gemini authentication context is required.")
    try:
        _check_account(manager, account)
        snapshot = read_cleanup_ledger(manager._store, account, cid=chat_id)
        _check_account(manager, account)
        if chat_id is not None and not snapshot.entries:
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The chat is not in this account's MCP ownership ledger.")
        if action == "list":
            return _list_cleanup(manager, account, snapshot, limit=limit, offset=offset, include_completed=include_completed)
    except _AccountChanged:
        return _account_changed_read()
    except Exception:
        return _ledger_failure()

    planned = [entry for entry in snapshot.entries if action == "recheck" or entry.pending_possible][offset:offset + limit]
    receipts: list[CleanupReceipt] = []
    attempted = 0
    stopped = False
    client: Any = None
    initialized = False
    try:
        for entry in planned:
            _check_account(manager, account)
            # Ambiguity at planning cannot become implicit permission after
            # a later row disappears. The caller must inspect it again.
            current = entry
            scope: _OwnedCleanupClient | None = None
            try:
                if entry.row is None:
                    receipts.append(_receipt(entry, CleanupState.FAILED, reason=entry.verification))
                    continue
                current = _fresh_entry(manager, account, snapshot.file, entry)
                if (preflight := _preflight(current, action=action, manager=manager, owner=account)) is not None:
                    receipts.append(preflight)
                    continue
                if not initialized:
                    # Empty/deferred/ambiguous batches never initialize the client.
                    await initializer()
                    _check_account(manager, account)
                    client = client_provider()
                    _check_account(manager, account)
                    initialized = True
                    current = _fresh_entry(manager, account, snapshot.file, entry)
                    if (preflight := _preflight(current, action=action, manager=manager, owner=account)) is not None:
                        receipts.append(preflight)
                        continue
                # A stale callable from a previous target never acquires the
                # next target's authority, even if core dispatch is delayed.
                scope = _OwnedCleanupClient(client, manager, account, snapshot.file, current)
                scope._check_target()
                attempted += 1
                if action == "recheck":
                    observation = await manager.recheck_cleanup_result(current.chat_id, client=scope)
                else:
                    observation = await manager.delete_chat_result(current.chat_id, client=scope, _expected_account=account)
                current = scope._check_target()
                receipt = _verified_receipt(current, observation, action=action,
                                            exact_history_read=scope.exact_history_read)
            except (_AccountChanged, _ClientUnverified):
                raise
            except Exception:
                # A lost observation, local I/O or SDK fault is not proof of
                # absence and not permission to send the remaining mutations.
                _check_account(manager, account)
                if scope is not None:
                    try:
                        scope.check()
                    except (_AccountChanged, _ClientUnverified):
                        raise
                    except Exception:
                        pass
                receipt = _receipt(current, CleanupState.FAILED, reason="cleanup_outcome_unverified")
            finally:
                if scope is not None:
                    scope.active = False
            receipts.append(receipt)
            if receipt.state is CleanupState.FAILED:
                stopped = True
                break
        _check_account(manager, account)
    except _AccountChanged:
        return _account_changed_cleanup(len(planned), attempted)
    except _ClientUnverified:
        return _account_changed_cleanup(len(planned), attempted, verification="cleanup_client_identity_unverified")
    except Exception:
        stopped = True
    return _batch_result(receipts, target_count=len(planned), attempted=attempted,
                         invalid_count=snapshot.invalid_count, stopped=stopped)
