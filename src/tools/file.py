import asyncio
from dataclasses import dataclass, replace
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urlparse

from ..adapters.mcp_sdk import MCPServer, TextContent

from ..adapters import append_artifact_block, attach_domain_result, domain_text
from ..adapters.file_analysis_text import analysis_display, analysis_failure_text, analysis_warnings_text
from ..adapters.literal_text import literal_media_label
from ..adapters.reply_text import displayable_chat_id, render_reply_text
from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    get_gemini_client,
    initialize_client,
    finalize_remote_chat_cleanup_from_response,
    schedule_remote_chat_cleanup,
)
from gemini_web_core.constants import resolve_model_name
from gemini_web_core.domain.results import classify_exception
from ..domain import (
    Artifact,
    ArtifactKind,
    ArtifactResultData,
    ArtifactState,
    CleanupObservation,
    CleanupState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
)
from ..services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_from_remote,
    extract_response_artifacts,
    observed_backend_from_response,
    response_chat_id,
)
from ..services.attachment_observation import AttachmentObservation, invalidate_attachment_artifact
from ..services.file_analysis_projection import (
    AnalysisObservation, AnalysisPresentationChanged, AnalysisProjection, input_evidence,
    project_analysis, with_analysis_observation,
)
from ..services.reply_collection import ReplyCallbackSnapshots, ReplyIdentity, ReplyShapeChanged, ReplySnapshot
from ..services.source_evidence import ResponseEvidence, response_evidence
from ..services.understanding_evidence import is_utf8_text
from ..services.web_urls import is_http_url
from .annotations import MUTATES_REMOTE
from .utils import validate_local_file_path
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames

logger = logging.getLogger(__name__)


class _AnalysisAttachmentChanged(RuntimeError):
    """The input location no longer identifies the observed local file."""


class _AnalysisIdentityChanged(RuntimeError):
    """The request returned conflicting explicit conversation identities."""


class _AnalysisCleanupObserver:
    """Register only request-owned SDK identities without ending the request."""

    def __init__(self, *, owner: str, retain_chat: bool, delay: int | None, source: str):
        self.owner = owner
        self.retain_chat = retain_chat
        self.interrupted_delay = max(1800, delay or 0)
        self.source = source
        self.registered: set[str] = set()
        self.failed: set[str] = set()
        self.chat_id: str | None = None
        self.conflict = False
        self.identity = ReplyIdentity()
        self.reply_callbacks = ReplyCallbackSnapshots()

    def observe(self, value: Any, *, callback: bool = False) -> None:
        try:
            observed = ReplyIdentity.observed(value)
            self.identity = self.identity.merge(ReplyIdentity(observed.cid, observed.rid))
        except ReplyShapeChanged:
            self.conflict = True
            return
        if callback:
            self.reply_callbacks.observe(value)
        if self.conflict or not observed.cid:
            return
        cid = observed.cid
        self.chat_id = cid
        if cid in self.registered:
            return
        try:
            result = schedule_remote_chat_cleanup(
                cid, retain_chat=True,
                source=f"{self.source}:in_progress", _owner_account=self.owner,
            )
            if (not isinstance(result, CleanupObservation) or result.upstream_chat_id != cid
                    or result.state is not CleanupState.RETAINED):
                self.failed.add(cid)
                return
            self.failed.discard(cid)
            self.registered.add(cid)
        except Exception:
            self.failed.add(cid)

    def require_scope(self) -> None:
        if current_account_key() != self.owner:
            raise PermissionError("Conversation account changed")
        if self.conflict:
            raise _AnalysisIdentityChanged("Conflicting conversation identities")

    def finalization_target(self, response: Any) -> Any:
        self.require_scope()
        if self.chat_id and response_chat_id(response) != self.chat_id:
            return SimpleNamespace(cid=self.chat_id, metadata=[self.chat_id])
        return response

    def settle_interrupted(self, response: Any) -> None:
        if response is not None:
            self.observe(response)
        if self.retain_chat:
            return
        for cid in self.registered | self.failed:
            try:
                schedule_remote_chat_cleanup(
                    cid, delete_after_seconds=self.interrupted_delay,
                    source=f"{self.source}:interrupted", _owner_account=self.owner,
                )
            except Exception as error:
                logger.warning("Could not persist interrupted analysis cleanup error_type=%s", type(error).__name__)


