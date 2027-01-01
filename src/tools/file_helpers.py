"""Validation, cleanup observation, and result helpers for file and URL analysis tools."""

from __future__ import annotations

from dataclasses import dataclass, replace
import importlib
import logging
import sys
from typing import Any, Optional

from ..adapters import append_artifact_block, attach_domain_result, domain_text
from ..adapters.mcp_sdk import TextContent
from ..domain import (
    Artifact,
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
    artifact_result,
    classify_artifact_state,
    extract_response_artifacts,
    observed_backend_from_response,
    response_chat_id,
)

logger = logging.getLogger(__name__)


def _f() -> Any:
    mod = sys.modules.get("src.tools.file")
    return mod if mod is not None else importlib.import_module("src.tools.file")


class _AnalysisCleanupObserver:
    """Register only request-owned SDK identities without ending the request."""

    def __init__(self, *, owner: str, retain_chat: bool, delay: int | None, source: str):
        self.owner = owner
        self.retain_chat = retain_chat
        self.interrupted_delay = max(1800, delay or 0)
        self.source = source
        self.registered: set[str] = set()
        self.failed: set[str] = set()

    def observe(self, value: Any) -> None:
        cid = response_chat_id(value)
        if not cid or cid in self.registered:
            return
        try:
            result = _f().schedule_remote_chat_cleanup(
                cid,
                retain_chat=True,
                source=f"{self.source}:in_progress",
                _owner_account=self.owner,
            )
            if not isinstance(result, CleanupObservation) or result.state in {
                CleanupState.FAILED,
                CleanupState.INVALID_ID,
                CleanupState.NOT_APPLICABLE,
            }:
                self.failed.add(cid)
                return
            self.failed.discard(cid)
            self.registered.add(cid)
        except Exception:
            self.failed.add(cid)

    def settle_interrupted(self, response: Any) -> None:
        if response is not None:
            self.observe(response)
        if self.retain_chat:
            return
        for cid in self.registered | self.failed:
            try:
                _f().schedule_remote_chat_cleanup(
                    cid,
                    delete_after_seconds=self.interrupted_delay,
                    source=f"{self.source}:interrupted",
                    _owner_account=self.owner,
                )
            except Exception as error:
                logger.warning("Could not persist interrupted analysis cleanup error_type=%s", type(error).__name__)


async def _generate_analysis(
    client: Any,
    prompt: str,
    *,
    observer: _AnalysisCleanupObserver,
    **kwargs: Any,
) -> Any:
    """Observe early SDK identities and preserve any CID if metadata rolls back."""
    factory = getattr(type(client), "create_cleanup_chat", None)
    chat = factory(client) if callable(factory) else None
    if chat is not None:
        kwargs["chat"] = chat
    try:
        with _f().observe_cleanup_frames(observer.observe):
            return await client.generate_content(prompt, timeout=0, **kwargs)
    finally:
        if chat is not None:
            observer.observe(chat)


def _validate_file_path(file_path: str) -> tuple[bool, str]:
    """验证文件路径安全性，防止路径遍历攻击。"""
    result: tuple[bool, str] = _f().validate_local_file_path(file_path)
    return result


def _validate_url(url: str) -> tuple[bool, str]:
    """验证 URL 格式是否正确。

    Args:
        url: 要验证的 URL

    Returns:
        (is_valid, message): 是否有效及原因
    """
    if not url:
        return False, "URL 不能为空"

    try:
        result = _f().urlparse(url)
        if (
            result.scheme.lower() not in {"http", "https"}
            or not result.hostname
            or result.username is not None
            or result.password is not None
        ):
            return False, "URL 格式无效"
        _ = result.port

        return True, url
    except ValueError:
        return False, "URL 格式无效"


def _analysis_state(response: Any, outputs: tuple[Artifact, ...], source: Artifact) -> ArtifactState:
    state = classify_artifact_state(response, outputs)
    return source.state if state == ArtifactState.EMPTY else state


