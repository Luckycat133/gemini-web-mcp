"""
Deep Research MCP 工具
需要 AI Plus 订阅，研究过程可能需要数分钟。
"""

import asyncio
import json
import logging
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Callable, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from ..adapters.mcp_sdk import MCPServer, TextContent

from ..adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup,
)
from gemini_web_core.constants import resolve_model_name
from ..domain import (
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
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.account_identity import account_matches, current_account_key, operation_account_matches
from ..services import (
    artifact_exception_result,
    artifact_result,
    artifact_save_failure_result,
)
from gemini_web_core.services.model_policy import model_policy_scope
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
    finalize_terminal_research, inline_research_lease,
    research_response_matches_chat, research_scope_current, research_scope_failure,
    ResearchCleanupPreconditionError,
    research_chat_id as _research_chat_id,
    research_timed_out_result as _research_timed_out_result,
    research_start_outcome_unknown as _research_start_outcome_unknown,
    research_unknown_result as _research_unknown_result,
    resolve_deep_research_transport_model as _resolve_deep_research_transport_model,
    run_deep_research_start_phase as _run_deep_research_start_phase,
)
from ..services.research_reports import resolve_research_report
from .annotations import MUTATES_LOCAL, MUTATES_REMOTE, READS_PRIVATE_REMOTE

# Compatibility imports for existing local report helpers. Rendering and
# durable output ownership live in ordinary, credential-free services.
from ..services.research_derivatives import (
    RESEARCH_REPORT_ACTIONS as RESEARCH_REPORT_ACTIONS,
    _create_research_report_artifact,
    _verify_research_derivative,
    _format_research_report_actions,
    _format_research_report_artifact,
    _research_report_actions_payload,
    _research_artifact_kind as _research_artifact_kind,
    _render_research_artifact as _render_research_artifact,
    _render_report_webpage as _render_report_webpage,
    _render_infographic as _render_infographic,
    _render_quiz as _render_quiz,
    _render_flashcards as _render_flashcards,
    _render_audio_overview as _render_audio_overview,
    _render_custom_app_spec as _render_custom_app_spec,
    _safe_filename as _safe_filename,
)
from ..services.research_markdown import (
    _markdown_sections as _markdown_sections,
    _iter_source_links as _iter_source_links,
    _plain_excerpt as _plain_excerpt,
    _title_from_markdown,
)


logger = logging.getLogger(__name__)


