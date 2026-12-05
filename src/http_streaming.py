"""SSE streaming, tag filtering, and keepalive pump for the Gemini Web HTTP API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import json
from typing import Any, TypeVar
import uuid

from .http_codecs import _estimate_tokens

_SSE_KEEPALIVE_INTERVAL_SECONDS = 20.0
_T = TypeVar("_T")


class _StreamTagFilter:
    """Incrementally strip <FollowUp .../> UI tags and parse <tool_call>...</tool_call> blocks."""

    def __init__(self, allowed_tools: set[str]) -> None:
        self._allowed_tools = allowed_tools
        self._buf = ""
        self._pending_ws = ""
        self._last_was_stripped_tag = False

    def feed(self, chunk: str) -> list[tuple[str, Any]]:
        if not chunk:
            return []
        self._buf += chunk
        return self._drain(final=False)

    def finalize(self) -> list[tuple[str, Any]]:
        events = self._drain(final=True)
        if self._buf:
            self._emit_text_events(self._buf, events)
            self._buf = ""
        if self._pending_ws and not self._last_was_stripped_tag:
            events.append(("text", self._pending_ws))
        self._pending_ws = ""
        return events

    def _emit_text_events(self, text: str, out: list[tuple[str, Any]]) -> None:
        if not text:
            return
        if not text.strip("\r\n"):
            self._pending_ws += text
            return
        combined = f"{self._pending_ws}{text}"
        stripped = combined.rstrip("\r\n")
        trailing = combined[len(stripped) :]
        if stripped:
            out.append(("text", stripped))
            self._last_was_stripped_tag = False
        self._pending_ws = trailing

    def _drain(self, *, final: bool) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        while self._buf:
            lt = self._buf.find("<")
            if lt < 0:
                self._emit_text_events(self._buf, out)
                self._buf = ""
                break
            if lt > 0:
                self._emit_text_events(self._buf[:lt], out)
                self._buf = self._buf[lt:]

            lower = self._buf.lower()
            if lower.startswith("<followup"):
                consumed = self._consume_followup(final=final)
                if consumed is None:
                    break
                self._pending_ws = ""
                self._last_was_stripped_tag = True
                self._buf = self._buf[consumed:]
                continue

            if self._allowed_tools and lower.startswith("<tool_call"):
                consumed, parsed_events = self._consume_tool_call(final=final)
                if consumed is None:
                    break
                if parsed_events and all(k == "tool_use" for k, _ in parsed_events):
                    self._pending_ws = ""
                    self._last_was_stripped_tag = True
                    out.extend(parsed_events)
                else:
                    for ev_kind, ev_payload in parsed_events:
                        if ev_kind == "text":
                            self._emit_text_events(str(ev_payload), out)
                        else:
                            out.append((ev_kind, ev_payload))
                self._buf = self._buf[consumed:]
                continue

            if not final and self._is_possible_tag_prefix(lower):
                break

            self._emit_text_events(self._buf[0], out)
            self._buf = self._buf[1:]
        return out

    def _is_possible_tag_prefix(self, lower: str) -> bool:
        prefixes = ["<followup", "<tool_call"] if self._allowed_tools else ["<followup"]
        return any(target.startswith(lower) for target in prefixes)

    def _consume_followup(self, *, final: bool) -> int | None:
        after_name = self._buf[9:10]
        if not after_name:
            return 0 if final else None
        if not (after_name.isspace() or after_name in {"/", ">"}):
            return None if not final else 0

        open_end, self_closing = self._find_open_tag_end(self._buf)
        if open_end is None:
            return len(self._buf) if final else None
        if self_closing:
            return self._skip_surrounding_blank_lines(open_end)

        close_idx = self._buf.lower().find("</followup>", open_end)
        if close_idx < 0:
            return len(self._buf) if final else None
        return self._skip_surrounding_blank_lines(close_idx + len("</followup>"))

    def _consume_tool_call(self, *, final: bool) -> tuple[int | None, list[tuple[str, Any]]]:
        after_name = self._buf[10:11]
        if not after_name:
            return (0, []) if final else (None, [])
        if not (after_name.isspace() or after_name == ">"):
            return (0, [("text", "<tool_call")]) if final else (0, [("text", "<")])

        open_end, _ = self._find_open_tag_end(self._buf)
        if open_end is None:
            if final:
                raw = self._buf
                return len(raw), [("text", raw)]
            return None, []

        close_idx = self._buf.lower().find("</tool_call>", open_end)
        if close_idx < 0:
            if final:
                raw = self._buf
                return len(raw), [("text", raw)]
            return None, []

        end_idx = close_idx + len("</tool_call>")
        inner = self._buf[open_end:close_idx]
        parsed = self._parse_tool_call_json(inner)
        if parsed is not None:
            return self._skip_surrounding_blank_lines(end_idx), [("tool_use", parsed)]
        return end_idx, [("text", self._buf[:end_idx])]

    def _skip_surrounding_blank_lines(self, pos: int) -> int:
        while pos < len(self._buf) and self._buf[pos] in {"\r", "\n"}:
            pos += 1
        return pos

    @staticmethod
    def _find_open_tag_end(text: str) -> tuple[int | None, bool]:
        in_quote: str | None = None
        escaped = False
        for i in range(1, len(text)):
            ch = text[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quote is not None:
                escaped = True
                continue
            if ch in {'"', "'"}:
                if in_quote is None:
                    in_quote = ch
                elif in_quote == ch:
                    in_quote = None
                continue
            if ch == ">" and in_quote is None:
                self_closing = i > 0 and text[i - 1] == "/"
                return i + 1, self_closing
        return None, False

    def _parse_tool_call_json(self, inner: str) -> dict[str, Any] | None:
        candidate = inner.strip()
        payload = self._try_load_json_dict(candidate)
        if payload is None:
            first_brace = candidate.find("{")
            last_brace = candidate.rfind("}")
            if first_brace >= 0 and last_brace > first_brace:
                payload = self._try_load_json_dict(candidate[first_brace : last_brace + 1])
        if payload is None:
            return None
        name = str(payload.get("name") or "").strip()
        if name not in self._allowed_tools:
            return None
        raw_args = payload.get("arguments")
        if raw_args is None:
            raw_args = payload.get("input")
        if raw_args is None:
            raw_args = payload.get("parameters")
        if isinstance(raw_args, str):
            raw_args = self._try_load_json_dict(raw_args)
        elif raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            return None
        return {
            "id": f"toolu_{uuid.uuid4().hex[:24]}",
            "name": name,
            "input": raw_args,
        }

    @staticmethod
    def _try_load_json_dict(raw: str) -> dict[str, Any] | None:
        try:
            loaded = json.loads(raw)
        except Exception:
            return None
        return loaded if isinstance(loaded, dict) else None


def _anthropic_sse(event_name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _openai_sse(payload: dict[str, Any] | str) -> bytes:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"data: {body}\n\n".encode("utf-8")


@asynccontextmanager
async def _maybe_aclosing(events: AsyncIterator[_T]) -> AsyncIterator[AsyncIterator[_T]]:
    """Deterministically close async generators on early consumer disconnect or cancellation."""
    try:
        yield events
    finally:
        aclose = getattr(events, "aclose", None)
        if callable(aclose):
            await aclose()


async def _iter_with_keepalive(
    events: AsyncIterator[tuple[str, Any]],
    *,
    interval: float = _SSE_KEEPALIVE_INTERVAL_SECONDS,
) -> AsyncIterator[tuple[str, Any]]:
    """Pump upstream async events via a queue while ensuring instant slot/lock release on disconnect."""
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def _producer() -> None:
        try:
            async with _maybe_aclosing(events) as stream:
                async for item in stream:
                    await queue.put(("event", item))
            await queue.put(("eof", None))
        except asyncio.CancelledError:
            raise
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
        aclose = getattr(events, "aclose", None)
        if callable(aclose):
            with suppress(asyncio.CancelledError, Exception):
                await aclose()


async def collect_stream_events(
    events: AsyncIterator[tuple[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Drain normalized stream events into ``(thinking_text, done_payload)``."""
    done_info: dict[str, Any] = {}
    thinking_buf: list[str] = []
    async with _maybe_aclosing(events) as stream:
        async for kind, payload in stream:
            if kind == "thinking":
                thinking_buf.append(str(payload))
            elif kind == "done" and isinstance(payload, dict):
                done_info = payload
    return "".join(thinking_buf), done_info


