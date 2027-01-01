"""
Deep Research MCP 工具
需要 AI Plus 订阅，研究过程可能需要数分钟。
"""

import asyncio
import logging
import sys
from typing import Any

from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup as _default_finalize_remote_chat_cleanup,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup as schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
)
from gemini_web_core.constants import resolve_model_name
from gemini_web_core.infrastructure.account_identity import operation_account_matches as operation_account_matches
from gemini_web_core.infrastructure.operation_store import OperationStore as OperationStore

from ..adapters import domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import (
    DomainErrorCode,
    DomainResult,
    LongOperationData,
    OperationState,
    new_operation_id,
)
from ..services.research import (  # noqa: F401
    ResearchRequest,
    _failure_from_exception as _research_failure_from_exception,
    has_native_research_api as _has_native_research_api,
    make_research_cleanup_checkpoints as make_research_cleanup_checkpoints,
    operation_state_from_upstream as _operation_state_from_upstream,
    research_chat_id as _research_chat_id,
    research_domain_result as _research_domain_result,
    research_operation_data as _research_operation_data,
    research_start_outcome_unknown as _research_start_outcome_unknown,
    research_timed_out_result as _research_timed_out_result,
    research_unknown_result as _research_unknown_result,
    resolve_deep_research_transport_model as _resolve_deep_research_transport_model,
    run_deep_research_start_phase as _run_deep_research_start_phase,
)
from ..services.research_reports import resolve_research_report as resolve_research_report
from .annotations import MUTATES_LOCAL as MUTATES_LOCAL, MUTATES_REMOTE, READS_PRIVATE_REMOTE as READS_PRIVATE_REMOTE
from .research_artifacts import (  # noqa: F401
    RESEARCH_REPORT_ACTIONS as RESEARCH_REPORT_ACTIONS,
    _create_research_report_artifact as _create_research_report_artifact,
    _extract_sources_from_node as _extract_sources_from_node,
    _format_deep_research_result as _format_deep_research_result,
    _format_research_report_actions as _format_research_report_actions,
    _format_research_report_artifact as _format_research_report_artifact,
    _iter_source_links as _iter_source_links,
    _markdown_sections as _markdown_sections,
    _plain_excerpt as _plain_excerpt,
    _render_audio_overview as _render_audio_overview,
    _render_custom_app_spec as _render_custom_app_spec,
    _render_flashcards as _render_flashcards,
    _render_infographic as _render_infographic,
    _render_quiz as _render_quiz,
    _render_report_webpage as _render_report_webpage,
    _render_research_artifact as _render_research_artifact,
    _research_artifact_kind as _research_artifact_kind,
    _research_report_actions_payload as _research_report_actions_payload,
    _safe_filename as _safe_filename,
    _title_from_markdown as _title_from_markdown,
    _walk_nested_json as _walk_nested_json,
)
from .research_native import (
    _deep_research_generic_error,
    _deep_research_transport_timeout_error,
    _run_native_deep_research,
)
from .research_report_tools import _register_research_report_tools

logger = logging.getLogger(__name__)


def _finalize_remote_chat_cleanup(*args: Any, **kwargs: Any) -> Any:
    for mod_name in ("src.tools.research", "src.tools.research_polling"):
        mod = sys.modules.get(mod_name)
        fn = getattr(mod, "finalize_remote_chat_cleanup", None) if mod is not None else None
        if callable(fn) and fn is not _finalize_remote_chat_cleanup:
            return fn(*args, **kwargs)
    return _default_finalize_remote_chat_cleanup(*args, **kwargs)


finalize_remote_chat_cleanup = _finalize_remote_chat_cleanup


