"""Helper utilities extracted from media_jobs."""

from __future__ import annotations

import asyncio
import fcntl
import os
from pathlib import Path
import re
import stat
import sys
from types import SimpleNamespace
from typing import Any

from gemini_web_core.domain.results import classify_exception
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from .artifacts import response_chat_id
from gemini_web_core.services.model_policy import model_selection_from_response


class _LostMediaLease(RuntimeError):
    pass


async def _media_account_lock_impl(store: Any, *, account_key: str | None, media_type: str):
    """Serialize per-account video/music slots so concurrent calls do not collide upstream."""
    store_path = getattr(store, "path", None)
    if media_type not in {"image", "video", "music"} or not account_key or not isinstance(store_path, (str, Path)):
        yield
        return
    lock_dir = Path(store_path).resolve().parent / "locks"
    for ancestor in reversed((lock_dir, *lock_dir.parents)):
        if ancestor != lock_dir and os.path.islink(ancestor):
            raise ValueError(f"Refusing to open lock through symlink directory: {ancestor}")
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = lock_dir / f"media_{re.sub(r'[^a-zA-Z0-9_.-]', '_', account_key)}_{media_type}.lock"
    if os.path.islink(lock_path):
        raise ValueError(f"Refusing to open symlink lock file: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing to open non-regular lock file: {lock_path}")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _operation_account_matches(record: Any) -> bool:
    mod = sys.modules.get("src.services.media_jobs")
    fn = getattr(mod, "operation_account_matches", None) if mod is not None else None
    if callable(fn):
        return bool(fn(record))
    return bool(operation_account_matches(record))


def _checkpoint_impl(store: Any, operation_id: str, token: str, response: Any) -> None:
    record = store.get(operation_id) if hasattr(store, "get") else None
    account_changed = record is not None and not _operation_account_matches(record)
    cid = response_chat_id(response) or ""
    metadata: Any = getattr(response, "metadata", ())
    rid = metadata[1] if isinstance(metadata, (list, tuple)) and len(metadata) > 1 else ""
    try:
        rcid = getattr(response, "rcid", "")
    except (IndexError, AttributeError):
        rcid = ""
    if not rcid and isinstance(metadata, (list, tuple)) and len(metadata) > 2:
        rcid = metadata[2]
    selection = model_selection_from_response(response)
    selected: dict[str, Any] = {"selected_model": selection.effective_model} if selection is not None else {}
    if getattr(response, "_mcp_native_media", False) is True:
        selected["native_submission"] = True
        if account_changed:
            checkpointed = bool(cid and store.checkpoint_media(
                operation_id, worker_token=token, chat_id=cid, native_submission=True,
            ))
            attach = getattr(store, "attach_late_chat", None)
            if cid and not checkpointed and callable(attach):
                try:
                    attach(operation_id, cid)
                except Exception:
                    pass
            raise _LostMediaLease()
    if cid and not store.checkpoint_media(
        operation_id, worker_token=token, chat_id=cid, response_id=rid or None, candidate_id=rcid or None,
        **selected,
    ):
        attach = getattr(store, "attach_late_chat", None)
        if callable(attach):
            try:
                attach(operation_id, cid)
            except Exception:
                pass
        raise _LostMediaLease()
    if account_changed:
        raise _LostMediaLease()


def _unknown_impl(
    store: Any, operation_id: str, token: str, *, code: str | None = None, queued: bool = False,
    phase: str = "media_outcome_unverified",
) -> None:
    current = store.get(operation_id) if hasattr(store, "get") else None
    if (current is not None and getattr(current, "phase", None) == "native_media_submitted"
            and current.upstream_chat_id and not current.upstream_response_id):
        phase = "native_media_submitted"
    store.finish_worker(operation_id, worker_token=token, state="queued" if queued else "partial", phase=phase,
                        verification_status="not_observed", error_code=code)


def _rate_limited_read_impl(error: Exception, record: Any, *, store: Any, token: str) -> bool:
    """Preserve throttling so the original worker can back off without releasing cleanup."""
    if classify_exception(error).error_code != "RATE_LIMITED":
        return False
    if _operation_account_matches(record) and store.is_worker_owner(record.operation_id, token):
        _unknown_impl(store, record.operation_id, token, phase="media_readback_rate_limited", code="RATE_LIMITED")
    return True


def _matching_response_impl(history: Any, cid: str, rid: str, rcid: str) -> Any | None:
    for turn in getattr(history, "turns", ()) or ():
        response = getattr(turn, "model_output", None)
        if getattr(turn, "role", None) != "model" or response is None:
            continue
        metadata: Any = getattr(response, "metadata", ())
        if len(metadata) < 2 or metadata[0] != cid or metadata[1] != rid:
            continue
        for index, candidate in enumerate(getattr(response, "candidates", ()) or ()):
            if getattr(candidate, "rcid", None) != rcid:
                continue
            copy = getattr(response, "model_copy", None)
            if callable(copy):
                return copy(update={"chosen": index})
            return SimpleNamespace(metadata=metadata, candidates=response.candidates, chosen=index, rcid=rcid,
                                   text=getattr(candidate, "text", ""),
                                   images=getattr(candidate, "generated_images", ()),
                                   videos=getattr(candidate, "generated_videos", ()),
                                   media=getattr(candidate, "generated_media", ()))
    return None