async def _generate_analysis(client: Any, prompt: str, *, observer: _AnalysisCleanupObserver,
                             **kwargs: Any) -> Any:
    """Observe early SDK identities and preserve any CID if metadata rolls back."""
    factory = getattr(type(client), "create_cleanup_chat", None)
    chat = factory(client) if callable(factory) else None
    if chat is not None:
        kwargs["chat"] = chat
    observer.require_scope()
    try:
        with observe_cleanup_frames(lambda value: observer.observe(value, callback=True)):
            return await client.generate_content(prompt, timeout=0, **kwargs)
    finally:
        if chat is not None:
            observer.observe(chat)


def _validate_file_path(file_path: str) -> tuple[bool, str]:
    """验证文件路径安全性，防止路径遍历攻击。"""
    if not is_utf8_text(file_path):
        return False, "文件路径必须是有效 UTF-8 文本"
    valid, value = validate_local_file_path(file_path, preserve_whitespace=True)
    return valid, value


def _validate_url(url: str) -> tuple[bool, str]:
    """Use the same credential-free HTTP(S) policy as mixed-input analysis."""
    if not url:
        return False, "URL 不能为空"
    return (True, url) if is_utf8_text(url) and is_http_url(url) else (False, "URL 格式无效")


def _analysis_content(
    text: str,
    data: ArtifactResultData,
) -> list[TextContent]:
    content = [TextContent(type="text", text=text)]
    content = append_artifact_block(content, data.input_artifacts, heading="Input artifacts")
    return append_artifact_block(content, data.artifacts, heading="Output artifacts")


def _response_result_text(response: Any) -> str:
    """Render the same selected media observations as the typed result."""
    return render_reply_text(response, style="file")


@dataclass(frozen=True)
class _AnalysisContext:
    """Shared identity fields for the upload/URL analysis tools."""

    requested_model: str
    request_model: str
    effective_backend: str
    media_type: str
    operation: str
    source_artifact: Artifact


def _analysis_failure_response(error: Exception, context: _AnalysisContext, message: str,
                               observer: _AnalysisCleanupObserver | None = None) -> list[TextContent]:
    data = ArtifactResultData(
        state=ArtifactState.FAILED,
        input_artifacts=(context.source_artifact,),
        requested_model=context.requested_model,
        request_model=context.request_model,
        effective_backend=context.effective_backend,
        media_type=context.media_type,
    )
    result = artifact_exception_result(
        error,
        data,
        logger=logger,
        operation=context.operation,
    )
    result = _with_cleanup_registration_warning(result, None if isinstance(error, PermissionError) else observer)
    result = with_analysis_observation(result, AnalysisObservation(
        state="request_failed", input_evidence=input_evidence(context.source_artifact),
    ))
    content = _analysis_content(analysis_warnings_text(analysis_failure_text(message, result), result), data)
    return attach_domain_result(content, result, use_result_data=True)


def _with_cleanup_registration_warning(result: DomainResult[Any], observer: _AnalysisCleanupObserver | None,
                                       cleanup: Any = None) -> DomainResult[Any]:
    if observer is None:
        return result
    failed = set(observer.failed)
    if (isinstance(cleanup, CleanupObservation) and cleanup.upstream_chat_id
            and cleanup.state not in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}):
        failed.discard(cleanup.upstream_chat_id)
    if not failed:
        return result
    return replace(result, warnings=(*result.warnings, DomainWarning(
        code="cleanup_registration_unverified", message="A request-owned chat could not be registered for cleanup.",
    )), meta=replace(result.meta, details={**result.meta.details, "cleanup_registration_failed_chat_ids": tuple(sorted(failed))}))


def _invalid_analysis_input_response(
    error_message: str,
    suggested_action: str,
    requested_model: str,
    media_type: str,
) -> list[TextContent]:
    data = ArtifactResultData(
        state=ArtifactState.FAILED,
        requested_model=requested_model if is_utf8_text(requested_model) else None,
        media_type=media_type,
    )
    safe_message = literal_media_label(error_message, description=True)
    return domain_text(
        with_analysis_observation(DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            safe_message,
            data=data,
            suggested_action=suggested_action,
            verification_status="input_rejected",
        ), AnalysisObservation(state="input_rejected", input_evidence="input_rejected")),
        f"❌ {safe_message}",
        use_result_data=True,
    )


