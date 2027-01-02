"""Literal human-facing history projections from the already verified result."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .literal_text import literal_observed_label


_PLAIN_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")


def _label(value: object, *, fallback: str = "", limit: int = 512, kind: str = "title") -> str:
    # Ordinary opaque identifiers and registered source/field tokens remain
    # exactly copyable. Escape punctuation only where it could format a row.
    if (kind in {"identity", "source", "field", "reason", "error", "role"}
            and isinstance(value, str) and len(value) <= limit and _PLAIN_TOKEN.fullmatch(value)):
        return value
    return literal_observed_label(
        value if isinstance(value, str) else None, limit=limit, shortened=f" … [{kind} shortened]",
    ) or fallback


def _title(item: dict[str, Any], *, fallback: str = "Untitled") -> str:
    return _label(item.get("title"), fallback=fallback)


def _identity(value: object) -> str:
    return _label(value, limit=256, kind="identity")


def _metadata_conflicts(item: dict[str, Any]) -> str:
    return ", ".join(_label(field, limit=128, kind="field") for field in item.get("metadata_conflicts", ()))


def _catalog_notes(payload: dict[str, Any], *, compact: bool) -> list[str]:
    diagnostic = payload.get("diagnostic") or {}
    notes: list[str] = []
    if payload.get("total_count_is_exact") is not True:
        notes.append("Coverage: current fetched catalog only; remote completeness is unverified." if compact else
                     "范围：当前已取目录，未验证远端完整性。")
    if diagnostic.get("remote_more_unreachable"):
        notes.append("Current fetched prefix cannot advance this offset." if compact else
                     "当前已取目录无法推进此 offset；不能认定远端没有更多结果。")
    return notes


def render_history_list(payload: dict[str, Any], *, compact: bool = False) -> str:
    page = payload["items"]
    count, offset, total = payload["count"], payload["offset"], payload["total_count"]
    if not page:
        if total:
            text = (f"No chats on this catalog page: offset={offset}, fetched count={total}." if compact else
                    f"当前页暂无对话：offset={offset}；已取目录 {total} 条。")
        elif compact:
            text = "No chats in current catalog"
        else:
            text = "暂无历史对话。" if payload.get("total_count_is_exact") is True else "当前已取历史中暂无对话。"
        notes = _catalog_notes(payload, compact=compact) if total or (payload.get("diagnostic") or {}).get("remote_more_unreachable") else []
        return "\n".join([text, *notes])
    if compact:
        lines = []
    else:
        lines = ["## 📜 历史对话",
                 f"共 {total} 条" + ("（仅已取范围）" if payload.get("total_count_is_exact") is not True else "")
                 + f"；当前 {offset}..{offset + count - 1}"]
    for index, item in enumerate(page, offset + 1):
        title, identity = _title(item), _identity(item["id"])
        if compact:
            lines.append(f"{index}. {title} ({identity})")
        else:
            pin = " 📌" if item.get("is_pinned") else ""
            time_text = f" · {_label(item['time'])}" if item.get("time") else ""
            lines.append(f"{index}. {title}{pin} (ID: {identity}){time_text}")
        if conflicts := _metadata_conflicts(item):
            lines.append(f"   {'Metadata conflicts' if compact else '元数据冲突'}: {conflicts}")
    if payload["has_more"]:
        lines.append(f"next_offset={payload['next_offset']}" if compact else f"\n下一页: offset={payload['next_offset']}")
    lines.extend(_catalog_notes(payload, compact=compact))
    return "\n".join(lines)


def _turn_search_notes(payload: dict[str, Any], *, compact: bool) -> list[str]:
    diagnostic = payload.get("diagnostic") or {}
    coverage = diagnostic.get("turn_scan") or {}
    notes = []
    if coverage.get("unverified_count"):
        notes.append("Some chat reads were unverified; search is incomplete." if compact else "部分聊天正文未验证，搜索结果不完整。")
    if coverage.get("truncated_turn_count"):
        notes.append("Some turn text was truncated; search covered only returned prefixes." if compact else
                     "部分正文已截断，仅搜索已取得的前缀。")
    if coverage.get("turn_limits_reached_count"):
        notes.append("Turn limit reached; further turns were not established." if compact else
                     "已达到 turn 上限，未验证更早或更多正文。")
    if diagnostic.get("snippet_projection_unverified_count"):
        notes.append("Some match snippets were unverified." if compact else "部分匹配片段未验证。")
    return notes


def _snippet_preview(snippet: dict[str, Any], *, compact: bool) -> str:
    text = snippet.get("text", "")
    if not isinstance(text, str):
        return ""
    marker = "\n...[truncated]"
    truncated = snippet.get("text_truncated") is True and text.endswith(marker)
    prefix = text[:-len(marker)] if truncated else text
    width = 240 if compact else 4000
    start = 0
    span = snippet.get("match_span")
    if (len(prefix) > width and isinstance(span, (tuple, list)) and len(span) == 2
            and all(type(value) is int for value in span) and 0 <= span[0] < span[1] <= len(prefix)):
        match_width = span[1] - span[0]
        start = min(max(0, span[0] - max(0, width - match_width) // 2), len(prefix) - width)
    stop = min(len(prefix), start + width)
    window = prefix[start:stop].replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    preview = _label(window, limit=width, kind="snippet")
    if start:
        preview = "… " + preview
    if stop < len(prefix):
        preview += " …"
    if truncated:
        preview += " [source text truncated]"
    return preview


def render_history_search(payload: dict[str, Any], *, compact: bool = False) -> str:
    matches = payload["matches"]
    if compact:
        lines = [] if matches else ["No matches on the current catalog page."]
    else:
        lines = ["## Gemini 历史搜索", f"Query: {_label(payload['query'], kind='query')}",
                 f"Scanned: {payload['scanned_count']}/{payload['total_count']} · Matches: {payload['match_count']}"]
        if not matches:
            lines.append("未在当前已验证范围找到匹配项（当前目录页）。")
    for index, item in enumerate(matches, 1):
        title, identity = _title(item), _identity(item["id"])
        fields = ", ".join(_label(field, limit=128, kind="field") for field in item["matched_fields"])
        time_text = f" · {_label(item['time'])}" if item.get("time") else ""
        lines.append(f"{title} ({identity})" if compact else f"{index}. {title} (ID: {identity}) · fields={fields}{time_text}")
        if conflicts := _metadata_conflicts(item):
            lines.append(f"   {'Metadata conflicts' if compact else '元数据冲突'}: {conflicts}")
        snippets = item.get("snippets", [])
        for snippet in snippets[:3] if compact else snippets:
            if snippet.get("error"):
                lines.append(("  read error: " if compact else "   - read error: ")
                             + _label(snippet["error"], limit=128, kind="error"))
            else:
                role = _label(snippet.get("role"), fallback="unknown", limit=256, kind="role")
                idx = snippet.get("turn_index")
                lines.append(("  " if compact else "   - ") + f"turn {idx} {role}: {_snippet_preview(snippet, compact=compact)}")
    if payload["has_more"]:
        lines.append(f"next_offset={payload['next_offset']}" if compact else f"\n下一页: offset={payload['next_offset']}")
    lines.extend(_catalog_notes(payload, compact=compact))
    lines.extend(_turn_search_notes(payload, compact=compact))
    if not payload.get("scan_turns") and not compact:
        lines.append("\n说明: 当前只搜索标题/ID；如需正文匹配，传入 scan_turns=true。")
    return "\n".join(lines)


_STRUCTURAL_LINE = re.compile(r"(?m)^[ \t]*(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|<[/!A-Za-z]|Chat ID:|Turns:|Coverage:)")
_STRUCTURAL_INLINE = re.compile(r"<!--|</?(?:pre|code|script|style|textarea)(?:[\s>]|$)", re.I)


def _visible_turn(text: str, *, compact: bool) -> tuple[str, bool]:
    # Text content remains exactly the observed value in structured data.
    # Only nonprinting formatting controls are escaped in the human view.
    out: list[str] = []
    for character in text:
        if character in "\n\t":
            out.append(character)
        elif unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            out.append(f"\\u{ord(character):04x}" if ord(character) <= 0xffff else f"\\U{ord(character):08x}")
        else:
            out.append(character)
    visible = "".join(out)
    if not ((compact and "\n" in visible) or _STRUCTURAL_LINE.search(visible) or _STRUCTURAL_INLINE.search(visible)):
        return visible, False
    for character in ("`", "~"):
        longest = max((len(match.group()) for match in re.finditer(re.escape(character) + "+", visible)), default=0)
        length = max(3, longest + 1)
        if length <= 64:
            fence = character * length
            return f"{fence}\n{visible}\n{fence}", True
    # A pathological body cannot force unbounded wrapper delimiters. Indent
    # this literal display only; typed JSON still carries the exact turn.
    return "\n".join("    " + line for line in visible.split("\n")), True


def _read_notes(payload: dict[str, Any], *, compact: bool) -> list[str]:
    evidence = payload.get("turn_read") or {}
    notes = []
    if evidence.get("truncated_turn_count"):
        notes.append("Returned turn text was truncated." if compact else "返回的正文存在截断。")
    if evidence.get("turn_limits_reached_count"):
        notes.append("Turn limit reached; further turns were not established." if compact else "已达到 turn 上限，未验证更多正文。")
    return notes


def _render_turns(payload: dict[str, Any], *, compact: bool) -> list[str]:
    lines: list[str] = []
    for index, turn in enumerate(payload["turns"], 1):
        role = _label(turn.get("role"), fallback="unknown", limit=256, kind="role")
        body, framed = _visible_turn(turn["text"], compact=compact)
        if compact:
            lines.append((f"{role}:\n\n{body}" if body.startswith("    ") else f"{role}:\n{body}")
                         if framed else f"{role}: {body}")
        else:
            lines.extend(["", f"### {index}. {role}", body])
    return lines


def render_history_not_observed(payload: dict[str, Any], *, compact: bool = False) -> str:
    identity = _identity(payload["chat_id"])
    return f"Chat not observed: {identity}" if compact else f"未找到聊天: {identity}（未验证远端不存在）"


def render_history_read(payload: dict[str, Any], *, compact: bool = False) -> str:
    if compact:
        parts = [*_read_notes(payload, compact=True), *_render_turns(payload, compact=True)]
        return "\n\n".join(parts) if parts else "No turns"
    lines = [f"## 💬 聊天记录: {_identity(payload['chat_id'])}", f"返回 {payload['count']} 条 turn",
             *_read_notes(payload, compact=False), *_render_turns(payload, compact=False)]
    return "\n".join(lines)


def format_chat_export_markdown(payload: dict[str, Any]) -> str:
    metadata_raw = payload.get("metadata")
    metadata = metadata_raw if isinstance(metadata_raw, dict) else {}
    title = _label(metadata.get("title"), fallback=_identity(payload["chat_id"]))
    lines = [f"## Gemini Chat Export: {title}", f"Chat ID: {_identity(payload['chat_id'])}", f"Turns: {payload['count']}"]
    if metadata.get("time"):
        lines.append(f"Time: {_label(metadata['time'])}")
    if metadata.get("metadata_warning"):
        lines.append("Metadata unverified; the returned turn content is retained.")
    elif metadata and (metadata.get("title_observed") is False or not metadata.get("title")):
        lines.append("Metadata title not observed in the current catalog.")
    if conflicts := _metadata_conflicts(metadata):
        lines.append(f"Metadata conflicts: {conflicts}")
    lines.extend(_read_notes(payload, compact=True))
    lines.extend(_render_turns(payload, compact=False))
    return "\n".join(lines)


def format_scan_history_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    lines = ["## Gemini 历史对话深度扫描",
             ("合并唯一标识" if payload.get("goal_reference_count") else "合并唯一对话") + f": {payload['total_count']}"
             + ("（已取范围）" if not payload.get("total_count_is_exact") else "")
             + f"；当前 offset={payload['offset']} count={payload['count']}", "", "### 来源计数"]
    for name, count in payload["source_counts"].items():
        lines.append(f"- {_label(name, kind='source')}: {count}")
    if payload.get("goal_reference_count"):
        lines.append(f"仅 Remy 引用: {payload['goal_reference_count']} 条，未独立验证对话存在。")
    if payload["coverage_warnings"]:
        lines.extend(["", "### 覆盖警告"])
        for warning in payload["coverage_warnings"]:
            lines.append(f"- {_label(warning['source'], kind='source')}: {_label(warning['stopped_reason'], kind='reason')}")
    lines.extend(["", "### 当前页"])
    for index, item in enumerate(page, payload["offset"] + 1):
        pin = " 📌" if item.get("is_pinned") else ""
        time_text = f" · {_label(item['time'])}" if item.get("time") else ""
        sources = ", ".join(_label(source, kind="source") for source in item.get("sources", []))
        reference = " [仅引用: goal reference]" if item.get("metadata_kind") == "goal_reference" else ""
        lines.append(f"{index}. {_title(item, fallback='(untitled)')}{pin} (ID: {_identity(item.get('id', ''))}){time_text}{reference}")
        if sources:
            lines.append(f"   sources: {sources}")
        if item.get("project_id"):
            lines.append(f"   project_id: {_identity(item['project_id'])}")
        if conflicts := _metadata_conflicts(item):
            lines.append(f"   元数据冲突: {conflicts}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)
