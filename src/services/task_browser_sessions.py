"""Short-lived, process-local reuse of exact Task browser connections."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import logging
import time
from typing import Any, AsyncIterator
from weakref import WeakKeyDictionary

from gemini_web_core.infrastructure.account_identity import current_account_key
from ..infrastructure.task_browser import browser_client_matches, browser_identity
from .task_browser_transport import task_browser_connection

logger = logging.getLogger(__name__)
MAX_CONNECTIONS = 4
IDLE_TTL_SECONDS = 120.0
_CLOSE_TIMEOUT = 5.0
_CONNECT_TIMEOUT = 60.0

_Key = tuple[str, int, str, str, str, str]


@dataclass(eq=False)
class _Entry:
    key: _Key
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    context: Any = None
    rfb: Any = None
    opened: bool = False
    opening: asyncio.Task[Any] | None = None
    closing: asyncio.Task[None] | None = None
    last_used: float = field(default_factory=time.monotonic)
    borrowers: int = 0
    invalid: bool = False
    timer: asyncio.TimerHandle | None = None


class _Pool:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.entries: dict[_Key, _Entry] = {}
        self.draining = False


_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, _Pool] = WeakKeyDictionary()


def _pool() -> _Pool:
    loop = asyncio.get_running_loop()
    if loop not in _pools:
        _pools[loop] = _Pool()
    return _pools[loop]


def _identity(client: Any, observed: dict[str, Any]) -> _Key:
    account = current_account_key()
    if not account or not browser_client_matches(client, account):
        raise ValueError("Task browser account is unavailable.")
    metadata = browser_identity(observed)
    # The opaque connection token is intentionally omitted: the same VM can
    # advertise a refreshed token without becoming a different browser.
    digest = hashlib.sha256((metadata[0] + "\0" + metadata[1]).encode()).hexdigest()
    return account, id(client), metadata[2], metadata[3], observed["candidate"][0], digest


def _check(client: Any, observed: dict[str, Any], key: _Key) -> None:
    if _identity(client, observed) != key:
        raise ValueError("Task browser identity or account changed.")


def _cancel_timer(entry: _Entry) -> None:
    if entry.timer is not None:
        entry.timer.cancel()
        entry.timer = None


def _retire_pool_if_drained(pool: _Pool) -> None:
    # Keep the old pool permanently draining once detached, so a waiter with
    # that reference cannot create a competing pool during shutdown.
    loop = asyncio.get_running_loop()
    if pool.draining and not pool.entries and _pools.get(loop) is pool:
        del _pools[loop]


async def _retire(pool: _Pool, entry: _Entry) -> None:
    """Own a closing slot until its context (even a late open) actually exits."""
    try:
        if entry.opening is not None:
            try:
                await entry.opening
                entry.opened = True
            except (Exception, asyncio.CancelledError):
                # An unsuccessful __aenter__ owns its own exception cleanup.
                pass
            finally:
                entry.opening = None
        if entry.context is not None and entry.opened:
            await entry.context.__aexit__(None, None, None)
    except Exception as error:
        logger.warning("Task browser viewer teardown unverified error_type=%s", type(error).__name__)
    finally:
        entry.context = entry.rfb = None
        entry.opened = False
        async with pool.lock:
            if pool.entries.get(entry.key) is entry:
                del pool.entries[entry.key]
            _retire_pool_if_drained(pool)


def _invalidate(pool: _Pool, entry: _Entry) -> asyncio.Task[None] | None:
    """Called under pool.lock; retirement itself never holds that lock."""
    entry.invalid = True
    _cancel_timer(entry)
    if entry.borrowers == 0 and entry.closing is None:
        entry.closing = asyncio.create_task(_retire(pool, entry))
    return entry.closing


async def _wait_for_retirement(tasks: set[asyncio.Task[None]]) -> bool:
    if not tasks:
        return True
    # Do not wait forever for cancellation-resistant close, nor detach its
    # capacity reservation. The task retains the slot until it terminates.
    _, pending = await asyncio.wait(tasks, timeout=_CLOSE_TIMEOUT)
    return not pending


async def _expire(pool: _Pool, entry: _Entry) -> None:
    async with pool.lock:
        if pool.entries.get(entry.key) is not entry or entry.borrowers or entry.lock.locked() or entry.invalid:
            return
        if time.monotonic() - entry.last_used < IDLE_TTL_SECONDS:
            _arm(pool, entry)
            return
        task = _invalidate(pool, entry)
    if task is not None:
        await _wait_for_retirement({task})


def _arm(pool: _Pool, entry: _Entry) -> None:
    _cancel_timer(entry)
    delay = max(0.0, IDLE_TTL_SECONDS - (time.monotonic() - entry.last_used))
    loop = asyncio.get_running_loop()
    entry.timer = loop.call_later(delay, lambda: loop.create_task(_expire(pool, entry)))


async def _acquire(pool: _Pool, client: Any, observed: dict[str, Any], key: _Key) -> _Entry:
    while True:
        retire: set[asyncio.Task[None]] = set()
        async with pool.lock:
            _check(client, observed, key)
            if pool.draining:
                raise RuntimeError("Task browser connection pool is draining.")
            # A different account/client or a different VM for the same turn
            # retires the original session before a replacement can open.
            for old_key, old in list(pool.entries.items()):
                if (old_key[0] != key[0] or old_key[1] != key[1]
                        or old_key[2:5] == key[2:5] and old_key[5] != key[5]):
                    task = _invalidate(pool, old)
                    if task is not None:
                        retire.add(task)
            entry = pool.entries.get(key)
            if entry is not None and not entry.invalid:
                entry.borrowers += 1
                _cancel_timer(entry)
                return entry

            if any(item.invalid and item.borrowers for item in pool.entries.values()):
                raise RuntimeError("A previous Task browser viewer is still retiring.")
            retire.update(item.closing for item in pool.entries.values() if item.closing is not None)
            if not retire and len(pool.entries) >= MAX_CONNECTIONS:
                idle = [item for item in pool.entries.values()
                        if not item.invalid and not item.borrowers and not item.lock.locked()]
                if not idle:
                    raise RuntimeError("Task browser connection capacity is busy.")
                oldest = min(idle, key=lambda item: item.last_used)
                task = _invalidate(pool, oldest)
                if task is not None:
                    retire.add(task)
            if not retire:
                entry = _Entry(key)
                entry.borrowers = 1
                pool.entries[key] = entry
                return entry
        if not await _wait_for_retirement(retire):
            raise RuntimeError("A previous Task browser viewer has not finished closing.")


async def _open_entry(entry: _Entry, client: Any, observed: dict[str, Any], key: _Key) -> None:
    identity = browser_identity(observed)
    metadata: list[Any] = [None] * 12
    metadata[4], metadata[5], metadata[11] = identity[0], identity[1], identity[4]
    candidate: list[Any] = [None] * 13
    candidate[0], candidate[12] = key[4], [{"62": metadata}]
    reduced = {"chat_id": key[2], "response_id": key[3], "candidate_id": key[4], "candidate": candidate}
    entry.context = task_browser_connection(client, reduced)
    task = asyncio.create_task(entry.context.__aenter__())
    entry.opening = task
    try:
        done, _ = await asyncio.wait({task}, timeout=_CONNECT_TIMEOUT)
        if not done:
            raise TimeoutError("Task browser connection deadline expired.")
        entry.rfb = task.result()
        entry.opened = True
        entry.opening = None
    except BaseException:
        entry.invalid = True
        if not task.done():
            task.cancel()
        # Keep the context/open task for retirement if its entry completes late.
        raise


async def _release(pool: _Pool, entry: _Entry) -> None:
    async with pool.lock:
        entry.borrowers -= 1
        entry.last_used = time.monotonic()
        if entry.invalid:
            task = _invalidate(pool, entry)
        else:
            task = None
            if entry.borrowers == 0:
                _arm(pool, entry)
    if task is not None:
        await _wait_for_retirement({task})


@asynccontextmanager
async def pooled_task_browser_connection(client: Any, observed: dict[str, Any]) -> AsyncIterator[Any]:
    """Borrow one exact browser session; never replay an input or retain its response."""
    key = _identity(client, observed)
    pool = _pool()
    entry = await _acquire(pool, client, observed, key)
    acquired = False
    try:
        async with entry.lock:
            acquired = True
            _check(client, observed, key)
            if entry.invalid:
                raise ValueError("Task browser connection is no longer current.")
            if not entry.opened:
                await _open_entry(entry, client, observed, key)
                _check(client, observed, key)
                if entry.invalid:
                    raise ValueError("Task browser connection is no longer current.")
            try:
                yield entry.rfb
                _check(client, observed, key)
            except BaseException:
                entry.invalid = True
                raise
    except BaseException:
        # Cancellation while queued for the lease did not use the viewer
        # and must not poison an unrelated healthy active borrower.
        if acquired:
            entry.invalid = True
        raise
    finally:
        # The lease release must still run if the owning caller is cancelled
        # while waiting for the pool lock or an independent close.
        await asyncio.shield(_release(pool, entry))


async def close_task_browser_sessions() -> None:
    """Stop new borrows; active borrowers retire normally without interrupted input."""
    loop = asyncio.get_running_loop()
    pool = _pools.get(loop)
    if pool is None:
        return
    async with pool.lock:
        pool.draining = True
        tasks = set()
        for entry in tuple(pool.entries.values()):
            task = _invalidate(pool, entry)
            if task is not None:
                tasks.add(task)
        _retire_pool_if_drained(pool)
    # Active entries close only after their borrowers leave. A late close
    # keeps the old pool draining rather than opening a second viewer.
    await _wait_for_retirement(tasks)
