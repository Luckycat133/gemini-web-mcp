"""Stateless prompt, message, tool, attachment, and SSE codecs for the HTTP API gateway."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import uuid

from .services.streams import StreamTextAccumulator

_DEFAULT_CONTEXT_FILE_BYTES = 96000
_DEFAULT_INLINE_PROMPT_MAX_BYTES = 180000
_RETRY_COMPACT_PROMPT_MAX_BYTES = 130000
_LATEST_INLINE_MAX_BYTES = 12000
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL)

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


@dataclass(frozen=True)
class _PreparedMessage:
    role: str
    fingerprint: str
    text: str
    attachments: tuple[tuple[bytes, str], ...] = ()


def _context_file_bytes() -> int:
    raw = os.environ.get("GEMINI_API_CONTEXT_FILE_BYTES", "").strip()
    if not raw:
        return _DEFAULT_CONTEXT_FILE_BYTES
    try:
        parsed = int(raw)
    except ValueError:
        return _DEFAULT_CONTEXT_FILE_BYTES
    return parsed if parsed > 0 else 0


def _extract_latest_user_text(messages: list[_PreparedMessage]) -> str:
    for item in reversed(messages):
        if item.role == "user" and item.text:
            return item.text
    return messages[-1].text if messages else ""


def _inline_prompt_max_bytes() -> int:
    raw = os.environ.get("GEMINI_API_INLINE_MAX_BYTES", "").strip()
    if not raw:
        return _DEFAULT_INLINE_PROMPT_MAX_BYTES
    try:
        parsed = int(raw)
    except ValueError:
        return _DEFAULT_INLINE_PROMPT_MAX_BYTES
    return max(16000, parsed)


def _truncate_utf8_middle(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker = "\n[... truncated to fit Gemini Web inline limit ...]\n"
    avail = max(256, max_bytes - len(marker.encode("utf-8")))
    head_bytes = avail // 2
    tail_bytes = avail - head_bytes
    head = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail = raw[-tail_bytes:].decode("utf-8", errors="ignore")
    return f"{head}{marker}{tail}"


def _fit_inline_prompt(
    effective_system: str,
    messages: list[_PreparedMessage],
    *,
    max_bytes: int,
    delta_only: bool = False,
) -> str:
    """Keep prompt inline within Google's safe byte budget (avoiding 1095 on neon/carbon)."""
    full = _serialize_delta_prompt(messages) if delta_only else _serialize_fresh_prompt(effective_system, messages)
    if len(full.encode("utf-8")) <= max_bytes:
        return full
    if delta_only:
        return _truncate_utf8_middle(full, max_bytes)

    sys_budget = max_bytes // 2
    kept_system = _truncate_utf8_middle(effective_system, sys_budget) if effective_system else ""
    base_len = len(_serialize_fresh_prompt(kept_system, []).encode("utf-8")) + 256
    remaining = max(4096, max_bytes - base_len)

    kept_reversed: list[_PreparedMessage] = []
    used = 0
    for msg in reversed(messages):
        msg_bytes = len(msg.text.encode("utf-8")) + 48
        if kept_reversed and used + msg_bytes > remaining:
            break
        if not kept_reversed and msg_bytes > remaining:
            trimmed = _truncate_utf8_middle(msg.text, max(1024, remaining - 64))
            kept_reversed.append(
                _PreparedMessage(role=msg.role, fingerprint=msg.fingerprint, text=trimmed, attachments=msg.attachments)
            )
            used += len(trimmed.encode("utf-8")) + 48
            break
        kept_reversed.append(msg)
        used += msg_bytes

    kept_messages = list(reversed(kept_reversed))
    omitted = len(messages) - len(kept_messages)
    if omitted > 0:
        notice = _PreparedMessage(
            role="user",
            fingerprint="omitted-notice",
            text=f"[... {omitted} earlier conversation turns omitted to stay within Gemini Web inline context limit ...]",
        )
        kept_messages = [notice, *kept_messages]
    fitted = _serialize_fresh_prompt(kept_system, kept_messages)
    return fitted if len(fitted.encode("utf-8")) <= max_bytes else _truncate_utf8_middle(fitted, max_bytes)