def register_research_tools(mcp: MCPServer):

    async def _run_native_deep_research(
        client: Any,
        query: str,
        model: str,
        model_name: str,
        research_model: Any,
        thinking_level: str,
        model_note: str,
        poll_interval: int,
        wait_for_completion: bool,
        retain_chat: bool,
        delete_after_seconds: int | None,
    ) -> list[TextContent]:
        """Run Deep Research via the client's native plan/start/wait API."""
        operation_id = new_operation_id()
        store = OperationStore()
        store.create(operation_id, "gemini_deep_research", retain_chat=retain_chat,
                     delete_after_seconds=delete_after_seconds, requested_model=model,
                     thinking_level=thinking_level)
        record = store.get(operation_id)
        if record is None or not operation_account_matches(record):
            return domain_text(DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                                   "Operation account could not be verified."),
                               "无法验证研究账号。")

        async with inline_research_lease(store, operation_id) as token:
            if token is None:
                return domain_text(research_scope_failure(), "无法取得研究任务所有权。")

            def owns() -> bool:
                return research_scope_current(store, record, token)

            def scope_failure() -> list[TextContent]:
                return domain_text(research_scope_failure(),
                    f"无法验证研究账号或任务所有权。请使用原账号恢复。\n\nOperation handle: {operation_id}")

            checkpoints = make_research_cleanup_checkpoints(
                store, record, retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
                source="gemini_deep_research", schedule_chat_cleanup=schedule_remote_chat_cleanup,
                worker_token=token,
            )

            start = await _run_deep_research_start_phase(
                client,
                query=query,
                requested_model=model,
                resolved_model=model_name,
                research_model=research_model,
                model_note=model_note,
                thinking_level=thinking_level,
                operation="gemini_deep_research",
                operation_id=operation_id,
                schedule_chat_cleanup=schedule_remote_chat_cleanup,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                cleanup_source="gemini_deep_research",
                checkpoint=checkpoints.checkpoint,
                late_checkpoint=checkpoints.late_checkpoint,
                early_checkpoint=checkpoints.early_checkpoint,
                claim_confirmation=checkpoints.claim_confirmation,
                can_continue=checkpoints.can_continue,
            )
            if not checkpoints.can_continue():
                return scope_failure()
            current = store.get(operation_id)
            if current is None:
                return scope_failure()
            if current.state in {"completed", "failed", "unavailable", "cancelled"}:
                persisted = LongOperationData(operation=current.operation, state=OperationState(current.state),
                    operation_id=operation_id, upstream_chat_id=current.upstream_chat_id,
                    upstream_operation_id=current.upstream_operation_id)
                return domain_text(_research_domain_result(persisted), "原研究任务已结束。", use_result_data=True)
            if current.upstream_chat_id and not all(research_response_matches_chat(value, current.upstream_chat_id)
                    for value in (start.plan, start.chat, start.start_output)):
                result = _research_unknown_result("gemini_deep_research", operation_id, None,
                                                  SimpleNamespace(cid=current.upstream_chat_id))
                return domain_text(result, "研究回复无法验证；请通过原任务句柄检查。", use_result_data=True)
            if start.timed_out is not None:
                timeout_data = start.timed_out.data
                store.update(operation_id, state="timed_out",
                             phase="plan_outcome_unverified" if start.failure_phase == "plan" else "start_returned",
                             upstream_chat_id=timeout_data.upstream_chat_id if timeout_data else None,
                             upstream_operation_id=timeout_data.upstream_operation_id if timeout_data else None,
                             verification_status="completion_not_observed")
                return domain_text(
                    start.timed_out,
                    _deep_research_transport_timeout_error().text,
                    use_result_data=True,
                )
            if start.error is not None:
                cid = _research_chat_id(plan=start.plan, chat=start.chat, response=start.start_output)
                if _research_start_outcome_unknown(start):
                    phase = ("confirmation_requested" if current.phase == "confirmation_requested"
                             else "plan_outcome_unverified" if start.failure_phase in {"plan", "checkpoint"}
                             and not start.start_attempted else "start_returned")
                    store.update(operation_id, state="partial", phase=phase, upstream_chat_id=cid,
                                 verification_status="start_outcome_unverified")
                    result = _research_unknown_result("gemini_deep_research", operation_id, start.plan, start.chat)
                    return domain_text(result, "研究请求结果尚未确认；请保留句柄并稍后检查，勿重复启动。",
                                       use_result_data=True)
                store.update(operation_id, state="failed", phase="start_returned", upstream_chat_id=cid,
                             verification_status="start_failed")
                failure = _research_failure_from_exception(
                    start.error, ResearchRequest(query=query, operation="gemini_deep_research"),
                    operation_id=operation_id, plan=start.plan, chat=start.chat, failure_phase=start.failure_phase,
                )
                if not start.start_attempted:
                    failure = await finalize_terminal_research(store, record, failure,
                        source="gemini_deep_research", finalize_chat_cleanup=finalize_remote_chat_cleanup,
                        worker_token=token)
                if not owns():
                    return scope_failure()
                return domain_text(failure, _deep_research_generic_error(start.error).text, use_result_data=True)
            chat, plan, start_output = start.chat, start.plan, start.start_output

            # Commit the confirmed start before a long wait. Cancellation or a
            # process restart can then read this exact chat, never replay the query.
            started_state = (_operation_state_from_upstream(getattr(start_output, "state", None))
                             if not _has_ready_research_report(start_output) else OperationState.PARTIAL)
            if started_state is OperationState.COMPLETED:
                started_state = OperationState.PARTIAL
            started = _research_operation_data(started_state, operation_id=operation_id, plan=plan,
                                               chat=chat, response=start_output)
            store.update(operation_id, state=started_state.value, phase="start_returned",
                         upstream_chat_id=started.upstream_chat_id, upstream_operation_id=started.upstream_operation_id,
                         verification_status="start_outcome_observed")
            if not owns():
                return scope_failure()

            if not wait_for_completion or started_state in {OperationState.FAILED, OperationState.CANCELLED, OperationState.UNAVAILABLE}:
                state = (OperationState.COMPLETED if _has_ready_research_report(start_output)
                         else _operation_state_from_upstream(getattr(start_output, "state", None)))
                if state is OperationState.COMPLETED and not _has_ready_research_report(start_output):
                    state = OperationState.PARTIAL
                status = SimpleNamespace(
                    state=state.value,
                    done=state is OperationState.COMPLETED,
                    notes=["caller requested start-only execution"],
                )
                upstream_result = SimpleNamespace(
                    plan=plan,
                    start_output=start_output,
                    final_output=start_output if state is OperationState.COMPLETED else None,
                    statuses=[status],
                    done=state is OperationState.COMPLETED,
                    poll_count=0,
                )
                data = _research_operation_data(
                    state,
                    operation_id=operation_id,
                    plan=plan,
                    chat=chat,
                    upstream_result=upstream_result,
                    latest_upstream_state=state.value,
                    poll_count=0,
                )
                if state is OperationState.COMPLETED:
                    return await _save_and_present_research(
                        store, operation_id, upstream_result, query, model, research_model, model_note,
                        waited_for_completion=False, worker_token=token,
                    )
                operation_result = _research_domain_result(data)
                if state in {OperationState.FAILED, OperationState.CANCELLED, OperationState.UNAVAILABLE}:
                    operation_result = await finalize_terminal_research(store, record, operation_result,
                        source="gemini_deep_research", finalize_chat_cleanup=finalize_remote_chat_cleanup,
                        worker_token=token)
                if not owns():
                    return scope_failure()
                content = _format_deep_research_result(
                    query,
                    upstream_result,
                    model,
                    research_model,
                    model_note,
                    operation_state=state,
                    waited_for_completion=False,
                )
                return attach_domain_result(
                    [content],
                    operation_result,
                    use_result_data=True,
                )

            try:
                if _has_ready_research_report(start_output):
                    upstream_result = SimpleNamespace(
                        plan=plan, start_output=start_output, final_output=start_output,
                        statuses=[], done=True, poll_count=0,
                    )
                elif getattr(plan, "research_id", None):
                    upstream_result = await client.wait_for_deep_research(
                        plan, poll_interval=poll_interval, timeout=float("inf"),
                    )
                else:
                    upstream_result = await _wait_for_deep_research_by_chat(
                        client=client,
                        plan=plan,
                        chat=chat,
                        start_output=start_output,
                        poll_interval=poll_interval,
                        can_continue=owns,
                    )
            except asyncio.TimeoutError:
                if not owns():
                    return scope_failure()
                store.update(operation_id, state="timed_out", phase="report_wait_timed_out",
                             verification_status="completion_not_observed")
                return domain_text(
                    _research_timed_out_result(operation_id=operation_id, plan=plan, chat=chat, start_output=start_output),
                    _deep_research_transport_timeout_error().text,
                    use_result_data=True,
                )
            except Exception as error:
                if not owns():
                    return scope_failure()
                # The call failed but the original operation remains recoverable.
                result = _research_failure_from_exception(error,
                    ResearchRequest(query=query, operation="gemini_deep_research"), operation_id=operation_id,
                    plan=plan, chat=chat, failure_phase="report_wait")
                return domain_text(result, _deep_research_generic_error(error).text +
                    "\n研究报告读取尚未确认；请保留原任务句柄。", use_result_data=True)
            if not owns():
                return scope_failure()
            current = store.get(operation_id)
            if current is None:
                return scope_failure()
            if (current.upstream_chat_id and not research_response_matches_chat(
                    getattr(upstream_result, "final_output", None), current.upstream_chat_id)):
                result = _research_unknown_result("gemini_deep_research", operation_id, plan, chat)
                return domain_text(result, "研究报告身份无法验证；请保留原任务句柄。", use_result_data=True)
            upstream_result.start_output = start_output
            report_ready = _has_ready_research_report(getattr(upstream_result, "final_output", None))
            state = (
                OperationState.COMPLETED if report_ready else
                OperationState.PARTIAL
            )
            # Rendering must follow the same document evidence as the typed result.
            upstream_result.done = report_ready
            data = _research_operation_data(
                state,
                operation_id=operation_id,
                plan=plan,
                chat=chat,
                upstream_result=upstream_result,
            )
            store.update(operation_id, state=OperationState.PARTIAL.value, phase="report_readback",
                         upstream_chat_id=data.upstream_chat_id, upstream_operation_id=data.upstream_operation_id,
                         verification_status="report_observed" if data.report_available else "report_not_observed")
            if data.report_available:
                return await _save_and_present_research(
                    store, operation_id, upstream_result, query, model, research_model, model_note,
                    waited_for_completion=True, worker_token=token,
                )
            operation_result = _research_domain_result(data)
            content = _format_deep_research_result(
                query,
                upstream_result,
                model,
                research_model,
                model_note,
                operation_state=state,
                waited_for_completion=True,
            )
            return attach_domain_result(
                [content],
                operation_result,
                use_result_data=True,
            )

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
        store = OperationStore()
        operation_id = new_operation_id()
        store.create(operation_id, "gemini_deep_research", retain_chat=retain_chat,
                     delete_after_seconds=delete_after_seconds, requested_model=model,
                     thinking_level=thinking_level)
        record = store.get(operation_id)
        if record is None or not operation_account_matches(record):
            return domain_text(research_scope_failure(), "无法验证研究账号。")
        async with inline_research_lease(store, operation_id) as token:
            if token is None or not research_scope_current(store, record, token):
                return domain_text(research_scope_failure(), "无法验证研究任务所有权。")

            def attach(response: Any) -> str | None:
                cid = _research_chat_id(response=response)
                account = record.account_key
                if not account or not cid or not research_response_matches_chat(response, cid):
                    return None
                return cid if store.attach_research_observation(operation_id, cid,
                    account_key=account) else None

            from gemini_web_core.services.deadlines import await_before_deadline

            def late(done: asyncio.Future[Any]) -> None:
                try:
                    attach(done.result())
                except BaseException:
                    pass

            # Checkpoint that a request may have been sent. It must never be
            # replayed simply because its transport or process disappeared.
            store.update(operation_id, state="partial", phase="fallback_outcome_unverified",
                         verification_status="start_outcome_unverified")
            with model_policy_scope("research"):
                try:
                    response = await await_before_deadline(client.generate_content(
                        _format_research_query(query, model, model_note),
                        model=model_name, deep_research=True, thinking_level=thinking_level,
                    ), timeout=None, on_late=late)
                except asyncio.TimeoutError:
                    if not research_scope_current(store, record, token):
                        return domain_text(research_scope_failure(), "无法验证研究账号。")
                    result = _research_timed_out_result(operation_id=operation_id)
                    return domain_text(result, _deep_research_transport_timeout_error().text, use_result_data=True)
                except Exception as error:
                    if not research_scope_current(store, record, token):
                        return domain_text(research_scope_failure(), "无法验证研究账号。")
                    result = _research_failure_from_exception(error,
                        ResearchRequest(query=query, operation="gemini_deep_research"), operation_id=operation_id,
                        failure_phase="fallback_submission")
                    return domain_text(result, _deep_research_generic_error(error).text, use_result_data=True)
            cid = attach(response)
            if not research_scope_current(store, record, token):
                return domain_text(research_scope_failure(), "无法验证研究账号。")
            if cid is None and _research_chat_id(response=response):
                return domain_text(research_scope_failure(), "无法验证研究回复身份。")
            store.update(operation_id, state="accepted", phase="fallback_response_observed",
                         upstream_chat_id=cid, verification_status="start_outcome_unverified")
            scheduled = None
            try:
                # Register exactly the observed chat under its original owner.
                if cid:
                    scheduled = schedule_remote_chat_cleanup(
                        cid, retain_chat=retain_chat,
                        delete_after_seconds=(delete_after_seconds if retain_chat else
                                              max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
                        source="gemini_deep_research:fallback", _owner_account=record.account_key,
                    )
            except Exception:
                logger.exception("Fallback research cleanup could not be registered")
            if not research_scope_current(store, record, token):
                return domain_text(research_scope_failure(), "无法验证研究账号。")
            data = _research_operation_data(
                OperationState.ACCEPTED, operation_id=operation_id, response=response,
            )
            operation_result = _research_domain_result(data)
            cleanup = scheduled
            if isinstance(cleanup, CleanupObservation) and cleanup.upstream_chat_id == cid:
                data = replace(data, cleanup=cleanup)
                operation_result = replace(operation_result, data=data)
            if cid and (not isinstance(cleanup, CleanupObservation) or cleanup.upstream_chat_id != cid or
                    cleanup.state in {CleanupState.FAILED, CleanupState.INVALID_ID}):
                operation_result = replace(operation_result, warnings=(*operation_result.warnings, DomainWarning(
                    code="cleanup_unverified", message="Research chat cleanup was not verified.",
                )))
        if not operation_account_matches(record):
            return domain_text(research_scope_failure(), "无法验证研究账号。")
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

    def _deep_research_transport_timeout_error() -> TextContent:
        return TextContent(
            type="text",
            text="Deep Research 连接等待超时。请保留原任务句柄并检查结果。",
        )

    def _deep_research_generic_error(e: BaseException) -> TextContent:
        return TextContent(
            type="text",
            text=f"❌ Deep Research 失败（{type(e).__name__}）。\n\n"
            "请确认：\n1. 您的账户是否有 AI Plus 订阅？\n"
            "2. 该功能在您所在的区域是否可用？"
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
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query must not be blank."),
                               "研究主题不能为空。")
        if (not background or wait_for_completion) and operation_id is not None:
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT,
                                                     "operation_id requires background execution."),
                               "同步研究不接受 operation_id。")
        if background and not wait_for_completion:
            from ..services.background import submit_research
            result = await submit_research(ResearchRequest(
                query=query, model=model, thinking_level=thinking_level,
                retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
                operation="gemini_deep_research", operation_id=operation_id,
            ))
            return domain_text(result, "研究任务已提交。" if result.ok else "研究任务提交失败。",
                               use_result_data=True)
        previous_owner = current_account_key()
        await initialize_client()
        owner = current_account_key()
        if not owner or (previous_owner is not None and not account_matches(previous_owner, owner)):
            return domain_text(research_scope_failure(), "无法验证研究账号。")
        client = get_gemini_client()
        if not account_matches(owner, current_account_key()):
            return domain_text(research_scope_failure(), "无法验证研究账号。")
        await cleanup_due_remote_chats(client)
        if not account_matches(owner, current_account_key()):
            return domain_text(research_scope_failure(), "无法验证研究账号。")
        model_name = resolve_model_name(model)
        research_model, model_note = _resolve_deep_research_transport_model(model, client)

        try:
            logger.info("正在启动 Deep Research")
            poll_interval = max(3, poll_interval_seconds)

            if _has_native_research_api(client):
                return await _run_native_deep_research(
                    client, query, model, model_name, research_model,
                    thinking_level, model_note, poll_interval,
                    wait_for_completion, retain_chat, delete_after_seconds,
                )
            return await _run_fallback_deep_research(
                client, query, model, model_name, thinking_level,
                model_note, retain_chat, delete_after_seconds,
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

    @mcp.tool(annotations=READS_PRIVATE_REMOTE)
    async def gemini_list_research_report_actions(
        chat_id: str | None = None,
        response_format: Literal["markdown", "json"] = "markdown",
        operation_id: str | None = None,
    ) -> list[TextContent]:
        """
        列出已完成 Deep Research 报告可用于“从报告创建”的动作。

        目前 Gemini Web 的 READ_CHAT 原始响应可稳定读取报告、来源和沉浸式报告 ID，
        但没有观测到网页下拉菜单的稳定私有 mutation RPC。因此这里返回 MCP 侧
        支持的等价创建动作，并标明 native_web_menu_observed=false。
        """
        source, unavailable = await resolve_research_report(
            chat_id=chat_id, operation_id=operation_id, client_provider=get_gemini_client,
            client_initializer=initialize_client, fetch_report=_fetch_deep_research_immersive_report,
        )
        if source is None:
            assert unavailable is not None
            return domain_text(unavailable,
                domain_failure_text(unavailable) if not unavailable.ok else
                f"❌ 未能在聊天 {chat_id} 中读取 Deep Research 沉浸式报告。" if chat_id else
                "原 operation_id 尚无可验证的本地报告；请先读取同一句柄的 gemini_get_operation_result。",
                use_result_data=True)
        if not source.account_matches():
            return domain_text(DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Report account changed."), "报告账号已更改。")
        try:
            payload = _research_report_actions_payload(source.output, source.chat_id)
        except (ValueError, TypeError, UnicodeError):
            failure: DomainResult[Any] = DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
                "The report content could not be interpreted for local derivatives.")
            return domain_text(failure, domain_failure_text(failure), use_result_data=True)
        if source.operation_id:
            payload.update(operation_id=source.operation_id, report_source="verified_local_artifact")
        result = DomainResult.success(payload, verification_status=(
            "research_artifact_verified" if source.operation_id else "research_document_readback"))
        if response_format == "json":
            return attach_domain_result([TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
                                        result, use_result_data=True)
        return domain_text(result, _format_research_report_actions(payload), use_result_data=True)

    @mcp.tool(annotations=MUTATES_LOCAL)
    async def gemini_create_from_research_report(
        chat_id: str | None = None,
        artifact_type: Literal[
            "webpage",
            "infographic",
            "quiz",
            "flashcards",
            "audio_overview",
            "custom_app",
        ] = "webpage",
        output_dir: str = "generated_media/research_artifacts",
        response_format: Literal["markdown", "json"] = "markdown",
        operation_id: str | None = None,
    ) -> list[TextContent]:
        """
        从已完成 Deep Research 报告创建后续产物。

        这是 MCP 侧对 Gemini Web 报告页“创建...”菜单的等价实现：读取报告正文
        和来源，生成本地 artifact。菜单项来自 2026-06-21 网页实测；它不会调用
        未稳定观测到的 Gemini 私有菜单 mutation。
        """
        source, unavailable = await resolve_research_report(
            chat_id=chat_id, operation_id=operation_id, client_provider=get_gemini_client,
            client_initializer=initialize_client, fetch_report=_fetch_deep_research_immersive_report,
        )
        if source is None:
            assert unavailable is not None
            return domain_text(
                unavailable,
                domain_failure_text(unavailable) if not unavailable.ok else
                f"❌ 未能在聊天 {chat_id} 中读取 Deep Research 沉浸式报告。" if chat_id else
                "原 operation_id 尚无可验证的本地报告；请先读取同一句柄的 gemini_get_operation_result。",
                use_result_data=True,
            )
        if not source.account_matches():
            return domain_text(DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Report account changed."), "报告账号已更改。")
        chat_id = source.chat_id
        try:
            artifact = _create_research_report_artifact(
                report_output=source.output,
                artifact_type=artifact_type,
                chat_id=chat_id,
                output_dir=output_dir,
            )
            if source.operation_id:
                artifact.update(operation_id=source.operation_id, report_source="verified_local_artifact")
            typed_artifact = _verify_research_derivative(artifact)
        except OSError as error:
            data = ArtifactResultData(
                state=ArtifactState.FAILED,
                request_model=artifact_type,
                effective_backend="MCP local renderer",
                observed_backend="filesystem",
                source_chat_id=chat_id,
                media_type="research_report",
            )
            result = artifact_save_failure_result(
                error,
                data,
                logger=logger,
                operation="gemini_create_from_research_report",
            )
            return domain_text(
                result,
                "❌ Research report artifact creation failed. Check the output directory and retry.",
                use_result_data=True,
            )
        except Exception as error:
            data = ArtifactResultData(
                state=ArtifactState.FAILED,
                request_model=artifact_type,
                effective_backend="MCP local renderer",
                source_chat_id=chat_id,
                media_type="research_report",
            )
            result = artifact_exception_result(
                error,
                data,
                logger=logger,
                operation="gemini_create_from_research_report",
            )
            return domain_text(
                result,
                "❌ Research report artifact creation failed. Inspect the diagnostic ID and retry.",
                use_result_data=True,
            )

        if not source.account_matches():
            return domain_text(DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Report account changed."), "报告账号已更改。")
        data = ArtifactResultData(
            state=typed_artifact.state,
            artifacts=(typed_artifact,),
            request_model=artifact_type,
            effective_backend="MCP local renderer",
            observed_backend="filesystem",
            source_chat_id=chat_id,
            media_type="research_report",
        )
        save_failures = ("post_write_verification",) if typed_artifact.state == ArtifactState.FAILED else ()
        result = artifact_result(data, save_failures=save_failures)
        if response_format == "json":
            return attach_domain_result(
                [TextContent(type="text", text=json.dumps(artifact, ensure_ascii=False, indent=2))],
                result,
                use_result_data=True,
            )
        text = _format_research_report_artifact(artifact)
        if typed_artifact.state == ArtifactState.FAILED:
            text = f"❌ Research report artifact could not be verified.\n\n{text}"
        content = append_artifact_block([TextContent(type="text", text=text)], data.artifacts)
        return attach_domain_result(content, result, use_result_data=True)


async def _save_and_present_research(
    store: OperationStore, operation_id: str, upstream: Any, query: str,
    model: str, research_model: Any, model_note: str, *, waited_for_completion: bool,
    worker_token: str,
) -> list[TextContent]:
    from ..services.operations import OperationService

    record = store.get(operation_id)
    if record is None:
        return domain_text(DomainResult.failure(DomainErrorCode.INTERNAL_ERROR,
            "Research metadata could not be read back."), "研究元数据尚未验证。")
    if not research_scope_current(store, record, worker_token):
        return domain_text(research_scope_failure(), "无法验证研究任务所有权。")
    if not research_response_matches_chat(upstream.final_output, record.upstream_chat_id or ""):
        return domain_text(_research_unknown_result(record.operation, operation_id, None,
            SimpleNamespace(cid=record.upstream_chat_id)), "研究报告身份无法验证。", use_result_data=True)
    result = await OperationService(store, get_gemini_client, initialize_client,
        finalize_remote_chat_cleanup, worker_token=worker_token).save_report(
            record, upstream.final_output.deep_research_document)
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
    can_continue: Callable[[], bool] = lambda: True,
):
    """Fallback for Gemini Web responses that omit research_id in the plan."""
    cid = getattr(chat, "cid", "") or getattr(plan, "cid", "")
    fetch = getattr(client, "fetch_latest_chat_response", None)
    if not cid or not callable(fetch):
        return SimpleNamespace(
            plan=plan, start_output=start_output, final_output=None, statuses=[],
            done=False, poll_count=0,
        )

    def matches(response: Any) -> bool:
        return _has_ready_research_report(response) and research_response_matches_chat(response, cid)

    checks = 0
    while True:
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed before report readback")
        latest_output = await fetch(cid, limit=100, match=matches)
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed during report readback")
        checks += 1
        if matches(latest_output):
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
    return getattr(document, "ready", False) is True and isinstance(content, str) and bool(content.strip())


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
        markdown=text,
        sources=sources,
        source_evidence="structured_source_observed",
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