async def _init_analysis_client(initial_owner: str | None) -> tuple[Any, str]:
    """Initialization can replace the SDK client; bind before and after it."""
    try:
        await initialize_client()
    except Exception:
        if initial_owner is not None and current_account_key() != initial_owner:
            raise PermissionError("Conversation account changed") from None
        raise
    owner = current_account_key()
    if not owner or (initial_owner is not None and owner != initial_owner):
        raise PermissionError("Conversation account could not be verified")
    client = get_gemini_client()
    if current_account_key() != owner:
        raise PermissionError("Conversation account changed")
    await cleanup_due_remote_chats(client)
    if current_account_key() != owner:
        raise PermissionError("Conversation account changed")
    return client, owner


def _analysis_result(
    response: ReplySnapshot, context: _AnalysisContext, chat_id: str | None, *, evidence: ResponseEvidence,
) -> AnalysisProjection:
    observed_backend = observed_backend_from_response(response)
    source_artifact = replace(context.source_artifact, source_chat_id=chat_id, observed_backend=observed_backend)
    outputs = extract_response_artifacts(
        response, requested_backend=context.requested_model,
        request_model=context.request_model, effective_backend=context.effective_backend,
        observed_backend=observed_backend,
    )
    data = ArtifactResultData(
        state=ArtifactState.EMPTY,
        artifacts=tuple(replace(artifact, source_chat_id=chat_id) for artifact in outputs),
        input_artifacts=(source_artifact,),
        requested_model=context.requested_model, request_model=context.request_model,
        effective_backend=context.effective_backend, observed_backend=observed_backend,
        source_chat_id=chat_id, media_type=context.media_type,
    )
    return project_analysis(response, evidence, data)


def _valid_finalization(cleanup: Any, observer: _AnalysisCleanupObserver) -> bool:
    if not observer.chat_id:
        return isinstance(cleanup, CleanupObservation) and cleanup.state is CleanupState.NOT_APPLICABLE
    allowed = {CleanupState.RETAINED} if observer.retain_chat else {
        CleanupState.PENDING, CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED,
    }
    return (isinstance(cleanup, CleanupObservation) and cleanup.upstream_chat_id == observer.chat_id
            and cleanup.state in allowed)


