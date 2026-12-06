"""Sticky chat store, stream delta accumulator, and background cleanup helpers."""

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

__all__ = ['_api_symbol', '_active_account_key', '_same_account', '_FieldDeltaAccumulator', '_StickyEntry', '_cleanup_chat_ids', '_cleanup_owned_chat_pairs', '_schedule_background_cleanup', 'drain_background_cleanup_tasks', 'StickyChatStore']
