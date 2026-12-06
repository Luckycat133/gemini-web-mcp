"""Research report derivative action registration and artifact renderers."""

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from ..adapters.mcp_sdk import MCPServer, TextContent

from ..adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from ..client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
)
from ..constants import resolve_model_name
from ..domain import (
    ArtifactKind,
    ArtifactResultData,
    ArtifactState,
    CleanupObservation,
    CleanupState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
    new_operation_id,
)
from ..infrastructure.response_fields import has_ready_research_report
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.account_identity import operation_account_matches
from ..services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    artifact_save_failure_result,
)
from ..services.model_policy import model_policy_scope
from ..services.research import (
    RESEARCH_DEFERRED_CLEANUP_SECONDS,
    ResearchRequest,
    format_research_query as _format_research_query,
    has_native_research_api as _has_native_research_api,
    _failure_from_exception as _research_failure_from_exception,
    operation_state_from_upstream as _operation_state_from_upstream,
    research_domain_result as _research_domain_result,
    research_operation_data as _research_operation_data,
    make_research_cleanup_checkpoints,
    research_chat_id as _research_chat_id,
    research_timed_out_result as _research_timed_out_result,
    research_start_outcome_unknown as _research_start_outcome_unknown,
    research_unknown_result as _research_unknown_result,
    resolve_deep_research_transport_model as _resolve_deep_research_transport_model,
    run_deep_research_start_phase as _run_deep_research_start_phase,
)
from ..services.research_reports import resolve_research_report
from .annotations import MUTATES_LOCAL, MUTATES_REMOTE, READS_PRIVATE_REMOTE

logger = logging.getLogger(__name__)

_CITATION_MARKER_RE = re.compile(r"\[cite:[^\]]+\]")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s+", flags=re.MULTILINE)
_WHITESPACE_RE = re.compile(r"\s+")
_MD_SECTION_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
_MD_TITLE_HEADING_RE = re.compile(r"^#\s+(.+)$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")




RESEARCH_REPORT_ACTIONS: list[dict[str, str]] = [
    {
        "type": "webpage",
        "label": "网页",
        "description": "Create a local HTML webpage from the ready research report.",
    },
    {
        "type": "infographic",
        "label": "信息图",
        "description": "Create a local HTML infographic from the ready research report.",
    },
    {
        "type": "quiz",
        "label": "测验",
        "description": "Create a local Markdown quiz from the ready research report.",
    },
    {
        "type": "flashcards",
        "label": "抽认卡",
        "description": "Create local Markdown flashcards from the ready research report.",
    },
    {
        "type": "audio_overview",
        "label": "音频概览",
        "description": "Create a local Markdown narration script for an audio overview.",
    },
    {
        "type": "custom_app",
        "label": "描述你自己的应用",
        "description": "Create a local Markdown application specification from the report.",
    },
]


def _research_report_actions_payload(report_output, chat_id: str = "") -> dict[str, Any]:
    return {
        "chat_id": chat_id,
        "title": getattr(report_output, "title", "") or _title_from_markdown(getattr(report_output, "report", "")),
        "immersive_id": getattr(report_output, "immersive_id", ""),
        "native_web_menu_observed": bool(getattr(report_output, "native_web_menu_observed", False)),
        "native_web_menu_note": (
            "Observed in Gemini Web on 2026-06-21: 创建 -> 网页, 信息图, 测验, 抽认卡, 音频概览, "
            "plus a custom app description field. READ_CHAT still does not expose a stable private "
            "mutation RPC for invoking those menu items directly."
        ),
        "actions": RESEARCH_REPORT_ACTIONS,
    }


def _format_research_report_actions(payload: dict[str, Any]) -> str:
    lines = [
        "## Deep Research 报告创建动作",
        f"- 标题: {payload.get('title') or '(unknown)'}",
        f"- 沉浸式报告 ID: {payload.get('immersive_id') or '(unknown)'}",
        f"- 原生网页创建菜单项已观测: {'是' if payload.get('native_web_menu_observed') else '否'}",
        "",
        "### MCP 可用动作",
    ]
    for action in payload["actions"]:
        lines.append(f"- `{action['type']}`: {action['label']} - {action['description']}")
    lines.extend(["", payload["native_web_menu_note"]])
    return "\n".join(lines)