def register_research_tools(mcp: MCPServer) -> None:
    async def _run_fallback_deep_research(
        client: Any,
        query: str,
        model: str,
        model_name: str,
        thinking_level: str,
        model_note: str,
        retain_chat: bool,
        delete_after_seconds: int | None,
    ) -> list[TextContent]:
        """Fallback when the client lacks the native plan/start/wait API."""
        return await _run_fallback_deep_research_impl(
            client,
            query,
            model,
            model_name,
            thinking_level,
            model_note,
            retain_chat,
            delete_after_seconds,
            new_operation_id_fn=new_operation_id,
            schedule_cleanup_fn=schedule_remote_chat_cleanup_from_response,
        )

    @mcp.tool(annotations=MUTATES_REMOTE)
    async def gemini_deep_research(
        query: str,
        model: str = "flash",
        thinking_level: str = "standard",
        poll_interval_seconds: int = 10,
        wait_for_completion: bool = False,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        background: bool = True,
        operation_id: str | None = None,
    ) -> list[TextContent]:
        """
        启动 Deep Research 深度研究。

        需要 AI Plus 订阅！

        参数:
        - query: 研究主题或问题
        - model: 模型选择 (thinking/pro)
        - poll_interval_seconds: 研究状态轮询间隔（默认10秒）
        - background: 默认 True，提交后台任务并用返回的 operation_id 查询状态与结果
        - wait_for_completion: True 时显式等待最终报告；该选择优先于后台默认值
        - operation_id: 后台模式可指定句柄；同步模式不接受该参数

        工作流程:
        1. 创建研究计划
        2. 多轮搜索和分析
        3. 生成完整报告（含引用来源）
        """
        if not query.strip():
            return domain_text(
                DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query must not be blank."),
                "研究主题不能为空。",
            )
        if (not background or wait_for_completion) and operation_id is not None:
            return domain_text(
                DomainResult.failure(
                    DomainErrorCode.INVALID_ARGUMENT,
                    "operation_id requires background execution.",
                ),
                "同步研究不接受 operation_id。",
            )
        if background and not wait_for_completion:
            from ..services.background import submit_research

            result = await submit_research(
                ResearchRequest(
                    query=query,
                    model=model,
                    thinking_level=thinking_level,
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                    operation="gemini_deep_research",
                    operation_id=operation_id,
                )
            )
            return domain_text(
                result,
                "研究任务已提交。" if result.ok else "研究任务提交失败。",
                use_result_data=True,
            )
        client = get_gemini_client()
        await initialize_client()
        await cleanup_due_remote_chats(client)
        model_name = resolve_model_name(model)
        research_model, model_note = _resolve_deep_research_transport_model(model, client)

        try:
            logger.info("正在启动 Deep Research")
            poll_interval = max(3, poll_interval_seconds)

            if _has_native_research_api(client):
                return await _run_native_deep_research(
                    client,
                    query,
                    model,
                    model_name,
                    research_model,
                    thinking_level,
                    model_note,
                    poll_interval,
                    wait_for_completion,
                    retain_chat,
                    delete_after_seconds,
                )
            return await _run_fallback_deep_research(
                client,
                query,
                model,
                model_name,
                thinking_level,
                model_note,
                retain_chat,
                delete_after_seconds,
            )

        except asyncio.TimeoutError:
            logger.error("Deep Research 失败: request timed out")
            data = LongOperationData(
                operation="gemini_deep_research",
                state=OperationState.TIMED_OUT,
            )
            return domain_text(
                _research_domain_result(data),
                _deep_research_transport_timeout_error().text,
                use_result_data=True,
            )
        except Exception as e:
            logger.error("Deep Research 失败: error_type=%s", type(e).__name__)
            data = LongOperationData(
                operation="gemini_deep_research",
                state=OperationState.FAILED,
            )
            return domain_text(
                _research_domain_result(data),
                _deep_research_generic_error(e).text,
                use_result_data=True,
            )

    _register_research_report_tools(mcp)


from .research_polling import (  # noqa: E402
    _fetch_deep_research_immersive_report as _fetch_deep_research_immersive_report,
    _has_ready_research_report as _has_ready_research_report,
    _is_research_completion_message as _is_research_completion_message,
    _is_research_start_message as _is_research_start_message,
    _request_completed_research_report as _request_completed_research_report,
    _run_fallback_deep_research_impl as _run_fallback_deep_research_impl,
    _save_and_present_research as _save_and_present_research,
    _wait_for_deep_research_by_chat as _wait_for_deep_research_by_chat,
)
