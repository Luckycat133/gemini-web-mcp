"""Lightweight local Anthropic + OpenAI HTTP API with sticky Gemini Web sessions."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from .client_wrapper import delete_remote_chat, get_gemini_client, initialize_client
from .domain.results import DomainErrorCode, classify_exception
from .services.quota import fetch_initialized_quota_summary
from .services.resilience import try_auto_refresh_auth
from .services.streams import StreamTextAccumulator
from .tools.utils import extract_remote_chat_id

logger = logging.getLogger(__name__)

_STICKY_MAX_SESSIONS = 32
_STICKY_IDLE_TTL_SECONDS = 1800.0
_SAFE_MEDIA_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL)

_ADVERTISED_MODELS: tuple[dict[str, Any], ...] = tuple(
    {
        "id": model_id,
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-web-mcp",
        "context_length": 1048576,
    }
    for model_id in (
        "gemini-4-hydrogen",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-neon",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-carbon",
        "gemini-4-carbon-low",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
    )
)

_MODEL_BASE_ALIASES = {
    "hydrogen": "hydrogen",
    "gemini-4-hydrogen": "hydrogen",
    "flash": "hydrogen",
    "gemini-3.8-flash": "hydrogen",
    "neon": "neon",
    "gemini-4-neon": "neon",
    "pro": "neon",
    "gemini-3.1-pro": "neon",
    "carbon": "carbon",
    "gemini-4-carbon": "carbon",
    "thinking": "carbon",
    "auto": "auto",
}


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


@dataclass(frozen=True)
class _PreparedMessage:
    role: str
    fingerprint: str
    text: str
    attachments: tuple[tuple[bytes, str], ...] = ()


class StickyChatStore:
    """Bounded LRU store mapping conversation prefixes to active Gemini ChatSession metadata."""

    def __init__(
        self,
        *,
        max_sessions: int = _STICKY_MAX_SESSIONS,
        idle_ttl_seconds: float = _STICKY_IDLE_TTL_SECONDS,
    ) -> None:
        self._max_sessions = max_sessions
        self._idle_ttl_seconds = idle_ttl_seconds
        self._entries: OrderedDict[tuple[Any, ...], _StickyEntry] = OrderedDict()
        self._cid_counts: dict[str, int] = {}
        self._cid_locks: dict[str, asyncio.Lock] = {}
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
        clean_meta = tuple(str(item) for item in metadata if isinstance(item, str))
        if not clean_meta:
            return None
        cid = clean_meta[0] if clean_meta[0].startswith("c_") else None
        key = (model, thinking_level, system_hash, tuple(fingerprints))
        evict_cids: list[str] = []
        async with self._guard:
            evict_cids.extend(self._prune_expired_locked())
            existing = self._entries.pop(key, None)
            if existing is not None and existing.chat_id:
                self._decrement_cid_locked(existing.chat_id, evict_cids)
            self._entries[key] = _StickyEntry(metadata=clean_meta, chat_id=cid, updated_at=time.monotonic())
            if cid:
                self._cid_counts[cid] = self._cid_counts.get(cid, 0) + 1
            while len(self._entries) > self._max_sessions:
                _, oldest = self._entries.popitem(last=False)
                if oldest.chat_id:
                    self._decrement_cid_locked(oldest.chat_id, evict_cids)
        await _cleanup_chat_ids(evict_cids)
        return cid

    async def close(self) -> None:
        async with self._guard:
            all_cids = list(self._cid_counts.keys())
            self._entries.clear()
            self._cid_counts.clear()
            self._cid_locks.clear()
        await _cleanup_chat_ids(all_cids)

    def _prune_expired_locked(self) -> list[str]:
        cutoff = time.monotonic() - self._idle_ttl_seconds
        stale_keys = [k for k, v in self._entries.items() if v.updated_at < cutoff]
        to_delete: list[str] = []
        for key in stale_keys:
            entry = self._entries.pop(key)
            if entry.chat_id:
                self._decrement_cid_locked(entry.chat_id, to_delete)
        return to_delete

    def _decrement_cid_locked(self, cid: str, out: list[str]) -> None:
        count = self._cid_counts.get(cid, 0) - 1
        if count <= 0:
            self._cid_counts.pop(cid, None)
            self._cid_locks.pop(cid, None)
            out.append(cid)
        else:
            self._cid_counts[cid] = count


async def _cleanup_chat_ids(cids: list[str]) -> None:
    for cid in cids:
        if not cid:
            continue
        with suppress(Exception):
            await delete_remote_chat(cid)


def _media_dir() -> Path:
    configured = os.environ.get("GEMINI_API_MEDIA_DIR", "").strip()
    path = Path(configured).expanduser() if configured else (Path.home() / ".local/state/gemini-web-mcp/api-media")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_model_and_thinking(
    raw_model: str | None,
    *,
    effort: str | None = None,
    thinking_type: str | None = None,
) -> tuple[str, str]:
    cleaned = re.sub(r"\[[^\]]+\]$", "", (raw_model or "").strip()).lower()
    inferred_level: str | None = None
    for suffix in ("-low", "-medium", "-high"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            inferred_level = suffix[1:]
            break
    model = _MODEL_BASE_ALIASES.get(cleaned, "hydrogen")
    raw_effort = (effort or "").strip().lower()
    if raw_effort in {"low", "medium", "high"}:
        thinking = raw_effort
    elif raw_effort in {"max", "xhigh"}:
        thinking = "high"
    elif (thinking_type or "").strip().lower() == "disabled":
        thinking = "low"
    elif inferred_level is not None:
        thinking = inferred_level
    else:
        thinking = "medium"
    return model, thinking


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _extract_system_text(system_value: Any) -> str:
    if isinstance(system_value, str):
        return system_value.strip()
    if isinstance(system_value, list):
        parts: list[str] = []
        for item in system_value:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts)
    return ""


def _decode_base64_attachment(media_type: str | None, data_b64: str) -> tuple[bytes, str] | None:
    try:
        raw = base64.b64decode(data_b64, validate=False)
    except Exception:
        return None
    if not raw:
        return None
    ext = mimetypes.guess_extension((media_type or "").split(";")[0].strip()) or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    return raw, ext


def _parse_message(raw_msg: Mapping[str, Any]) -> _PreparedMessage:
    role = str(raw_msg.get("role") or "user").strip().lower()
    content = raw_msg.get("content")
    text_parts: list[str] = []
    attachments: list[tuple[bytes, str]] = []
    fp_parts: list[str] = [f"role={role}"]

    if isinstance(content, str):
        stripped = content.strip()
        if stripped:
            text_parts.append(stripped)
            fp_parts.append(f"text={_sha256_text(stripped)}")
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, Mapping):
                continue
            btype = str(block.get("type") or "")
            if btype in {"thinking", "redacted_thinking"}:
                continue
            if btype in {"text", "input_text"}:
                txt = str(block.get("text") or "").strip()
                if txt:
                    text_parts.append(txt)
                    fp_parts.append(f"text={_sha256_text(txt)}")
            elif btype in {"image", "document"}:
                src = block.get("source")
                if isinstance(src, Mapping) and src.get("type") == "base64":
                    decoded = _decode_base64_attachment(str(src.get("media_type") or ""), str(src.get("data") or ""))
                    if decoded is not None:
                        attachments.append(decoded)
                        fp_parts.append(f"blob={hashlib.sha256(decoded[0]).hexdigest()[:16]}")
            elif btype == "image_url":
                img_obj = block.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, Mapping) else img_obj
                if isinstance(url, str):
                    m = _DATA_URI_RE.match(url.strip())
                    if m:
                        decoded = _decode_base64_attachment(m.group(1), m.group(2))
                        if decoded is not None:
                            attachments.append(decoded)
                            fp_parts.append(f"blob={hashlib.sha256(decoded[0]).hexdigest()[:16]}")
                    else:
                        text_parts.append(url)
                        fp_parts.append(f"url={_sha256_text(url)}")
            elif btype == "tool_use":
                name = block.get("name", "tool")
                inp = json.dumps(block.get("input", {}), ensure_ascii=False, sort_keys=True)
                snippet = f"[tool_use:{name}] {inp}"
                text_parts.append(snippet)
                fp_parts.append(f"tu={_sha256_text(snippet)}")
            elif btype == "tool_result":
                inner = _extract_system_text(block.get("content")) or str(block.get("content") or "")
                snippet = f"[tool_result:{block.get('tool_use_id', '')}] {inner}".strip()
                text_parts.append(snippet)
                fp_parts.append(f"tr={_sha256_text(snippet)}")

    combined = "\n".join(text_parts).strip()
    return _PreparedMessage(
        role=role,
        fingerprint="|".join(fp_parts),
        text=combined,
        attachments=tuple(attachments),
    )


def _prepare_conversation(body: Mapping[str, Any]) -> tuple[str, list[_PreparedMessage]]:
    sys_parts: list[str] = []
    top_sys = _extract_system_text(body.get("system"))
    if top_sys:
        sys_parts.append(top_sys)
    prepared: list[_PreparedMessage] = []
    raw_msgs = body.get("messages")
    if isinstance(raw_msgs, list):
        for msg in raw_msgs:
            if not isinstance(msg, Mapping):
                continue
            item = _parse_message(msg)
            if item.role == "system":
                if item.text:
                    sys_parts.append(item.text)
            else:
                prepared.append(item)
    return "\n\n".join(sys_parts).strip(), prepared


def _serialize_fresh_prompt(system_text: str, messages: list[_PreparedMessage]) -> str:
    sections: list[str] = []
    if system_text:
        sections.append(f"[System Instructions]\n{system_text}")
    if len(messages) == 1 and messages[0].role == "user":
        sections.append(messages[0].text or "(See attached file(s))")
    else:
        for item in messages:
            label = "User" if item.role == "user" else "Assistant"
            sections.append(f"[{label}]\n{item.text or '(attachment)'}")
    return "\n\n".join(sections).strip()


def _serialize_delta_prompt(messages: list[_PreparedMessage]) -> str:
    if len(messages) == 1:
        return messages[0].text or "(See attached file(s))"
    return "\n\n".join(
        f"[{'User' if item.role == 'user' else 'Assistant'}]\n{item.text or '(attachment)'}"
        for item in messages
    ).strip()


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


def _format_images_markdown(saved_images: list[dict[str, str]]) -> str:
    if not saved_images:
        return ""
    lines = ["", *[f"![{img['title']}]({img['url']})\nLocal file: `{img['local_path']}`" for img in saved_images]]
    return "\n".join(lines)


def _anthropic_sse(event_name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _openai_sse(payload: dict[str, Any] | str) -> bytes:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"data: {body}\n\n".encode("utf-8")


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


async def _execute_gemini_stream(
    *,
    store: StickyChatStore,
    semaphore: asyncio.Semaphore,
    model: str,
    thinking_level: str,
    system_text: str,
    messages: list[_PreparedMessage],
    media_dir: Path,
    base_url: str,
) -> tuple[bool, str | None, AsyncIterator[tuple[str, Any]]]:
    """Resolve sticky session + initialize client, then yield normalized stream events."""
    system_hash = _sha256_text(system_text)
    fingerprints = [m.fingerprint for m in messages]
    match = await store.match_prefix(
        model=model,
        thinking_level=thinking_level,
        system_hash=system_hash,
        fingerprints=fingerprints,
    )
    sticky_hit = match is not None
    if match is not None:
        split_idx, prev_meta, prev_cid = match
        delta_msgs = messages[split_idx:]
        prompt_text = _serialize_delta_prompt(delta_msgs)
        attach_msgs = delta_msgs
        existing_meta: tuple[str, ...] | None = prev_meta
    else:
        prompt_text = _serialize_fresh_prompt(system_text, messages)
        attach_msgs = messages
        prev_cid = None
        existing_meta = None

    client = await initialize_client()

    async def run_stream() -> AsyncIterator[tuple[str, Any]]:
        nonlocal client
        text_acc = _FieldDeltaAccumulator("text_delta", "text")
        thought_acc = _FieldDeltaAccumulator("thoughts_delta", "thoughts")
        final_response: Any = None
        observed_meta: list[str] = []

        async with semaphore:
            async with store.lock_for(prev_cid):
                with tempfile.TemporaryDirectory(prefix="gemini-web-api-in-") as temp_dir:
                    file_paths = await _materialize_attachments(temp_dir, attach_msgs)
                    for attempt in range(2):
                        chat = (
                            client.start_chat(metadata=list(existing_meta), model=model)
                            if existing_meta is not None
                            else client.start_chat(model=model)
                        )
                        try:
                            async for chunk in client.generate_content_stream(
                                prompt=prompt_text,
                                model=model,
                                thinking_level=thinking_level,
                                files=file_paths or None,
                                chat=chat,
                            ):
                                final_response = chunk
                                thought_piece = thought_acc.consume(chunk)
                                if thought_piece:
                                    yield ("thinking", thought_piece)
                                text_piece = text_acc.consume(chunk)
                                if text_piece:
                                    yield ("text", text_piece)
                            chat_meta = getattr(chat, "metadata", None) or getattr(final_response, "metadata", None)
                            if isinstance(chat_meta, (list, tuple)):
                                observed_meta = [str(x) for x in chat_meta if isinstance(x, str)]
                            break
                        except Exception as error:
                            classified = classify_exception(error)
                            if (
                                attempt == 0
                                and final_response is None
                                and classified.error is not None
                                and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED}
                                and await try_auto_refresh_auth(error)
                            ):
                                client = get_gemini_client()
                                text_acc = _FieldDeltaAccumulator("text_delta", "text")
                                thought_acc = _FieldDeltaAccumulator("thoughts_delta", "thoughts")
                                continue
                            raise

        saved_images = await _save_generated_images(final_response, client, media_dir, base_url)
        img_md = _format_images_markdown(saved_images)
        if img_md:
            yield ("text", img_md)
        full_visible = (text_acc.text + img_md).strip()
        cid = (observed_meta[0] if observed_meta and observed_meta[0].startswith("c_")
               else extract_remote_chat_id(final_response))
        if observed_meta and full_visible:
            assistant_fp = f"role=assistant|text={_sha256_text(full_visible)}"
            await store.record(
                model=model,
                thinking_level=thinking_level,
                system_hash=system_hash,
                fingerprints=[*fingerprints, assistant_fp],
                metadata=observed_meta,
            )
        yield ("done", {"chat_id": cid, "images": saved_images, "text": full_visible, "thinking": thought_acc.text})

    return sticky_hit, prev_cid, run_stream()


def create_app() -> Starlette:
    """Create the ASGI application exposing Anthropic + OpenAI endpoints over Gemini Web."""
    store = StickyChatStore()
    max_concurrency = max(1, int(os.environ.get("GEMINI_API_MAX_CONCURRENCY", "2")))
    semaphore = asyncio.Semaphore(max_concurrency)
    media_dir = _media_dir()

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({
            "status": "ok",
            "service": "gemini-web-api",
            "version": __version__,
            "sticky_sessions": store.active_count,
        })

    async def list_models(_request: Request) -> JSONResponse:
        return JSONResponse({"object": "list", "data": list(_ADVERTISED_MODELS)})

    async def quota(_request: Request) -> JSONResponse:
        res = await fetch_initialized_quota_summary(get_gemini_client, initialize_client)
        status = 200 if res.ok else 503
        return JSONResponse({"ok": res.ok, "data": res.data, "error": res.error.message if res.error else None}, status_code=status)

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
        sys_text, msgs = _prepare_conversation(body if isinstance(body, Mapping) else {})
        total = _estimate_tokens(sys_text) + sum(_estimate_tokens(m.text) for m in msgs)
        return JSONResponse({"input_tokens": max(1, total)})

    async def anthropic_messages(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse({"error": {"type": "invalid_request_error", "message": "Expected JSON object"}}, status_code=400)
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse({"error": {"type": "invalid_request_error", "message": "messages must not be empty"}}, status_code=400)
        raw_out_cfg = body.get("output_config")
        raw_think_cfg = body.get("thinking")
        out_cfg: Mapping[str, Any] = raw_out_cfg if isinstance(raw_out_cfg, Mapping) else {}
        think_cfg: Mapping[str, Any] = raw_think_cfg if isinstance(raw_think_cfg, Mapping) else {}
        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(out_cfg.get("effort") or "") or None,
            thinking_type=str(think_cfg.get("type") or "") or None,
        )
        base_url = str(request.base_url).rstrip("/")
        input_tokens = _estimate_tokens(system_text) + sum(_estimate_tokens(m.text) for m in messages)
        try:
            sticky_hit, chat_id, events = await _execute_gemini_stream(
                store=store,
                semaphore=semaphore,
                model=model,
                thinking_level=thinking_level,
                system_text=system_text,
                messages=messages,
                media_dir=media_dir,
                base_url=base_url,
            )
        except Exception as err:
            classified = classify_exception(err)
            code = 401 if classified.error and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED} else 502
            msg = classified.error.message if classified.error else str(err)
            return JSONResponse({"type": "error", "error": {"type": "api_error", "message": msg}}, status_code=code)

        headers = {"X-Gemini-Sticky-Session": "hit" if sticky_hit else "miss"}
        if chat_id:
            headers["X-Gemini-Chat-Id"] = chat_id
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"

        if body.get("stream"):
            async def sse_gen() -> AsyncIterator[bytes]:
                yield _anthropic_sse("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id, "type": "message", "role": "assistant", "model": requested_model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                    },
                })
                block_idx = 0
                thinking_open = False
                text_open = False
                text_idx = 0
                out_text = ""
                try:
                    async for kind, payload in events:
                        if kind == "thinking":
                            if not thinking_open:
                                thinking_open = True
                                yield _anthropic_sse("content_block_start", {
                                    "type": "content_block_start", "index": block_idx,
                                    "content_block": {"type": "thinking", "thinking": ""},
                                })
                            yield _anthropic_sse("content_block_delta", {
                                "type": "content_block_delta", "index": block_idx,
                                "delta": {"type": "thinking_delta", "thinking": payload},
                            })
                        elif kind == "text":
                            if thinking_open:
                                yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
                                thinking_open = False
                                block_idx += 1
                            if not text_open:
                                text_open = True
                                text_idx = block_idx
                                yield _anthropic_sse("content_block_start", {
                                    "type": "content_block_start", "index": text_idx,
                                    "content_block": {"type": "text", "text": ""},
                                })
                            out_text += str(payload)
                            yield _anthropic_sse("content_block_delta", {
                                "type": "content_block_delta", "index": text_idx,
                                "delta": {"type": "text_delta", "text": payload},
                            })
                    if thinking_open:
                        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
                        block_idx += 1
                    if not text_open and not out_text:
                        yield _anthropic_sse("content_block_start", {
                            "type": "content_block_start", "index": block_idx,
                            "content_block": {"type": "text", "text": ""},
                        })
                        text_open = True
                        text_idx = block_idx
                    if text_open:
                        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": text_idx})
                    yield _anthropic_sse("message_delta", {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": _estimate_tokens(out_text)},
                    })
                    yield _anthropic_sse("message_stop", {"type": "message_stop"})
                except Exception as err:
                    yield _anthropic_sse("error", {"type": "error", "error": {"type": "api_error", "message": str(err)}})

            return StreamingResponse(sse_gen(), media_type="text/event-stream", headers=headers)

        done_info: dict[str, Any] = {}
        thinking_buf: list[str] = []
        async for kind, payload in events:
            if kind == "thinking":
                thinking_buf.append(str(payload))
            elif kind == "done" and isinstance(payload, dict):
                done_info = payload
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        content_blocks: list[dict[str, Any]] = []
        if thinking_buf:
            content_blocks.append({"type": "thinking", "thinking": "".join(thinking_buf)})
        final_text = str(done_info.get("text") or "")
        content_blocks.append({"type": "text", "text": final_text})
        return JSONResponse({
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": requested_model,
            "content": content_blocks,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": _estimate_tokens(final_text)},
        }, headers=headers)

    async def openai_chat_completions(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse({"error": {"message": "Expected JSON object", "type": "invalid_request_error"}}, status_code=400)
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse({"error": {"message": "messages must not be empty", "type": "invalid_request_error"}}, status_code=400)
        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(body.get("reasoning_effort") or "") or None,
        )
        base_url = str(request.base_url).rstrip("/")
        try:
            sticky_hit, chat_id, events = await _execute_gemini_stream(
                store=store,
                semaphore=semaphore,
                model=model,
                thinking_level=thinking_level,
                system_text=system_text,
                messages=messages,
                media_dir=media_dir,
                base_url=base_url,
            )
        except Exception as err:
            classified = classify_exception(err)
            code = 401 if classified.error and classified.error.code in {DomainErrorCode.AUTH_EXPIRED, DomainErrorCode.AUTH_REQUIRED} else 502
            msg = classified.error.message if classified.error else str(err)
            return JSONResponse({"error": {"message": msg, "type": "api_error"}}, status_code=code)

        headers = {"X-Gemini-Sticky-Session": "hit" if sticky_hit else "miss"}
        if chat_id:
            headers["X-Gemini-Chat-Id"] = chat_id
        req_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())

        if body.get("stream"):
            async def oai_sse() -> AsyncIterator[bytes]:
                yield _openai_sse({
                    "id": req_id, "object": "chat.completion.chunk", "created": created, "model": requested_model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                })
                try:
                    async for kind, payload in events:
                        if kind == "thinking":
                            yield _openai_sse({
                                "id": req_id, "object": "chat.completion.chunk", "created": created, "model": requested_model,
                                "choices": [{"index": 0, "delta": {"reasoning_content": payload}, "finish_reason": None}],
                            })
                        elif kind == "text":
                            yield _openai_sse({
                                "id": req_id, "object": "chat.completion.chunk", "created": created, "model": requested_model,
                                "choices": [{"index": 0, "delta": {"content": payload}, "finish_reason": None}],
                            })
                    yield _openai_sse({
                        "id": req_id, "object": "chat.completion.chunk", "created": created, "model": requested_model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    })
                    yield _openai_sse("[DONE]")
                except Exception as err:
                    yield _openai_sse({"error": {"message": str(err), "type": "api_error"}})
                    yield _openai_sse("[DONE]")

            return StreamingResponse(oai_sse(), media_type="text/event-stream", headers=headers)

        done_info: dict[str, Any] = {}
        async for kind, payload in events:
            if kind == "done" and isinstance(payload, dict):
                done_info = payload
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        final_text = str(done_info.get("text") or "")
        message: dict[str, Any] = {"role": "assistant", "content": final_text}
        if done_info.get("thinking"):
            message["reasoning_content"] = done_info["thinking"]
        if done_info.get("images"):
            message["images"] = done_info["images"]
        return JSONResponse({
            "id": req_id,
            "object": "chat.completion",
            "created": created,
            "model": requested_model,
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": _estimate_tokens(final_text), "total_tokens": _estimate_tokens(final_text)},
        }, headers=headers)

    async def openai_images_generations(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, Mapping) or not str(body.get("prompt") or "").strip():
            return JSONResponse({"error": {"message": "prompt must not be empty"}}, status_code=400)
        prompt = f"Generate an image: {str(body['prompt']).strip()}"
        model, _ = _resolve_model_and_thinking(str(body.get("model") or "gemini-4-hydrogen"))
        base_url = str(request.base_url).rstrip("/")
        client = await initialize_client()
        async with semaphore:
            chat = client.start_chat(model=model)
            response = await client.generate_content(prompt=prompt, model=model, chat=chat)
        saved = await _save_generated_images(response, client, media_dir, base_url)
        cid = extract_remote_chat_id(response)
        if cid:
            await _cleanup_chat_ids([cid])
        if not saved:
            return JSONResponse({"error": {"message": getattr(response, "text", None) or "No image generated"}}, status_code=502)
        items: list[dict[str, str]] = []
        for entry in saved:
            item: dict[str, str] = {"url": entry["url"]}
            if body.get("response_format") == "b64_json":
                item["b64_json"] = base64.b64encode(Path(entry["local_path"]).read_bytes()).decode("ascii")
            items.append(item)
        return JSONResponse({"created": int(time.time()), "data": items})

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await store.close()

    return Starlette(
        routes=[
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