def _research_artifact_kind(path: str) -> ArtifactKind:
    return ArtifactKind.WEBPAGE if os.path.splitext(path)[1].lower() == ".html" else ArtifactKind.REPORT


def _create_research_report_artifact(
    report_output,
    artifact_type: str,
    chat_id: str,
    output_dir: str,
) -> dict[str, Any]:
    report = getattr(report_output, "report", "") or getattr(report_output, "text", "")
    sources = getattr(report_output, "sources", []) or []
    title = getattr(report_output, "title", "") or _title_from_markdown(report) or "Deep Research Report"
    content, extension = _render_research_artifact(artifact_type, title, report, sources)
    safe_title = _safe_filename(title)[:80] or "deep-research"
    safe_chat_id = _safe_filename(chat_id) or "chat"
    filename = f"{safe_chat_id}-{safe_title}-{artifact_type}.{extension}"
    path = os.path.abspath(os.path.join(output_dir, filename))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return {
        "chat_id": chat_id,
        "artifact_type": artifact_type,
        "title": title,
        "path": path,
        "bytes": len(content.encode("utf-8")),
        "source_count": len(sources),
        "native_web_menu_observed": bool(getattr(report_output, "native_web_menu_observed", False)),
        "native_web_menu_note": (
            "Created by the MCP-side report action matching the observed Gemini Web create menu. "
            "No stable native Gemini private mutation RPC was present in the captured READ_CHAT payload."
        ),
    }


def _render_research_artifact(
    artifact_type: str,
    title: str,
    report: str,
    sources: list[dict[str, str]],
) -> tuple[str, str]:
    sections = _markdown_sections(report)
    if artifact_type == "webpage":
        return _render_report_webpage(title, report, sources, sections), "html"
    if artifact_type == "infographic":
        return _render_infographic(title, report, sources, sections), "html"
    if artifact_type == "quiz":
        return _render_quiz(title, report, sources, sections), "md"
    if artifact_type == "flashcards":
        return _render_flashcards(title, report, sources, sections), "md"
    if artifact_type == "audio_overview":
        return _render_audio_overview(title, report, sources, sections), "md"
    if artifact_type == "custom_app":
        return _render_custom_app_spec(title, report, sources, sections), "md"
    raise ValueError(f"Unsupported artifact_type: {artifact_type}")


def _format_research_report_artifact(artifact: dict[str, Any]) -> str:
    return (
        "## Research Report Artifact Created\n"
        f"- 类型: `{artifact['artifact_type']}`\n"
        f"- 标题: {artifact['title']}\n"
        f"- 文件: {artifact['path']}\n"
        f"- 来源数: {artifact['source_count']}\n"
        f"- 原生网页创建菜单项已观测: {'是' if artifact['native_web_menu_observed'] else '否'}\n\n"
        f"{artifact['native_web_menu_note']}"
    )


