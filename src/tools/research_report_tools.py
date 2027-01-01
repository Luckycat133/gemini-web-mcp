"""Research report derivative action MCP tools for src.tools.research."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from ..adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import (
    ArtifactResultData,
    ArtifactState,
    DomainErrorCode,
    DomainResult,
)
from ..services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    artifact_save_failure_result,
)
from .annotations import MUTATES_LOCAL, READS_PRIVATE_REMOTE
from .research_native import _r

logger = logging.getLogger(__name__)


async def _resolve_report_or_error(
    chat_id: str | None,
    operation_id: str | None,
) -> tuple[Any | None, list[TextContent] | None]:
    facade = _r()
    source, unavailable = await facade.resolve_research_report(
        chat_id=chat_id,
        operation_id=operation_id,
        client_provider=facade.get_gemini_client,
        client_initializer=facade.initialize_client,
        fetch_report=facade._fetch_deep_research_immersive_report,
    )
    if source is None:
        assert unavailable is not None
        return None, domain_text(
            unavailable,
            domain_failure_text(unavailable)
            if not unavailable.ok
            else f"❌ 未能在聊天 {chat_id} 中读取 Deep Research 沉浸式报告。"
            if chat_id
            else "原 operation_id 尚无可验证的本地报告；请先读取同一句柄的 gemini_get_operation_result。",
            use_result_data=True,
        )
    if not source.account_matches():
        return None, domain_text(
            DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
            "报告账号已更改。",
        )
    return source, None


def _register_research_report_tools(mcp: MCPServer) -> None:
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
        facade = _r()
        source, error_content = await _resolve_report_or_error(chat_id, operation_id)
        if error_content is not None:
            return error_content
        assert source is not None
        payload = facade._research_report_actions_payload(source.output, source.chat_id)
        if source.operation_id:
            payload.update(operation_id=source.operation_id, report_source="verified_local_artifact")
        result = DomainResult.success(
            payload,
            verification_status=(
                "research_artifact_verified" if source.operation_id else "research_document_readback"
            ),
        )
        if response_format == "json":
            return attach_domain_result(
                [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
                result,
                use_result_data=True,
            )
        return domain_text(result, facade._format_research_report_actions(payload), use_result_data=True)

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
        facade = _r()
        source, error_content = await _resolve_report_or_error(chat_id, operation_id)
        if error_content is not None:
            return error_content
        assert source is not None
        chat_id = source.chat_id
        try:
            artifact = facade._create_research_report_artifact(
                report_output=source.output,
                artifact_type=artifact_type,
                chat_id=chat_id,
                output_dir=output_dir,
            )
            if source.operation_id:
                artifact.update(operation_id=source.operation_id, report_source="verified_local_artifact")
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
            return domain_text(
                DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
                "报告账号已更改。",
            )
        typed_artifact = artifact_from_local_path(
            facade._research_artifact_kind(artifact["path"]),
            artifact["path"],
            title=artifact["title"],
            source_chat_id=chat_id,
            request_model=artifact_type,
            effective_backend="MCP local renderer",
            observed_backend="filesystem",
        )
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
        text = facade._format_research_report_artifact(artifact)
        if typed_artifact.state == ArtifactState.FAILED:
            text = f"❌ Research report artifact could not be verified.\n\n{text}"
        content = append_artifact_block([TextContent(type="text", text=text)], data.artifacts)
        return attach_domain_result(content, result, use_result_data=True)
