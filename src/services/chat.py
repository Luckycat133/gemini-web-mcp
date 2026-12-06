"""Shared chat application service for the primary and compact MCP adapters."""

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



from ._chat_helpers import _ChatHelpersMixin
from ._chat_models import *  # noqa: F401,F403
from ._chat_session import _ChatSessionMixin


class ChatService(_ChatSessionMixin, _ChatHelpersMixin):
    """Own request construction and execution below both MCP presentation layers."""

    def __init__(self, dependencies: ChatServiceDependencies):
        self._dependencies = dependencies

    @staticmethod
    def _account_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "The conversation account could not be verified.",
                                    verification_status="account_mismatch_or_unbound")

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
        observer = _FrameCleanup(self, retain_chat=request.retain_chat,
                                 delay=(request.delete_after_seconds if request.retain_chat else
                                        max(DEFAULT_SESSION_MAX_AGE_SECONDS, request.delete_after_seconds or 0)),
                                 source=request.cleanup_source, owner=owner, hold_in_flight=True)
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
                                    client.generate_content(**request_kwargs), timeout=None,
                                    on_late=late_response,
                                )
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                generation_cancelled = current is not None and current.cancelling() > 0
                                raise
                        observer.observe(response)
                except Exception as error:
                    if attempt == 0 and not observer.registered and not isinstance(error, TimeoutError):
                        from .resilience import is_transient_error, try_auto_refresh_auth

                        if is_transient_error(error) or await try_auto_refresh_auth(error):
                            client = self._dependencies.client_provider()
                            await asyncio.sleep(0.5)
                            if self._dependencies.account_key_provider() != owner:
                                return self._account_failure()
                            continue
                    raise
                if (attempt == 0 and is_generation_failure_reply(getattr(response, "text", None))
                        and not extract_response_artifacts(response)):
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
                scheduled = CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=self._response_chat_id(response),
                                               source=request.cleanup_source)
            if self._dependencies.account_key_provider() != owner:
                scheduled = CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=self._response_chat_id(response),
                                               source=request.cleanup_source)
            if self._dependencies.account_key_provider() == owner and isinstance(scheduled, CleanupObservation) and scheduled.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}:
                observer.failed.add(self._response_chat_id(response) or "")
            completed = True
        finally:
            if chat is not None:
                observer.observe(chat)
            if not generation_cancelled and (
                    not completed or observer.failed or self._dependencies.account_key_provider() != owner):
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
        observer = _FrameCleanup(self, retain_chat=request.retain_chat,
                                 delay=max(DEFAULT_SESSION_MAX_AGE_SECONDS, request.delete_after_seconds or 0),
                                 source=request.cleanup_source, owner=owner, hold_in_flight=True)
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
                                await await_before_deadline(collect_stream(), timeout=None,
                                                            on_late=late_stream)
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                generation_cancelled = current is not None and current.cancelling() > 0
                                raise
                    break
                except Exception as error:
                    if attempt == 0 and not observer.registered and not responses and not isinstance(error, TimeoutError):
                        from .resilience import is_transient_error, try_auto_refresh_auth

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
                        scheduled = CleanupObservation(state=CleanupState.FAILED,
                                                       upstream_chat_id=self._response_chat_id(cleanup_response),
                                                       source=request.cleanup_source)
                    if self._dependencies.account_key_provider() != owner:
                        scheduled = CleanupObservation(state=CleanupState.FAILED,
                                                       upstream_chat_id=self._response_chat_id(cleanup_response),
                                                       source=request.cleanup_source)
                    remote_chat_id, cleanup = self._scheduled_cleanup(
                        scheduled, fallback_chat_id=self._response_chat_id(cleanup_response),
                        retain_chat=request.retain_chat, source=request.cleanup_source,
                    )
                    if (self._dependencies.account_key_provider() == owner and
                            cleanup.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}):
                        observer.failed.add(remote_chat_id or "")
                completed = final_response is not None
        finally:
            if chat is not None:
                observer.observe(chat)
            if not generation_cancelled and (
                    not completed or observer.failed or self._dependencies.account_key_provider() != owner):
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
                details={"service": "chat", "lifecycle": ConversationLifecycleMetadata.stateless(
                    upstream_chat_id=observed_id, retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    cleanup=cleanup_observation_for_policy(observed_id, retain_chat=request.retain_chat,
                                                          source=request.cleanup_source),
                )},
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