def _spill_large_prompt_to_file(
    prompt: str,
    latest_user_text: str,
) -> tuple[str, Path | None, Path | None]:
    """Move oversized inline prompts into an uploaded `message.txt` attachment."""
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


def _resolve_model_and_thinking(
    raw_model: str | None,
    *,
    effort: str | None = None,
    thinking_type: str | None = None,
    max_tokens: int | None = None,
    has_tools: bool = False,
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
    # Fast-path short utility requests (e.g., title/topic classifiers) when not
    # explicitly requesting high thinking or carrying tool definitions.
    if (
        inferred_level is None
        and not has_tools
        and isinstance(max_tokens, int)
        and 0 < max_tokens <= 128
        and raw_effort not in {"high", "max", "xhigh"}
    ):
        thinking = "low"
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


def _compact_schema(schema: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return schema
    if isinstance(schema, list):
        return [_compact_schema(item, depth + 1) for item in schema]
    if not isinstance(schema, Mapping):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in {"$schema", "additionalProperties", "examples", "default"}:
            continue
        if key == "description" and isinstance(value, str):
            trimmed = " ".join(value.strip().split())
            if depth > 0 and len(trimmed) > 120:
                trimmed = trimmed[:117].rstrip() + "..."
            out[key] = trimmed
        else:
            out[key] = _compact_schema(value, depth + 1)
    return out


def _extract_tools(body: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    raw_choice = body.get("tool_choice")
    forced_name: str | None = None
    choice_mode: str | None = None
    if isinstance(raw_choice, str):
        normalized = raw_choice.strip().lower()
        if normalized == "none":
            return [], None
        if normalized in {"any", "required"}:
            choice_mode = "any"
    elif isinstance(raw_choice, Mapping):
        ctype = str(raw_choice.get("type") or "").strip().lower()
        if ctype == "none":
            return [], None
        if ctype == "any":
            choice_mode = "any"
        elif ctype == "tool" and isinstance(raw_choice.get("name"), str):
            forced_name = raw_choice["name"].strip()
            choice_mode = f"tool:{forced_name}"
        elif ctype == "function":
            fn = raw_choice.get("function")
            if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                forced_name = fn["name"].strip()
                choice_mode = f"tool:{forced_name}"

    raw_tools = body.get("tools")
    if not isinstance(raw_tools, list):
        return [], choice_mode

    tools: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        if isinstance(item.get("function"), Mapping):
            fn = item["function"]
            name = str(fn.get("name") or "").strip()
            desc = str(fn.get("description") or "").strip()
            schema = fn.get("parameters") if isinstance(fn.get("parameters"), Mapping) else {}
        else:
            name = str(item.get("name") or "").strip()
            desc = str(item.get("description") or "").strip()
            schema = item.get("input_schema") if isinstance(item.get("input_schema"), Mapping) else {}
        if not name:
            continue
        if forced_name and name != forced_name:
            continue
        first_line = " ".join((desc.splitlines()[0] if desc else "").split())
        if len(first_line) > 220:
            first_line = first_line[:217].rstrip() + "..."
        tools.append({
            "name": name,
            "description": first_line,
            "parameters": _compact_schema(schema),
        })
    return tools, choice_mode


def _format_param_type(prop_schema: Any, depth: int = 0) -> str:
    if not isinstance(prop_schema, Mapping):
        return "any"
    enum_vals = prop_schema.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return "|".join(json.dumps(v, ensure_ascii=False) for v in enum_vals[:6])
    for union_key in ("anyOf", "oneOf"):
        variants = prop_schema.get(union_key)
        if isinstance(variants, list) and variants and depth < 2:
            rendered = [_format_param_type(v, depth + 1) for v in variants[:4]]
            return "|".join(dict.fromkeys(rendered))
    ptype = prop_schema.get("type")
    if isinstance(ptype, list):
        return "|".join(str(t) for t in ptype)
    if ptype == "array":
        item_t = _format_param_type(prop_schema.get("items"), depth + 1) if depth < 2 else "any"
        return f"{item_t}[]"
    if ptype == "object" and isinstance(prop_schema.get("properties"), Mapping) and depth < 1:
        props = prop_schema["properties"]
        req = set(prop_schema.get("required") or []) if isinstance(prop_schema.get("required"), list) else set()
        fields = [
            f"{k}{'' if k in req else '?'}: {_format_param_type(v, depth + 1)}"
            for k, v in list(props.items())[:6]
        ]
        if len(props) > 6:
            fields.append("...")
        return "{" + ", ".join(fields) + "}"
    return str(ptype) if ptype else "any"


def _format_tool_signature(tool: Mapping[str, Any]) -> str:
    name = str(tool["name"])
    raw_params = tool.get("parameters")
    params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
    raw_props = params.get("properties")
    props: Mapping[str, Any] = raw_props if isinstance(raw_props, Mapping) else {}
    raw_req = params.get("required")
    req = set(raw_req) if isinstance(raw_req, list) else set()
    sig_parts = [
        f"{pname}{'' if pname in req else '?'}: {_format_param_type(pschema)}"
        for pname, pschema in props.items()
    ]
    raw_desc = str(tool.get("description") or "").strip()
    desc = raw_desc[:157].rstrip() + "..." if len(raw_desc) > 160 else raw_desc
    sig = f"{name}({', '.join(sig_parts)})"
    return f"* {sig} — {desc}" if desc else f"* {sig}"


def _format_tools_instructions(tools: list[dict[str, Any]], tool_choice: str | None) -> str:
    if not tools:
        return ""
    lines = [
        "[Local Client Tools Bridge]",
        "You have access to the following local client tools executed by the caller environment.",
        "When you need local file, shell, search, or client actions, DO NOT claim tools are unavailable—emit one or more XML tool call blocks (raw XML, never inside markdown code fences):",
        "<tool_call>",
        '{"name": "<tool_name>", "arguments": { ... }}',
        "</tool_call>",
        "Rules:",
        "- Stop immediately after emitting <tool_call> block(s) and wait for [tool_result:...] messages in the next turn.",
        "- Never fabricate or guess tool outputs.",
        "- You may emit multiple <tool_call> blocks in one response for parallel execution.",
    ]
    if tool_choice == "any":
        lines.append("- Requirement: You MUST call at least one tool from the list below in this turn.")
    elif tool_choice and tool_choice.startswith("tool:"):
        target = tool_choice.split(":", 1)[1]
        lines.append(f"- Requirement: You MUST call the tool `{target}` in this turn.")
    lines.append("Available tools:")
    for tool in tools:
        lines.append(_format_tool_signature(tool))
    return "\n".join(lines)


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


def _format_tool_use_snippet(name: str, args_value: Any) -> str:
    if isinstance(args_value, str):
        try:
            parsed = json.loads(args_value)
            inp = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
        except Exception:
            inp = args_value.strip() or "{}"
    elif isinstance(args_value, Mapping):
        inp = json.dumps(dict(args_value), ensure_ascii=False, sort_keys=True)
    else:
        inp = json.dumps({}, ensure_ascii=False, sort_keys=True)
    return f"[tool_use:{name}] {inp}"


def _extract_nested_attachments(
    content: Any,
    attachments: list[tuple[bytes, str]],
    fp_parts: list[str],
) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return str(content).strip() if content is not None else ""
    texts: list[str] = []
    for item in content:
        if isinstance(item, str) and item.strip():
            texts.append(item.strip())
        elif isinstance(item, Mapping):
            itype = str(item.get("type") or "")
            if itype in {"text", "input_text"}:
                txt = str(item.get("text") or "").strip()
                if txt:
                    texts.append(txt)
            elif itype in {"image", "document"}:
                src = item.get("source")
                if isinstance(src, Mapping) and src.get("type") == "base64":
                    decoded = _decode_base64_attachment(str(src.get("media_type") or ""), str(src.get("data") or ""))
                    if decoded is not None:
                        attachments.append(decoded)
                        fp_parts.append(f"blob={hashlib.sha256(decoded[0]).hexdigest()[:16]}")
            elif itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, Mapping) else img_obj
                if isinstance(url, str):
                    match = _DATA_URI_RE.match(url.strip())
                    if match:
                        decoded = _decode_base64_attachment(match.group(1), match.group(2))
                        if decoded is not None:
                            attachments.append(decoded)
                            fp_parts.append(f"blob={hashlib.sha256(decoded[0]).hexdigest()[:16]}")
                    else:
                        texts.append(url)
    return "\n".join(texts).strip()


def _parse_message(raw_msg: Mapping[str, Any]) -> _PreparedMessage:
    role = str(raw_msg.get("role") or "user").strip().lower()
    content = raw_msg.get("content")
    text_parts: list[str] = []
    attachments: list[tuple[bytes, str]] = []

    if role == "tool":
        tool_call_id = str(raw_msg.get("tool_call_id") or "").strip()
        fp_parts = ["role=user"]
        inner = _extract_nested_attachments(content, attachments, fp_parts)
        if not inner and attachments:
            inner = "(See attached file(s))"
        snippet = f"[tool_result:{tool_call_id}] {inner}".strip()
        text_parts.append(snippet)
        fp_parts.append(f"tr={_sha256_text(snippet)}")
        return _PreparedMessage(
            role="user",
            fingerprint="|".join(fp_parts),
            text=snippet,
            attachments=tuple(attachments),
        )

    fp_parts = [f"role={role}"]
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
                name = str(block.get("name") or "tool")
                snippet = _format_tool_use_snippet(name, block.get("input", {}))
                text_parts.append(snippet)
                fp_parts.append(f"tu={_sha256_text(snippet)}")
            elif btype == "tool_result":
                inner = _extract_nested_attachments(block.get("content"), attachments, fp_parts)
                if not inner and attachments:
                    inner = "(See attached file(s))"
                snippet = f"[tool_result:{block.get('tool_use_id', '')}] {inner}".strip()
                text_parts.append(snippet)
                fp_parts.append(f"tr={_sha256_text(snippet)}")

    raw_tool_calls = raw_msg.get("tool_calls")
    if role == "assistant" and isinstance(raw_tool_calls, list):
        for tc in raw_tool_calls:
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function")
            if not isinstance(fn, Mapping):
                continue
            name = str(fn.get("name") or "tool")
            snippet = _format_tool_use_snippet(name, fn.get("arguments", "{}"))
            text_parts.append(snippet)
            fp_parts.append(f"tu={_sha256_text(snippet)}")

    combined = "\n".join(text_parts).strip()
    return _PreparedMessage(
        role=role,
        fingerprint="|".join(fp_parts),
        text=combined,
        attachments=tuple(attachments),
    )


def _role_label(role: str) -> str:
    return {"user": "User", "assistant": "Assistant", "system": "System"}.get(role, "User")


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
            # Only leading system messages belong in the invariant system prompt;
            # mid-conversation synthetic system reminders stay in turn order so
            # sticky prefix hashes still match previous turns.
            if item.role == "system" and not prepared:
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
            sections.append(f"[{_role_label(item.role)}]\n{item.text or '(attachment)'}")
    return "\n\n".join(sections).strip()


def _serialize_delta_prompt(messages: list[_PreparedMessage]) -> str:
    if len(messages) == 1:
        return messages[0].text or "(See attached file(s))"
    return "\n\n".join(
        f"[{_role_label(item.role)}]\n{item.text or '(attachment)'}"
        for item in messages
    ).strip()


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

        lower_buf = self._buf.lower()
        search_from = open_end
        first_close_idx = -1
        while True:
            close_idx = lower_buf.find("</tool_call>", search_from)
            if close_idx < 0:
                if final:
                    if first_close_idx >= 0:
                        end_idx = first_close_idx + len("</tool_call>")
                        return end_idx, [("text", self._buf[:end_idx])]
                    raw = self._buf
                    return len(raw), [("text", raw)]
                return None, []
            if first_close_idx < 0:
                first_close_idx = close_idx
            end_idx = close_idx + len("</tool_call>")
            parsed = self._parse_tool_call_json(self._buf[open_end:close_idx])
            if parsed is not None:
                return self._skip_surrounding_blank_lines(end_idx), [("tool_use", parsed)]
            search_from = end_idx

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
        stripped = raw.strip()
        candidates = [raw]
        if stripped.startswith("{"):
            if stripped != raw:
                candidates.append(stripped)
            candidates.append(stripped + "}")
            candidates.append(stripped + "}}")
        for text in candidates:
            for strict in (True, False):
                try:
                    loaded = json.loads(text, strict=strict)
                except Exception:
                    continue
                if isinstance(loaded, dict):
                    return loaded
        return None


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
