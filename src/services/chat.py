"""Shared chat application service for the primary and compact MCP adapters."""

from __future__ import annotations
from .chat_helpers import CleanupStrategy as CleanupStrategy
from .chat_helpers import SessionMessageRequest as SessionMessageRequest
from .chat_helpers import StartSessionRequest as StartSessionRequest

import asyncio
from dataclasses import replace
from typing import Any

from ..domain import (
    CleanupObservation,
    CleanupState,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    cleanup_observation_for_policy,
)
from gemini_web_core.constants import DEFAULT_SESSION_MAX_AGE_SECONDS, is_generation_failure_reply
from .artifacts import extract_response_artifacts
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.streams import StreamTextAccumulator
from gemini_web_core.services.model_policy import model_policy_scope, model_selection_from_response


from .chat_helpers import (
    ChatOperationData,
    ChatRequest,
    ChatServiceDependencies,
    _FrameCleanup,
)

from .chat_sessions import _ChatSessionMixin


class ChatService(_ChatSessionMixin):
    """Own request construction and execution below both MCP presentation layers."""

    def __init__(self, dependencies: ChatServiceDependencies):
        self._dependencies = dependencies

    @staticmethod
    def _account_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(
            DomainErrorCode.AUTH_REQUIRED,
            "The conversation account could not be verified.",
            verification_status="account_mismatch_or_unbound",
        )

    async def generate(self, request: ChatRequest) -> DomainResult[ChatOperationData]:
        normalized_model = self._dependencies.normalize_model(request.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        client = await self._prepare_client()
        owner = self._dependencies.account_key_provider()
        if not owner:
            return self._account_failure()
        request_kwargs = self._one_shot_kwargs(
            request,
            effective_model=effective_model,
        )
        observer = _FrameCleanup(
            self,
            retain_chat=request.retain_chat,
            delay=(
                request.delete_after_seconds
                if request.retain_chat
                else max(DEFAULT_SESSION_MAX_AGE_SECONDS, request.delete_after_seconds or 0)
            ),
            source=request.cleanup_source,
            owner=owner,
            hold_in_flight=True,
        )
        factory = getattr(type(client), "create_cleanup_chat", None)
        chat = factory(client) if callable(factory) else None
        if chat is not None:
            request_kwargs["chat"] = chat
        completed = False

        def late_response(done: Any) -> None:
            if not done.cancelled() and done.exception() is None:
                observer.observe(done.result())
            observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)

        generation_cancelled = False
        try:
            for attempt in range(2):
                if attempt > 0:
                    chat = factory(client) if callable(factory) else None
                    if chat is not None:
                        request_kwargs["chat"] = chat
                    else:
                        request_kwargs.pop("chat", None)
                try:
                    with observe_cleanup_frames(observer.observe):
                        with model_policy_scope("query", allow_fallback=True, requested_alias=normalized_model):
                            try:
                                response = await await_before_deadline(
                                    client.generate_content(**request_kwargs),
                                    timeout=None,
                                    on_late=late_response,
                                )
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                generation_cancelled = current is not None and current.cancelling() > 0
                                raise
                        observer.observe(response)
                except Exception as error:
                    if attempt == 0 and not observer.registered and not isinstance(error, TimeoutError):
                        from gemini_web_core.services.resilience import is_transient_error, try_auto_refresh_auth

                        if is_transient_error(error) or await try_auto_refresh_auth(error):
                            client = self._dependencies.client_provider()
                            await asyncio.sleep(0.5)
                            if self._dependencies.account_key_provider() != owner:
                                return self._account_failure()
                            continue
                    raise
                if (
                    attempt == 0
                    and is_generation_failure_reply(getattr(response, "text", None))
                    and not extract_response_artifacts(response)
                ):
                    try:
                        if self._dependencies.account_key_provider() == owner:
                            await self._finalize_one_shot(response, request, expected_account=owner)
                    except Exception:
                        pass
                    await asyncio.sleep(0.5)
                    continue
                break
            if self._dependencies.account_key_provider() == owner:
                scheduled = await self._finalize_one_shot(response, request, expected_account=owner)
            else:
                scheduled = CleanupObservation(
                    state=CleanupState.FAILED,
                    upstream_chat_id=self._response_chat_id(response),
                    source=request.cleanup_source,
                )
            if self._dependencies.account_key_provider() != owner:
                scheduled = CleanupObservation(
                    state=CleanupState.FAILED,
                    upstream_chat_id=self._response_chat_id(response),
                    source=request.cleanup_source,
                )
            if (
                self._dependencies.account_key_provider() == owner
                and isinstance(scheduled, CleanupObservation)
                and scheduled.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}
            ):
                observer.failed.add(self._response_chat_id(response) or "")
            completed = True
        finally:
            if chat is not None:
                observer.observe(chat)
            if not generation_cancelled and (
                not completed or observer.failed or self._dependencies.account_key_provider() != owner
            ):
                observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)
        if observer.failed:
            raise RuntimeError("Conversation cleanup could not be persisted.")
        remote_chat_id, cleanup = self._scheduled_cleanup(
            scheduled,
            fallback_chat_id=self._response_chat_id(response),
            retain_chat=request.retain_chat,
            source=request.cleanup_source,
        )
        return self._reply_result(
            ChatOperationData(
                requested_model=request.model,
                normalized_model=normalized_model,
                effective_model=effective_model,
                lifecycle=ConversationLifecycleMetadata.stateless(
                    upstream_chat_id=remote_chat_id,
                    retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    cleanup=cleanup,
                ),
                temporary=request.temporary,
                remote_chat_id=remote_chat_id,
                response=response,
            )
        )

    async def generate_stream(
        self,
        request: ChatRequest,
    ) -> DomainResult[ChatOperationData]:
        normalized_model = self._dependencies.normalize_model(request.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        client = await self._prepare_client()
        owner = self._dependencies.account_key_provider()
        if not owner:
            return self._account_failure()
        request_kwargs = self._one_shot_kwargs(
            request,
            effective_model=effective_model,
        )
        responses: list[Any] = []
        collector = StreamTextAccumulator()
        known_responses: dict[str, Any] = {}
        observer = _FrameCleanup(
            self,
            retain_chat=request.retain_chat,
            delay=max(DEFAULT_SESSION_MAX_AGE_SECONDS, request.delete_after_seconds or 0),
            source=request.cleanup_source,
            owner=owner,
            hold_in_flight=True,
        )
        factory = getattr(type(client), "create_cleanup_chat", None)
        chat = factory(client) if callable(factory) else None
        if chat is not None:
            request_kwargs["chat"] = chat
        completed = False

        async def collect_stream() -> None:
            async for response in client.generate_content_stream(**request_kwargs):
                responses.append(response)
                observer.observe(response)
                cid = self._response_chat_id(response)
                if cid:
                    known_responses[cid] = response
                collector.consume(response)

        def late_stream(_done: Any) -> None:
            observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)

        generation_cancelled = False
        try:
            for attempt in range(2):
                if attempt > 0:
                    responses.clear()
                    known_responses.clear()
                    collector = StreamTextAccumulator()
                    chat = factory(client) if callable(factory) else None
                    if chat is not None:
                        request_kwargs["chat"] = chat
                    else:
                        request_kwargs.pop("chat", None)
                try:
                    with observe_cleanup_frames(observer.observe):
                        with model_policy_scope("query", allow_fallback=True, requested_alias=normalized_model):
                            try:
                                await await_before_deadline(collect_stream(), timeout=None, on_late=late_stream)
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                generation_cancelled = current is not None and current.cancelling() > 0
                                raise
                    break
                except Exception as error:
                    if (
                        attempt == 0
                        and not observer.registered
                        and not responses
                        and not isinstance(error, TimeoutError)
                    ):
                        from gemini_web_core.services.resilience import is_transient_error, try_auto_refresh_auth

                        if is_transient_error(error) or await try_auto_refresh_auth(error):
                            client = self._dependencies.client_provider()
                            await asyncio.sleep(0.5)
                            if self._dependencies.account_key_provider() != owner:
                                return self._account_failure()
                            continue
                    raise
            with observe_cleanup_frames(observer.observe):
                final_response = responses[-1] if responses else None
                remote_chat_id = None
                cleanup = CleanupObservation()
                if final_response is not None:
                    cleanup_response = final_response
                    if not self._response_chat_id(cleanup_response) and known_responses:
                        cleanup_response = next(reversed(known_responses.values()))
                    if self._dependencies.account_key_provider() == owner:
                        scheduled = await self._finalize_one_shot(cleanup_response, request, expected_account=owner)
                    else:
                        scheduled = CleanupObservation(
                            state=CleanupState.FAILED,
                            upstream_chat_id=self._response_chat_id(cleanup_response),
                            source=request.cleanup_source,
                        )
                    if self._dependencies.account_key_provider() != owner:
                        scheduled = CleanupObservation(
                            state=CleanupState.FAILED,
                            upstream_chat_id=self._response_chat_id(cleanup_response),
                            source=request.cleanup_source,
                        )
                    remote_chat_id, cleanup = self._scheduled_cleanup(
                        scheduled,
                        fallback_chat_id=self._response_chat_id(cleanup_response),
                        retain_chat=request.retain_chat,
                        source=request.cleanup_source,
                    )
                    if self._dependencies.account_key_provider() == owner and cleanup.state in {
                        CleanupState.FAILED,
                        CleanupState.INVALID_ID,
                        CleanupState.NOT_APPLICABLE,
                    }:
                        observer.failed.add(remote_chat_id or "")
                completed = final_response is not None
        finally:
            if chat is not None:
                observer.observe(chat)
            if not generation_cancelled and (
                not completed or observer.failed or self._dependencies.account_key_provider() != owner
            ):
                observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)
        if observer.failed:
            raise RuntimeError("Conversation cleanup could not be persisted.")
        if final_response is None:
            observed_id = self._response_chat_id(chat) if chat is not None else None
            return DomainResult.failure(
                DomainErrorCode.UPSTREAM_CHANGED,
                "Gemini returned no response frames; completion and the effective model could not be verified.",
                requested_backend=request.model,
                verification_status="upstream_response_missing",
                details={
                    "service": "chat",
                    "lifecycle": ConversationLifecycleMetadata.stateless(
                        upstream_chat_id=observed_id,
                        retain_chat=request.retain_chat,
                        delete_after_seconds=request.delete_after_seconds,
                        cleanup=cleanup_observation_for_policy(
                            observed_id, retain_chat=request.retain_chat, source=request.cleanup_source
                        ),
                    ),
                },
            )
        return self._reply_result(
            ChatOperationData(
                requested_model=request.model,
                normalized_model=normalized_model,
                effective_model=effective_model,
                lifecycle=ConversationLifecycleMetadata.stateless(
                    upstream_chat_id=remote_chat_id,
                    retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    cleanup=cleanup,
                ),
                temporary=request.temporary,
                stream=collector.metadata,
                remote_chat_id=remote_chat_id,
                response=final_response,
                responses=tuple(responses),
                stream_text=collector.text,
            )
        )

    async def _prepare_client(self) -> Any:
        client = self._dependencies.client_provider()
        try:
            await self._dependencies.client_initializer()
        except Exception as error:
            from gemini_web_core.services.resilience import is_transient_error, try_auto_refresh_auth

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
        self,
        response: Any,
        request: ChatRequest,
        *,
        expected_account: str,
    ) -> CleanupObservation | str | None:
        finalize = self._dependencies.finalize_response_cleanup
        kwargs = dict(
            retain_chat=request.retain_chat,
            delete_after_seconds=request.delete_after_seconds,
            source=request.cleanup_source,
        )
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
                warnings.append(
                    DomainWarning(
                        code="model_fallback",
                        message="Verified Flash quota exhaustion selected Flash-Lite for this new request.",
                    )
                )
            if not selection.thinking_selectable:
                warnings.append(
                    DomainWarning(
                        code="thinking_unavailable",
                        message="Thinking strength is fixed in quota fallback; the requested strength was not applied.",
                    )
                )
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
