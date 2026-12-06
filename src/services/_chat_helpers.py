"""Request preparation, cleanup policy, and reply helpers for _chat_service_cls()."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, cast

from ..domain import (
    CleanupObservation,
    CleanupState,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    SessionLifecycleState,
    StreamCollectionMetadata,
    cleanup_observation_for_policy,
    is_valid_remote_chat_id,
)
from ..session_manager import SessionData, SessionOperationResult
from ..infrastructure.account_identity import current_account_key
from ..constants import DEFAULT_SESSION_MAX_AGE_SECONDS, is_generation_failure_reply
from .artifacts import extract_response_artifacts
from .cleanup_scope import observe_cleanup_frames
from .deadlines import await_before_deadline
from .streams import StreamTextAccumulator
from .model_policy import ModelSelection, model_policy_scope, model_selection_from_response



from ._chat_models import *



def _chat_service_cls():
    from .chat import ChatService
    return ChatService

class _ChatHelpersMixin:
    async def _prepare_client(self) -> Any:
        client = self._dependencies.client_provider()
        try:
            await self._dependencies.client_initializer()
        except Exception as error:
            from .resilience import is_transient_error, try_auto_refresh_auth

            if is_transient_error(error):
                await asyncio.sleep(0.5)
                client = self._dependencies.client_provider()
                await self._dependencies.client_initializer()
            elif not await try_auto_refresh_auth(error):
                raise
            else:
                client = self._dependencies.client_provider()
        await self._dependencies.cleanup_due_remote_chats(client)
        return client

    async def _finalize_one_shot(
        self, response: Any, request: ChatRequest, *, expected_account: str,
    ) -> CleanupObservation | str | None:
        finalize = self._dependencies.finalize_response_cleanup
        kwargs = dict(retain_chat=request.retain_chat, delete_after_seconds=request.delete_after_seconds,
                      source=request.cleanup_source)
        if finalize is not None:
            return await finalize(response, expected_account=expected_account, **kwargs)
        return self._dependencies.schedule_response_cleanup(response, **kwargs)

    @staticmethod
    def _one_shot_kwargs(
        request: ChatRequest,
        *,
        effective_model: str,
    ) -> dict[str, Any]:
        request_kwargs: dict[str, Any] = {
            "prompt": request.message,
            "files": list(request.files) or None,
            "model": effective_model,
            "thinking_level": request.thinking_level,
            "timeout": 0,
        }
        if request.include_gem_argument:
            request_kwargs["gem"] = request.gem_id
        if request.include_temporary_argument:
            request_kwargs["temporary"] = request.temporary
        if request.learning_mode:
            request_kwargs["learning_mode"] = request.learning_mode
        return request_kwargs

    @staticmethod
    def _session_request_kwargs(
        request: SessionMessageRequest,
        state: SessionData,
    ) -> dict[str, Any]:
        thinking_level = state.thinking_level
        if request.fallback_empty_thinking_level:
            thinking_level = thinking_level or request.thinking_level
        request_kwargs: dict[str, Any] = {
            "prompt": request.message,
            "files": list(request.files) or None,
            "thinking_level": thinking_level,
            "timeout": 0,
        }
        if request.include_temporary:
            request_kwargs["temporary"] = state.temporary if request.temporary is None else request.temporary
        learning_mode = request.learning_mode or state.learning_mode
        if learning_mode:
            request_kwargs["learning_mode"] = learning_mode
        return request_kwargs

    def _schedule_session_cleanup(
        self,
        request: SessionMessageRequest,
        state: SessionData,
        response: Any,
    ) -> tuple[str | None, CleanupObservation]:
        retain_chat = state.retain_chat if request.retain_chat is None else request.retain_chat
        delete_after_seconds = request.delete_after_seconds
        if delete_after_seconds is None:
            delete_after_seconds = state.delete_after_seconds
        if delete_after_seconds is None:
            # Active sessions need their upstream conversation until reset or
            # expiry; this finite hold is not an explicit indefinite retention.
            delete_after_seconds = DEFAULT_SESSION_MAX_AGE_SECONDS

        if request.cleanup_strategy in {
            CleanupStrategy.RESPONSE,
            CleanupStrategy.RESPONSE_THEN_SESSION,
        }:
            scheduled = self._dependencies.schedule_response_cleanup(
                response,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=request.cleanup_source,
            )
            remote_chat_id, cleanup = self._scheduled_cleanup(
                scheduled,
                fallback_chat_id=self._response_chat_id(response),
                retain_chat=retain_chat,
                source=request.cleanup_source,
            )
            if remote_chat_id or request.cleanup_strategy == CleanupStrategy.RESPONSE:
                return remote_chat_id, cleanup

        remote_chat_id = self._session_chat_id(state)
        scheduled = self._dependencies.schedule_chat_cleanup(
            remote_chat_id,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=request.cleanup_source,
        )
        return self._scheduled_cleanup(
            scheduled,
            fallback_chat_id=remote_chat_id,
            retain_chat=retain_chat,
            source=request.cleanup_source,
        )

    def _apply_session_policy(
        self, request: SessionMessageRequest, state: SessionData,
    ) -> tuple[tuple[str, CleanupObservation | None] | None, DomainResult[ChatOperationData] | None]:
        """Persist explicit session policy before a due-cleanup pass or upstream send."""
        if request.retain_chat is None and request.delete_after_seconds is None:
            return None, None
        retain = state.retain_chat if request.retain_chat is None else request.retain_chat
        ttl = state.delete_after_seconds if request.delete_after_seconds is None else max(0, request.delete_after_seconds)
        cid = self._session_chat_id(state)
        policy: tuple[str, CleanupObservation | None] | None = None
        if cid:
            effective_ttl = DEFAULT_SESSION_MAX_AGE_SECONDS if ttl is None else ttl
            try:
                reschedule = {"reschedule_pending": True} if request.delete_after_seconds is not None else {}
                observation = self._dependencies.schedule_chat_cleanup(
                    cid, retain_chat=retain, delete_after_seconds=effective_ttl, source=request.cleanup_source,
                    **reschedule,
                )
            except Exception:
                return None, DomainResult.failure(
                    DomainErrorCode.INTERNAL_ERROR, "The session cleanup policy could not be saved; no message was sent.",
                    verification_status="cleanup_policy_not_saved",
                )
            if isinstance(observation, CleanupObservation) and observation.state is CleanupState.FAILED:
                return None, DomainResult.failure(
                    DomainErrorCode.INTERNAL_ERROR, "The session cleanup policy could not be saved; no message was sent.",
                    verification_status="cleanup_policy_not_saved",
                )
            policy = (cid, observation)
        state.retain_chat = retain
        state.delete_after_seconds = ttl
        return policy, None

    def _session_cleanup_after_send(
        self, request: SessionMessageRequest, state: SessionData, response: Any,
        policy: tuple[str, CleanupObservation | None] | None,
    ) -> tuple[str | None, CleanupObservation]:
        response_cid = self._response_chat_id(response)
        actual_cid = response_cid or self._session_chat_id(state)
        if policy is not None and actual_cid == policy[0]:
            return self._scheduled_cleanup(
                policy[1], fallback_chat_id=policy[0], retain_chat=state.retain_chat, source=request.cleanup_source,
            )
        return self._schedule_session_cleanup(request, state, response)

    def _completed_session_policy(
        self, request: SessionMessageRequest, state: SessionData, cid: str,
    ) -> tuple[str, CleanupObservation | None]:
        """Replace the in-flight hold only after the exact session reply completes."""
        delay = state.delete_after_seconds
        if delay is None:
            delay = DEFAULT_SESSION_MAX_AGE_SECONDS
        try:
            observation = self._dependencies.schedule_chat_cleanup(
                cid, retain_chat=state.retain_chat, delete_after_seconds=delay,
                source=request.cleanup_source, reschedule_pending=True,
            )
        except Exception:
            observation = CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        return cid, observation

    def _session_reply_result(
        self,
        request: SessionMessageRequest,
        state: SessionData,
        *,
        response: Any,
        responses: Sequence[Any] = (),
        stream_text: str = "",
        stream: StreamCollectionMetadata | None = None,
        remote_chat_id: str | None,
        cleanup: CleanupObservation,
        request_id: str,
        verification_status: str,
    ) -> DomainResult[ChatOperationData]:
        normalized_model = self._dependencies.normalize_model(state.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        temporary = state.temporary if request.temporary is None else request.temporary
        return self._reply_result(
            ChatOperationData(
                requested_model=state.model,
                normalized_model=normalized_model,
                effective_model=effective_model,
                lifecycle=self._session_lifecycle(
                    state,
                    retain_chat=(state.retain_chat if request.retain_chat is None else request.retain_chat),
                    delete_after_seconds=(
                        state.delete_after_seconds
                        if request.delete_after_seconds is None
                        else request.delete_after_seconds
                    ),
                    cleanup=cleanup,
                ),
                session_id=state.session_id,
                session_state=state,
                temporary=temporary,
                stream=stream,
                remote_chat_id=remote_chat_id,
                response=response,
                responses=tuple(responses),
                stream_text=stream_text,
            ),
            request_id=request_id,
            verification_status=verification_status,
        )

    @staticmethod
    def _session_chat_id(state: SessionData) -> str | None:
        cid = getattr(state.session, "cid", None)
        return cid if is_valid_remote_chat_id(cid) else state.upstream_chat_id

    @staticmethod
    def _response_chat_id(response: Any) -> str | None:
        cid = getattr(response, "cid", None)
        if is_valid_remote_chat_id(cid):
            return cid
        metadata = getattr(response, "metadata", None)
        if isinstance(metadata, list) and metadata:
            candidate = metadata[0]
            if is_valid_remote_chat_id(candidate):
                return candidate
        return None

    @staticmethod
    def _scheduled_cleanup(
        scheduled: CleanupObservation | str | None,
        *,
        fallback_chat_id: str | None,
        retain_chat: bool,
        source: str,
    ) -> tuple[str | None, CleanupObservation]:
        if isinstance(scheduled, CleanupObservation):
            remote_chat_id = scheduled.upstream_chat_id or fallback_chat_id
            return remote_chat_id, scheduled
        embedded = getattr(scheduled, "cleanup_observation", None)
        if isinstance(embedded, CleanupObservation):
            remote_chat_id = embedded.upstream_chat_id or fallback_chat_id
            return remote_chat_id, embedded
        remote_chat_id = scheduled if is_valid_remote_chat_id(scheduled) else fallback_chat_id
        return remote_chat_id, cleanup_observation_for_policy(
            remote_chat_id,
            retain_chat=retain_chat,
            source=source,
        )

    @staticmethod
    def _session_lifecycle(
        state: SessionData,
        *,
        retain_chat: bool | None = None,
        delete_after_seconds: int | None = None,
        cleanup: CleanupObservation | None = None,
    ) -> ConversationLifecycleMetadata:
        return ConversationLifecycleMetadata(
            session_id=state.session_id,
            upstream_chat_id=_chat_service_cls()._session_chat_id(state),
            session_state=SessionLifecycleState.ACTIVE,
            retain_chat=state.retain_chat if retain_chat is None else retain_chat,
            delete_after_seconds=(state.delete_after_seconds if delete_after_seconds is None else delete_after_seconds),
            cleanup=cleanup or CleanupObservation(),
        )

    @staticmethod
    def _copy_failure(
        result: DomainResult[Any],
    ) -> DomainResult[ChatOperationData]:
        assert result.error is not None
        return DomainResult(
            ok=False,
            data=None,
            error=result.error,
            warnings=result.warnings,
            meta=result.meta,
        )

    @staticmethod
    def _reply_result(
        data: ChatOperationData,
        *,
        request_id: str | None = None,
        verification_status: str = "upstream_response_received",
    ) -> DomainResult[ChatOperationData]:
        selection = model_selection_from_response(data.response)
        warnings: list[DomainWarning] = []
        details: dict[str, Any] = {"service": "chat", "lifecycle": data.lifecycle}
        if selection is not None:
            data = replace(data, effective_model=selection.effective_model, model_selection=selection)
            details["model_selection"] = selection
            if selection.fallback_reason:
                warnings.append(DomainWarning(code="model_fallback", message="Verified Flash quota exhaustion selected Flash-Lite for this new request."))
            if not selection.thinking_selectable:
                warnings.append(DomainWarning(code="thinking_unavailable", message="Thinking strength is fixed in quota fallback; the requested strength was not applied."))
        final_text = getattr(data.response, "text", None) or data.stream_text
        if is_generation_failure_reply(final_text) and not extract_response_artifacts(data.response):
            return DomainResult.failure(
                DomainErrorCode.UPSTREAM_REJECTED,
                "Gemini returned a generation failure notice.",
                data=replace(data, session_state=None),
                retryable=True,
                request_id=request_id,
                warnings=warnings,
                requested_backend=data.requested_model,
                effective_backend=data.effective_model,
                verification_status="upstream_generation_failure_observed",
                details=details,
            )
        return DomainResult.success(
            data,
            warnings=tuple(warnings),
            request_id=request_id,
            requested_backend=data.requested_model,
            effective_backend=data.effective_model,
            verification_status=verification_status,
            details=details,
        )

__all__ = ['_ChatHelpersMixin']
