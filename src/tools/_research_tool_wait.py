"""Deep Research polling, immersive report fetch, and result formatting helpers."""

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




from ._research_tool_render import _title_from_markdown


def _research_tool_mod():
    from . import research
    return research


async def _save_and_present_research(
    store: OperationStore, operation_id: str, upstream: Any, query: str,
    model: str, research_model: Any, model_note: str, *, waited_for_completion: bool,
) -> list[TextContent]:
    from ..services.operations import OperationService

    record = store.get(operation_id)
    if record is None:
        return domain_text(DomainResult.failure(DomainErrorCode.INTERNAL_ERROR,
            "Research metadata could not be read back."), "研究元数据尚未验证。")
    result = await OperationService(store, _research_tool_mod().get_gemini_client, _research_tool_mod().initialize_client,
        _research_tool_mod().finalize_remote_chat_cleanup).save_report(record, upstream.final_output.deep_research_document)
    data = result.data
    if data is None:
        return domain_text(result, "无法验证研究报告或其账号。", use_result_data=True)
    preview = SimpleNamespace(ready=True, content=data.report or "", markdown=data.report or "")
    rendered = SimpleNamespace(plan=upstream.plan, statuses=getattr(upstream, "statuses", ()),
        start_output=getattr(upstream, "start_output", None), done=data.report_available,
        final_output=SimpleNamespace(deep_research_document=preview) if data.report_available else None)
    content = _format_deep_research_result(query, rendered, model, research_model, model_note,
        operation_state=data.state, waited_for_completion=waited_for_completion)
    return append_artifact_block(attach_domain_result([content], result, use_result_data=True), data.artifacts)


async def _wait_for_deep_research_by_chat(
    client,
    plan,
    chat,
    start_output,
    poll_interval: int,
):
    """Fallback for Gemini Web responses that omit research_id in the plan."""
    cid = getattr(chat, "cid", "") or getattr(plan, "cid", "")
    fetch = getattr(client, "fetch_latest_chat_response", None)
    if not cid or not callable(fetch):
        return SimpleNamespace(
            plan=plan, start_output=start_output, final_output=None, statuses=[],
            done=False, poll_count=0,
        )

    checks = 0
    while True:
        latest_output = await fetch(cid, limit=100, match=has_ready_research_report)
        checks += 1
        if has_ready_research_report(latest_output):
            return SimpleNamespace(
                plan=plan,
                start_output=start_output,
                final_output=latest_output,
                statuses=[SimpleNamespace(state="completed", done=True, notes=[])],
                done=True,
                poll_count=checks,
            )
        await asyncio.sleep(poll_interval)


def _is_research_start_message(text: str) -> bool:
    lower = text.lower()
    return any(
        marker in lower
        for marker in (
            "i'm on it",
            "i’ll let you know",
            "i'll let you know",
            "research is finished",
            "while i'm researching",
            "leave this chat",
            "i've finished the research",
            "i have finished the research",
            "我已经完成了研究",
            "研究完成后",
            "我这就开始",
        )
    )


def _is_research_completion_message(text: str) -> bool:
    lower = text.lower()
    return any(
        marker in lower
        for marker in (
            "i've finished the research",
            "i have finished the research",
            "我已经完成了研究",
        )
    )


async def _request_completed_research_report(chat):
    if not hasattr(chat, "send_message"):
        return None
    prompt = (
        "请把刚才 Deep Research 完成的完整报告正文粘贴出来，并在末尾列出所有来源链接。"
        "不要只说已经完成。"
    )
    try:
        with model_policy_scope("research"):
            return await chat.send_message(prompt)
    except Exception as e:
        logger.warning("Failed to retrieve completed Deep Research report by follow-up: error_type=%s", type(e).__name__)
        return None


async def _fetch_deep_research_immersive_report(client, cid: str):
    """Read only a ready SDK research document from the specified chat."""
    fetch = getattr(client, "fetch_latest_chat_response", None)
    if not cid or not callable(fetch):
        return None
    try:
        response = await fetch(cid, limit=100, match=has_ready_research_report)
    except Exception as error:
        logger.warning("Failed to read Deep Research report: error_type=%s", type(error).__name__)
        return None
    if not has_ready_research_report(response):
        return None
    document = response.deep_research_document
    report = document.content.strip()
    sources = []
    source_numbers = []
    for source in getattr(document, "sources", None) or ():
        url = getattr(source, "url", None)
        title = getattr(source, "title", None)
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                continue
        except ValueError:
            continue
        sources.append({"url": url, "title": title if isinstance(title, str) and title.strip() else url})
        source_id = getattr(source, "id", None)
        source_numbers.append(source_id if isinstance(source_id, int) and source_id > 0 else None)
    markdown = getattr(document, "markdown", None)
    text = markdown.strip() if isinstance(markdown, str) and markdown.strip() else report
    if text == report and sources:
        source_lines = [
            f"{number}. [{source['title']}]({source['url']})"
            for number, source in zip(source_numbers, sources, strict=True) if number is not None
        ]
        if source_lines:
            text += "\n\n## 来源链接\n" + "\n".join(source_lines)
    return SimpleNamespace(
        text=text,
        report=report,
        sources=sources,
        title=getattr(document, "title", None) or _title_from_markdown(report),
        immersive_id=getattr(document, "id", None) or "",
        native_web_menu_observed=False,
    )


def _walk_nested_json(obj: Any, path: tuple[Any, ...] = ()):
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

__all__ = ['_save_and_present_research', '_wait_for_deep_research_by_chat', '_is_research_start_message', '_is_research_completion_message', '_request_completed_research_report', '_fetch_deep_research_immersive_report', '_walk_nested_json', '_extract_sources_from_node', '_format_deep_research_result']
