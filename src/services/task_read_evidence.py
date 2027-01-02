"""Authority and immutable evidence for explicit, read-only Task account calls.

The core registry, request builders, response parsers and native confirmation
recognition remain the protocol authority. This module binds one observation
to its account, actual client, exact permitted read contracts and deadline.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
import hashlib
import math
from typing import Any, TypeGuard

from gemini_web_core.infrastructure.account_identity import account_matches
from gemini_web_core.infrastructure.rpc_contracts import get_contract
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.domain.web_tasks import (
    STATUS_ACCOUNT_MISMATCH, STATUS_ACCOUNT_REQUIRED, STATUS_READ_ERROR, STATUS_WRONG_IDENTITY,
    WebTask, WebTaskPage,
)

from ..domain import DomainErrorCode

TASK_READ_TIMEOUT = 30.0
TASK_INIT_TIMEOUT = 60.0
_MAX_RESPONSE_CHARS = 8 * 1024 * 1024
_MAX_CURSOR_CHARS = 4096
_MAX_ID_CHARS = 256
_MAX_NUMBER = 2**53 - 1
_READ_CONTRACTS = frozenset({"tasks.list", "tasks.get", "tasks.progress_latest", "tasks.progress_turn"})


class TaskReadError(RuntimeError):
    def __init__(self, code: DomainErrorCode, message: str, verification: str):
        super().__init__(message)
        self.code, self.verification = code, verification


def account_error(*, required: bool = False) -> TaskReadError:
    return TaskReadError(DomainErrorCode.AUTH_REQUIRED, "Gemini Task account changed or is unavailable.",
                         STATUS_ACCOUNT_REQUIRED if required else STATUS_ACCOUNT_MISMATCH)


def evidence_error(*, wrong_identity: bool = False) -> TaskReadError:
    return TaskReadError(DomainErrorCode.VERIFICATION_FAILED, "The Task read could not be verified.",
                         STATUS_WRONG_IDENTITY if wrong_identity else STATUS_READ_ERROR)


def _closed_error() -> TaskReadError:
    return TaskReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "The Task read transport is unavailable.",
                         STATUS_READ_ERROR)


def valid_task_identity(value: object, prefix: str = "c_") -> TypeGuard[str]:
    return (isinstance(value, str) and value.startswith(prefix) and len(prefix) < len(value) <= _MAX_ID_CHARS
            and all(char.isprintable() and not char.isspace() for char in value))


def valid_page_token(value: object, *, allow_empty: bool = False) -> bool:
    return value is None or (
        isinstance(value, str) and (allow_empty or bool(value)) and len(value) <= _MAX_CURSOR_CHARS
        and value == value.strip() and all(char.isprintable() for char in value)
    )


def _account_identity(provider: Callable[[], str | None]) -> str | None:
    try:
        owner = provider()
    except Exception:
        raise account_error() from None
    if owner is None:
        return None
    if (not isinstance(owner, str) or not owner or len(owner) > _MAX_ID_CHARS
            or any(not ch.isprintable() or ch.isspace() for ch in owner)):
        raise account_error()
    return owner


def _valid_time(value: Any) -> bool:
    if value is None:
        return True
    if type(value) in (int, float):
        return abs(value) <= _MAX_NUMBER and math.isfinite(value)
    if not isinstance(value, str) or not 0 < len(value) <= 128 or not value.isprintable():
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def verified_task(value: Any, *, exact_id: str | None = None) -> WebTask:
    """Snapshot and validate the core DTO rather than trusting its raw fields."""
    if not isinstance(value, WebTask):
        raise evidence_error()
    cid, description, status, pinned, created, updated = (
        value.chat_id, value.description, value.upstream_status, value.is_pinned, value.created_at, value.updated_at,
    )
    if not valid_task_identity(cid):
        raise evidence_error()
    if exact_id is not None and cid != exact_id:
        raise evidence_error(wrong_identity=True)
    # Preserve the domain's existing unknown status mapping, including a
    # legacy boolean/negative integer. Never coerce an untyped value to it.
    if (description is not None and not isinstance(description, str)
            or status is not None and (type(status) not in (int, bool) or abs(status) > _MAX_NUMBER)
            or pinned is not None and type(pinned) is not bool
            or not _valid_time(created) or not _valid_time(updated)):
        raise evidence_error()
    return WebTask(cid, description, status, pinned, created, updated)


def verified_task_page(value: Any, *, limit: int, requested_cursor: str | None) -> WebTaskPage[WebTask]:
    if not isinstance(value, WebTaskPage):
        raise evidence_error()
    items, token, omitted = value.items, value.next_page_token, value.unaddressable_count
    if (not isinstance(items, tuple) or len(items) > limit or type(omitted) is not int
            or not 0 <= omitted <= limit - len(items) or not valid_page_token(token)
            or token is not None and (token == requested_cursor or not items and omitted == 0)):
        raise evidence_error()
    rows = tuple(verified_task(item) for item in items)
    if len({item.chat_id for item in rows}) != len(rows):
        raise evidence_error()
    return WebTaskPage(rows, token, omitted)


@dataclass(frozen=True, slots=True)
class _ObservedTaskResponse:
    status_code: int
    text: str


class TaskReadScope:
    """One initialized account and a bounded, non-mutation transport lease."""

    def __init__(self, owner: str, provider: Callable[[], str | None], client: Any, *,
                 client_supplied: bool, deadline: float,
                 contracts: tuple[tuple[str, dict[str, Any]], ...]):
        self.owner, self.provider, self.client = owner, provider, client
        self.client_supplied, self.deadline = client_supplied, deadline
        self.active = True
        self._allowed: frozenset[tuple[str, str]] = self._read_requests(contracts)

    @staticmethod
    def _read_requests(contracts: tuple[tuple[str, dict[str, Any]], ...]) -> frozenset[tuple[str, str]]:
        allowed = set()
        for key, arguments in contracts:
            if key not in _READ_CONTRACTS:
                raise evidence_error()
            contract = get_contract(key)
            if contract.mode != "read":
                raise evidence_error()
            allowed.add((contract.rpc_id, contract.build_payload(**arguments)))
        return frozenset(allowed)

    def check_account(self) -> None:
        if _account_identity(self.provider) != self.owner:
            raise account_error()

    def check(self) -> None:
        self.check_account()
        if not self.active or asyncio.get_running_loop().time() >= self.deadline:
            raise TimeoutError("Task observation expired.")
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        if self.client_supplied:
            if self.client is None or getattr(self.client, "_running", True) is False:
                raise _closed_error()
            try:
                missing = object()
                jar: Any = getattr(self.client, "cookies", missing)
                if jar is not missing:
                    psid = jar.get("__Secure-1PSID")
                    if (not isinstance(psid, str) or not psid or not account_matches(
                            hashlib.sha256(psid.encode()).hexdigest(), self.owner)):
                        raise account_error()
            except Exception:
                self.check_account()
                raise account_error() from None
        self.check_account()

    def close(self) -> None:
        self.active = False

    async def invoke(self, callback: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        async def issue() -> Any:
            self.check()
            token = _active_task_read.set(self)
            try:
                return await callback(*args)
            finally:
                _active_task_read.reset(token)

        self.check()
        try:
            result = await await_before_deadline(issue(), timeout=self.deadline - asyncio.get_running_loop().time())
        except Exception:
            self.check()
            raise
        self.check()
        return result

    def guarded_transport(self, client: Any) -> _TaskReadTransport:
        self.check()
        if not self.client_supplied or client is not self.client:
            raise account_error()
        return _TaskReadTransport(self)


class _TaskReadTransport:
    """Expose only the real core read contract calls authorized for this request."""

    def __init__(self, scope: TaskReadScope):
        self._scope = scope

    async def _batch_execute(self, requests: Any, **kwargs: Any) -> _ObservedTaskResponse:
        scope = self._scope
        scope.check()
        if not isinstance(requests, (tuple, list)) or len(requests) != 1:
            raise evidence_error()
        rpc_id, payload = getattr(requests[0], "rpcid", None), getattr(requests[0], "payload", None)
        if not isinstance(rpc_id, str) or not isinstance(payload, str) or (rpc_id, payload) not in scope._allowed:
            raise evidence_error()
        call = getattr(scope.client, "_batch_execute", None)
        if not callable(call):
            raise _closed_error()
        scope.check()
        try:
            response = await call(requests, **kwargs)
        except Exception:
            scope.check()
            raise
        scope.check()
        status, text = getattr(response, "status_code", None), getattr(response, "text", None)
        if type(status) is not int or not isinstance(text, str) or len(text) > _MAX_RESPONSE_CHARS:
            raise evidence_error()
        scope.check()
        return _ObservedTaskResponse(status, text)


_active_task_read: ContextVar[TaskReadScope | None] = ContextVar("active_task_read", default=None)


def guarded_task_client(client: Any) -> Any:
    """Bind the core transport only on the explicit read path, never on writes."""
    scope = _active_task_read.get()
    return client if scope is None else scope.guarded_transport(client)


def current_task_read_client() -> _TaskReadTransport:
    scope = _active_task_read.get()
    if scope is None:
        raise account_error()
    return scope.guarded_transport(scope.client)


def valid_timeout(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value <= _MAX_NUMBER and math.isfinite(value)


async def begin_task_read(initializer: Callable[[], Awaitable[Any]],
                          account_key: Callable[[], str | None], client_provider: Callable[[], Any] | None,
                          *, init_timeout: float, read_timeout: float,
                          contracts: tuple[tuple[str, dict[str, Any]], ...]) -> TaskReadScope:
    """Allow first authentication binding, but capture it before provider access."""
    original = _account_identity(account_key)

    def check_initial_owner() -> str | None:
        nonlocal original
        current = _account_identity(account_key)
        if original is not None and original != current:
            raise account_error()
        if original is None:
            original = current
        return current

    async def initialize() -> None:
        check_initial_owner()
        await initializer()

    try:
        await await_before_deadline(initialize(), timeout=init_timeout)
    except Exception:
        check_initial_owner()
        raise
    owner = check_initial_owner()
    if owner is None:
        raise account_error(required=True)
    deadline = asyncio.get_running_loop().time() + read_timeout
    try:
        client = client_provider() if client_provider is not None else None
    except Exception:
        check_initial_owner()
        raise
    scope = TaskReadScope(owner, account_key, client, client_supplied=client_provider is not None,
                          deadline=deadline, contracts=contracts)
    try:
        scope.check()
    except BaseException:
        scope.close()
        raise
    return scope
