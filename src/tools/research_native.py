"""Native Deep Research start/wait execution flow for src.tools.research."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import importlib
import sys
from types import SimpleNamespace
from typing import Any

from ..adapters import attach_domain_result, domain_text
from ..adapters.mcp_sdk import TextContent
from ..domain import (
    DomainErrorCode,
    DomainResult,
    OperationState,
)
from ..services.research import (
    ResearchRequest,
    _failure_from_exception as _research_failure_from_exception,
    make_research_cleanup_checkpoints,
    operation_state_from_upstream as _operation_state_from_upstream,
    research_chat_id as _research_chat_id,
    research_domain_result as _research_domain_result,
    research_operation_data as _research_operation_data,
    research_start_outcome_unknown as _research_start_outcome_unknown,
    research_timed_out_result as _research_timed_out_result,
    research_unknown_result as _research_unknown_result,
)


def _r() -> Any:
    mod = sys.modules.get("src.tools.research")
    return mod if mod is not None else importlib.import_module("src.tools.research")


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
        "2. 该功能在您所在的区域是否可用？",
    )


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
    facade = _r()
    operation_id = facade.new_operation_id()
    store = facade.OperationStore()
    store.create(
        operation_id,
        "gemini_deep_research",
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        requested_model=model,
        thinking_level=thinking_level,
    )
    record = store.get(operation_id)
    if record is None or not facade.operation_account_matches(record):
        return domain_text(
            DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
            ),
            "无法验证研究账号。",
        )

    checkpoints = make_research_cleanup_checkpoints(
        store,
        record,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source="gemini_deep_research",
        schedule_chat_cleanup=facade.schedule_remote_chat_cleanup,
    )

    start = await facade._run_deep_research_start_phase(
        client,
        query=query,
        requested_model=model,
        resolved_model=model_name,
        research_model=research_model,
        model_note=model_note,
        thinking_level=thinking_level,
        operation="gemini_deep_research",
        operation_id=operation_id,
        schedule_chat_cleanup=facade.schedule_remote_chat_cleanup,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        cleanup_source="gemini_deep_research",
        checkpoint=checkpoints.checkpoint,
        late_checkpoint=checkpoints.late_checkpoint,
        early_checkpoint=checkpoints.early_checkpoint,
        claim_confirmation=lambda: (
            facade.operation_account_matches(record)
            and store.claim_research_confirmation(operation_id, expected_phase="plan_created")
        ),
    )
    if not facade.operation_account_matches(record):
        result = _research_unknown_result("gemini_deep_research", operation_id, start.plan, start.chat)
        return domain_text(result, "研究账号已更改；原任务状态尚未确认。", use_result_data=True)
    if start.timed_out is not None:
        timeout_data = start.timed_out.data
        store.update(
            operation_id,
            state="timed_out",
            phase="plan_outcome_unverified" if start.failure_phase == "plan" else "start_returned",
            upstream_chat_id=timeout_data.upstream_chat_id if timeout_data else None,
            upstream_operation_id=timeout_data.upstream_operation_id if timeout_data else None,
            verification_status="completion_not_observed",
        )
        return domain_text(
            start.timed_out,
            _deep_research_transport_timeout_error().text,
            use_result_data=True,
        )
    if start.error is not None:
        cid = _research_chat_id(plan=start.plan, chat=start.chat, response=start.start_output)
        if _research_start_outcome_unknown(start):
            phase = "plan_outcome_unverified" if start.failure_phase == "plan" else "start_returned"
            store.update(
                operation_id,
                state="partial",
                phase=phase,
                upstream_chat_id=cid,
                verification_status="start_outcome_unverified",
            )
            result = _research_unknown_result("gemini_deep_research", operation_id, start.plan, start.chat)
            return domain_text(
                result,
                "研究请求结果尚未确认；请保留句柄并稍后检查，勿重复启动。",
                use_result_data=True,
            )
        store.update(
            operation_id,
            state="failed",
            phase="start_returned",
            upstream_chat_id=cid,
            verification_status="start_failed",
        )
        if not start.start_attempted and not retain_chat:
            store.release_cleanup(operation_id)
            if cid:
                await facade._finalize_remote_chat_cleanup(
                    cid,
                    retain_chat=False,
                    delete_after_seconds=delete_after_seconds,
                    source="gemini_deep_research",
                )
        failure = _research_failure_from_exception(
            start.error,
            ResearchRequest(query=query, operation="gemini_deep_research"),
            operation_id=operation_id,
            plan=start.plan,
            chat=start.chat,
            failure_phase=start.failure_phase,
        )
        return domain_text(failure, _deep_research_generic_error(start.error).text, use_result_data=True)
    chat, plan, start_output = start.chat, start.plan, start.start_output

    if not wait_for_completion:
        state = (
            OperationState.COMPLETED
            if facade._has_ready_research_report(start_output)
            else _operation_state_from_upstream(getattr(start_output, "state", None))
        )
        if state is OperationState.COMPLETED and not facade._has_ready_research_report(start_output):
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
        store.update(
            operation_id,
            state=state.value,
            phase="start_returned",
            upstream_chat_id=data.upstream_chat_id,
            upstream_operation_id=data.upstream_operation_id,
            verification_status="start_outcome_observed",
        )
        if state is OperationState.COMPLETED:
            return list(
                await facade._save_and_present_research(
                    store,
                    operation_id,
                    upstream_result,
                    query,
                    model,
                    research_model,
                    model_note,
                    waited_for_completion=False,
                )
            )
        if state in {OperationState.FAILED, OperationState.CANCELLED} and not retain_chat:
            store.release_cleanup(operation_id)
            if data.upstream_chat_id:
                cleanup = await facade._finalize_remote_chat_cleanup(
                    data.upstream_chat_id,
                    retain_chat=False,
                    delete_after_seconds=delete_after_seconds,
                    source="gemini_deep_research",
                )
                if cleanup is not None:
                    store.update_cleanup(operation_id, cleanup.state.value)
                    data = replace(data, cleanup=cleanup)
        operation_result = _research_domain_result(data)
        content = facade._format_deep_research_result(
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
        if facade._has_ready_research_report(start_output):
            upstream_result = SimpleNamespace(
                plan=plan,
                start_output=start_output,
                final_output=start_output,
                statuses=[],
                done=True,
                poll_count=0,
            )
        elif getattr(plan, "research_id", None):
            upstream_result = await client.wait_for_deep_research(
                plan,
                poll_interval=poll_interval,
                timeout=float("inf"),
            )
        else:
            upstream_result = await facade._wait_for_deep_research_by_chat(
                client=client,
                plan=plan,
                chat=chat,
                start_output=start_output,
                poll_interval=poll_interval,
            )
    except asyncio.TimeoutError:
        store.update(
            operation_id,
            state="timed_out",
            phase="report_wait_timed_out",
            verification_status="completion_not_observed",
        )
        return domain_text(
            _research_timed_out_result(operation_id=operation_id, plan=plan, chat=chat, start_output=start_output),
            _deep_research_transport_timeout_error().text,
            use_result_data=True,
        )
    if not facade.operation_account_matches(record):
        result = _research_unknown_result("gemini_deep_research", operation_id, plan, chat)
        return domain_text(result, "研究账号已更改；原任务状态尚未确认。", use_result_data=True)
    upstream_result.start_output = start_output
    report_ready = facade._has_ready_research_report(getattr(upstream_result, "final_output", None))
    state = OperationState.COMPLETED if report_ready else OperationState.PARTIAL
    # Rendering must follow the same document evidence as the typed result.
    upstream_result.done = report_ready
    data = _research_operation_data(
        state,
        operation_id=operation_id,
        plan=plan,
        chat=chat,
        upstream_result=upstream_result,
    )
    store.update(
        operation_id,
        state=state.value,
        phase="report_readback",
        upstream_chat_id=data.upstream_chat_id,
        upstream_operation_id=data.upstream_operation_id,
        verification_status="report_observed" if data.report_available else "report_not_observed",
    )
    if data.report_available:
        return list(
            await facade._save_and_present_research(
                store,
                operation_id,
                upstream_result,
                query,
                model,
                research_model,
                model_note,
                waited_for_completion=True,
            )
        )
    operation_result = _research_domain_result(data)
    content = facade._format_deep_research_result(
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
