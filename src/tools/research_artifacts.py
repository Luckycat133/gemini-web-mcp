"""Deep Research report extraction, artifact rendering, and formatting helpers."""

import json
import logging
import os
import re
import tempfile
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from ..adapters.mcp_sdk import TextContent
from ..domain import (
    ArtifactKind,
    OperationState,
)
from .research_renderers import (
    _CITATION_MARKER_RE as _CITATION_MARKER_RE,
    _INLINE_CODE_RE as _INLINE_CODE_RE,
    _MARKDOWN_HEADING_RE as _MARKDOWN_HEADING_RE,
    _MARKDOWN_LINK_RE as _MARKDOWN_LINK_RE,
    _MD_SECTION_HEADING_RE as _MD_SECTION_HEADING_RE,
    _MD_TITLE_HEADING_RE as _MD_TITLE_HEADING_RE,
    _SAFE_FILENAME_RE as _SAFE_FILENAME_RE,
    _WHITESPACE_RE as _WHITESPACE_RE,
    _iter_source_links as _iter_source_links,
    _markdown_sections as _markdown_sections,
    _plain_excerpt as _plain_excerpt,
    _render_audio_overview as _render_audio_overview,
    _render_custom_app_spec as _render_custom_app_spec,
    _render_flashcards as _render_flashcards,
    _render_infographic as _render_infographic,
    _render_quiz as _render_quiz,
    _render_report_webpage as _render_report_webpage,
    _safe_filename as _safe_filename,
    _title_from_markdown as _title_from_markdown,
)

logger = logging.getLogger(__name__)

_MAX_JSON_WALK_DEPTH = 256


def _walk_nested_json(obj: Any, path: tuple[Any, ...] = ()):
    if len(path) > _MAX_JSON_WALK_DEPTH:
        return
    yield path, obj
    if isinstance(obj, str):
        value = obj.strip()
        if value and value[0] in "[{":
            try:
                parsed = json.loads(value)
            except Exception as e:
                logger.debug("Skipping non-JSON string at %s: %s", path, e)
                return
            yield from _walk_nested_json(parsed, path + ("json",))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            yield from _walk_nested_json(item, path + (idx,))
    elif isinstance(obj, dict):
        for key, item in obj.items():
            yield from _walk_nested_json(item, path + (key,))