async def stream_anthropic_sse(
    events: AsyncIterator[tuple[str, Any]],
    *,
    msg_id: str,
    requested_model: str,
    input_tokens: int,
) -> AsyncIterator[bytes]:
    """Render normalized stream events as Anthropic Messages SSE bytes."""
    async with _maybe_aclosing(events):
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
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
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
            async with _maybe_aclosing(_iter_with_keepalive(events)) as keepalive_stream:
                async for kind, payload in keepalive_stream:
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
        except asyncio.CancelledError:
            raise
        except Exception as err:
            yield _anthropic_sse("error", {"type": "error", "error": {"type": "api_error", "message": str(err)}})


async def stream_openai_sse(
    events: AsyncIterator[tuple[str, Any]],
    *,
    req_id: str,
    created: int,
    requested_model: str,
    prompt_tokens: int,
    include_usage: bool,
) -> AsyncIterator[bytes]:
    """Render normalized stream events as OpenAI Chat Completions SSE bytes."""
    async with _maybe_aclosing(events):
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
            async with _maybe_aclosing(_iter_with_keepalive(events)) as keepalive_stream:
                async for kind, payload in keepalive_stream:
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
                    },
                })
            yield _openai_sse("[DONE]")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            yield _openai_sse({"error": {"message": str(err), "type": "api_error"}})
            yield _openai_sse("[DONE]")
