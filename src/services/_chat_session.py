"""Multi-turn session lifecycle and recovery methods for _chat_service_cls()."""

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

class _ChatSessionMixin:
    async def start_session(
        self,
        request: StartSessionRequest,
    ) -> DomainResult[ChatOperationData]:
        normalized_model = self._dependencies.normalize_model(request.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        client = await self._prepare_client()
        owner = self._dependencies.account_key_provider()
        if not owner:
            return self._account_failure()
        start_kwargs: dict[str, Any] = {"model": effective_model}
        if request.include_gem_argument:
            start_kwargs["gem"] = request.gem_id
        session = client.start_chat(**start_kwargs)
        created = self._dependencies.create_session(
            session,
            normalized_model,
            thinking_level=request.thinking_level,
            learning_mode=request.learning_mode,
            temporary=request.temporary,
            retain_chat=request.retain_chat,
            delete_after_seconds=request.delete_after_seconds,
        )
        if not created.ok or created.session is None:
            return self._copy_failure(created)
        state = created.session
        state.account_key = owner
        return self._reply_result(
            ChatOperationData(
                requested_model=request.model,
                normalized_model=normalized_model,
                effective_model=effective_model,
                lifecycle=self._session_lifecycle(state),
                session_id=state.session_id,
                session_state=state,
                temporary=state.temporary,
                remote_chat_id=self._session_chat_id(state),
            ),
            request_id=created.meta.request_id,
            verification_status=created.meta.verification_status,
        )

    async def send_session(
        self,
        request: SessionMessageRequest,
    ) -> DomainResult[ChatOperationData]:
        lookup = self._dependencies.lookup_session(request.session_id)
        if not lookup.ok or lookup.session is None:
            return self._copy_failure(lookup)
        state = lookup.session
        async with state._policy_lock:
            if state.lifecycle_state is not SessionLifecycleState.ACTIVE:
                return DomainResult.failure(
                    DomainErrorCode.SESSION_NOT_FOUND, "The session no longer exists.",
                    suggested_action="Start a new session explicitly with ask-gemini and start_session=true.",
                )
            return await self._send_session_locked(request, state)

    async def _send_session_locked(
        self, request: SessionMessageRequest, state: SessionData,
    ) -> DomainResult[ChatOperationData]:
        if not state.account_key or self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        if request.recover_only:
            return await self._recover_session_pending(request, state)
        if state.pending_turn is not None:
            return self._session_pending_failure()
        policy, failure = self._apply_session_policy(request, state)
        if failure is not None:
            return failure
        if request.prepare_client:
            await self._prepare_client()

        if self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        request_kwargs = self._session_request_kwargs(request, state)
        observer = _FrameCleanup(self, retain_chat=state.retain_chat,
                                 delay=(state.delete_after_seconds if state.retain_chat else
                                        max(DEFAULT_SESSION_MAX_AGE_SECONDS, state.delete_after_seconds or 0)),
                                 source=request.cleanup_source, owner=state.account_key, reschedule_pending=True)
        prior_metadata = tuple(getattr(state.session, "metadata", ()) or ())
        def observe_session(value: Any) -> None:
            cid = self._response_chat_id(value)
            if cid:
                if self._remember_session_turn(state, value, cid, prior_metadata):
                    state.unverified_chat_ids.add(cid)
            observer.observe(value)

        try:
            sent = await self._send_session_request(
                self._dependencies.send_session_message, request.session_id, request_kwargs,
                observe=observe_session,
            )
        except BaseException as error:
            observe_session(state.session)
            if observer.failed:
                observer.fallback(immediate=False)
            if self._ambiguous_session_error(error):
                self._protect_ambiguous_session_turn(state, prior_metadata)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return await self._recover_session_pending(request, state)
            raise
        if observer.failed:
            raise RuntimeError("Conversation cleanup could not be persisted.")
        if self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        if not sent.ok or sent.session is None:
            return self._copy_failure(sent)
        state = sent.session
        response = sent.response
        if not self._session_reply_matches_pending(state, response):
            return await self._recover_session_pending(request, state)
        if not self._session_reply_has_content(response):
            observe_session(response if self._response_chat_id(response) else state.session)
            self._protect_ambiguous_session_turn(state, prior_metadata)
            if observer.failed:
                raise RuntimeError("Conversation cleanup could not be persisted.")
            return await self._recover_session_pending(request, state)
        completed_cid = self._response_chat_id(response)
        if completed_cid:
            state.unverified_chat_ids.discard(completed_cid)
            state.pending_turn = None
            if completed_cid in observer.registered:
                policy = self._completed_session_policy(request, state, completed_cid)
        remote_chat_id, cleanup = self._session_cleanup_after_send(request, state, response, policy)
        return self._session_reply_result(
            request,
            state,
            response=response,
            remote_chat_id=remote_chat_id,
            cleanup=cleanup,
            request_id=sent.meta.request_id,
            verification_status=sent.meta.verification_status,
        )

    async def send_session_stream(
        self,
        request: SessionMessageRequest,
    ) -> DomainResult[ChatOperationData]:
        lookup = self._dependencies.lookup_session(request.session_id)
        if not lookup.ok or lookup.session is None:
            return self._copy_failure(lookup)
        state = lookup.session
        async with state._policy_lock:
            if state.lifecycle_state is not SessionLifecycleState.ACTIVE:
                return DomainResult.failure(
                    DomainErrorCode.SESSION_NOT_FOUND, "The session no longer exists.",
                    suggested_action="Start a new session explicitly with ask-gemini and start_session=true.",
                )
            return await self._send_session_stream_locked(request, state)

    async def _send_session_stream_locked(
        self, request: SessionMessageRequest, state: SessionData,
    ) -> DomainResult[ChatOperationData]:
        if not state.account_key or self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        if request.recover_only:
            return await self._recover_session_pending(request, state)
        if state.pending_turn is not None:
            return self._session_pending_failure()
        policy, failure = self._apply_session_policy(request, state)
        if failure is not None:
            return failure
        if request.prepare_client:
            await self._prepare_client()

        if self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        request_kwargs = self._session_request_kwargs(request, state)
        observer = _FrameCleanup(self, retain_chat=state.retain_chat,
                                 delay=(state.delete_after_seconds if state.retain_chat else
                                        max(DEFAULT_SESSION_MAX_AGE_SECONDS, state.delete_after_seconds or 0)),
                                 source=request.cleanup_source, owner=state.account_key, reschedule_pending=True)
        prior_metadata = tuple(getattr(state.session, "metadata", ()) or ())
        def observe_session(value: Any) -> None:
            cid = self._response_chat_id(value)
            if cid:
                if self._remember_session_turn(state, value, cid, prior_metadata):
                    state.unverified_chat_ids.add(cid)
            observer.observe(value)

        try:
            streamed = await self._send_session_request(
                self._dependencies.send_session_message_stream, request.session_id, request_kwargs,
                observe=observe_session,
            )
        except BaseException as error:
            observe_session(state.session)
            if observer.failed:
                observer.fallback(immediate=False)
            if self._ambiguous_session_error(error):
                self._protect_ambiguous_session_turn(state, prior_metadata)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return await self._recover_session_pending(request, state)
            raise
        if observer.failed:
            raise RuntimeError("Conversation cleanup could not be persisted.")
        if self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        if not streamed.ok or streamed.session is None:
            return self._copy_failure(streamed)
        state = streamed.session
        responses = tuple(streamed.response or ())
        final_response = responses[-1] if responses else None
        if not self._session_reply_matches_pending(state, final_response):
            return await self._recover_session_pending(request, state)
        matching_responses = tuple(response for response in responses if self._session_reply_matches_pending(state, response))
        collector = StreamTextAccumulator()
        for response in matching_responses:
            collector.consume(response)
        if not collector.text.strip() and not any(self._session_reply_has_content(response) for response in matching_responses):
            observe_session(final_response if self._response_chat_id(final_response) else state.session)
            self._protect_ambiguous_session_turn(state, prior_metadata)
            if observer.failed:
                raise RuntimeError("Conversation cleanup could not be persisted.")
            return await self._recover_session_pending(request, state)
        completed_cid = self._response_chat_id(final_response)
        if completed_cid:
            state.unverified_chat_ids.discard(completed_cid)
            state.pending_turn = None
            if completed_cid in observer.registered:
                policy = self._completed_session_policy(request, state, completed_cid)
        remote_chat_id, cleanup = self._session_cleanup_after_send(request, state, final_response, policy)
        return self._session_reply_result(
            request,
            state,
            response=final_response,
            responses=responses,
            stream_text=collector.text,
            stream=collector.metadata,
            remote_chat_id=remote_chat_id,
            cleanup=cleanup,
            request_id=streamed.meta.request_id,
            verification_status=streamed.meta.verification_status,
        )

    @staticmethod
    async def _send_session_request(
        send: Callable[..., Awaitable[SessionOperationResult]], session_id: str, arguments: dict[str, Any],
        *, observe: Callable[[Any], None],
    ) -> SessionOperationResult:
        from ..thinking_client import strict_session_recovery_scope

        async def send_once() -> SessionOperationResult:
            # The transport may report identity while acknowledging cancellation.
            with strict_session_recovery_scope(), observe_cleanup_frames(observe), model_policy_scope("query"):
                return await send(session_id, **arguments)

        return cast(SessionOperationResult, await await_before_deadline(
            send_once(), timeout=None,
        ))

    @staticmethod
    def _remember_session_turn(state: SessionData, value: Any, cid: str, previous: tuple[Any, ...]) -> bool:
        metadata = getattr(value, "metadata", None)
        values = metadata if isinstance(metadata, (tuple, list)) and metadata and metadata[0] == cid else ()
        rid = values[1] if len(values) > 1 and isinstance(values[1], str) else ""
        rcid = values[2] if len(values) > 2 and isinstance(values[2], str) and values[2] else None
        if len(previous) > 1 and previous[0] == cid and previous[1] and (not rid or rid == previous[1]):
            return False  # Do not recover the preceding reply as the current one.
        if len(previous) > 2 and rid and rid != previous[1] and rcid == previous[2]:
            rcid = None  # SDK metadata updates may retain the preceding candidate ID.
        current = state.pending_turn
        if current is None or not current[0]:
            state.pending_turn = (cid, rid, rcid)
        elif (current[0] == cid and (not current[1] or not rid or current[1] == rid)
              and (not current[2] or not rcid or current[2] == rcid)):
            state.pending_turn = (cid, rid or current[1], rcid or current[2])
        return True

    @staticmethod
    def _ambiguous_session_error(error: BaseException) -> bool:
        from gemini_webapi.exceptions import (
            APIError, GeminiError, ModelInvalidError, TemporarilyBlockedError, UsageLimitExceededError,
        )
        # AuthError, local validation/model-policy exceptions and the explicit
        # rejection classes below are not evidence that a turn was accepted.
        # API/parse errors and EOF, however, may follow an accepted request even
        # when no response identity reached the client.
        return (isinstance(error, (TimeoutError, APIError, GeminiError, asyncio.CancelledError))
                and not isinstance(error, (UsageLimitExceededError, ModelInvalidError, TemporarilyBlockedError)))

    @staticmethod
    def _protect_ambiguous_session_turn(state: SessionData, previous: tuple[Any, ...]) -> None:
        if state.pending_turn is None:
            # The request may have been accepted even without new turn metadata.
            cid = previous[0] if previous and is_valid_remote_chat_id(previous[0]) else ""
            state.pending_turn = (cid, "", None)
            if cid:
                state.unverified_chat_ids.add(cid)

    @staticmethod
    def _session_reply_matches_pending(state: SessionData, response: Any) -> bool:
        """Never clear an observed pending turn for a different returned reply."""
        pending = state.pending_turn
        if pending is None:
            return True
        metadata = getattr(response, "metadata", ())
        if not isinstance(metadata, (tuple, list)) or not metadata or metadata[0] != pending[0]:
            return False
        rid = metadata[1] if len(metadata) > 1 else None
        rcid = getattr(response, "rcid", None) or (metadata[2] if len(metadata) > 2 else None)
        return bool(pending[0] and (not pending[1] or rid == pending[1])
                    and (pending[2] is None or rcid == pending[2]))

    @staticmethod
    def _session_reply_has_content(response: Any) -> bool:
        text = getattr(response, "text", None)
        return (isinstance(text, str) and bool(text.strip())) or bool(extract_response_artifacts(response))

    @staticmethod
    def _session_pending_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(
            DomainErrorCode.TIMED_OUT,
            "The previous session reply is unverified; use recover_only to read the original turn.",
            operation_state=OperationState.TIMED_OUT, verification_status="session_reply_unverified",
        )

    async def _recover_session_pending(
        self, request: SessionMessageRequest, state: SessionData,
    ) -> DomainResult[ChatOperationData]:
        from gemini_webapi.types import Candidate, ModelOutput
        from .web_context_transport import fetch_workflow_turn

        pending = state.pending_turn
        if not state.account_key or self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        # The session service holds this lock until the original SDK call
        # exits, even if the caller already timed out.
        if not pending or not pending[1] or state._send_lock.locked():
            return self._session_pending_failure()
        cid, rid, rcid = pending
        client = getattr(state.session, "geminiclient", None) or self._dependencies.client_provider()
        try:
            result = await fetch_workflow_turn(client, cid, rid, rcid)
        except Exception:
            return self._session_pending_failure()
        if self._dependencies.account_key_provider() != state.account_key:
            return self._account_failure()
        if (not isinstance(result, dict) or result.get("chat_id") != cid or result.get("rid") != rid
                or (rcid is not None and result.get("rcid") != rcid) or result.get("completed") is not True
                or result.get("input_required") or not isinstance(result.get("text"), str)
                or not result["text"].strip() or not isinstance(result.get("rcid"), str)):
            return self._session_pending_failure()
        metadata = [cid, rid, result["rcid"]]
        output = ModelOutput(metadata=metadata, candidates=[Candidate(rcid=result["rcid"], text=result["text"])])
        state.session.metadata = metadata
        state.session.last_output = output
        state.upstream_chat_id = cid
        state.pending_turn = None
        state.unverified_chat_ids.discard(cid)
        policy = self._completed_session_policy(request, state, cid)
        remote_chat_id, cleanup = self._session_cleanup_after_send(request, state, output, policy)
        return self._session_reply_result(
            request, state, response=output, stream_text=output.text, remote_chat_id=remote_chat_id, cleanup=cleanup,
            request_id=SessionOperationResult.success(state, output).meta.request_id,
            verification_status="original_session_reply_verified",
        )

__all__ = ['_ChatSessionMixin']