def _extract_sources_from_node(node: Any) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for _path, item in _walk_nested_json(node):
        if not isinstance(item, list) or len(item) < 3:
            continue
        # 条目形状为 [favicon, url, title]；favicon 仅用于结构校验，不参与输出。
        favicon, url, title = item[0], item[1], item[2]
        if not (isinstance(favicon, str) and isinstance(url, str) and isinstance(title, str)):
            continue
        if not title.strip():
            continue
        try:
            parsed_url = urlsplit(url)
            hostname = parsed_url.hostname
            port = parsed_url.port
        except ValueError:
            continue
        scheme = parsed_url.scheme.lower()
        if scheme not in {"http", "https"} or not hostname:
            continue
        normalized_hostname = hostname.rstrip(".").lower()
        # 来源必须是普通域名：IPv6 字面量、含空格等畸形主机名一律丢弃，
        # 防止绕过下方 google/gstatic 过滤。
        if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", normalized_hostname):
            continue
        is_googleusercontent = normalized_hostname == "googleusercontent.com" or normalized_hostname.endswith(
            ".googleusercontent.com"
        )
        is_gstatic = normalized_hostname == "gstatic.com" or normalized_hostname.endswith(".gstatic.com")
        if is_googleusercontent:
            continue
        if is_gstatic:
            # 先 unquote 再匹配，防止 %66avicon 这类编码绕过；只认已知图标路径，
            # 避免 /favicon-notes 之类的正常 gstatic 页面被误杀。
            favicon_path = unquote(parsed_url.path).lower()
            if favicon_path.startswith(("/favicon.ico", "/faviconv")):
                continue
        # 去重键做归一化：scheme/主机小写、默认端口、结尾斜杠、fragment 差异视为同一来源。
        netloc = parsed_url.netloc.lower()
        default_port = {"http": 80, "https": 443}.get(scheme)
        if port is not None and port == default_port:
            netloc = netloc.rsplit(":", 1)[0]
        dedupe_key = urlunsplit((scheme, netloc, parsed_url.path.rstrip("/") or "/", parsed_url.query, ""))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        sources.append({"url": url, "title": title})
    return sources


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
    safe_type = _safe_filename(artifact_type) or "artifact"
    filename = f"{safe_chat_id}-{safe_title}-{safe_type}.{extension}"
    if os.path.basename(filename) != filename or filename in {".", ".."}:
        raise ValueError("Research artifact output path escaped target directory.")

    raw_output_dir = os.path.abspath(output_dir)
    if os.path.islink(raw_output_dir):
        raise ValueError("Refusing to write research artifact into symlinked output directory.")
    base_dir = os.path.realpath(raw_output_dir)
    os.makedirs(base_dir, exist_ok=True)
    candidate = os.path.join(base_dir, filename)
    if os.path.dirname(os.path.abspath(candidate)) != base_dir:
        raise ValueError("Research artifact output path escaped target directory.")
    if os.path.islink(candidate):
        raise ValueError("Refusing to overwrite symlinked research artifact path.")
    resolved_parent = os.path.realpath(os.path.dirname(candidate))
    if resolved_parent != base_dir:
        raise ValueError("Research artifact output path escaped target directory.")

    encoded = content.encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=base_dir)
    fd_open = True
    try:
        os.fchmod(fd, 0o644)
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write while persisting research artifact")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd_open = False
        if os.path.islink(candidate):
            raise ValueError("Refusing to overwrite symlinked research artifact path.")
        os.replace(tmp_path, candidate)
        try:
            dir_fd = os.open(base_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return {
        "chat_id": chat_id,
        "artifact_type": artifact_type,
        "title": title,
        "path": candidate,
        "bytes": len(encoded),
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


def _format_deep_research_result(
    query: str,
    result,
    requested_model: str = "",
    research_model: Any = "",
    model_note: str = "",
    *,
    operation_state: OperationState | None = None,
    waited_for_completion: bool = True,
) -> TextContent:
    plan = result.plan
    statuses = getattr(result, "statuses", []) or []
    final_output = getattr(result, "final_output", None)
    start_output = getattr(result, "start_output", None)
    done = bool(getattr(result, "done", False))
    if operation_state is None:
        operation_state = (
            OperationState.COMPLETED if done else OperationState.TIMED_OUT
        )
    heading = "报告" if done else "状态"

    lines = [
        f"# 📚 Deep Research {heading}: {query}",
        "",
        "## 状态",
        f"- 完成: {'是' if done else '否'}",
        f"- MCP 状态: {operation_state.value}",
    ]
    if requested_model:
        lines.append(f"- 请求模型: {requested_model}")
    if model_note:
        lines.append(f"- 实际研究传输: {model_note}")
    if getattr(plan, "research_id", None):
        lines.append(f"- Research ID: {plan.research_id}")
    if getattr(plan, "title", None):
        lines.append(f"- 标题: {plan.title}")
    if statuses:
        last_status = statuses[-1]
        lines.append(f"- 最新状态: {getattr(last_status, 'state', 'unknown')}")
        notes = getattr(last_status, "notes", []) or []
        if notes:
            lines.append(f"- 最新进度: {notes[-1]}")

    document = getattr(final_output, "deep_research_document", None)
    content = getattr(document, "content", "")
    report_text = ""
    if getattr(document, "ready", False) and isinstance(content, str) and content.strip():
        report_text = getattr(document, "markdown", None) or content
    if report_text.strip():
        lines.extend(["", "## 报告", report_text.strip()])
    else:
        start_text = getattr(start_output, "text", "") if start_output else ""
        plan_text = getattr(plan, "response_text", "") or start_text
        if not done:
            if not waited_for_completion:
                if operation_state is OperationState.ACCEPTED:
                    state_text = "研究确认已发送，运行状态尚未验证"
                else:
                    state_text = "研究已排队" if operation_state is OperationState.QUEUED else "研究已启动"
                prefix = f"{state_text}；本次调用未等待最终报告。"
            elif operation_state is OperationState.TIMED_OUT:
                prefix = "等待已超时，尚未观察到可读取的最终报告。"
            else:
                prefix = "尚未观察到可读取的最终报告。"
            plan_text = prefix + "\n\n" + plan_text
        lines.extend(
            [
                "",
                "## 当前结果",
                plan_text.strip(),
            ]
        )

    if statuses:
        lines.extend(["", "## 轮询记录"])
        for status in statuses[-8:]:
            state = getattr(status, "state", "unknown")
            status_label = "done" if getattr(status, "done", False) else "running"
            note = ""
            notes = getattr(status, "notes", []) or []
            if notes:
                note = f" - {notes[-1]}"
            lines.append(f"- {state} ({status_label}){note}")

    return TextContent(type="text", text="\n".join(lines))