async def _execute_analysis(
    context: _AnalysisContext, prompt: str, *, initial_owner: str | None, thinking_level: str,
    retain_chat: bool, delete_after_seconds: int | None,
    file_path: str | None = None, observation: AttachmentObservation | None = None,
) -> list[TextContent]:
    observer: _AnalysisCleanupObserver | None = None
    response = None
    cleanup_finalized = False
    timeout_message = ("❌ Error: 文件分析超时，请检查认证状态或稍后重试。" if file_path is not None
                       else "❌ Error: URL 分析超时，请稍后重试。")
    failure_message = ("❌ Error: 文件分析失败，请查看结构化错误详情。" if file_path is not None
                       else "❌ Error: URL 分析失败，请查看结构化错误详情。")
    try:
        client, owner = await _init_analysis_client(initial_owner)
        observer = _AnalysisCleanupObserver(owner=owner, retain_chat=retain_chat, delay=delete_after_seconds,
                                            source=context.operation)
        kwargs: dict[str, Any] = {"model": context.request_model, "thinking_level": thinking_level}
        if file_path is not None:
            # A path that disappeared or became empty during initialization
            # must not be submitted as a valid input.
            if observation is None or not observation.matches():
                raise _AnalysisAttachmentChanged()
            kwargs["files"] = [file_path]
        response = await _generate_analysis(client, prompt, observer=observer, **kwargs)
        observer.observe(response)
        observer.require_scope()
        try:
            reply = observer.reply_callbacks.delivered(response)
            observer.identity.merge(ReplyIdentity(reply.identity.cid, reply.rid))
        except ReplyShapeChanged as error:
            raise _AnalysisIdentityChanged("Invalid selected reply") from error
        if observation is not None and not observation.matches():
            raise _AnalysisAttachmentChanged()
        evidence = response_evidence((), reply)
        projected = _analysis_result(reply, context, observer.chat_id, evidence=evidence)
        # The original formatter remains the error/cancellation seam. A
        # pending or terminal notice never supplies its draft as answer text.
        body = _response_result_text(replace(reply, text=projected.answer))
        if displayable_chat_id(observer.chat_id) and response_chat_id(reply) != observer.chat_id:
            body += f"\n\nRemote chat ID: {observer.chat_id}"
        result_text, answer_offset = analysis_display(projected, body, file_path=file_path,
                                                      failure_message=failure_message)
        assert projected.result.data is not None
        content = _analysis_content(result_text, projected.result.data)
        result = projected.bind_visible_answer(content[0].text, answer_offset)
        assert result.data is not None
        observer.require_scope()

        if result.data.state is not ArtifactState.QUEUED:
            # Projection does not change finalization ownership or policy.
            # If only cleanup confirmation fails, retain the already observed
            # reply and let the existing interrupted policy settle its chat.
            try:
                cleanup = await finalize_remote_chat_cleanup_from_response(
                    observer.finalization_target(response), retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds, source=context.operation,
                    client=client, expected_account=owner,
                )
            except (OSError, RuntimeError) as error:
                observer.require_scope()
                if isinstance(error, PermissionError) or classify_exception(error).error_code not in {
                    DomainErrorCode.INTERNAL_ERROR.value, DomainErrorCode.NETWORK_ERROR.value,
                    DomainErrorCode.TIMED_OUT.value,
                }:
                    raise
                cleanup = None
            observer.require_scope()
            cleanup_finalized = _valid_finalization(cleanup, observer)
            if observation is not None and not observation.matches():
                raise _AnalysisAttachmentChanged()
            if not cleanup_finalized:
                # Never publish unrelated cleanup observations as this reply's.
                cleanup = CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=observer.chat_id,
                                             source=context.operation)
                result = replace(result, warnings=(*result.warnings, DomainWarning(
                    code="cleanup_finalization_unverified", message="Cleanup finalization was not verified.",
                )))
            result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
            result = _with_cleanup_registration_warning(result, observer, cleanup)
        else:
            result = _with_cleanup_registration_warning(result, observer)
        # Cleanup diagnostics arrive after the selected answer is composed.
        # Appending them does not invalidate its existing codepoint receipt.
        content[0] = content[0].model_copy(update={"text": analysis_warnings_text(content[0].text, result)})
        return attach_domain_result(content, result, use_result_data=True)
    except _AnalysisAttachmentChanged:
        data = ArtifactResultData(
            state=ArtifactState.FAILED, input_artifacts=(invalidate_attachment_artifact(context.source_artifact),),
            requested_model=context.requested_model, request_model=context.request_model,
            effective_backend=context.effective_backend, media_type=context.media_type,
        )
        result = DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED, "Local attachment identity changed; analysis association is unverified.",
            data=data, requested_backend=context.requested_model, effective_backend=context.effective_backend,
            verification_status="input_file_identity_changed",
        )
        result = with_analysis_observation(result, AnalysisObservation(
            state="unverified", input_evidence="input_identity_changed",
        ))
        return attach_domain_result(_analysis_content(analysis_failure_text(failure_message, result), data), result, use_result_data=True)
    except (_AnalysisIdentityChanged, AnalysisPresentationChanged) as error:
        data = ArtifactResultData(state=ArtifactState.FAILED, input_artifacts=(context.source_artifact,),
                                 requested_model=context.requested_model, request_model=context.request_model,
                                 effective_backend=context.effective_backend, media_type=context.media_type)
        result = DomainResult.failure(
            DomainErrorCode.UPSTREAM_CHANGED,
            "Selected reply could not be represented faithfully." if isinstance(error, AnalysisPresentationChanged)
            else "Gemini returned inconsistent reply identities.",
            data=data, requested_backend=context.requested_model, effective_backend=context.effective_backend,
            verification_status=("upstream_analysis_presentation_unverified" if isinstance(error, AnalysisPresentationChanged)
                                 else "upstream_response_identity_mismatch"),
        )
        result = with_analysis_observation(result, AnalysisObservation(
            state="unverified", input_evidence=input_evidence(context.source_artifact),
        ))
        return attach_domain_result(_analysis_content(analysis_failure_text(failure_message, result), data), result, use_result_data=True)
    except asyncio.TimeoutError as error:
        return _analysis_failure_response(error, context, timeout_message, observer)
    except Exception as error:
        classified_error = PermissionError("Conversation account changed") if (
            observer is not None and current_account_key() != observer.owner
        ) else error
        return _analysis_failure_response(classified_error, context, failure_message, observer)
    finally:
        if observer is not None and not cleanup_finalized:
            observer.settle_interrupted(response)


