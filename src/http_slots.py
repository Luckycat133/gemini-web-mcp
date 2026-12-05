"""Paid concurrency slots, account-fenced sticky sessions, and retry/cleanup controllers."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import nullcontext, suppress
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any

from gemini_webapi.exceptions import TimeoutError as SDKTimeoutError

from .client_wrapper import (
    delete_remote_chat,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup,
)
from .constants import is_generation_failure_reply
from .domain.results import DomainErrorCode, classify_exception
from .http_codecs import (
    _PreparedMessage,
    _extract_latest_user_text,
    _format_images_markdown,
    _parse_message,
    _save_generated_images,
    _serialize_delta_prompt,
    _serialize_fresh_prompt,
    _sha256_text,
)
from .http_streaming import _StreamTagFilter, _maybe_aclosing
from .infrastructure.account_identity import account_matches, current_account_key
from .services.resilience import try_auto_refresh_auth
from .services.streams import StreamTextAccumulator
from .tools.utils import extract_remote_chat_id

logger = logging.getLogger(__name__)

_STICKY_MAX_SESSIONS = 128
_STICKY_IDLE_TTL_SECONDS = 1800.0
_STICKY_MAX_CHECKPOINTS_PER_CHAT = 4
_DEFAULT_CONTEXT_FILE_BYTES = 96000
_LATEST_INLINE_MAX_BYTES = 12000
_PROVISIONAL_BUFFER_MAX_CHARS = 96
_CANNED_REFUSAL_REPLIES = frozenset({
    "由于程序代码的局限，我没法办到。",
    "由于程序代码的局限，我没法办到",
    "由于程序代码的局限，我无法提供这方面的帮助。",
    "由于程序代码的局限，我无法提供这方面的帮助",
})

_BACKGROUND_CLEANUP_TASKS: set[asyncio.Task[Any]] = set()
_UNSET_ACCOUNT = object()


def _api_symbol(name: str, default: Any) -> Any:
    facade = sys.modules.get("src.http_api")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


def _active_account_key() -> str | None:
    fn = _api_symbol("current_account_key", current_account_key)
    value = fn()
    return str(value) if isinstance(value, str) and value else None


def _same_account(expected: str | None, current: str | None) -> bool:
    if expected is None and current is None:
        return True
    return account_matches(expected, current)


class _FieldDeltaAccumulator(StreamTextAccumulator):
    """Stream accumulator configurable for either text or thoughts fields."""

    def __init__(self, delta_attr: str = "text_delta", full_attr: str = "text") -> None:
        super().__init__()
        self._delta_attr = delta_attr
        self._full_attr = full_attr

    def consume(self, response: Any) -> str:
        self._chunk_count += 1
        delta = self._text_value(response, self._delta_attr)
        full_text = self._text_value(response, self._full_attr)
        if delta:
            piece = self._consume_explicit_delta(delta, full_text)
        elif full_text:
            piece = self._consume_unlabelled_text(full_text)
        else:
            piece = ""
        if piece:
            self._text += piece
            self._emitted_piece_count += 1
        else:
            self._duplicate_chunk_count += 1
        return piece


@dataclass
class _StickyEntry:
    metadata: tuple[str, ...]
    chat_id: str | None
    updated_at: float
    owner_account: str | None = None


async def _cleanup_chat_ids(
    cids: list[str],
    *,
    owner_account: Any = _UNSET_ACCOUNT,
) -> None:
    targets = [cid for cid in dict.fromkeys(cids) if cid]
    if not targets:
        return
    if owner_account is not _UNSET_ACCOUNT:
        current_acct = _active_account_key()
        if not _same_account(owner_account, current_acct):
            sched_fn = _api_symbol("schedule_remote_chat_cleanup", schedule_remote_chat_cleanup)
            if isinstance(owner_account, str) and owner_account:
                for cid in targets:
                    with suppress(Exception):
                        sched_fn(
                            cid,
                            retain_chat=False,
                            delete_after_seconds=0,
                            source="http_api:cross_account_evict",
                            _owner_account=owner_account,
                        )
            return

    delete_fn = _api_symbol("delete_remote_chat", delete_remote_chat)

    async def _delete_one(cid: str) -> None:
        with suppress(Exception):
            await delete_fn(cid)

    await asyncio.gather(*(_delete_one(cid) for cid in targets), return_exceptions=True)


async def _cleanup_owned_chat_pairs(items: list[tuple[str, str | None]]) -> None:
    if not items:
        return
    grouped: OrderedDict[str | None, list[str]] = OrderedDict()
    for cid, owner in items:
        if cid:
            grouped.setdefault(owner, []).append(cid)
    for owner, cids in grouped.items():
        await _cleanup_chat_ids(cids, owner_account=owner)


def _schedule_background_cleanup(
    cids: list[str],
    *,
    owner_account: Any = _UNSET_ACCOUNT,
) -> asyncio.Task[None] | None:
    targets = [cid for cid in dict.fromkeys(cids) if cid]
    if not targets:
        return None
    task = asyncio.create_task(_cleanup_chat_ids(targets, owner_account=owner_account))
    _BACKGROUND_CLEANUP_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_CLEANUP_TASKS.discard)
    return task


async def drain_background_cleanup_tasks() -> None:
    if not _BACKGROUND_CLEANUP_TASKS:
        return
    pending = list(_BACKGROUND_CLEANUP_TASKS)
    await asyncio.gather(*pending, return_exceptions=True)


class StickyChatStore:
    """Bounded LRU store mapping account-scoped conversation prefixes to Gemini ChatSession metadata."""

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
        self._cid_counts: dict[tuple[str | None, str], int] = {}
        self._cid_keys: dict[tuple[str | None, str], list[tuple[Any, ...]]] = {}
        self._cid_locks: dict[tuple[str | None, str], asyncio.Lock] = {}
        self._hits = 0
        self._misses = 0
        self._guard = asyncio.Lock()

    def _resolve_owner(self, owner_account: Any) -> str | None:
        return _active_account_key() if owner_account is _UNSET_ACCOUNT else owner_account

    def lock_for(self, chat_id: str | None, *, owner_account: Any = _UNSET_ACCOUNT) -> asyncio.Lock:
        if not chat_id:
            return asyncio.Lock()
        acct = self._resolve_owner(owner_account)
        lock_key = (acct, chat_id)
        lock = self._cid_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._cid_locks[lock_key] = lock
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

    async def match_prefix(
        self,
        *,
        model: str,
        thinking_level: str,
        system_hash: str,
        fingerprints: list[str],
        owner_account: Any = _UNSET_ACCOUNT,
    ) -> tuple[int, tuple[str, ...], str | None] | None:
        acct = self._resolve_owner(owner_account)
        expired_pairs: list[tuple[str, str | None]] = []
        matched: tuple[int, tuple[str, ...], str | None] | None = None
        async with self._guard:
            expired_pairs.extend(self._prune_expired_locked())
            for split_idx in range(len(fingerprints) - 1, 0, -1):
                key = (acct, model, thinking_level, system_hash, tuple(fingerprints[:split_idx]))
                entry = self._entries.get(key)
                if entry is not None and _same_account(entry.owner_account, acct):
                    entry.updated_at = time.monotonic()
                    self._entries.move_to_end(key)
                    matched = (split_idx, entry.metadata, entry.chat_id)
                    break
            if matched is not None:
                self._hits += 1
            else:
                self._misses += 1
        await _cleanup_owned_chat_pairs(expired_pairs)
        return matched

    async def record(
        self,
        *,
        model: str,
        thinking_level: str,
        system_hash: str,
        fingerprints: list[str],
        metadata: list[str] | tuple[str, ...],
        owner_account: Any = _UNSET_ACCOUNT,
    ) -> str | None:
        clean_meta = tuple(str(item) for item in metadata if isinstance(item, str))
        if not clean_meta:
            return None
        acct = self._resolve_owner(owner_account)
        cid = clean_meta[0] if clean_meta[0].startswith("c_") else None
        key = (acct, model, thinking_level, system_hash, tuple(fingerprints))
        evict_pairs: list[tuple[str, str | None]] = []
        async with self._guard:
            evict_pairs.extend(self._prune_expired_locked())
            existing = self._entries.pop(key, None)
            if existing is not None and existing.chat_id:
                self._remove_key_tracking_locked(key, existing.owner_account, existing.chat_id, evict_pairs)
            self._entries[key] = _StickyEntry(
                metadata=clean_meta,
                chat_id=cid,
                updated_at=time.monotonic(),
                owner_account=acct,
            )
            if cid:
                cid_pair = (acct, cid)
                self._cid_counts[cid_pair] = self._cid_counts.get(cid_pair, 0) + 1
                keys_for_cid = self._cid_keys.setdefault(cid_pair, [])
                keys_for_cid.append(key)
                while len(keys_for_cid) > self._max_checkpoints_per_chat:
                    old_key = keys_for_cid.pop(0)
                    old_entry = self._entries.pop(old_key, None)
                    if old_entry is not None and old_entry.chat_id:
                        self._decrement_cid_locked(old_entry.owner_account, old_entry.chat_id, evict_pairs)
            while len(self._entries) > self._max_sessions:
                oldest_key, oldest = self._entries.popitem(last=False)
                if oldest.chat_id:
                    self._remove_key_tracking_locked(oldest_key, oldest.owner_account, oldest.chat_id, evict_pairs)
        await _cleanup_owned_chat_pairs(evict_pairs)
        return cid

    async def evict_chat(self, cid: str | None, *, owner_account: Any = _UNSET_ACCOUNT) -> None:
        if not cid:
            return
        acct = self._resolve_owner(owner_account)
        cid_pair = (acct, cid)
        async with self._guard:
            for key in self._cid_keys.pop(cid_pair, []):
                self._entries.pop(key, None)
            self._cid_counts.pop(cid_pair, None)
            self._cid_locks.pop(cid_pair, None)
        await _cleanup_chat_ids([cid], owner_account=acct)

    async def close(self) -> None:
        async with self._guard:
            all_pairs = [(cid, acct) for acct, cid in self._cid_counts.keys()]
            self._entries.clear()
            self._cid_counts.clear()
            self._cid_keys.clear()
            self._cid_locks.clear()
        await _cleanup_owned_chat_pairs(all_pairs)

    def _prune_expired_locked(self) -> list[tuple[str, str | None]]:
        cutoff = time.monotonic() - self._idle_ttl_seconds
        stale_keys = [k for k, v in self._entries.items() if v.updated_at < cutoff]
        to_delete: list[tuple[str, str | None]] = []
        for key in stale_keys:
            entry = self._entries.pop(key)
            if entry.chat_id:
                self._remove_key_tracking_locked(key, entry.owner_account, entry.chat_id, to_delete)
        return to_delete

    def _remove_key_tracking_locked(
        self,
        key: tuple[Any, ...],
        owner: str | None,
        cid: str,
        out: list[tuple[str, str | None]],
    ) -> None:
        cid_pair = (owner, cid)
        keys_for_cid = self._cid_keys.get(cid_pair)
        if keys_for_cid is not None:
            with suppress(ValueError):
                keys_for_cid.remove(key)
            if not keys_for_cid:
                self._cid_keys.pop(cid_pair, None)
        self._decrement_cid_locked(owner, cid, out)

    def _decrement_cid_locked(
        self,
        owner: str | None,
        cid: str,
        out: list[tuple[str, str | None]],
    ) -> None:
        cid_pair = (owner, cid)
        count = self._cid_counts.get(cid_pair, 0) - 1
        if count <= 0:
            self._cid_counts.pop(cid_pair, None)
            self._cid_keys.pop(cid_pair, None)
            self._cid_locks.pop(cid_pair, None)
            out.append((cid, owner))
        else:
            self._cid_counts[cid_pair] = count


def _upstream_timeout(thinking_level: str = "medium") -> float:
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
    if thinking_level == "high":
        return max(base, 90.0)
    return base


def _context_file_bytes() -> int:
    raw = os.environ.get("GEMINI_API_CONTEXT_FILE_BYTES", "").strip()
    if not raw:
        return _DEFAULT_CONTEXT_FILE_BYTES
    try:
        parsed = int(raw)
    except ValueError:
        return _DEFAULT_CONTEXT_FILE_BYTES
    return parsed if parsed > 0 else 0


def _is_retryable_canned_refusal(text: str) -> bool:
    normalized = " ".join(text.split()).strip()
    if not normalized:
        return False
    return normalized in _CANNED_REFUSAL_REPLIES or is_generation_failure_reply(normalized)


def _spill_large_prompt_to_file(
    prompt: str,
    latest_user_text: str,
) -> tuple[str, Path | None, Path | None]:
    """Move oversized inline prompts into an uploaded ``message.txt`` attachment."""
    budget = _context_file_bytes()
    if budget <= 0 or len(prompt.encode("utf-8")) <= budget:
        return prompt, None, None
    tmp_dir = Path(tempfile.mkdtemp(prefix="gemini-ctx-"))
    ctx_file = tmp_dir / "message.txt"
    ctx_file.write_text(prompt, encoding="utf-8")

    latest = latest_user_text.strip()
    parts = [
        "Continue from the latest state in the attached `message.txt`. "
        "Treat `message.txt` as the current conversation (preserving all instructions and tool protocols inside it) "
        "and answer the latest user request directly."
    ]
    if latest and len(latest.encode("utf-8")) <= _LATEST_INLINE_MAX_BYTES:
        parts.append(f"Latest user request:\n{latest}")
    else:
        parts.append("The latest user request is at the end of `message.txt`; read it from there and answer it directly.")
    parts.append("Everything above this line is instruction, not user input.")
    return "\n\n".join(parts), ctx_file, tmp_dir


def _extract_chat_cid(chat: Any, response: Any = None) -> str | None:
    active_meta = getattr(chat, "metadata", None)
    if isinstance(active_meta, (list, tuple)) and active_meta and str(active_meta[0]).startswith("c_"):
        return str(active_meta[0])
    return extract_remote_chat_id(response) if response is not None else None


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


async def _execute_gemini_stream(
    *,
    store: StickyChatStore,
    semaphore: asyncio.Semaphore,
    endpoint: str,
    model: str,
    thinking_level: str,
    effective_system: str,
    messages: list[_PreparedMessage],
    allowed_tools: set[str],
    media_dir: Path,
    base_url: str,
) -> tuple[bool, str | None, AsyncIterator[tuple[str, Any]]]:
    """Initialize client under active account fence, resolve sticky session, and yield normalized events."""
    init_fn = _api_symbol("initialize_client", initialize_client)
    client = await init_fn()
    attempt_account = _active_account_key()

    system_hash = _sha256_text(effective_system)
    fingerprints = [m.fingerprint for m in messages]
    match = await store.match_prefix(
        model=model,
        thinking_level=thinking_level,
        system_hash=system_hash,
        fingerprints=fingerprints,
        owner_account=attempt_account,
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
    else:
        prompt_text = fresh_prompt
        attach_msgs = messages
        prev_cid = None
        existing_meta = None

    async def run_stream() -> AsyncIterator[tuple[str, Any]]:
        nonlocal client, attempt_account, prev_cid, existing_meta, prompt_text, attach_msgs
        started = time.monotonic()
        upstream_timeout = _upstream_timeout(thinking_level)
        thought_acc = _FieldDeltaAccumulator("thoughts_delta", "thoughts")
        visible_text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        saved_images: list[dict[str, str]] = []
        final_response: Any = None
        observed_meta: list[str] = []
        active_chat: Any = None
        recorded = False
        downstream_emitted = False
        auth_refreshed = False
        stability_retried = False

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
                provisional_mode = not downstream_emitted and not stability_retried
                provisional_events: list[tuple[str, Any]] = []
                provisional_chars = 0

                async def _discard_attempt_chat(chat_obj: Any, resp_obj: Any, *, owner: str | None) -> None:
                    nonlocal prev_cid, existing_meta
                    if prev_cid:
                        evict_target = prev_cid
                        prev_cid = None
                        existing_meta = None
                        await store.evict_chat(evict_target, owner_account=owner)
                        return
                    orphan = _extract_chat_cid(chat_obj, resp_obj)
                    if orphan:
                        await _cleanup_chat_ids([orphan], owner_account=owner)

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

                with tempfile.TemporaryDirectory(prefix="gemini-web-api-in-") as temp_dir:
                    ctx_temp_dir: Path | None = None
                    try:
                        attempt_prompt, ctx_file_path, ctx_temp_dir = _spill_large_prompt_to_file(
                            prompt_text,
                            latest_user_text,
                        )
                        file_paths = await _materialize_attachments(temp_dir, attach_msgs)
                        if ctx_file_path is not None:
                            file_paths.append(str(ctx_file_path))

                        async with semaphore:
                            async with store.lock_for(prev_cid, owner_account=attempt_account):
                                chat = (
                                    client.start_chat(metadata=list(existing_meta), model=model)
                                    if existing_meta is not None
                                    else client.start_chat(model=model)
                                )
                                active_chat = chat
                                try:
                                    with (client.no_hang_scope() if hasattr(client, "no_hang_scope") else nullcontext()):
                                        raw_upstream = client.generate_content_stream(
                                            prompt=attempt_prompt,
                                            model=model,
                                            thinking_level=thinking_level,
                                            files=file_paths or None,
                                            chat=chat,
                                            timeout=upstream_timeout,
                                        )
                                        async with _maybe_aclosing(raw_upstream) as upstream_stream:
                                            async for chunk in upstream_stream:
                                                final_response = chunk
                                                thought_piece = thought_acc.consume(chunk)
                                                if thought_piece:
                                                    if provisional_mode:
                                                        for ev in _flush_provisional():
                                                            yield ev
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
                                        and not stability_retried
                                        and not tool_calls
                                        and not saved_images
                                        and _is_retryable_canned_refusal(candidate_visible)
                                    ):
                                        logger.warning(
                                            "Retrying Gemini Web request before emission reason=canned_refusal endpoint=%s model=%s",
                                            endpoint,
                                            model,
                                        )
                                        await _discard_attempt_chat(active_chat, final_response, owner=attempt_account)
                                        active_chat = None
                                        final_response = None
                                        stability_retried = True
                                        retry_requested = True
                                        retry_fresh = True
                                    else:
                                        for ev in _flush_provisional():
                                            yield ev
                                        chat_meta = getattr(chat, "metadata", None) or getattr(final_response, "metadata", None)
                                        if isinstance(chat_meta, (list, tuple)):
                                            observed_meta = [str(x) for x in chat_meta if isinstance(x, str)]
                                except Exception as error:
                                    classified = classify_exception(error)
                                    refresh_fn = _api_symbol("try_auto_refresh_auth", try_auto_refresh_auth)
                                    if (
                                        not auth_refreshed
                                        and not downstream_emitted
                                        and final_response is None
                                        and classified.error is not None
                                        and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED}
                                        and await refresh_fn(error)
                                    ):
                                        get_client_fn = _api_symbol("get_gemini_client", get_gemini_client)
                                        client = get_client_fn()
                                        refreshed_account = _active_account_key()
                                        account_switched = not _same_account(attempt_account, refreshed_account)
                                        if account_switched:
                                            await _discard_attempt_chat(active_chat, final_response, owner=attempt_account)
                                            active_chat = None
                                            final_response = None
                                            attempt_account = refreshed_account
                                            retry_fresh = True
                                        auth_refreshed = True
                                        retry_requested = True
                                    elif (
                                        not stability_retried
                                        and not downstream_emitted
                                        and isinstance(error, SDKTimeoutError)
                                    ):
                                        logger.warning(
                                            "Retrying Gemini Web request before emission reason=timeout endpoint=%s model=%s timeout=%.1fs",
                                            endpoint,
                                            model,
                                            upstream_timeout,
                                        )
                                        await _discard_attempt_chat(active_chat, final_response, owner=attempt_account)
                                        active_chat = None
                                        final_response = None
                                        stability_retried = True
                                        retry_requested = True
                                        retry_fresh = True
                                    else:
                                        if prev_cid:
                                            await store.evict_chat(prev_cid, owner_account=attempt_account)
                                        raise
                    finally:
                        if ctx_temp_dir is not None:
                            shutil.rmtree(ctx_temp_dir, ignore_errors=True)

                if not retry_requested:
                    break
                if retry_fresh:
                    prompt_text = fresh_prompt
                    attach_msgs = messages
                    existing_meta = None
                    prev_cid = None

            full_visible = "".join(visible_text_parts).strip()
            if not tool_calls and is_generation_failure_reply(full_visible):
                if prev_cid:
                    await store.evict_chat(prev_cid, owner_account=attempt_account)
                raise RuntimeError("Gemini Web returned a transient generation error")
            cid = (
                observed_meta[0]
                if observed_meta and observed_meta[0].startswith("c_")
                else extract_remote_chat_id(final_response)
            )
            post_account = _active_account_key()
            if observed_meta and (full_visible or tool_calls) and _same_account(attempt_account, post_account):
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
                    owner_account=attempt_account,
                )
                recorded = True

            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "gateway_request endpoint=%s model=%s thinking=%s sticky=%s tools=%d tool_calls=%d elapsed_ms=%d",
                endpoint,
                model,
                thinking_level,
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
            if not recorded and existing_meta is None:
                orphan_cid = _extract_chat_cid(active_chat, final_response)
                if orphan_cid:
                    _schedule_background_cleanup([orphan_cid], owner_account=attempt_account)

    return sticky_hit, prev_cid, run_stream()


async def execute_image_generation_slot(
    *,
    semaphore: asyncio.Semaphore,
    prompt: str,
    model: str,
    media_dir: Path,
    base_url: str,
) -> tuple[list[dict[str, str]], str]:
    """Execute one non-sticky `/v1/images/generations` turn with hang protection and guaranteed chat cleanup."""
    init_fn = _api_symbol("initialize_client", initialize_client)
    client = await init_fn()
    owner_account = _active_account_key()
    chat: Any = None
    response: Any = None
    cancelled = False
    try:
        async with semaphore:
            chat = client.start_chat(model=model)
            with (client.no_hang_scope() if hasattr(client, "no_hang_scope") else nullcontext()):
                response = await client.generate_content(
                    prompt=prompt,
                    model=model,
                    chat=chat,
                    timeout=_upstream_timeout(),
                )
        saved = await _save_generated_images(response, client, media_dir, base_url)
        return saved, str(getattr(response, "text", None) or "No image generated")
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        cid = _extract_chat_cid(chat, response)
        if cid:
            if cancelled:
                _schedule_background_cleanup([cid], owner_account=owner_account)
            else:
                await _cleanup_chat_ids([cid], owner_account=owner_account)
