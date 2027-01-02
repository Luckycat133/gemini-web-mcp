"""Literal local-prompt presentation and exact, content-free list identities."""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from typing import Any

from .mcp_sdk import TextContent

# A valid prompt may itself contain Markdown. Only display labels are escaped;
# the requested prompt body is always returned exactly, without truncation.
_LABEL_SPECIAL = re.compile('[\\\\`*\\[\\]#<>&\\x00-\\x1f\\x7f-\\x9f\\u061c\\u200b-\\u200f\\u2028-\\u202e\\u2060-\\u206f\\ufeff]')
_MAX_FENCE_LENGTH = 64


def prompt_label(value: str) -> str:
    def char_text(match: re.Match[str]) -> str:
        char = match.group()
        if char == "\n":
            return r"\n"
        if char == "\r":
            return r"\r"
        if char == "\t":
            return r"\t"
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}:
            return f"\\u{ord(char):04x}" if ord(char) <= 0xffff else f"\\U{ord(char):08x}"
        if char in "<>&":
            return html.escape(char, quote=False)
        return chr(92) + char
    return _LABEL_SPECIAL.sub(char_text, value)

def prompt_summary(record: dict[str, Any]) -> dict[str, Any]:
    """List metadata identifies entries without copying their private prompt bodies."""
    return {key: record[key] for key in ("id", "name", "category", "created_at", "updated_at") if key in record}


def prompt_text(text: str, **metadata: Any) -> TextContent:
    return TextContent(type="text", text=text, _meta={"prompt_catalog": metadata})


def _detail_metadata(record: dict[str, Any], delivery: str) -> dict[str, Any]:
    body = record["content"].encode("utf-8")
    return {
        "ok": True, "action": "get", "prompt_id": record["id"], "name": record["name"],
        **{key: record[key] for key in ("category", "description", "created_at", "updated_at") if key in record},
        "content_size_bytes": len(body), "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_delivery": delivery,
    }


def _fence(body: str) -> str | None:
    # Preserve the ordinary historical backtick fence, but use a short tilde
    # fence if a long run of backticks would inflate the output.
    for character in ("`", "~"):
        longest = max((match.end() - match.start() for match in re.finditer(re.escape(character) + "+", body)),
                      default=0)
        length = max(3, longest + 1)
        if length <= _MAX_FENCE_LENGTH:
            return character * length
    return None


def primary_prompt_detail(record: dict[str, Any]) -> list[TextContent]:
    body = record["content"]
    header = (
        f"## {prompt_label(record['name'])}\n"
        f"**ID**: {prompt_label(record['id'])}\n"
        f"**分类**: {prompt_label(record.get('category') or '未分类')}\n"
        f"**创建时间**: {prompt_label(record.get('created_at') or '未知')}\n"
        f"**更新时间**: {prompt_label(record.get('updated_at') or '未知')}\n\n"
        f"### 描述\n{prompt_label(record.get('description', '无描述'))}\n\n"
        "### 提示词内容"
    )
    fence = _fence(body)
    if fence is None:
        # Do not allocate two arbitrary-length fence runs or truncate the
        # prompt. The second text block is the exact original text.
        return [prompt_text(header + "\n（下一条文本为原文）", **_detail_metadata(record, "separate_text")),
                TextContent(type="text", text=body)]
    return [prompt_text(f"{header}\n{fence}\n{body}\n{fence}\n", **_detail_metadata(record, "text"))]


def compact_prompt_detail(record: dict[str, Any]) -> list[TextContent]:
    return [prompt_text(f"{prompt_label(record['name'])}\n---\n{record['content']}",
                        **_detail_metadata(record, "text"))]