def _render_report_webpage(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    summary = _plain_excerpt(report, 520)
    report_points = sections[:6] or [{"heading": "Research takeaways", "body": report}]
    source_items = "\n".join(
        (
            f'<li><a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">'
            f"{html.escape(title)}</a></li>"
        )
        for url, title in _iter_source_links(sources, limit=12)
    )
    points_html = "\n".join(
        (
            "<section>"
            f"<h2>{html.escape(item['heading'])}</h2>"
            f"<p>{html.escape(_plain_excerpt(item['body'], 420))}</p>"
            "</section>"
        )
        for item in report_points
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: light; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
    body {{ margin: 0; background: #f7f4ed; color: #18201c; }}
    header {{ min-height: 62vh; display: grid; align-content: end; padding: 8vw; background: linear-gradient(135deg, #18201c, #2f5d62 48%, #b85c38); color: white; }}
    main {{ max-width: 960px; margin: 0 auto; padding: 48px 24px 72px; }}
    h1 {{ max-width: 900px; margin: 0; font-size: clamp(2.3rem, 7vw, 5.6rem); line-height: .96; }}
    h2 {{ margin: 0 0 12px; font-size: 1.35rem; }}
    p {{ line-height: 1.72; }}
    .dek {{ max-width: 760px; margin-top: 22px; font-size: 1.12rem; color: #f3efe6; }}
    .player {{ display: flex; align-items: center; gap: 14px; margin-top: 36px; }}
    .play {{ width: 54px; height: 54px; border-radius: 50%; border: 0; background: white; color: #18201c; font-size: 1.25rem; }}
    section {{ border-top: 1px solid #d6cfc0; padding: 28px 0; }}
    ol {{ padding-left: 22px; line-height: 1.7; }}
    a {{ color: #245a68; }}
  </style>
</head>
<body>
  <header>
    <h1>{html.escape(title)}</h1>
    <p class="dek">{html.escape(summary)}</p>
    <div class="player"><button class="play" aria-label="Open">↗</button><span>Webpage generated from Gemini Deep Research</span></div>
  </header>
  <main>
    {points_html}
    <section>
      <h2>Sources</h2>
      <ol>
        {source_items}
      </ol>
    </section>
  </main>
</body>
</html>
"""


def _render_infographic(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    cards = sections[:6] or [{"heading": title, "body": report}]
    card_html = "\n".join(
        (
            "<article>"
            f"<strong>{idx:02d}</strong>"
            f"<h2>{html.escape(item['heading'])}</h2>"
            f"<p>{html.escape(_plain_excerpt(item['body'], 230))}</p>"
            "</article>"
        )
        for idx, item in enumerate(cards, 1)
    )
    source_count = len(sources)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} - Infographic</title>
  <style>
    body {{ margin: 0; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #fbfaf7; color: #17211c; }}
    main {{ max-width: 1120px; margin: 0 auto; padding: 56px 24px; }}
    h1 {{ font-size: clamp(2rem, 5vw, 4.4rem); line-height: 1; margin: 0 0 18px; }}
    .meta {{ color: #5d675f; margin-bottom: 34px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }}
    article {{ border: 1px solid #d9d2c7; border-radius: 8px; padding: 22px; background: white; min-height: 220px; }}
    strong {{ color: #b44e32; font-size: .9rem; }}
    h2 {{ font-size: 1.15rem; margin: 12px 0; }}
    p {{ line-height: 1.6; }}
  </style>
</head>
<body>
  <main>
    <h1>{html.escape(title)}</h1>
    <p class="meta">Infographic generated from Gemini Deep Research · {source_count} sources preserved</p>
    <section class="grid">{card_html}</section>
  </main>
</body>
</html>
"""


def _render_quiz(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    questions = sections[:8] or [{"heading": title, "body": report}]
    lines = [
        f"# 测验：{title}",
        "",
        "根据 Deep Research 报告生成的本地测验草稿。",
    ]
    for idx, item in enumerate(questions, 1):
        lines.extend(
            [
                "",
                f"## Q{idx}. {item['heading']}",
                "问题：以下哪一项最能概括这一节的重点？",
                f"- A. {_plain_excerpt(item['body'], 120)}",
                "- B. 该主题与报告主线无关",
                "- C. 报告没有给出任何证据",
                "",
                "答案：A",
            ]
        )
    lines.extend(["", "## 来源"])
    for idx, (url, title) in enumerate(_iter_source_links(sources, limit=8), 1):
        lines.append(f"{idx}. [{title}]({url})")
    return "\n".join(lines) + "\n"


def _render_flashcards(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    cards = sections[:12] or [{"heading": title, "body": report}]
    lines = [f"# 抽认卡：{title}", ""]
    for idx, item in enumerate(cards, 1):
        lines.extend(
            [
                f"## Card {idx}",
                f"Front: {item['heading']}",
                f"Back: {_plain_excerpt(item['body'], 260)}",
                "",
            ]
        )
    return "\n".join(lines) + "\n"


def _render_audio_overview(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    beats = sections[:5] or [{"heading": title, "body": report}]
    lines = [
        f"# 音频概览脚本：{title}",
        "",
        "这是 Gemini Web 原生“音频概览”菜单项的本地脚本等价物，不会生成远端音频文件。",
        "",
        "## Opening",
        f"Host A: 今天我们用几分钟拆解这份研究：{title}。",
        f"Host B: 核心背景是：{_plain_excerpt(report, 180)}",
    ]
    for idx, item in enumerate(beats, 1):
        lines.extend(
            [
                "",
                f"## Segment {idx}: {item['heading']}",
                f"Host A: {_plain_excerpt(item['body'], 260)}",
                f"Host B: 听众需要记住的是：{_plain_excerpt(item['body'], 180)}",
            ]
        )
    lines.extend(["", "## Source Trail"])
    for idx, (url, title) in enumerate(_iter_source_links(sources, limit=8), 1):
        lines.append(f"{idx}. [{title}]({url})")
    return "\n".join(lines) + "\n"


def _render_custom_app_spec(
    title: str,
    report: str,
    sources: list[dict[str, str]],
    sections: list[dict[str, str]],
) -> str:
    first_takeaway = sections[0]["heading"] if sections else title
    return (
        f"# 自定义应用规格：{title}\n\n"
        "对应 Gemini Web 创建菜单里的“描述你自己的应用”输入框。\n\n"
        "## Suggested App\n"
        f"Build an interactive research companion for `{title}`.\n\n"
        "## Core Data\n"
        f"- Summary: {_plain_excerpt(report, 360)}\n"
        f"- First module: {first_takeaway}\n"
        f"- Source count: {len(sources)}\n\n"
        "## Expected UI\n"
        "- Report summary\n"
        "- Section navigator\n"
        "- Source-backed cards\n"
        "- Quiz or reflection prompts\n"
    )


def _markdown_sections(report: str) -> list[dict[str, str]]:
    sections: list[dict[str, str]] = []
    current_heading = ""
    current_body: list[str] = []
    for line in report.splitlines():
        match = _MD_SECTION_HEADING_RE.match(line.strip())
        if match:
            if current_heading and current_body:
                sections.append({"heading": current_heading, "body": "\n".join(current_body).strip()})
            current_heading = match.group(2).strip()
            current_body = []
        elif current_heading:
            current_body.append(line)
    if current_heading and current_body:
        sections.append({"heading": current_heading, "body": "\n".join(current_body).strip()})
    return [item for item in sections if _plain_excerpt(item["body"], 40)]


def _iter_source_links(sources: list[dict[str, str]], limit: int) -> list[tuple[str, str]]:
    links: list[tuple[str, str]] = []
    for source in sources:
        url = source.get("url") if isinstance(source, dict) else None
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        raw_title = source.get("title") if isinstance(source, dict) else None
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else url
        links.append((url, title))
        if len(links) >= limit:
            break
    return links


def _plain_excerpt(markdown: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    text = _CITATION_MARKER_RE.sub("", markdown)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _MARKDOWN_LINK_RE.sub(r"\1", text)
    text = _MARKDOWN_HEADING_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


def _title_from_markdown(markdown: str) -> str:
    for line in markdown.splitlines():
        match = _MD_TITLE_HEADING_RE.match(line.strip())
        if match:
            return match.group(1).strip()
    return ""


def _safe_filename(value: str) -> str:
    value = _SAFE_FILENAME_RE.sub("-", value.strip())
    return value.strip("-._")

__all__ = ['RESEARCH_REPORT_ACTIONS', '_research_report_actions_payload', '_format_research_report_actions', '_research_artifact_kind', '_create_research_report_artifact', '_render_research_artifact', '_format_research_report_artifact', '_render_report_webpage', '_render_infographic', '_render_quiz', '_render_flashcards', '_render_audio_overview', '_render_custom_app_spec', '_markdown_sections', '_iter_source_links', '_plain_excerpt', '_title_from_markdown', '_safe_filename']
