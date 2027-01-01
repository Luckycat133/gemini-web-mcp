"""Streaming one-shot chat execution mixin for ChatService."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ..domain import (
    CleanupObservation,
    CleanupState,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    cleanup_observation_for_policy,
)
from gemini_web_core.constants import DEFAULT_SESSION_MAX_AGE_SECONDS
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.model_policy import model_policy_scope
from gemini_web_core.services.streams import StreamTextAccumulator
from .chat_helpers import (
    ChatOperationData,
    ChatRequest,
    ChatServiceDependencies,
    _FrameCleanup,
)

class _ChatStreamMixin:
    _dependencies: ChatServiceDependencies

    if TYPE_CHECKING:
        async def _prepare_client(self) -> Any: ...
        def _account_failure(self) -> DomainResult[ChatOperationData]: ...
        def _one_shot_kwargs(self, request: ChatRequest, *, effective_model: str) -> dict[str, Any]: ...
        def _response_chat_id(self, response: Any) -> str | None: ...
        async def _finalize_one_shot(
            self, response: Any, request: ChatRequest, *, expected_account: str
        ) -> CleanupObservation | str | None: ...
        def _scheduled_cleanup(
            self,
            scheduled: CleanupObservation | str | None,
            *,
            fallback_chat_id: str | None,
            retain_chat: bool,
            source: str,
        ) -> tuple[str | None, CleanupObservation]: ...
        def _reply_result(
            self,
            data: ChatOperationData,
            *,
            request_id: str | None = None,
            verification_status: str = "upstream_response_received",
        ) -> DomainResult[ChatOperationData]: ...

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
            self,  # type: ignore[arg-type]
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
