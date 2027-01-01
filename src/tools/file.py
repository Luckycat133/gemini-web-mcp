"""File upload and URL analysis MCP tools."""

import asyncio
from dataclasses import replace
import logging
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats as cleanup_due_remote_chats,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client as get_gemini_client,
    initialize_client as initialize_client,
    schedule_remote_chat_cleanup as schedule_remote_chat_cleanup,
)
from gemini_web_core.constants import resolve_model_name
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames as observe_cleanup_frames

from ..adapters import append_artifact_block as append_artifact_block, attach_domain_result, domain_text as domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import (
    Artifact as Artifact,
    ArtifactKind,
    ArtifactResultData as ArtifactResultData,
    ArtifactState as ArtifactState,
    CleanupObservation as CleanupObservation,
    CleanupState as CleanupState,
    DomainErrorCode as DomainErrorCode,
    DomainResult as DomainResult,
    DomainWarning as DomainWarning,
)
from ..services import (
    artifact_exception_result as artifact_exception_result,
    artifact_from_local_path,
    artifact_from_remote,
    artifact_result as artifact_result,
    classify_artifact_state as classify_artifact_state,
    extract_response_artifacts as extract_response_artifacts,
    observed_backend_from_response,
    response_chat_id,
)
from .annotations import MUTATES_REMOTE
from .file_helpers import (  # noqa: F401
    _AnalysisCleanupObserver as _AnalysisCleanupObserver,
    _AnalysisContext as _AnalysisContext,
    _analysis_content as _analysis_content,
    _analysis_failure_response as _analysis_failure_response,
    _analysis_state as _analysis_state,
    _analysis_success_result as _analysis_success_result,
    _generate_analysis as _generate_analysis,
    _init_analysis_client as _init_analysis_client,
    _invalid_analysis_input_response as _invalid_analysis_input_response,
    _response_result_text as _response_result_text,
    _url_analysis_prompt as _url_analysis_prompt,
    _validate_file_path as _validate_file_path,
    _validate_url as _validate_url,
    _with_cleanup_registration_warning as _with_cleanup_registration_warning,
)
from .utils import validate_local_file_path as validate_local_file_path

logger = logging.getLogger(__name__)