def _url_analysis_prompt(analysis_prompt: Optional[str], valid_url: str) -> str:
    if analysis_prompt and analysis_prompt.strip():
        return (
            f"{analysis_prompt}\n\n"
            f"URL: {valid_url}\n"
            "Use the URL above as the content source for your answer."
        )
    return f"Please analyze the content at this URL: {valid_url}"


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
        initial_owner = current_account_key()
        if any(value is not None and not is_utf8_text(value) for value in (analysis_prompt, model, thinking_level)):
            return _invalid_analysis_input_response(
                "Analysis arguments must be valid UTF-8 text.", "Provide valid Unicode input.",
                requested_model=model, media_type="file_analysis",
            )
        is_safe, safe_path_or_error = _validate_file_path(file_path)
        if not is_safe:
            return _invalid_analysis_input_response(
                safe_path_or_error, "Provide an existing file inside an allowed directory.",
                requested_model=model, media_type="file_analysis",
            )
        safe_path = safe_path_or_error
        model_name = resolve_model_name(model)
        try:
            observation = AttachmentObservation.observe(safe_path)
            source_artifact = artifact_from_local_path(
                ArtifactKind.FILE, safe_path, title=Path(safe_path).name,
                requested_backend=model, request_model=model_name, effective_backend=model_name,
            )
        except (OSError, ValueError):
            return _invalid_analysis_input_response(
                "Local analysis input is empty or unavailable.", "Provide a nonempty existing file.",
                requested_model=model, media_type="file_analysis",
            )
        if (source_artifact.state is not ArtifactState.LOCAL or source_artifact.size_bytes != observation.size
                or not observation.matches()):
            return _invalid_analysis_input_response(
                "Local analysis input is empty or unavailable.", "Provide a nonempty existing file.",
                requested_model=model, media_type="file_analysis",
            )
        context = _AnalysisContext(model, model_name, model_name, "file_analysis", "gemini_upload_file", source_artifact)
        prompt = (analysis_prompt if analysis_prompt and analysis_prompt.strip()
                  else "Please analyze this file and tell me what you see.")
        return await _execute_analysis(context, prompt, initial_owner=initial_owner, thinking_level=thinking_level,
                                       retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
                                       file_path=safe_path, observation=observation)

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
        initial_owner = current_account_key()
        if any(value is not None and not is_utf8_text(value) for value in (analysis_prompt, model, thinking_level)):
            return _invalid_analysis_input_response(
                "Analysis arguments must be valid UTF-8 text.", "Provide valid Unicode input.",
                requested_model=model, media_type="url_analysis",
            )
        is_valid, valid_url_or_error = _validate_url(url)
        if not is_valid:
            return _invalid_analysis_input_response(
                valid_url_or_error, "Provide an absolute URL with a scheme and host.",
                requested_model=model, media_type="url_analysis",
            )
        valid_url = valid_url_or_error
        model_name = resolve_model_name(model)
        source_artifact = artifact_from_remote(
            ArtifactKind.WEBPAGE, valid_url, title=urlparse(valid_url).netloc,
            requested_backend=model, request_model=model_name, effective_backend=model_name,
            verification_method="input_uri_provided",
        )
        context = _AnalysisContext(model, model_name, model_name, "url_analysis", "gemini_analyze_url", source_artifact)
        return await _execute_analysis(context, _url_analysis_prompt(analysis_prompt, valid_url),
                                       initial_owner=initial_owner, thinking_level=thinking_level,
                                       retain_chat=retain_chat, delete_after_seconds=delete_after_seconds)
