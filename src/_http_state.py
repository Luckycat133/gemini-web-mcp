"""Sticky chat LRU store, concurrency limiter, and API error classification for the HTTP gateway."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import os
import re
import time
from typing import Any

from gemini_webapi.exceptions import (
    APIError as SDKAPIError,
    AuthError as SDKAuthError,
    ModelInvalidError as SDKModelInvalidError,
    TemporarilyBlockedError as SDKTemporarilyBlockedError,
    TimeoutError as SDKTimeoutError,
    UsageLimitExceededError as SDKUsageLimitExceededError,
)

from .constants import is_generation_failure_reply, is_research_refusal_reply
from .domain.results import DomainErrorCode, classify_exception
from .services.process_session_transport import is_process_session_metadata

_STICKY_MAX_SESSIONS = 128
_PROVISIONAL_BUFFER_MAX_CHARS = 160
_STICKY_IDLE_TTL_SECONDS = 600.0
_STICKY_MAX_CHECKPOINTS_PER_CHAT = 4
_DEFAULT_MAX_CONCURRENCY = 2
_DEFAULT_MAX_QUEUE = 8
_DEFAULT_QUEUE_TIMEOUT_SECONDS = 120.0
_SERIALIZED_STREAM_MODELS = frozenset({"neon", "carbon"})
_SWEEP_INTERVAL_SECONDS = 30.0
_CODE_1095_COOLDOWN_SECONDS = 20.0
_CANNED_REFUSAL_REPLIES = frozenset({
    "由于程序代码的局限，我没法办到。",
    "由于程序代码的局限，我没法办到",
    "由于程序代码的局限，我无法提供这方面的帮助。",
    "由于程序代码的局限，我无法提供这方面的帮助",
})
_CANNED_REFUSAL_RE = re.compile(
    r"\A(?:"
    r"由于程序代码的局限|"
    r"(?:很)?抱歉[，,]?\s*我(?:无法|不能|没法|帮不了)|"
    r"我(?:无法|不能|没法)(?:提供这方面的帮助|协助|帮助|满足|处理|完成|回答这个问题)|"
    r"出于安全(?:原因|考虑|政策)|"
    r"I(?:'m| am) sorry,?\s*(?:but\s+)?I (?:can['’]t|cannot) (?:help|assist|fulfill|comply|do that)|"
    r"I (?:can['’]t|cannot) (?:help|assist) with that|"
    r"Sorry,?\s*I (?:can['’]t|cannot) (?:help|assist|do that)"
    r")",
    re.IGNORECASE,
)


def _http_api_mod():
    from . import http_api
    return http_api


@dataclass
class _StickyEntry:
    metadata: tuple[str, ...]
    chat_id: str | None
    updated_at: float


class StickyChatStore:
    """Bounded LRU store mapping conversation prefixes to active Gemini ChatSession metadata."""

    def __init__(
        self,
        *,
        max_sessions: int = _STICKY_MAX_SESSIONS,
        idle_ttl_seconds: float = _STICKY_IDLE_TTL_SECONDS,
        max_checkpoints_per_chat: int = _STICKY_MAX_CHECKPOINTS_PER_CHAT,
    ) -> None:
        self._max_sessions = max_sessions
        self._idle_ttl_seconds = idle_ttl_seconds
        self._max_checkpoints_per_chat = max(1, max_checkpoints_per_chat)
        self._entries: OrderedDict[tuple[Any, ...], _StickyEntry] = OrderedDict()
        self._cid_counts: dict[str, int] = {}
        self._cid_keys: dict[str, list[tuple[Any, ...]]] = {}
        self._cid_locks: dict[str, asyncio.Lock] = {}
        self._hits = 0
        self._misses = 0
        self._guard = asyncio.Lock()

    def lock_for(self, chat_id: str | None) -> asyncio.Lock:
        if not chat_id:
            return asyncio.Lock()
        lock = self._cid_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._cid_locks[chat_id] = lock
        return lock

    @property
    def active_count(self) -> int:
        return len(self._entries)

    @property
    def chat_count(self) -> int:
        return len(self._cid_counts)

    @property
    def hits(self) -> int:
        return self._hits

    @property
    def misses(self) -> int:
        return self._misses

    @property
    def idle_ttl_seconds(self) -> float:
        return self._idle_ttl_seconds

    async def prune_expired(self) -> int:
        async with self._guard:
            expired_cids = self._prune_expired_locked()
        await _http_api_mod()._cleanup_chat_ids(expired_cids)
        return len(expired_cids)

    async def match_prefix(
        self,
        *,
        model: str,
        thinking_level: str,
        system_hash: str,
        fingerprints: list[str],
    ) -> tuple[int, tuple[str, ...], str | None] | None:
        expired_cids: list[str] = []
        matched: tuple[int, tuple[str, ...], str | None] | None = None
        async with self._guard:
            expired_cids.extend(self._prune_expired_locked())
            for split_idx in range(len(fingerprints) - 1, 0, -1):
                key = (model, thinking_level, system_hash, tuple(fingerprints[:split_idx]))
                entry = self._entries.get(key)
                if entry is not None:
                    entry.updated_at = time.monotonic()
                    self._entries.move_to_end(key)
                    matched = (split_idx, entry.metadata, entry.chat_id)
                    break
            if matched is not None:
                self._hits += 1
            else:
                self._misses += 1
        await _http_api_mod()._cleanup_chat_ids(expired_cids)
        return matched

    async def record(
        self,
        *,
        model: str,
        thinking_level: str,
        system_hash: str,
        fingerprints: list[str],
        metadata: list[str] | tuple[str, ...],
    ) -> str | None:
        clean_meta = tuple(_normalize_chat_metadata(metadata))
        if not clean_meta:
            return None
        cid = clean_meta[0] if clean_meta[0].startswith("c_") else None
        key = (model, thinking_level, system_hash, tuple(fingerprints))
        evict_cids: list[str] = []
        async with self._guard:
            evict_cids.extend(self._prune_expired_locked())
            existing = self._entries.pop(key, None)
            if existing is not None and existing.chat_id:
                self._remove_key_tracking_locked(key, existing.chat_id, evict_cids)
            self._entries[key] = _StickyEntry(metadata=clean_meta, chat_id=cid, updated_at=time.monotonic())
            if cid:
                self._cid_counts[cid] = self._cid_counts.get(cid, 0) + 1
                keys_for_cid = self._cid_keys.setdefault(cid, [])
                keys_for_cid.append(key)
                while len(keys_for_cid) > self._max_checkpoints_per_chat:
                    old_key = keys_for_cid.pop(0)
                    old_entry = self._entries.pop(old_key, None)
                    if old_entry is not None and old_entry.chat_id:
                        self._decrement_cid_locked(old_entry.chat_id, evict_cids)
            while len(self._entries) > self._max_sessions:
                oldest_key, oldest = self._entries.popitem(last=False)
                if oldest.chat_id:
                    self._remove_key_tracking_locked(oldest_key, oldest.chat_id, evict_cids)
        if cid:
            with suppress(Exception):
                _http_api_mod().schedule_remote_chat_cleanup(
                    cid,
                    retain_chat=False,
                    delete_after_seconds=max(0, int(self._idle_ttl_seconds)),
                    source="http_api:sticky",
                    reschedule_pending=True,
                )
        await _http_api_mod()._cleanup_chat_ids(evict_cids)
        return cid

    async def evict_chat(self, cid: str | None) -> None:
        if not cid:
            return
        async with self._guard:
            for key in self._cid_keys.pop(cid, []):
                self._entries.pop(key, None)
            self._cid_counts.pop(cid, None)
            self._cid_locks.pop(cid, None)
        await _http_api_mod()._cleanup_chat_ids([cid], retry_delay=1.5)

    async def close(self) -> None:
        async with self._guard:
            all_cids = list(self._cid_counts.keys())
            self._entries.clear()
            self._cid_counts.clear()
            self._cid_keys.clear()
            self._cid_locks.clear()
        await _http_api_mod()._cleanup_chat_ids(all_cids)

    def _prune_expired_locked(self) -> list[str]:
        cutoff = time.monotonic() - self._idle_ttl_seconds
        stale_keys = [k for k, v in self._entries.items() if v.updated_at < cutoff]
        to_delete: list[str] = []
        for key in stale_keys:
            entry = self._entries.pop(key)
            if entry.chat_id:
                self._remove_key_tracking_locked(key, entry.chat_id, to_delete)
        return to_delete

    def _remove_key_tracking_locked(self, key: tuple[Any, ...], cid: str, out: list[str]) -> None:
        keys_for_cid = self._cid_keys.get(cid)
        if keys_for_cid is not None:
            with suppress(ValueError):
                keys_for_cid.remove(key)
            if not keys_for_cid:
                self._cid_keys.pop(cid, None)
        self._decrement_cid_locked(cid, out)

    def _decrement_cid_locked(self, cid: str, out: list[str]) -> None:
        count = self._cid_counts.get(cid, 0) - 1
        if count <= 0:
            self._cid_counts.pop(cid, None)
            self._cid_keys.pop(cid, None)
            self._cid_locks.pop(cid, None)
            out.append(cid)
        else:
            self._cid_counts[cid] = count


def _sticky_idle_ttl() -> float:
    raw = os.environ.get("GEMINI_API_STICKY_IDLE_TTL", "").strip()
    if not raw:
        return _STICKY_IDLE_TTL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _STICKY_IDLE_TTL_SECONDS
    return parsed if parsed > 0 else _STICKY_IDLE_TTL_SECONDS


def _sweep_interval() -> float:
    raw = os.environ.get("GEMINI_API_SWEEP_INTERVAL", "").strip()
    if not raw:
        return _SWEEP_INTERVAL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _SWEEP_INTERVAL_SECONDS
    return parsed if parsed > 0 else 0.0


def _normalize_chat_metadata(chat_meta: Any) -> list[str]:
    if not isinstance(chat_meta, (list, tuple)):
        return []
    if is_process_session_metadata(chat_meta):
        return [str(x) for x in chat_meta[:4] if isinstance(x, str)]
    # StreamGenerate ChatSession metadata only needs [cid, rid, rcid]; stripping
    # positional Nones from the 10-slot SDK array shifts the trailing "" into
    # indices 3 -> 4 -> 5 across sticky turns and causes HTTP 400 on Turn 4.
    return [str(x) for x in chat_meta[:3] if isinstance(x, str)]


def _is_retryable_upstream_error(
    error: Exception,
    *,
    has_sticky_meta: bool,
    client_closed: bool = False,
) -> bool:
    if isinstance(
        error,
        (SDKUsageLimitExceededError, SDKTemporarilyBlockedError, SDKModelInvalidError, SDKAuthError),
    ):
        return False
    if isinstance(error, (SDKTimeoutError, asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    msg = str(error)
    if any(
        token in msg
        for token in (
            "curl: (28)",
            "curl: (35)",
            "curl: (52)",
            "curl: (56)",
            "SSL_connect",
            "Connection closed abruptly",
            "connection to Gemini was lost",
            "recovery timed out",
            "Status: 0",
            "Status: 500",
            "Status: 502",
            "Status: 503",
            "Unknown API error code:",
            "temporary error",
        )
    ):
        return True
    if isinstance(error, SDKAPIError) and (has_sticky_meta or client_closed) and "Status: 400" in msg:
        return True
    if client_closed and "closed" in msg.lower():
        return True
    return False


def _is_retryable_canned_refusal(text: str) -> bool:
    normalized = " ".join(text.split()).strip()
    if not normalized:
        return False
    return (
        normalized in _CANNED_REFUSAL_REPLIES
        or is_generation_failure_reply(normalized)
        or is_research_refusal_reply(normalized)
        or (len(normalized) <= _PROVISIONAL_BUFFER_MAX_CHARS and bool(_CANNED_REFUSAL_RE.match(normalized)))
    )


class _GatewayOverloadedError(RuntimeError):
    """Raised when the local gateway concurrency queue is full or wait timed out."""

    def __init__(self, message: str = "Gateway concurrency limit reached; retry shortly.", *, retry_after: int = 5) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after


class _StreamGenerateRateLimitedError(RuntimeError):
    """Raised when Google StreamGenerate returns gRPC 8 / BardErrorInfo 1095 (RESOURCE_EXHAUSTED)."""

    def __init__(
        self,
        message: str = "Gemini Web StreamGenerate is temporarily rate-limited (code 1095); retry after cooldown or switch to gemini-4-hydrogen.",
        *,
        retry_after: int = int(_CODE_1095_COOLDOWN_SECONDS),
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after))


class _ConcurrencyLimiter:
    """Bounded concurrency + FIFO queue + single-flight StreamGenerate lane."""

    def __init__(
        self,
        *,
        max_concurrent: int = _DEFAULT_MAX_CONCURRENCY,
        max_queued: int = _DEFAULT_MAX_QUEUE,
        queue_timeout: float = _DEFAULT_QUEUE_TIMEOUT_SECONDS,
    ) -> None:
        self.max_concurrent = max(1, max_concurrent)
        self.max_queued = max(0, max_queued)
        self.queue_timeout = max(0.0, queue_timeout)
        self._slot_queue: asyncio.Queue[int] = asyncio.Queue()
        for slot_id in range(self.max_concurrent):
            self._slot_queue.put_nowait(slot_id)
        self._heavy_model_sem = asyncio.Semaphore(1)
        self._sg_1095_cooldown_until = 0.0
        self._active = 0
        self._queued = 0
        self._rejected = 0

    def note_stream_generate_1095(self, cooldown_seconds: float = _CODE_1095_COOLDOWN_SECONDS) -> None:
        if cooldown_seconds > 0:
            self._sg_1095_cooldown_until = max(self._sg_1095_cooldown_until, time.monotonic() + cooldown_seconds)

    def stream_generate_cooldown_remaining(self) -> float:
        return max(0.0, self._sg_1095_cooldown_until - time.monotonic())

    def reserve(self) -> None:
        """Reserve a queue slot up front so overload rejects with 429/529 before streaming starts."""
        if self._active + self._queued >= self.max_concurrent + self.max_queued:
            self._rejected += 1
            raise _GatewayOverloadedError()
        self._queued += 1

    def cancel_reservation(self) -> None:
        if self._queued > 0:
            self._queued -= 1

    async def acquire_slot_client(self, _slot_id: int, *, reset: bool = False) -> Any:
        """Return the active GeminiClient; StreamGenerate is single-flight while processSession isolates its own HTTP session."""
        if reset:
            with suppress(Exception):
                await _http_api_mod().recover_client_connection(refresh_browser_cookie=False)
        return await _http_api_mod().initialize_client()

    async def close(self) -> None:
        return None

    @asynccontextmanager
    async def slot(
        self,
        *,
        reserved: bool = False,
        model: str | None = None,
        serialized: bool | None = None,
    ) -> AsyncIterator[int]:
        if not reserved:
            self.reserve()
        # Google rejects concurrent in-flight StreamGenerate calls with error 1095,
        # while /v1/processSession (Hydrogen) runs safely in parallel in the remaining slot.
        need_serial = serialized if serialized is not None else bool(model and model in _SERIALIZED_STREAM_MODELS)
        heavy_acquired = False
        slot_id: int | None = None
        deadline = (time.monotonic() + self.queue_timeout) if self.queue_timeout > 0 else None
        try:
            if need_serial:
                if deadline is not None:
                    await asyncio.wait_for(
                        self._heavy_model_sem.acquire(),
                        timeout=max(0.001, deadline - time.monotonic()),
                    )
                else:
                    await self._heavy_model_sem.acquire()
                heavy_acquired = True
                cooldown_rem = self.stream_generate_cooldown_remaining()
                if cooldown_rem > 0:
                    raise _StreamGenerateRateLimitedError(retry_after=max(1, int(cooldown_rem + 0.99)))
            if deadline is not None:
                slot_id = await asyncio.wait_for(
                    self._slot_queue.get(),
                    timeout=max(0.001, deadline - time.monotonic()),
                )
            else:
                slot_id = await self._slot_queue.get()
            self._queued = max(0, self._queued - 1)
            self._active += 1
            yield slot_id
        except asyncio.TimeoutError as exc:
            self._queued = max(0, self._queued - 1)
            self._rejected += 1
            raise _GatewayOverloadedError("Gateway concurrency queue timed out; retry shortly.") from exc
        except BaseException:
            if slot_id is None:
                self._queued = max(0, self._queued - 1)
            raise
        finally:
            if slot_id is not None:
                self._active = max(0, self._active - 1)
                self._slot_queue.put_nowait(slot_id)
            if heavy_acquired:
                self._heavy_model_sem.release()

    def snapshot(self) -> dict[str, int]:
        return {
            "max": self.max_concurrent,
            "active": self._active,
            "queued": self._queued,
            "max_queue": self.max_queued,
            "rejected": self._rejected,
        }


def _max_concurrency() -> int:
    raw = os.environ.get("GEMINI_API_MAX_CONCURRENCY", "").strip()
    try:
        return max(1, int(raw)) if raw else _DEFAULT_MAX_CONCURRENCY
    except ValueError:
        return _DEFAULT_MAX_CONCURRENCY


def _max_queue() -> int:
    raw = os.environ.get("GEMINI_API_MAX_QUEUE", "").strip()
    try:
        return max(0, int(raw)) if raw else _DEFAULT_MAX_QUEUE
    except ValueError:
        return _DEFAULT_MAX_QUEUE


def _queue_timeout() -> float:
    raw = os.environ.get("GEMINI_API_QUEUE_TIMEOUT", "").strip()
    try:
        parsed = float(raw) if raw else _DEFAULT_QUEUE_TIMEOUT_SECONDS
    except ValueError:
        return _DEFAULT_QUEUE_TIMEOUT_SECONDS
    return max(0.0, parsed)


def _api_error_response_parts(err: Exception, *, anthropic: bool) -> tuple[int, str, str, dict[str, str]]:
    """Map exceptions to cloud-compatible HTTP status, error type, message, and headers."""
    if isinstance(err, _GatewayOverloadedError):
        status = 529 if anthropic else 429
        err_type = "overloaded_error" if anthropic else "rate_limit_error"
        return status, err_type, str(err), {"Retry-After": str(max(1, err.retry_after_seconds))}
    if isinstance(err, _StreamGenerateRateLimitedError):
        return 429, "rate_limit_error", str(err), {"Retry-After": str(max(1, err.retry_after_seconds))}
    classified = classify_exception(err)
    if classified.error and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED}:
        return 401, "authentication_error", classified.error.message, {}
    if classified.error and classified.error.code == DomainErrorCode.RATE_LIMITED:
        retry_after = getattr(err, "retry_after_seconds", None)
        wait = int(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else 30
        return 429, "rate_limit_error", classified.error.message, {"Retry-After": str(wait)}
    msg = classified.error.message if classified.error else str(err)
    return 502, "api_error", msg, {}


def _api_error_status_and_message(err: Exception) -> tuple[int, str]:
    status, _err_type, msg, _hdrs = _api_error_response_parts(err, anthropic=True)
    return status, msg