def register_file_tools(mcp: MCPServer) -> None:
    """Register all file and URL related MCP tools.

    Args:
        mcp: MCPServer instance
    """

    @mcp.tool(annotations=MUTATES_REMOTE)
    async def gemini_upload_file(
        file_path: str,
        analysis_prompt: Optional[str] = None,
        model: str = "flash",
        thinking_level: str = "standard",
        retain_chat: bool = False,
        delete_after_seconds: Optional[int] = None,
    ) -> list[TextContent]:
        """上传文件供 Gemini 分析。

        支持: 图片、PDF、文档等。

        Args:
            file_path: 文件路径
            analysis_prompt: 可选分析提示词
            model: 模型选择 (flash-lite/flash/pro; fast/thinking 为兼容别名)
        """
        is_safe, safe_path_or_error = _validate_file_path(file_path)
        if not is_safe:
            return _invalid_analysis_input_response(
                safe_path_or_error,
                "Provide an existing file inside an allowed directory.",
                requested_model=model,
                media_type="file_analysis",
            )
        safe_file_path = safe_path_or_error

        model_name = resolve_model_name(model)
        source_artifact = artifact_from_local_path(
            ArtifactKind.FILE,
            safe_file_path,
            title=Path(safe_file_path).name,
            requested_backend=model,
            request_model=model_name,
            effective_backend=model_name,
        )
        context = _AnalysisContext(
            requested_model=model,
            request_model=model_name,
            effective_backend=model_name,
            media_type="file_analysis",
            operation="gemini_upload_file",
            source_artifact=source_artifact,
        )

        logger.info(f"上传文件: {safe_file_path}")

        response = None
        cleanup_finalized = False
        observer: _AnalysisCleanupObserver | None = None
        try:
            client = await _init_analysis_client()
            owner = current_account_key()
            if not owner:
                raise PermissionError("Conversation account could not be verified")
            observer = _AnalysisCleanupObserver(
                owner=owner,
                retain_chat=retain_chat,
                delay=delete_after_seconds,
                source="gemini_upload_file",
            )
            prompt = analysis_prompt or "Please analyze this file and tell me what you see."

            response = await _generate_analysis(
                client,
                prompt,
                observer=observer,
                files=[safe_file_path],
                model=model_name,
                thinking_level=thinking_level,
            )
            observer.observe(response)
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")

            result_text = _response_result_text(response)
            source_artifact = artifact_from_local_path(
                ArtifactKind.FILE,
                safe_file_path,
                title=Path(safe_file_path).name,
                source_chat_id=response_chat_id(response),
                requested_backend=model,
                request_model=model_name,
                effective_backend=model_name,
                observed_backend=observed_backend_from_response(response),
            )
            data, result = _analysis_success_result(response, source_artifact, model, model_name, "file_analysis")
            content = _analysis_content(
                f"✅ Successfully analyzed {Path(safe_file_path).name}\n\n{result_text}",
                data,
            )
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")
            cleanup = await finalize_remote_chat_cleanup_from_response(
                response,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source="gemini_upload_file",
            )
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")
            result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
            result = _with_cleanup_registration_warning(result, observer, cleanup)
            finalized = attach_domain_result(content, result, use_result_data=True)
            cleanup_finalized = True
            return finalized
        except asyncio.TimeoutError as error:
            return _analysis_failure_response(error, context, "❌ Error: 文件分析超时，请检查认证状态或稍后重试。", observer)
        except Exception as e:
            return _analysis_failure_response(e, context, "❌ Error: 文件分析失败，请查看结构化错误详情。", observer)
        finally:
            if observer is not None and not cleanup_finalized:
                observer.settle_interrupted(response)

    @mcp.tool(annotations=MUTATES_REMOTE)
    async def gemini_analyze_url(
        url: str,
        analysis_prompt: Optional[str] = None,
        model: str = "flash",
        thinking_level: str = "standard",
        retain_chat: bool = False,
        delete_after_seconds: Optional[int] = None,
    ) -> list[TextContent]:
        """分析 URL 内容。

        支持: YouTube 视频、网页等。

        Args:
            url: 网址
            analysis_prompt: 可选分析提示词
            model: 模型选择
        """
        is_valid, valid_url_or_error = _validate_url(url)
        if not is_valid:
            return _invalid_analysis_input_response(
                valid_url_or_error,
                "Provide an absolute URL with a scheme and host.",
                requested_model=model,
                media_type="url_analysis",
            )
        valid_url = valid_url_or_error

        model_name = resolve_model_name(model)
        source_artifact = artifact_from_remote(
            ArtifactKind.WEBPAGE,
            valid_url,
            title=urlparse(valid_url).netloc,
            requested_backend=model,
            request_model=model_name,
            effective_backend=model_name,
            verification_method="input_uri_provided",
        )
        context = _AnalysisContext(
            requested_model=model,
            request_model=model_name,
            effective_backend=model_name,
            media_type="url_analysis",
            operation="gemini_analyze_url",
            source_artifact=source_artifact,
        )

        prompt = _url_analysis_prompt(analysis_prompt, valid_url)

        logger.info("开始 URL 分析")

        response = None
        cleanup_finalized = False
        observer: _AnalysisCleanupObserver | None = None
        try:
            client = await _init_analysis_client()
            owner = current_account_key()
            if not owner:
                raise PermissionError("Conversation account could not be verified")
            observer = _AnalysisCleanupObserver(
                owner=owner,
                retain_chat=retain_chat,
                delay=delete_after_seconds,
                source="gemini_analyze_url",
            )
            response = await _generate_analysis(
                client,
                prompt,
                observer=observer,
                model=model_name,
                thinking_level=thinking_level,
            )
            observer.observe(response)
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")

            result_text = _response_result_text(response)
            source_artifact = artifact_from_remote(
                ArtifactKind.WEBPAGE,
                valid_url,
                title=urlparse(valid_url).netloc,
                source_chat_id=response_chat_id(response),
                requested_backend=model,
                request_model=model_name,
                effective_backend=model_name,
                observed_backend=observed_backend_from_response(response),
                verification_method="input_uri_provided",
            )
            data, result = _analysis_success_result(response, source_artifact, model, model_name, "url_analysis")
            content = _analysis_content(result_text, data)
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")
            cleanup = await finalize_remote_chat_cleanup_from_response(
                response,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source="gemini_analyze_url",
            )
            if current_account_key() != owner:
                raise PermissionError("Conversation account changed")
            result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
            result = _with_cleanup_registration_warning(result, observer, cleanup)
            finalized = attach_domain_result(content, result, use_result_data=True)
            cleanup_finalized = True
            return finalized
        except asyncio.TimeoutError as error:
            return _analysis_failure_response(error, context, "❌ Error: URL 分析超时，请稍后重试。", observer)
        except Exception as e:
            return _analysis_failure_response(e, context, "❌ Error: URL 分析失败，请查看结构化错误详情。", observer)
        finally:
            if observer is not None and not cleanup_finalized:
                observer.settle_interrupted(response)
