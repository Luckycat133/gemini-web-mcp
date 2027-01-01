"""Deep Research polling and artifact presentation helpers."""

from __future__ import annotations

import sys

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from ..adapters import TextContent, append_artifact_block, attach_domain_result, domain_text
from gemini_web_core.client_wrapper import (
    finalize_remote_chat_cleanup as _default_finalize_remote_chat_cleanup,
    get_gemini_client,
    initialize_client,
)
from ..domain import (
    CleanupObservation,
    CleanupState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
)
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.services.model_policy import model_policy_scope
from ..services.research import (
    RESEARCH_DEFERRED_CLEANUP_SECONDS,
    format_research_query as _format_research_query,
    research_chat_id as _research_chat_id,
    research_domain_result as _research_domain_result,
    research_operation_data as _research_operation_data,
)
from .research_artifacts import (
    _title_from_markdown,
    _format_deep_research_result,
)

logger = logging.getLogger(__name__)

def _finalize_remote_chat_cleanup(*args, **kwargs):
    for mod_name in ("src.tools.research", "src.tools.research_polling"):
        mod = sys.modules.get(mod_name)
        fn = getattr(mod, "finalize_remote_chat_cleanup", None) if mod is not None else None
        if callable(fn) and fn is not _finalize_remote_chat_cleanup:
            return fn(*args, **kwargs)
    return _default_finalize_remote_chat_cleanup(*args, **kwargs)



finalize_remote_chat_cleanup = _finalize_remote_chat_cleanup

async def _save_and_present_research(
    store: OperationStore, operation_id: str, upstream: Any, query: str,
    model: str, research_model: Any, model_note: str, *, waited_for_completion: bool,
) -> list[TextContent]:
    from ..services.operations import OperationService

    record = store.get(operation_id)
    if record is None:
        return domain_text(DomainResult.failure(DomainErrorCode.INTERNAL_ERROR,
            "Research metadata could not be read back."), "研究元数据尚未验证。")
    result = await OperationService(store, get_gemini_client, initialize_client,
        _finalize_remote_chat_cleanup).save_report(record, upstream.final_output.deep_research_document)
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
        latest_output = await fetch(cid, limit=100, match=_has_ready_research_report)
        checks += 1
        if _has_ready_research_report(latest_output):
            return SimpleNamespace(
                plan=plan,
                start_output=start_output,
                final_output=latest_output,
                statuses=[SimpleNamespace(state="completed", done=True, notes=[])],
                done=True,
                poll_count=checks,
            )
        await asyncio.sleep(poll_interval)


def _has_ready_research_report(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", "")
    return bool(getattr(document, "ready", False)) and isinstance(content, str) and bool(content.strip())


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
        response = await fetch(cid, limit=100, match=_has_ready_research_report)
    except Exception as error:
        logger.warning("Failed to read Deep Research report: error_type=%s", type(error).__name__)
        return None
    if not _has_ready_research_report(response):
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


async def _run_fallback_deep_research_impl(
    client: Any,
    query: str,
    model: str,
    model_name: str,
    thinking_level: str,
    model_note: str,
    retain_chat: bool,
    delete_after_seconds: int | None,
    *,
    new_operation_id_fn: Callable[[], str],
    schedule_cleanup_fn: Callable[..., Any],
) -> list[TextContent]:
    """Fallback when the client lacks the native plan/start/wait API."""
    with model_policy_scope("research"):
        response = await client.generate_content(
            _format_research_query(query, model, model_note),
            model=model_name,
            deep_research=True,
            thinking_level=thinking_level,
        )
    cid = _research_chat_id(response=response)
    operation_id = None
    if cid:
        operation_id = new_operation_id_fn()
        store = OperationStore()
        store.create(
            operation_id,
            "gemini_deep_research",
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
        )
        store.update(
            operation_id,
            state="accepted",
            phase="fallback_response_observed",
            upstream_chat_id=cid,
            verification_status="start_outcome_unverified",
        )
    scheduled = None
    try:
        scheduled = schedule_cleanup_fn(
            response,
            retain_chat=retain_chat,
            delete_after_seconds=(
                delete_after_seconds
                if retain_chat
                else max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)
            ),
            source="gemini_deep_research:fallback",
        )
    except Exception:
        logger.exception("Fallback research cleanup could not be registered")
    data = _research_operation_data(
        OperationState.ACCEPTED,
        operation_id=operation_id,
        response=response,
    )
    operation_result = _research_domain_result(data)
    cleanup = getattr(scheduled, "cleanup_observation", None)
    if isinstance(cleanup, CleanupObservation):
        data = replace(data, cleanup=cleanup)
        operation_result = replace(operation_result, data=data)
    if cid and (
        not isinstance(cleanup, CleanupObservation)
        or cleanup.state in {CleanupState.FAILED, CleanupState.INVALID_ID}
    ):
        operation_result = replace(
            operation_result,
            warnings=(
                *operation_result.warnings,
                DomainWarning(
                    code="cleanup_unverified",
                    message="Research chat cleanup was not verified.",
                ),
            ),
        )
    text = (
        f"# 📚 Deep Research 计划: {query}\n\n"
        f"- 请求模型: {model}\n"
        f"- 实际研究传输: {model_note}\n\n"
        f"{response.text}\n\n"
        "⚠️ 当前 gemini-webapi 客户端没有暴露完整研究轮询 API，"
        "这里只能返回已收到的回复，研究运行状态尚未验证。"
    )
    if operation_id:
        text += f"\n\nOperation handle: {operation_id}"
    return domain_text(operation_result, text, use_result_data=True)


