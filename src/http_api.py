"""Lightweight local Anthropic + OpenAI HTTP API with sticky Gemini Web sessions."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from gemini_webapi.exceptions import (
    APIError as SDKAPIError,
    AuthError as SDKAuthError,
    ModelInvalidError as SDKModelInvalidError,
    TemporarilyBlockedError as SDKTemporarilyBlockedError,
    TimeoutError as SDKTimeoutError,
    UsageLimitExceededError as SDKUsageLimitExceededError,
)

from . import __version__
from .client_wrapper import (
    cleanup_due_remote_chats,
    delete_remote_chat,
    get_gemini_client,
    initialize_client,
    list_pending_remote_chat_cleanup,
    recover_client_connection,
    schedule_remote_chat_cleanup,
)
from .constants import is_generation_failure_reply, is_research_refusal_reply
from .domain.results import DomainErrorCode, classify_exception
from .services.cleanup_scope import observe_cleanup_frames
from .services.process_session_transport import (
    extract_process_session_continuation,
    is_process_session_metadata,
    process_session_enabled,
    stream_process_session,
)
from .services.quota import fetch_initialized_quota_summary
from .services.resilience import try_auto_refresh_auth
from .services.streams import StreamTextAccumulator
from .services.web_task_approvals import watch_web_task_approvals, web_task_approvals_enabled
from .tools.utils import extract_remote_chat_id
from ._http_codecs import (
    _FieldDeltaAccumulator,
    _PreparedMessage,
    _context_file_bytes,
    _extract_latest_user_text,
    _inline_prompt_max_bytes,
    _truncate_utf8_middle,
    _fit_inline_prompt,
    _spill_large_prompt_to_file,
    _resolve_model_and_thinking,
    _sha256_text,
    _extract_system_text,
    _compact_schema,
    _extract_tools,
    _format_param_type,
    _format_tool_signature,
    _format_tools_instructions,
    _decode_base64_attachment,
    _format_tool_use_snippet,
    _extract_nested_attachments,
    _parse_message,
    _role_label,
    _prepare_conversation,
    _serialize_fresh_prompt,
    _serialize_delta_prompt,
    _StreamTagFilter,
    _format_images_markdown,
    _anthropic_sse,
    _openai_sse,
    _estimate_tokens,
)

logger = logging.getLogger(__name__)

_STICKY_MAX_SESSIONS = 128
_STICKY_IDLE_TTL_SECONDS = 600.0
_STICKY_MAX_CHECKPOINTS_PER_CHAT = 4
_DEFAULT_MAX_CONCURRENCY = 2
_DEFAULT_MAX_QUEUE = 8
_DEFAULT_QUEUE_TIMEOUT_SECONDS = 120.0
_SERIALIZED_STREAM_MODELS = frozenset({"neon", "carbon"})
_SWEEP_INTERVAL_SECONDS = 30.0
_MEDIA_MAX_AGE_SECONDS = 86400.0
_SSE_KEEPALIVE_INTERVAL_SECONDS = 20.0
_DEFAULT_CONTEXT_FILE_BYTES = 96000
_DEFAULT_INLINE_PROMPT_MAX_BYTES = 180000
_RETRY_COMPACT_PROMPT_MAX_BYTES = 130000
_CODE_1095_BACKOFF_SECONDS = (2.0,)
_CODE_1095_COOLDOWN_SECONDS = 20.0
_LATEST_INLINE_MAX_BYTES = 12000
_PROVISIONAL_BUFFER_MAX_CHARS = 160
_MAX_REFUSAL_RETRIES = 2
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
_SAFE_MEDIA_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL)

_ADVERTISED_MODELS: tuple[dict[str, Any], ...] = tuple(
    {
        "id": model_id,
        "name": display_name,
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-web-mcp",
        "context_length": 1048576,
        "max_output_tokens": 128000,
        "effort_levels": ["low", "medium", "high"],
    }
    for model_id, display_name in (
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-carbon", "Gemini 4 Carbon"),
    )
)

_MODEL_BASE_ALIASES = {
    "hydrogen": "hydrogen",
    "gemini-4-hydrogen": "hydrogen",
    "flash": "hydrogen",
    "neon": "neon",
    "gemini-4-neon": "neon",
    "pro": "neon",
    "carbon": "carbon",
    "gemini-4-carbon": "carbon",
    "thinking": "carbon",
    "auto": "auto",
}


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
        await _cleanup_chat_ids(expired_cids)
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
        await _cleanup_chat_ids(expired_cids)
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
                schedule_remote_chat_cleanup(
                    cid,
                    retain_chat=False,
                    delete_after_seconds=max(0, int(self._idle_ttl_seconds)),
                    source="http_api:sticky",
                    reschedule_pending=True,
                )
        await _cleanup_chat_ids(evict_cids)
        return cid

    async def evict_chat(self, cid: str | None) -> None:
        if not cid:
            return
        async with self._guard:
            for key in self._cid_keys.pop(cid, []):
                self._entries.pop(key, None)
            self._cid_counts.pop(cid, None)
            self._cid_locks.pop(cid, None)
        await _cleanup_chat_ids([cid], retry_delay=1.5)

    async def close(self) -> None:
        async with self._guard:
            all_cids = list(self._cid_counts.keys())
            self._entries.clear()
            self._cid_counts.clear()
            self._cid_keys.clear()
            self._cid_locks.clear()
        await _cleanup_chat_ids(all_cids)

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


_stream_process_session = stream_process_session


def _can_use_process_session(
    client: Any,
    model: str,
    thinking_level: str,
    file_paths: list[str],
    existing_meta: tuple[str, ...] | None,
) -> bool:
    """Use /v1/processSession for eligible non-Task Hydrogen turns on real initialized clients."""
    if not process_session_enabled():
        return False
    if model != "hydrogen" or thinking_level not in {"low", "medium", "high"} or file_paths:
        return False
    if existing_meta is not None and not is_process_session_metadata(existing_meta):
        return False
    return bool(getattr(client, "_running", False) and getattr(client, "build_label", None))


def _header_truthy(request: Request, *names: str) -> bool:
    for name in names:
        raw = (request.headers.get(name) or "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
    return False


def _temporary_chat_enabled() -> bool:
    """Use native Gemini Web temporary chat by default to isolate personal memory and keep history clean."""
    return os.environ.get("GEMINI_API_TEMPORARY_CHAT", "1").strip().lower() not in {"0", "false", "no", "off"}


def _resolve_temporary_chat(request: Request, *, one_shot: bool) -> bool:
    raw = (request.headers.get("X-Gemini-Temporary") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return bool(one_shot or _temporary_chat_enabled())


async def _cleanup_chat_ids(cids: list[str], *, retry_delay: float = 0.0) -> None:
    targets = [cid for cid in dict.fromkeys(cids) if cid]
    if not targets:
        return

    async def _delete_one(cid: str) -> None:
        deleted = False
        with suppress(Exception):
            cur = get_gemini_client()
            if cur is not None and not getattr(cur, "_running", True):
                await initialize_client()
        with suppress(Exception):
            deleted = bool(await delete_remote_chat(cid))
        if not deleted and retry_delay > 0:
            await asyncio.sleep(retry_delay)
            with suppress(Exception):
                cur = get_gemini_client()
                if cur is not None and not getattr(cur, "_running", True):
                    await initialize_client()
            with suppress(Exception):
                deleted = bool(await delete_remote_chat(cid))
        if not deleted:
            with suppress(Exception):
                schedule_remote_chat_cleanup(
                    cid,
                    retain_chat=False,
                    delete_after_seconds=0,
                    source="http_api:cleanup_retry",
                    reschedule_pending=True,
                )

    await asyncio.gather(*(_delete_one(cid) for cid in targets), return_exceptions=True)


def _media_dir() -> Path:
    configured = os.environ.get("GEMINI_API_MEDIA_DIR", "").strip()
    path = Path(configured).expanduser() if configured else (Path.home() / ".local/state/gemini-web-mcp/api-media")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _prune_stale_media(media_dir: Path, max_age_seconds: float = _MEDIA_MAX_AGE_SECONDS) -> None:
    cutoff = time.time() - max_age_seconds
    with suppress(OSError):
        for entry in media_dir.iterdir():
            if not entry.is_file():
                continue
            with suppress(OSError):
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()


def _upstream_timeout(thinking_level: str = "medium", model: str = "hydrogen") -> float:
    raw = os.environ.get("GEMINI_API_UPSTREAM_TIMEOUT", "").strip()
    if not raw:
        base = 45.0
    else:
        try:
            parsed = float(raw)
        except ValueError:
            base = 45.0
        else:
            if parsed <= 0:
                return 0.0
            base = parsed
    if model == "carbon":
        return max(base, 180.0 if thinking_level == "high" else 90.0)
    if model == "neon":
        if thinking_level == "high":
            return max(base, 120.0)
        if thinking_level == "medium":
            return max(base, 60.0)
        return base
    if thinking_level == "high":
        return max(base, 90.0)
    return base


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


def _extract_chat_cid(chat: Any, response: Any = None) -> str | None:
    active_meta = getattr(chat, "metadata", None)
    if isinstance(active_meta, (list, tuple)) and active_meta and str(active_meta[0]).startswith("c_"):
        return str(active_meta[0])
    return extract_remote_chat_id(response) if response is not None else None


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
                await recover_client_connection(refresh_browser_cookie=False)
        return await initialize_client()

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


async def _materialize_attachments(
    temp_dir: str,
    messages: list[_PreparedMessage],
) -> list[str]:
    paths: list[str] = []
    idx = 0
    for msg in messages:
        for data, ext in msg.attachments:
            idx += 1
            file_path = Path(temp_dir) / f"upload_{idx}{ext}"
            file_path.write_bytes(data)
            paths.append(str(file_path))
    return paths


async def _save_generated_images(
    response: Any,
    client: Any,
    media_dir: Path,
    base_url: str,
) -> list[dict[str, str]]:
    _prune_stale_media(media_dir)
    images = getattr(response, "images", None) or ()
    saved: list[dict[str, str]] = []
    http_client = getattr(client, "client", None)
    for item in images:
        name = f"img_{uuid.uuid4().hex[:16]}.png"
        try:
            saved_path = await item.save(path=str(media_dir), filename=name, verbose=False, client=http_client)
        except Exception as err:
            logger.debug("Skipping unsaved generated image error_type=%s", type(err).__name__)
            continue
        actual_name = Path(saved_path).name if saved_path else name
        saved.append({
            "filename": actual_name,
            "local_path": str(media_dir / actual_name),
            "url": f"{base_url.rstrip('/')}/v1/media/{actual_name}",
            "title": getattr(item, "title", None) or "Generated Image",
        })
    return saved


async def _iter_with_keepalive(
    events: AsyncIterator[tuple[str, Any]],
    *,
    interval: float = _SSE_KEEPALIVE_INTERVAL_SECONDS,
) -> AsyncIterator[tuple[str, Any]]:
    """Pump upstream async events via a queue so keepalive timeouts never cancel the generator."""
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def _producer() -> None:
        try:
            async for item in events:
                await queue.put(("event", item))
            await queue.put(("eof", None))
        except BaseException as exc:  # noqa: BLE001
            await queue.put(("error", exc))

    task = asyncio.create_task(_producer())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield ("keepalive", None)
                continue
            if kind == "eof":
                break
            if kind == "error":
                raise payload
            yield payload
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


async def _execute_gemini_stream(
    *,
    store: StickyChatStore,
    limiter: _ConcurrencyLimiter,
    endpoint: str,
    model: str,
    thinking_level: str,
    effective_system: str,
    messages: list[_PreparedMessage],
    allowed_tools: set[str],
    media_dir: Path,
    base_url: str,
    one_shot: bool = False,
    temporary_chat: bool | None = None,
) -> tuple[bool, str | None, int, AsyncIterator[tuple[str, Any]]]:
    """Resolve sticky session + reserve concurrency slot, then yield normalized stream events."""
    if model in _SERIALIZED_STREAM_MODELS:
        cooldown_rem = limiter.stream_generate_cooldown_remaining()
        if cooldown_rem > 0:
            raise _StreamGenerateRateLimitedError(retry_after=max(1, int(cooldown_rem + 0.99)))
    limiter.reserve()
    try:
        system_hash = _sha256_text(effective_system)
        fingerprints = [m.fingerprint for m in messages]
        match = await store.match_prefix(
            model=model,
            thinking_level=thinking_level,
            system_hash=system_hash,
            fingerprints=fingerprints,
        )
        sticky_hit = match is not None
        fresh_prompt = _serialize_fresh_prompt(effective_system, messages)
        latest_user_text = _extract_latest_user_text(messages)
        if match is not None:
            split_idx, prev_meta, prev_cid = match
            delta_msgs = messages[split_idx:]
            prompt_text = _serialize_delta_prompt(delta_msgs)
            attach_msgs = delta_msgs
            existing_meta: tuple[str, ...] | None = prev_meta
            cached_tokens = _estimate_tokens(effective_system) + sum(
                _estimate_tokens(m.text) for m in messages[:split_idx]
            )
        else:
            prompt_text = fresh_prompt
            attach_msgs = messages
            prev_cid = None
            existing_meta = None
            cached_tokens = 0

        client = await initialize_client()
    except BaseException:
        limiter.cancel_reservation()
        raise

    async def run_stream() -> AsyncIterator[tuple[str, Any]]:
        nonlocal client, prev_cid, existing_meta, prompt_text, attach_msgs
        started = time.monotonic()
        upstream_timeout = _upstream_timeout(thinking_level, model=model)
        thought_acc = _FieldDeltaAccumulator("thoughts_delta", "thoughts")
        visible_text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        saved_images: list[dict[str, str]] = []
        final_response: Any = None
        observed_meta: list[str] = []
        observed_cids: list[str] = []
        active_chat: Any = None
        recorded = False
        downstream_emitted = False
        auth_refreshed = False
        stability_retried = False
        code_1095_retries = 0
        refusal_retries = 0
        ps_disabled_for_request = False
        used_process_session = False
        used_temporary = False
        reservation_consumed = False
        disable_ctx_file = model in {"neon", "carbon"}
        inline_budget = _inline_prompt_max_bytes()

        def _on_observed_identity(obj: Any) -> None:
            cand = extract_remote_chat_id(obj)
            if not (isinstance(cand, str) and cand.startswith("c_")):
                raw_cid = getattr(obj, "cid", None)
                if isinstance(raw_cid, str) and raw_cid.startswith("c_"):
                    cand = raw_cid
                else:
                    return
            if cand not in observed_cids:
                observed_cids.append(cand)
            with suppress(Exception):
                schedule_remote_chat_cleanup(
                    cand,
                    retain_chat=False,
                    delete_after_seconds=60 if one_shot else max(60, int(store.idle_ttl_seconds)),
                    source="http_api:oneshot" if one_shot else "http_api:sticky",
                    reschedule_pending=True,
                )

        try:
            while True:
                text_acc = _FieldDeltaAccumulator("text_delta", "text")
                thought_acc = _FieldDeltaAccumulator("thoughts_delta", "thoughts")
                tag_filter = _StreamTagFilter(allowed_tools)
                visible_text_parts.clear()
                tool_calls.clear()
                saved_images = []
                final_response = None
                observed_meta = []
                active_chat = None
                provisional_mode = not downstream_emitted and (not stability_retried or refusal_retries < _MAX_REFUSAL_RETRIES)
                provisional_events: list[tuple[str, Any]] = []
                provisional_chars = 0

                async def _discard_attempt_chat(chat_obj: Any, resp_obj: Any) -> None:
                    nonlocal prev_cid, existing_meta
                    targets: list[str] = list(observed_cids)
                    observed_cids.clear()
                    fallback_cid = _extract_chat_cid(chat_obj, resp_obj)
                    if fallback_cid and fallback_cid not in targets:
                        targets.append(fallback_cid)
                    if prev_cid:
                        evict_target = prev_cid
                        prev_cid = None
                        existing_meta = None
                        await store.evict_chat(evict_target)
                        targets = [t for t in targets if t != evict_target]
                    if targets:
                        await _cleanup_chat_ids(targets, retry_delay=1.5)

                def _flush_provisional() -> list[tuple[str, Any]]:
                    nonlocal provisional_mode, downstream_emitted
                    if not provisional_events:
                        provisional_mode = False
                        return []
                    flushed = list(provisional_events)
                    provisional_events.clear()
                    provisional_mode = False
                    downstream_emitted = True
                    return flushed

                retry_requested = False
                retry_fresh = False
                retry_delay = 0.0

                with tempfile.TemporaryDirectory(prefix="gemini-web-api-in-") as temp_dir:
                    ctx_temp_dir: Path | None = None
                    try:
                        if disable_ctx_file:
                            attempt_prompt = _fit_inline_prompt(
                                effective_system,
                                attach_msgs if existing_meta is not None else messages,
                                max_bytes=inline_budget,
                                delta_only=existing_meta is not None,
                            )
                            ctx_file_path, ctx_temp_dir = None, None
                        else:
                            attempt_prompt, ctx_file_path, ctx_temp_dir = _spill_large_prompt_to_file(
                                prompt_text,
                                latest_user_text,
                            )
                        file_paths = await _materialize_attachments(temp_dir, attach_msgs)
                        if ctx_file_path is not None:
                            file_paths.append(str(ctx_file_path))

                        # Serialize per-session turns before acquiring a global concurrency slot
                        # so concurrent requests on the same chat never starve other sessions.
                        async with store.lock_for(prev_cid):
                            use_reserved = not reservation_consumed
                            reservation_consumed = True
                            use_ps_hint = not ps_disabled_for_request and _can_use_process_session(
                                client,
                                model,
                                thinking_level,
                                file_paths,
                                existing_meta,
                            )
                            async with limiter.slot(
                                reserved=use_reserved,
                                model=model,
                                serialized=not use_ps_hint,
                            ) as slot_id:
                                if not getattr(client, "_running", True):
                                    client = await limiter.acquire_slot_client(slot_id)
                                use_ps = not ps_disabled_for_request and _can_use_process_session(
                                    client,
                                    model,
                                    thinking_level,
                                    file_paths,
                                    existing_meta,
                                )
                                temporary_turn = bool(
                                    temporary_chat if temporary_chat is not None else (one_shot or _temporary_chat_enabled())
                                )
                                used_process_session = use_ps
                                used_temporary = temporary_turn
                                chat = None
                                if not use_ps:
                                    chat = (
                                        client.start_chat(metadata=list(existing_meta), model=model)
                                        if existing_meta is not None
                                        else client.start_chat(model=model)
                                    )
                                    active_chat = chat
                                try:
                                    stream_ctx = (
                                        nullcontext()
                                        if use_ps
                                        else (client.no_hang_scope() if hasattr(client, "no_hang_scope") else nullcontext())
                                    )
                                    cleanup_ctx = observe_cleanup_frames(_on_observed_identity)
                                    with stream_ctx, cleanup_ctx:
                                        if use_ps:
                                            upstream_iter: AsyncIterator[Any] = _stream_process_session(
                                                client=client,
                                                prompt=attempt_prompt,
                                                model=model,
                                                thinking_level=thinking_level,
                                                temporary=temporary_turn,
                                                continuation=extract_process_session_continuation(existing_meta),
                                                timeout=upstream_timeout,
                                            )
                                        else:
                                            upstream_iter = client.generate_content_stream(
                                                prompt=attempt_prompt,
                                                model=model,
                                                thinking_level=thinking_level,
                                                files=file_paths or None,
                                                chat=chat,
                                                temporary=temporary_turn,
                                                timeout=upstream_timeout,
                                            )
                                        async for chunk in upstream_iter:
                                            final_response = chunk
                                            thought_piece = thought_acc.consume(chunk)
                                            if thought_piece:
                                                if provisional_mode:
                                                    provisional_events.append(("thinking", thought_piece))
                                                else:
                                                    downstream_emitted = True
                                                    yield ("thinking", thought_piece)
                                            text_piece = text_acc.consume(chunk)
                                            if text_piece:
                                                for ev_kind, ev_payload in tag_filter.feed(text_piece):
                                                    if ev_kind == "text":
                                                        piece_str = str(ev_payload)
                                                        visible_text_parts.append(piece_str)
                                                        if provisional_mode:
                                                            provisional_events.append((ev_kind, ev_payload))
                                                            provisional_chars += len(piece_str)
                                                            if provisional_chars > _PROVISIONAL_BUFFER_MAX_CHARS:
                                                                for ev in _flush_provisional():
                                                                    yield ev
                                                        else:
                                                            downstream_emitted = True
                                                            yield (ev_kind, ev_payload)
                                                    elif ev_kind == "tool_use":
                                                        if provisional_mode:
                                                            for ev in _flush_provisional():
                                                                yield ev
                                                        tool_calls.append(ev_payload)
                                                        downstream_emitted = True
                                                        yield (ev_kind, ev_payload)

                                    for ev_kind, ev_payload in tag_filter.finalize():
                                        if ev_kind == "text":
                                            piece_str = str(ev_payload)
                                            visible_text_parts.append(piece_str)
                                            if provisional_mode:
                                                provisional_events.append((ev_kind, ev_payload))
                                            else:
                                                downstream_emitted = True
                                                yield (ev_kind, ev_payload)
                                        elif ev_kind == "tool_use":
                                            if provisional_mode:
                                                for ev in _flush_provisional():
                                                    yield ev
                                            tool_calls.append(ev_payload)
                                            downstream_emitted = True
                                            yield (ev_kind, ev_payload)

                                    saved_images = await _save_generated_images(final_response, client, media_dir, base_url)
                                    img_md = _format_images_markdown(saved_images)
                                    if img_md:
                                        if provisional_mode:
                                            for ev in _flush_provisional():
                                                yield ev
                                        visible_text_parts.append(img_md)
                                        downstream_emitted = True
                                        yield ("text", img_md)

                                    candidate_visible = "".join(visible_text_parts).strip()
                                    if (
                                        provisional_mode
                                        and not downstream_emitted
                                        and refusal_retries < _MAX_REFUSAL_RETRIES
                                        and not tool_calls
                                        and not saved_images
                                        and _is_retryable_canned_refusal(candidate_visible)
                                    ):
                                        refusal_retries += 1
                                        logger.warning(
                                            "Retrying Gemini Web request before emission reason=canned_refusal attempt=%d endpoint=%s model=%s transport=%s",
                                            refusal_retries,
                                            endpoint,
                                            model,
                                            "process_session" if use_ps else "stream_generate",
                                        )
                                        await _discard_attempt_chat(active_chat, final_response)
                                        active_chat = None
                                        final_response = None
                                        if use_ps:
                                            ps_disabled_for_request = True
                                        retry_requested = True
                                        retry_fresh = True
                                    else:
                                        for ev in _flush_provisional():
                                            yield ev
                                        chat_meta = (
                                            getattr(final_response, "metadata", None)
                                            if use_ps
                                            else (getattr(chat, "metadata", None) or getattr(final_response, "metadata", None))
                                        )
                                        observed_meta = _normalize_chat_metadata(chat_meta)
                                except Exception as error:
                                    classified = classify_exception(error)
                                    if (
                                        use_ps
                                        and not downstream_emitted
                                        and not ps_disabled_for_request
                                    ):
                                        logger.warning(
                                            "Falling back from processSession to StreamGenerate reason=%s endpoint=%s model=%s",
                                            type(error).__name__,
                                            endpoint,
                                            model,
                                        )
                                        await _discard_attempt_chat(active_chat, final_response)
                                        active_chat = None
                                        final_response = None
                                        ps_disabled_for_request = True
                                        retry_requested = True
                                        retry_fresh = True
                                    elif (
                                        not auth_refreshed
                                        and not downstream_emitted
                                        and final_response is None
                                        and classified.error is not None
                                        and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED}
                                        and await try_auto_refresh_auth(error)
                                    ):
                                        if slot_id > 0:
                                            client = await limiter.acquire_slot_client(slot_id, reset=True)
                                        else:
                                            client = get_gemini_client()
                                        auth_refreshed = True
                                        retry_requested = True
                                    elif (
                                        not downstream_emitted
                                        and (
                                            ("code: 1095" in str(error) and code_1095_retries < len(_CODE_1095_BACKOFF_SECONDS))
                                            or (
                                                "code: 1095" not in str(error)
                                                and not stability_retried
                                                and _is_retryable_upstream_error(
                                                    error,
                                                    has_sticky_meta=existing_meta is not None,
                                                    client_closed=not getattr(client, "_running", True),
                                                )
                                            )
                                        )
                                    ):
                                        err_text = str(error)
                                        is_code_1095 = "code: 1095" in err_text
                                        preserve_sticky = False
                                        if is_code_1095:
                                            retry_delay = (
                                                0.0
                                                if os.environ.get("PYTEST_CURRENT_TEST")
                                                else _CODE_1095_BACKOFF_SECONDS[code_1095_retries]
                                            )
                                            code_1095_retries += 1
                                            disable_ctx_file = True
                                            inline_budget = min(inline_budget, _RETRY_COMPACT_PROMPT_MAX_BYTES)
                                            preserve_sticky = existing_meta is not None and code_1095_retries == 1
                                        else:
                                            stability_retried = True
                                        logger.warning(
                                            "Retrying Gemini Web request before emission reason=%s slot=%d attempt_1095=%d backoff=%.1fs endpoint=%s model=%s detail=%s",
                                            type(error).__name__,
                                            slot_id,
                                            code_1095_retries,
                                            retry_delay,
                                            endpoint,
                                            model,
                                            err_text[:160],
                                        )
                                        if not getattr(client, "_running", True):
                                            client = await limiter.acquire_slot_client(slot_id, reset=False)
                                        elif any(
                                            t in err_text for t in ("curl: (", "SSL_connect", "Connection closed", "Status: 0")
                                        ):
                                            client = await limiter.acquire_slot_client(slot_id, reset=True)
                                        if not preserve_sticky:
                                            await _discard_attempt_chat(active_chat, final_response)
                                        active_chat = None
                                        final_response = None
                                        retry_requested = True
                                        retry_fresh = not preserve_sticky
                                    else:
                                        err_text = str(error)
                                        if not getattr(client, "_running", True):
                                            with suppress(Exception):
                                                client = await limiter.acquire_slot_client(slot_id, reset=False)
                                        if prev_cid:
                                            evict_target = prev_cid
                                            prev_cid = None
                                            existing_meta = None
                                            await store.evict_chat(evict_target)
                                        if "code: 1095" in err_text:
                                            if not os.environ.get("PYTEST_CURRENT_TEST"):
                                                limiter.note_stream_generate_1095()
                                            raise _StreamGenerateRateLimitedError() from error
                                        raise
                    finally:
                        if ctx_temp_dir is not None:
                            shutil.rmtree(ctx_temp_dir, ignore_errors=True)

                if not retry_requested:
                    break
                if retry_delay > 0:
                    await asyncio.sleep(retry_delay)
                if retry_fresh:
                    prompt_text = fresh_prompt
                    attach_msgs = messages
                    existing_meta = None
                    prev_cid = None

            full_visible = "".join(visible_text_parts).strip()
            if not tool_calls and is_generation_failure_reply(full_visible):
                if prev_cid:
                    await store.evict_chat(prev_cid)
                raise RuntimeError("Gemini Web returned a transient generation error")
            cid = (
                observed_meta[0]
                if observed_meta and observed_meta[0].startswith("c_")
                else (extract_remote_chat_id(final_response) or (observed_cids[-1] if observed_cids else None))
            )
            if one_shot:
                cleanup_targets = list(observed_cids)
                if cid and cid not in cleanup_targets:
                    cleanup_targets.append(cid)
                await _cleanup_chat_ids(cleanup_targets, retry_delay=1.5)
                recorded = True
            elif observed_meta and (full_visible or tool_calls):
                assistant_blocks: list[dict[str, Any]] = []
                if full_visible:
                    assistant_blocks.append({"type": "text", "text": full_visible})
                for call in tool_calls:
                    assistant_blocks.append({
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call["input"],
                    })
                assistant_fp = _parse_message({"role": "assistant", "content": assistant_blocks}).fingerprint
                await store.record(
                    model=model,
                    thinking_level=thinking_level,
                    system_hash=system_hash,
                    fingerprints=[*fingerprints, assistant_fp],
                    metadata=observed_meta,
                )
                recorded = True

            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "gateway_request endpoint=%s model=%s thinking=%s transport=%s temporary=%d sticky=%s tools=%d tool_calls=%d elapsed_ms=%d",
                endpoint,
                model,
                thinking_level,
                "process_session" if used_process_session else "stream_generate",
                1 if used_temporary else 0,
                "hit" if sticky_hit else "miss",
                len(allowed_tools),
                len(tool_calls),
                elapsed_ms,
            )
            yield (
                "done",
                {
                    "chat_id": cid,
                    "images": saved_images,
                    "text": full_visible,
                    "thinking": thought_acc.text,
                    "tool_calls": tool_calls,
                },
            )
        finally:
            if not reservation_consumed:
                limiter.cancel_reservation()
            if not recorded:
                protected_cid = prev_cid if existing_meta is not None else None
                cleanup_targets = [c for c in observed_cids if c != protected_cid]
                orphan_cid = _extract_chat_cid(active_chat, final_response)
                if orphan_cid and orphan_cid != protected_cid and orphan_cid not in cleanup_targets:
                    cleanup_targets.append(orphan_cid)
                if cleanup_targets:
                    asyncio.create_task(_cleanup_chat_ids(cleanup_targets, retry_delay=1.5))

    return sticky_hit, prev_cid, cached_tokens, run_stream()


def create_app() -> Starlette:
    """Create the ASGI application exposing Anthropic + OpenAI endpoints over Gemini Web."""
    store = StickyChatStore(idle_ttl_seconds=_sticky_idle_ttl())
    limiter = _ConcurrencyLimiter(
        max_concurrent=_max_concurrency(),
        max_queued=_max_queue(),
        queue_timeout=_queue_timeout(),
    )
    media_dir = _media_dir()

    def _base_headers(
        *,
        request_id: str,
        sticky_hit: bool,
        chat_id: str | None,
        temporary_chat: bool | None = None,
    ) -> dict[str, str]:
        snap = limiter.snapshot()
        effective_temp = _temporary_chat_enabled() if temporary_chat is None else temporary_chat
        hdrs = {
            "X-Request-Id": request_id,
            "X-Gemini-Sticky-Session": "hit" if sticky_hit else "miss",
            "X-Gemini-Temporary-Chat": "1" if effective_temp else "0",
            "X-Gemini-Cache-TTL": str(int(store.idle_ttl_seconds)),
            "X-RateLimit-Limit-Requests": str(snap["max"]),
            "X-RateLimit-Remaining-Requests": str(max(0, snap["max"] - snap["active"])),
        }
        if chat_id:
            hdrs["X-Gemini-Chat-Id"] = chat_id
        return hdrs

    async def hello(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({
            "status": "ok",
            "service": "gemini-web-api",
            "version": __version__,
            "temporary_chat": _temporary_chat_enabled(),
            "prompt_cache_ttl_seconds": int(store.idle_ttl_seconds),
            "sticky_sessions": store.active_count,
            "sticky_chats": store.chat_count,
            "sticky_hits": store.hits,
            "sticky_misses": store.misses,
            "concurrency": limiter.snapshot(),
        })

    async def list_models(_request: Request) -> JSONResponse:
        return JSONResponse({"object": "list", "data": list(_ADVERTISED_MODELS)})

    async def quota(_request: Request) -> JSONResponse:
        res = await fetch_initialized_quota_summary(get_gemini_client, initialize_client)
        status = 200 if res.ok else 503
        return JSONResponse(
            {"ok": res.ok, "data": res.data, "error": res.error.message if res.error else None},
            status_code=status,
        )

    async def get_media(request: Request) -> Response:
        name = request.path_params.get("filename", "")
        if not _SAFE_MEDIA_NAME.fullmatch(name):
            return JSONResponse({"error": "Invalid filename"}, status_code=400)
        target = (media_dir / name).resolve()
        if target.parent != media_dir.resolve() or not target.is_file():
            return JSONResponse({"error": "Media not found"}, status_code=404)
        return FileResponse(target)

    async def count_tokens(request: Request) -> JSONResponse:
        body = await request.json()
        body_map: Mapping[str, Any] = body if isinstance(body, Mapping) else {}
        sys_text, msgs = _prepare_conversation(body_map)
        tools, choice_mode = _extract_tools(body_map)
        effective_system = "\n\n".join(p for p in (sys_text, _format_tools_instructions(tools, choice_mode)) if p)
        total = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in msgs)
        return JSONResponse({"input_tokens": max(1, total)})

    async def anthropic_messages(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse(
                {"error": {"type": "invalid_request_error", "message": "Expected JSON object"}},
                status_code=400,
            )
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse(
                {"error": {"type": "invalid_request_error", "message": "messages must not be empty"}},
                status_code=400,
            )
        tools, choice_mode = _extract_tools(body)
        tools_prompt = _format_tools_instructions(tools, choice_mode)
        effective_system = "\n\n".join(p for p in (system_text, tools_prompt) if p)
        allowed_tools = {t["name"] for t in tools}

        raw_out_cfg = body.get("output_config")
        raw_think_cfg = body.get("thinking")
        out_cfg: Mapping[str, Any] = raw_out_cfg if isinstance(raw_out_cfg, Mapping) else {}
        think_cfg: Mapping[str, Any] = raw_think_cfg if isinstance(raw_think_cfg, Mapping) else {}
        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        raw_max_tokens = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(out_cfg.get("effort") or "") or None,
            thinking_type=str(think_cfg.get("type") or "") or None,
            max_tokens=raw_max_tokens,
            has_tools=bool(tools),
        )
        one_shot = (
            _header_truthy(request, "X-Gemini-Temporary", "X-Gemini-One-Shot")
            or (not tools and isinstance(raw_max_tokens, int) and 0 < raw_max_tokens <= 128 and len(messages) == 1)
        )
        temporary_chat = _resolve_temporary_chat(request, one_shot=one_shot)
        base_url = str(request.base_url).rstrip("/")
        total_input_tokens = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in messages)
        try:
            sticky_hit, chat_id, cached_tokens, events = await _execute_gemini_stream(
                store=store,
                limiter=limiter,
                endpoint="/v1/messages",
                model=model,
                thinking_level=thinking_level,
                effective_system=effective_system,
                messages=messages,
                allowed_tools=allowed_tools,
                media_dir=media_dir,
                base_url=base_url,
                one_shot=one_shot,
                temporary_chat=temporary_chat,
            )
        except Exception as err:
            code, err_type, msg, err_hdrs = _api_error_response_parts(err, anthropic=True)
            return JSONResponse(
                {"type": "error", "error": {"type": err_type, "message": msg}},
                status_code=code,
                headers=err_hdrs,
            )

        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        headers = _base_headers(request_id=msg_id, sticky_hit=sticky_hit, chat_id=chat_id, temporary_chat=temporary_chat)
        if sticky_hit:
            cache_read_tokens = min(cached_tokens, max(0, total_input_tokens - 1))
            cache_creation_tokens = 0
            uncached_input_tokens = max(1, total_input_tokens - cache_read_tokens)
        elif not one_shot:
            cache_read_tokens = 0
            cache_creation_tokens = min(_estimate_tokens(effective_system), max(0, total_input_tokens - 1))
            uncached_input_tokens = max(1, total_input_tokens - cache_creation_tokens)
        else:
            cache_read_tokens = 0
            cache_creation_tokens = 0
            uncached_input_tokens = max(1, total_input_tokens)
        anthropic_input_usage = {
            "input_tokens": uncached_input_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_read_input_tokens": cache_read_tokens,
        }

        if body.get("stream"):
            async def sse_gen() -> AsyncIterator[bytes]:
                yield _anthropic_sse("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": requested_model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {**anthropic_input_usage, "output_tokens": 0},
                    },
                })
                block_idx = 0
                thinking_open = False
                text_open = False
                text_idx = 0
                out_text = ""
                tool_count = 0
                tool_arg_chars = 0
                try:
                    async for kind, payload in _iter_with_keepalive(events):
                        if kind == "keepalive":
                            yield _anthropic_sse("ping", {"type": "ping"})
                        elif kind == "thinking":
                            if not thinking_open:
                                thinking_open = True
                                yield _anthropic_sse("content_block_start", {
                                    "type": "content_block_start",
                                    "index": block_idx,
                                    "content_block": {"type": "thinking", "thinking": ""},
                                })
                            yield _anthropic_sse("content_block_delta", {
                                "type": "content_block_delta",
                                "index": block_idx,
                                "delta": {"type": "thinking_delta", "thinking": payload},
                            })
                        elif kind == "text":
                            if thinking_open:
                                yield _anthropic_sse("content_block_delta", {
                                    "type": "content_block_delta",
                                    "index": block_idx,
                                    "delta": {"type": "signature_delta", "signature": "gemini-web"},
                                })
                                yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
                                thinking_open = False
                                block_idx += 1
                            if not text_open:
                                text_open = True
                                text_idx = block_idx
                                yield _anthropic_sse("content_block_start", {
                                    "type": "content_block_start",
                                    "index": text_idx,
                                    "content_block": {"type": "text", "text": ""},
                                })
                            out_text += str(payload)
                            yield _anthropic_sse("content_block_delta", {
                                "type": "content_block_delta",
                                "index": text_idx,
                                "delta": {"type": "text_delta", "text": payload},
                            })
                        elif kind == "tool_use":
                            if thinking_open:
                                yield _anthropic_sse("content_block_delta", {
                                    "type": "content_block_delta",
                                    "index": block_idx,
                                    "delta": {"type": "signature_delta", "signature": "gemini-web"},
                                })
                                yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
                                thinking_open = False
                                block_idx += 1
                            if text_open:
                                yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": text_idx})
                                text_open = False
                                block_idx += 1
                            tool_idx = block_idx
                            block_idx += 1
                            tool_count += 1
                            args_json = json.dumps(payload["input"], ensure_ascii=False)
                            tool_arg_chars += len(args_json)
                            yield _anthropic_sse("content_block_start", {
                                "type": "content_block_start",
                                "index": tool_idx,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": payload["id"],
                                    "name": payload["name"],
                                    "input": {},
                                },
                            })
                            yield _anthropic_sse("content_block_delta", {
                                "type": "content_block_delta",
                                "index": tool_idx,
                                "delta": {"type": "input_json_delta", "partial_json": args_json},
                            })
                            yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": tool_idx})

                    if thinking_open:
                        yield _anthropic_sse("content_block_delta", {
                            "type": "content_block_delta",
                            "index": block_idx,
                            "delta": {"type": "signature_delta", "signature": "gemini-web"},
                        })
                        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
                        block_idx += 1
                    if not text_open and not out_text and tool_count == 0:
                        yield _anthropic_sse("content_block_start", {
                            "type": "content_block_start",
                            "index": block_idx,
                            "content_block": {"type": "text", "text": ""},
                        })
                        text_open = True
                        text_idx = block_idx
                    if text_open:
                        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": text_idx})
                    stop_reason = "tool_use" if tool_count > 0 else "end_turn"
                    total_out_tokens = _estimate_tokens(out_text) + max(0, (tool_arg_chars + 3) // 4)
                    yield _anthropic_sse("message_delta", {
                        "type": "message_delta",
                        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                        "usage": {"output_tokens": total_out_tokens},
                    })
                    yield _anthropic_sse("message_stop", {"type": "message_stop"})
                except Exception as err:
                    _code, err_type, msg, _hdrs = _api_error_response_parts(err, anthropic=True)
                    yield _anthropic_sse("error", {"type": "error", "error": {"type": err_type, "message": msg}})

            return StreamingResponse(sse_gen(), media_type="text/event-stream", headers=headers)

        done_info: dict[str, Any] = {}
        thinking_buf: list[str] = []
        try:
            async for kind, payload in events:
                if kind == "thinking":
                    thinking_buf.append(str(payload))
                elif kind == "done" and isinstance(payload, dict):
                    done_info = payload
        except Exception as err:
            code, err_type, msg, err_hdrs = _api_error_response_parts(err, anthropic=True)
            return JSONResponse(
                {"type": "error", "error": {"type": err_type, "message": msg}},
                status_code=code,
                headers=err_hdrs,
            )
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        content_blocks: list[dict[str, Any]] = []
        if thinking_buf:
            content_blocks.append({"type": "thinking", "thinking": "".join(thinking_buf), "signature": "gemini-web"})
        final_text = str(done_info.get("text") or "")
        raw_done_tools = done_info.get("tool_calls")
        done_tools: list[dict[str, Any]] = raw_done_tools if isinstance(raw_done_tools, list) else []
        if final_text or not done_tools:
            content_blocks.append({"type": "text", "text": final_text})
        for call in done_tools:
            content_blocks.append({
                "type": "tool_use",
                "id": call["id"],
                "name": call["name"],
                "input": call["input"],
            })
        stop_reason = "tool_use" if done_tools else "end_turn"
        out_tokens = _estimate_tokens(final_text) + sum(
            _estimate_tokens(json.dumps(call["input"], ensure_ascii=False)) for call in done_tools
        )
        return JSONResponse(
            {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": requested_model,
                "content": content_blocks,
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": {**anthropic_input_usage, "output_tokens": out_tokens},
            },
            headers=headers,
        )

    async def openai_chat_completions(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse({"error": {"message": "Expected JSON object", "type": "invalid_request_error"}}, status_code=400)
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse({"error": {"message": "messages must not be empty", "type": "invalid_request_error"}}, status_code=400)
        tools, choice_mode = _extract_tools(body)
        tools_prompt = _format_tools_instructions(tools, choice_mode)
        effective_system = "\n\n".join(p for p in (system_text, tools_prompt) if p)
        allowed_tools = {t["name"] for t in tools}

        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        raw_oai_max = body.get("max_completion_tokens")
        if not isinstance(raw_oai_max, int):
            raw_oai_max = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(body.get("reasoning_effort") or "") or None,
            max_tokens=raw_oai_max,
            has_tools=bool(tools),
        )
        one_shot = (
            _header_truthy(request, "X-Gemini-Temporary", "X-Gemini-One-Shot")
            or (not tools and isinstance(raw_oai_max, int) and 0 < raw_oai_max <= 128 and len(messages) == 1)
        )
        temporary_chat = _resolve_temporary_chat(request, one_shot=one_shot)
        base_url = str(request.base_url).rstrip("/")
        prompt_tokens = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in messages)
        try:
            sticky_hit, chat_id, cached_tokens, events = await _execute_gemini_stream(
                store=store,
                limiter=limiter,
                endpoint="/v1/chat/completions",
                model=model,
                thinking_level=thinking_level,
                effective_system=effective_system,
                messages=messages,
                allowed_tools=allowed_tools,
                media_dir=media_dir,
                base_url=base_url,
                one_shot=one_shot,
                temporary_chat=temporary_chat,
            )
        except Exception as err:
            code, err_type, msg, err_hdrs = _api_error_response_parts(err, anthropic=False)
            return JSONResponse({"error": {"message": msg, "type": err_type}}, status_code=code, headers=err_hdrs)

        req_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        headers = _base_headers(request_id=req_id, sticky_hit=sticky_hit, chat_id=chat_id, temporary_chat=temporary_chat)
        created = int(time.time())
        stream_opts = body.get("stream_options")
        include_usage = isinstance(stream_opts, Mapping) and bool(stream_opts.get("include_usage"))
        cached_prompt_tokens = min(cached_tokens, prompt_tokens) if sticky_hit else 0

        if body.get("stream"):
            async def oai_sse() -> AsyncIterator[bytes]:
                yield _openai_sse({
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": requested_model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                })
                tool_idx = 0
                out_text = ""
                tool_arg_chars = 0
                try:
                    async for kind, payload in _iter_with_keepalive(events):
                        if kind == "keepalive":
                            yield b": keepalive\n\n"
                        elif kind == "thinking":
                            yield _openai_sse({
                                "id": req_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": requested_model,
                                "choices": [{"index": 0, "delta": {"reasoning_content": payload}, "finish_reason": None}],
                            })
                        elif kind == "text":
                            out_text += str(payload)
                            yield _openai_sse({
                                "id": req_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": requested_model,
                                "choices": [{"index": 0, "delta": {"content": payload}, "finish_reason": None}],
                            })
                        elif kind == "tool_use":
                            args_str = json.dumps(payload["input"], ensure_ascii=False)
                            tool_arg_chars += len(args_str)
                            yield _openai_sse({
                                "id": req_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": requested_model,
                                "choices": [{
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [{
                                            "index": tool_idx,
                                            "id": payload["id"],
                                            "type": "function",
                                            "function": {"name": payload["name"], "arguments": args_str},
                                        }],
                                    },
                                    "finish_reason": None,
                                }],
                            })
                            tool_idx += 1
                    finish_reason = "tool_calls" if tool_idx > 0 else "stop"
                    yield _openai_sse({
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    })
                    if include_usage:
                        comp_tokens = _estimate_tokens(out_text) + max(0, (tool_arg_chars + 3) // 4)
                        yield _openai_sse({
                            "id": req_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": requested_model,
                            "choices": [],
                            "usage": {
                                "prompt_tokens": prompt_tokens,
                                "completion_tokens": comp_tokens,
                                "total_tokens": prompt_tokens + comp_tokens,
                                "prompt_tokens_details": {"cached_tokens": cached_prompt_tokens},
                            },
                        })
                    yield _openai_sse("[DONE]")
                except Exception as err:
                    _code, err_type, msg, _hdrs = _api_error_response_parts(err, anthropic=False)
                    yield _openai_sse({"error": {"message": msg, "type": err_type}})
                    yield _openai_sse("[DONE]")

            return StreamingResponse(oai_sse(), media_type="text/event-stream", headers=headers)

        done_info: dict[str, Any] = {}
        try:
            async for kind, payload in events:
                if kind == "done" and isinstance(payload, dict):
                    done_info = payload
        except Exception as err:
            code, err_type, msg, err_hdrs = _api_error_response_parts(err, anthropic=False)
            return JSONResponse({"error": {"message": msg, "type": err_type}}, status_code=code, headers=err_hdrs)
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        final_text = str(done_info.get("text") or "")
        raw_done_tools = done_info.get("tool_calls")
        done_tools: list[dict[str, Any]] = raw_done_tools if isinstance(raw_done_tools, list) else []
        message: dict[str, Any] = {"role": "assistant", "content": final_text if (final_text or not done_tools) else None}
        if done_tools:
            message["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": json.dumps(call["input"], ensure_ascii=False)},
                }
                for call in done_tools
            ]
        if done_info.get("thinking"):
            message["reasoning_content"] = done_info["thinking"]
        if done_info.get("images"):
            message["images"] = done_info["images"]
        finish_reason = "tool_calls" if done_tools else "stop"
        comp_tokens = _estimate_tokens(final_text) + sum(
            _estimate_tokens(json.dumps(call["input"], ensure_ascii=False)) for call in done_tools
        )
        return JSONResponse(
            {
                "id": req_id,
                "object": "chat.completion",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": comp_tokens,
                    "total_tokens": prompt_tokens + comp_tokens,
                    "prompt_tokens_details": {"cached_tokens": cached_prompt_tokens},
                },
            },
            headers=headers,
        )

    async def openai_images_generations(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, Mapping) or not str(body.get("prompt") or "").strip():
            return JSONResponse({"error": {"message": "prompt must not be empty"}}, status_code=400)
        prompt = f"Generate an image: {str(body['prompt']).strip()}"
        model, _ = _resolve_model_and_thinking(str(body.get("model") or "gemini-4-hydrogen"))
        base_url = str(request.base_url).rstrip("/")
        chat = None
        response = None
        try:
            client = await initialize_client()
            async with limiter.slot(model=model, serialized=True) as slot_id:
                if not getattr(client, "_running", True):
                    client = await limiter.acquire_slot_client(slot_id)
                chat = client.start_chat(model=model)
                hang_ctx = client.no_hang_scope() if hasattr(client, "no_hang_scope") else nullcontext()
                with hang_ctx:
                    response = await client.generate_content(
                        prompt=prompt,
                        model=model,
                        chat=chat,
                        temporary=_temporary_chat_enabled(),
                        timeout=_upstream_timeout(model=model),
                    )
        except Exception as err:
            orphan_cid = _extract_chat_cid(chat) if chat is not None else None
            if orphan_cid:
                await _cleanup_chat_ids([orphan_cid], retry_delay=1.5)
            code, err_type, msg, err_hdrs = _api_error_response_parts(err, anthropic=False)
            return JSONResponse({"error": {"message": msg, "type": err_type}}, status_code=code, headers=err_hdrs)
        saved = await _save_generated_images(response, client, media_dir, base_url)
        cid = _extract_chat_cid(chat, response) if chat is not None else extract_remote_chat_id(response)
        if cid:
            await _cleanup_chat_ids([cid], retry_delay=1.5)
        if not saved:
            return JSONResponse({"error": {"message": getattr(response, "text", None) or "No image generated"}}, status_code=502)
        items: list[dict[str, str]] = []
        for entry in saved:
            item: dict[str, str] = {"url": entry["url"]}
            if body.get("response_format") == "b64_json":
                item["b64_json"] = base64.b64encode(Path(entry["local_path"]).read_bytes()).decode("ascii")
            items.append(item)
        return JSONResponse({"created": int(time.time()), "data": items})

    async def _warmup_client() -> None:
        try:
            await initialize_client()
            with suppress(Exception):
                await cleanup_due_remote_chats()
            logger.info("Gemini Web client warmup complete.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini Web client warmup failed: %s", exc)

    async def _cleanup_if_due() -> None:
        pending = list_pending_remote_chat_cleanup()
        if any(item["delete_at"] <= time.time() for item in pending.values()):
            await cleanup_due_remote_chats()

    async def _sweep_loop(interval: float) -> None:
        await asyncio.sleep(min(5.0, interval))
        with suppress(Exception):
            await _cleanup_if_due()
        while True:
            await asyncio.sleep(interval)
            with suppress(Exception):
                await store.prune_expired()
            with suppress(Exception):
                await _cleanup_if_due()

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        warmup_task: asyncio.Task[None] | None = None
        sweep_task: asyncio.Task[None] | None = None
        approval_task: asyncio.Task[None] | None = None
        if os.environ.get("GEMINI_API_SKIP_WARMUP") != "1":
            warmup_task = asyncio.create_task(_warmup_client())
            if web_task_approvals_enabled():
                approval_task = asyncio.create_task(watch_web_task_approvals())
        sweep_interval = _sweep_interval()
        if sweep_interval > 0:
            sweep_task = asyncio.create_task(_sweep_loop(sweep_interval))
        try:
            yield
        finally:
            for bg_task in (approval_task, sweep_task, warmup_task):
                if bg_task is not None and not bg_task.done():
                    bg_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await bg_task
            await limiter.close()
            await store.close()

    return Starlette(
        routes=[
            Route("/api/hello", hello, methods=["GET", "HEAD"]),
            Route("/health", health, methods=["GET"]),
            Route("/v1/models", list_models, methods=["GET"]),
            Route("/v1/quota", quota, methods=["GET"]),
            Route("/v1/media/{filename}", get_media, methods=["GET"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
            Route("/v1/messages", anthropic_messages, methods=["POST"]),
            Route("/v1/chat/completions", openai_chat_completions, methods=["POST"]),
            Route("/v1/images/generations", openai_images_generations, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