def _analysis_content(
    text: str,
    data: ArtifactResultData,
) -> list[TextContent]:
    content = [TextContent(type="text", text=text)]
    content = append_artifact_block(content, data.input_artifacts, heading="Input artifacts")
    return append_artifact_block(content, data.artifacts, heading="Output artifacts")


def _response_result_text(response: Any) -> str:
    """Assemble the shared text body: upstream text plus images and chat id."""
    result_text: str = response.text
    if response.images:
        result_text += "\n\n📷 Images in response:\n"
        for i, img in enumerate(response.images, 1):
            img_info = f"{i}. {img.title or 'Untitled image'}"
            if hasattr(img, "url"):
                img_info += f": {img.url}"
            result_text += f"\n{img_info}"
    remote_chat_id = response_chat_id(response)
    if remote_chat_id:
        result_text += f"\n\nRemote chat ID: {remote_chat_id}"
    return result_text


@dataclass(frozen=True)
class _AnalysisContext:
    """Shared identity fields for the upload/URL analysis tools."""

    requested_model: str
    request_model: str
    effective_backend: str
    media_type: str
    operation: str
    source_artifact: Artifact


def _with_cleanup_registration_warning(
    result: DomainResult[Any],
    observer: _AnalysisCleanupObserver | None,
    cleanup: Any = None,
) -> DomainResult[Any]:
    if observer is None:
        return result
    failed = set(observer.failed)
    if (
        isinstance(cleanup, CleanupObservation)
        and cleanup.upstream_chat_id
        and cleanup.state not in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}
    ):
        failed.discard(cleanup.upstream_chat_id)
    if not failed:
        return result
    return replace(
        result,
        warnings=(
            *result.warnings,
            DomainWarning(
                code="cleanup_registration_unverified",
                message="A request-owned chat could not be registered for cleanup.",
            ),
        ),
        meta=replace(
            result.meta,
            details={**result.meta.details, "cleanup_registration_failed_chat_ids": tuple(sorted(failed))},
        ),
    )


def _analysis_failure_response(
    error: Exception,
    context: _AnalysisContext,
    message: str,
    observer: _AnalysisCleanupObserver | None = None,
) -> list[TextContent]:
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
    result = _with_cleanup_registration_warning(result, observer)
    return attach_domain_result(
        [TextContent(type="text", text=message)],
        result,
        use_result_data=True,
    )


def _invalid_analysis_input_response(
    error_message: str,
    suggested_action: str,
    requested_model: str,
    media_type: str,
) -> list[TextContent]:
    data = ArtifactResultData(
        state=ArtifactState.FAILED,
        requested_model=requested_model,
        media_type=media_type,
    )
    return domain_text(
        DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            error_message,
            data=data,
            suggested_action=suggested_action,
            verification_status="input_rejected",
        ),
        f"❌ {error_message}",
        use_result_data=True,
    )


async def _init_analysis_client() -> Any:
    facade = _f()
    client = facade.get_gemini_client()
    await facade.initialize_client()
    await facade.cleanup_due_remote_chats(client)
    return client


def _analysis_success_result(
    response: Any,
    source_artifact: Artifact,
    model: str,
    model_name: str,
    media_type: str,
) -> tuple[ArtifactResultData, Any]:
    observed_backend = observed_backend_from_response(response)
    outputs = extract_response_artifacts(
        response,
        requested_backend=model,
        request_model=model_name,
        effective_backend=model_name,
        observed_backend=observed_backend,
    )
    data = ArtifactResultData(
        state=_analysis_state(response, outputs, source_artifact),
        artifacts=outputs,
        input_artifacts=(source_artifact,),
        requested_model=model,
        request_model=model_name,
        effective_backend=model_name,
        observed_backend=observed_backend,
        source_chat_id=response_chat_id(response),
        media_type=media_type,
    )
    return data, artifact_result(data)


def _url_analysis_prompt(analysis_prompt: Optional[str], valid_url: str) -> str:
    if analysis_prompt:
        return (
            f"{analysis_prompt}\n\n"
            f"URL: {valid_url}\n"
            "Use the URL above as the content source for your answer."
        )
    return f"Please analyze the content at this URL: {valid_url}"
