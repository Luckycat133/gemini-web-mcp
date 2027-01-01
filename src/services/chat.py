"""Shared chat application service for the primary and compact MCP adapters."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from types import SimpleNamespace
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
from gemini_web_core.session_manager import SessionData, SessionOperationResult
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.constants import DEFAULT_SESSION_MAX_AGE_SECONDS, is_generation_failure_reply
from .artifacts import extract_response_artifacts
from .attachment_observation import AttachmentObservation, attachments_match
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline
from .reply_collection import (
    CollectedReply, ReplyIdentity as _ReplyIdentity, ReplyShapeChanged as _ChatIdentityChanged,
    ReplyCallbackSnapshots, ReplySnapshot, collect_reply, maybe_snapshot, snapshot_reply,
)
from gemini_web_core.services.model_policy import ModelSelection, model_policy_scope, model_selection_from_response



class CleanupStrategy(str, Enum):
    """Select the existing remote-chat cleanup behavior for an adapter path."""

    RESPONSE = "response"
    SESSION = "session"
    RESPONSE_THEN_SESSION = "response_then_session"


@dataclass(frozen=True)
class ChatServiceDependencies:
    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    cleanup_due_remote_chats: Callable[[Any], Awaitable[int]]
    create_session: Callable[..., SessionOperationResult]
    lookup_session: Callable[[str], SessionOperationResult]
    send_session_message: Callable[..., Awaitable[SessionOperationResult]]
    send_session_message_stream: Callable[..., Awaitable[SessionOperationResult]]
    schedule_response_cleanup: Callable[..., CleanupObservation | str | None]
    schedule_chat_cleanup: Callable[..., CleanupObservation | None]
    normalize_model: Callable[[str], str]
    resolve_model: Callable[[str], str]
    finalize_response_cleanup: Callable[..., Awaitable[CleanupObservation]] | None = None
    account_key_provider: Callable[[], str | None] = current_account_key


@dataclass(frozen=True)
class ChatRequest:
    message: str
    model: str = "flash"
    thinking_level: str = "standard"
    learning_mode: str | None = None
    files: tuple[str, ...] = ()
    gem_id: str | None = None
    temporary: bool = False
    retain_chat: bool = False
    delete_after_seconds: int | None = None
    cleanup_source: str = "gemini_chat"
    include_gem_argument: bool = True
    include_temporary_argument: bool = True
    attachment_observations: tuple[AttachmentObservation, ...] = ()


@dataclass(frozen=True)
class StartSessionRequest:
    model: str = "flash"
    thinking_level: str = "standard"
    learning_mode: str | None = None
    gem_id: str | None = None
    temporary: bool = False
    retain_chat: bool = False
    delete_after_seconds: int | None = None
    include_gem_argument: bool = True


@dataclass(frozen=True)
class SessionMessageRequest:
    session_id: str
    message: str
    recover_only: bool = False
    files: tuple[str, ...] = ()
    learning_mode: str | None = None
    thinking_level: str = "standard"
    temporary: bool | None = None
    retain_chat: bool | None = None
    delete_after_seconds: int | None = None
    prepare_client: bool = False
    include_temporary: bool = True
    fallback_empty_thinking_level: bool = False
    cleanup_strategy: CleanupStrategy = CleanupStrategy.SESSION
    cleanup_source: str = ""
    attachment_observations: tuple[AttachmentObservation, ...] = ()


@dataclass(frozen=True)
class ChatOperationData:
    requested_model: str
    normalized_model: str
    effective_model: str
    lifecycle: ConversationLifecycleMetadata = field(
        default_factory=ConversationLifecycleMetadata.stateless,
    )
    session_id: str | None = None
    session_state: SessionData | None = None
    temporary: bool = False
    stream: StreamCollectionMetadata | None = None
    remote_chat_id: str | None = None
    model_selection: ModelSelection | None = None
    response: Any = field(default=None, metadata={"domain_exclude": True})
    responses: tuple[Any, ...] = field(
        default=(),
        metadata={"domain_exclude": True},
    )
    stream_text: str = field(default="", metadata={"domain_exclude": True})
    reply_collection: CollectedReply | None = field(default=None, metadata={"domain_exclude": True})

    @property
    def reply(self) -> ReplySnapshot | None:
        """Public evidence stays bound to what was observed, not a live DTO."""
        return self.reply_collection.terminal if self.reply_collection is not None else maybe_snapshot(self.response)

    @property
    def reply_frames(self) -> tuple[ReplySnapshot, ...]:
        if self.reply_collection is not None:
            return self.reply_collection.frames
        return tuple(snapshot for value in self.responses if (snapshot := maybe_snapshot(value)) is not None)

    @property
    def answer_text(self) -> str:
        if self.reply_collection is not None:
            return self.reply_collection.text
        reply = self.reply
        if reply is None:
            return ""
        # Compatibility for older in-process service adapters without an
        # observation receipt: native nonempty snapshots are authoritative.
        if reply.is_cumulative and reply.text.strip():
            return reply.text
        return self.stream_text or reply.text


class _ChatAccountChanged(RuntimeError):
    """Account binding changed while a conversation call was in progress."""


class _AttachmentChanged(RuntimeError):
    """An observed local file changed before this request could be submitted."""


def _cleanup_evidence(
    value: Any, cid: str | None, *, retain: bool, source: str, allow_completed: bool = False,
    allow_legacy_id: bool = False,
) -> CleanupObservation:
    """An unrelated, absent, or contradictory callback is not proof."""
    if cid is None:
        return CleanupObservation(source=source)
    observation = value if isinstance(value, CleanupObservation) else getattr(value, "cleanup_observation", None)
    allowed = {CleanupState.RETAINED} if retain else {CleanupState.PENDING}
    if not retain and allow_completed:
        allowed.update((CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED))
    if isinstance(observation, CleanupObservation):
        if observation.upstream_chat_id == cid and observation.state in allowed:
            return observation
    elif allow_legacy_id and value == cid:
        # Older response-scheduling adapters return the exact scheduled CID,
        # never evidence of an upstream deletion.
        return cleanup_observation_for_policy(cid, retain_chat=retain, source=source)
    return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)


class _FrameCleanup:
    """Track acceptance independently of durable cleanup registration."""

    def __init__(self, service: "ChatService", *, retain_chat: bool, delay: int | None, source: str, owner: str,
                 reschedule_pending: bool = False, hold_in_flight: bool = False):
        self.service = service
        self.retain_chat = retain_chat
        self.delay = delay
        self.source = source
        self.owner = owner
        self.reschedule_pending = reschedule_pending
        self.hold_in_flight = hold_in_flight
        self.observed: set[str] = set()
        self.registered: set[str] = set()
        self.failed: set[str] = set()
        self.observations: dict[str, CleanupObservation] = {}

    def _schedule(self, cid: str, *, retain: bool, delay: int | None, reschedule: bool) -> CleanupObservation:
        try:
            options: dict[str, Any] = {
                "retain_chat": retain, "delete_after_seconds": delay, "source": self.source,
                "_owner_account": self.owner,
            }
            if reschedule:
                options["reschedule_pending"] = True
            value = self.service._dependencies.schedule_chat_cleanup(cid, **options)
            return _cleanup_evidence(value, cid, retain=retain, source=self.source,
                                     allow_completed=not self.hold_in_flight or reschedule)
        except Exception:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=self.source)

    def _record(self, cid: str, observation: CleanupObservation) -> None:
        self.observations[cid] = observation
        if observation.state is CleanupState.FAILED:
            self.failed.add(cid)
            self.registered.discard(cid)
        else:
            self.failed.discard(cid)
            self.registered.add(cid)

    def observe(self, value: Any) -> None:
        cid = self.service._response_chat_id(value)
        if not cid or cid in self.observed:
            return
        # Receiving a CID proves the request might have committed even when
        # the cleanup database is unavailable. Never replay on that basis.
        self.observed.add(cid)
        self._record(cid, self._schedule(cid, retain=self.retain_chat or self.hold_in_flight,
            delay=None if self.hold_in_flight else self.delay, reschedule=self.reschedule_pending))

    def finalize(self, cid: str, value: Any, *, delete_after_seconds: int | None) -> CleanupObservation:
        self.observed.add(cid)
        observed = _cleanup_evidence(value, cid, retain=self.retain_chat, source=self.source,
                                     allow_completed=True, allow_legacy_id=True)
        self._record(cid, observed)
        if cid in self.failed:
            self.fallback(immediate=True, delete_after_seconds=delete_after_seconds)
            observed = self.observations[cid]
        return observed

    def fallback(self, *, immediate: bool, delete_after_seconds: int | None = None) -> None:
        for cid in sorted(self.observed):
            self._record(cid, self._schedule(cid, retain=self.retain_chat,
                delay=delete_after_seconds if immediate else self.delay,
                reschedule=immediate or self.reschedule_pending))




class ChatService:
    """Own request construction and execution below both MCP presentation layers."""

    def __init__(self, dependencies: ChatServiceDependencies):
        self._dependencies = dependencies

    @staticmethod
    def _account_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "The conversation account could not be verified.",
                                    verification_status="account_mismatch_or_unbound")

    @staticmethod
    def _attachment_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED, "A local attachment no longer matches the validated file; this submission was blocked.",
            verification_status="input_file_identity_changed",
        )

    async def generate(self, request: ChatRequest) -> DomainResult[ChatOperationData]:
        return await self._generate(request, stream=False)

    async def generate_stream(self, request: ChatRequest) -> DomainResult[ChatOperationData]:
        return await self._generate(request, stream=True)

    async def _generate(self, request: ChatRequest, *, stream: bool) -> DomainResult[ChatOperationData]:
        """Own one-shot submission, observation, retry, and exact cleanup for both surfaces."""
        if not attachments_match(request.files, request.attachment_observations):
            return self._attachment_failure()
        initiating_owner = self._dependencies.account_key_provider()
        normalized_model = self._dependencies.normalize_model(request.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        if self._dependencies.account_key_provider() != initiating_owner:
            return self._account_failure()
        try:
            client, owner = await self._prepare_client(expected_owner=initiating_owner)
        except _ChatAccountChanged:
            return self._account_failure()

        for attempt in range(2):
            observer = _FrameCleanup(self, retain_chat=request.retain_chat,
                delay=(request.delete_after_seconds if request.retain_chat else
                       max(DEFAULT_SESSION_MAX_AGE_SECONDS, request.delete_after_seconds or 0)),
                source=request.cleanup_source, owner=owner, hold_in_flight=True)
            identity = _ReplyIdentity()
            conflict = False
            responses: list[Any] = []
            snapshots: list[ReplySnapshot] = []
            reply_callbacks = ReplyCallbackSnapshots()
            cleanup_response = None
            chat = None
            completed = False
            generation_cancelled = False

            def observe(value: Any, *, response_frame: bool = False) -> None:
                nonlocal identity, conflict, cleanup_response
                try:
                    got = _ReplyIdentity.observed(value)
                    # A single reply can contain multiple selected candidates.
                    # CID/RID must remain exact; candidate selection will be
                    # resolved from the terminal frame, without mixing text.
                    identity = identity.merge(replace(got, rcid=None))
                except _ChatIdentityChanged:
                    conflict = True
                    return
                if not response_frame:
                    reply_callbacks.observe(value)
                if got.cid:
                    observer.observe(value)
                    if response_frame or cleanup_response is None:
                        cleanup_response = value

            def ensure_scope() -> None:
                if self._dependencies.account_key_provider() != owner:
                    raise _ChatAccountChanged("Conversation account changed")
                if conflict:
                    raise _ChatIdentityChanged("Conversation reply identity changed")

            async def collect() -> Any:
                ensure_scope()
                if not attachments_match(request.files, request.attachment_observations):
                    raise _AttachmentChanged()
                if not stream:
                    output = await client.generate_content(**request_kwargs)
                    responses.append(output)
                    observe(output, response_frame=True)
                    ensure_scope()
                    if output is not None:
                        snapshots.append(reply_callbacks.delivered(output))
                    return output
                async for output in client.generate_content_stream(**request_kwargs):
                    responses.append(output)
                    observe(output, response_frame=True)
                    ensure_scope()
                    snapshots.append(reply_callbacks.delivered(output))
                return responses[-1] if responses else None

            def late(done: asyncio.Future[Any]) -> None:
                if not done.cancelled() and done.exception() is None and done.result() is not None:
                    observe(done.result(), response_frame=True)
                if chat is not None:
                    observe(chat)
                observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)

            try:
                ensure_scope()
                request_kwargs = self._one_shot_kwargs(request, effective_model=effective_model)
                factory = getattr(type(client), "create_cleanup_chat", None)
                chat = factory(client) if callable(factory) else None
                if chat is not None:
                    request_kwargs["chat"] = chat
                ensure_scope()
                try:
                    with observe_cleanup_frames(observe), model_policy_scope(
                        "query", allow_fallback=True, requested_alias=normalized_model,
                    ):
                        response = await await_before_deadline(collect(), timeout=None, on_late=late)
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    generation_cancelled = current is not None and current.cancelling() > 0
                    raise
                except (_ChatAccountChanged, _ChatIdentityChanged, _AttachmentChanged):
                    raise
                except Exception as error:
                    if chat is not None:
                        observe(chat)
                    ensure_scope()
                    # A failed cleanup write is still acceptance evidence.
                    if attempt == 0 and not observer.observed and not responses and not isinstance(error, TimeoutError):
                        from gemini_web_core.services.resilience import is_transient_error, try_auto_refresh_auth
                        if is_transient_error(error) or await try_auto_refresh_auth(error):
                            ensure_scope()
                            await asyncio.sleep(0.5)
                            ensure_scope()
                            client = self._dependencies.client_provider()
                            ensure_scope()
                            continue
                    raise

                if chat is not None:
                    observe(chat)
                ensure_scope()
                if response is None:
                    observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)
                    ensure_scope()
                    cleanup = observer.observations.get(identity.cid or "", CleanupObservation(source=request.cleanup_source))
                    completed = True
                    return DomainResult.failure(
                        DomainErrorCode.UPSTREAM_CHANGED, "Gemini returned no response frames.",
                        requested_backend=request.model, verification_status="upstream_response_missing",
                        details={"service": "chat", "lifecycle": ConversationLifecycleMetadata.stateless(
                            upstream_chat_id=identity.cid, retain_chat=request.retain_chat,
                            delete_after_seconds=request.delete_after_seconds, cleanup=cleanup)},
                    )
                projection = collect_reply(snapshots, stream=stream)
                # Legacy opaque identifiers can match sources, but cannot
                # silently contradict a recognized routing identity.
                identity.merge(_ReplyIdentity(projection.terminal.identity.cid, projection.terminal.rid))
                if stream:
                    responses = [responses[index] for index in projection.selected_indices]
                # Cleanup must use the exact proven chat, not a last frame
                # which omitted its identity or an unrelated callback CID.
                cleanup_target = cleanup_response if cleanup_response is not None else response
                target_identity = _ReplyIdentity.observed(cleanup_target)
                if identity.cid and target_identity.cid not in (None, identity.cid):
                    raise _ChatIdentityChanged("The cleanup target's identity changed")
                if identity.cid and target_identity.cid is None:
                    # The SDK may clear a mutable ModelOutput's metadata
                    # after its frame was delivered. Use the original immutable
                    # CID observation, never adopt a contradictory new CID.
                    cleanup_target = SimpleNamespace(cid=identity.cid, metadata=[identity.cid])
                try:
                    scheduled = await self._finalize_one_shot(cleanup_target, request,
                        expected_account=owner, chat_id=identity.cid)
                except Exception:
                    scheduled = None
                ensure_scope()
                cleanup = (observer.finalize(identity.cid, scheduled, delete_after_seconds=request.delete_after_seconds)
                           if identity.cid else CleanupObservation(source=request.cleanup_source))
                ensure_scope()
                completed = True  # finalization and bounded pinned fallback have both run
                if observer.failed:
                    raise RuntimeError("Conversation cleanup could not be persisted.")
                if (attempt == 0 and is_generation_failure_reply(projection.text)
                        and not extract_response_artifacts(projection.terminal)):
                    # This is an explicit rejected answer, not an ambiguous
                    # accepted transport failure. Its own chat is already finalized.
                    await asyncio.sleep(0.5)
                    ensure_scope()
                    continue
                return self._reply_result(ChatOperationData(
                    requested_model=request.model, normalized_model=normalized_model, effective_model=effective_model,
                    lifecycle=ConversationLifecycleMetadata.stateless(
                        upstream_chat_id=identity.cid, retain_chat=request.retain_chat,
                        delete_after_seconds=request.delete_after_seconds, cleanup=cleanup,
                    ),
                    temporary=request.temporary, remote_chat_id=identity.cid,
                    response=response, responses=tuple(responses) if stream else (),
                    stream=projection.stream, stream_text=projection.text if stream else "",
                    reply_collection=projection,
                ))
            except _ChatAccountChanged:
                return self._account_failure()
            except _AttachmentChanged:
                return self._attachment_failure()
            except _ChatIdentityChanged:
                return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED,
                    "Gemini returned inconsistent reply identities; no reply was returned.",
                    verification_status="upstream_response_identity_mismatch")
            finally:
                if not generation_cancelled and not completed:
                    if chat is not None:
                        observe(chat)
                    observer.fallback(immediate=True, delete_after_seconds=request.delete_after_seconds)
        raise AssertionError("Unreachable chat retry state")

    async def start_session(
        self,
        request: StartSessionRequest,
    ) -> DomainResult[ChatOperationData]:
        initiating_owner = self._dependencies.account_key_provider()
        normalized_model = self._dependencies.normalize_model(request.model)
        effective_model = self._dependencies.resolve_model(normalized_model)
        if self._dependencies.account_key_provider() != initiating_owner:
            return self._account_failure()
        try:
            client, owner = await self._prepare_client(expected_owner=initiating_owner)
        except _ChatAccountChanged:
            return self._account_failure()
        start_kwargs: dict[str, Any] = {"model": effective_model}
        if request.include_gem_argument:
            start_kwargs["gem"] = request.gem_id
        session = client.start_chat(**start_kwargs)
        if self._dependencies.account_key_provider() != owner:
            return self._account_failure()
        created = self._dependencies.create_session(
            session,
            normalized_model,
            thinking_level=request.thinking_level,
            learning_mode=request.learning_mode,
            temporary=request.temporary,
            retain_chat=request.retain_chat,
            delete_after_seconds=request.delete_after_seconds,
        )
        if self._dependencies.account_key_provider() != owner:
            return self._account_failure()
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

    async def send_session(self, request: SessionMessageRequest) -> DomainResult[ChatOperationData]:
        return await self._send_session(request, stream=False)

    async def send_session_stream(self, request: SessionMessageRequest) -> DomainResult[ChatOperationData]:
        return await self._send_session(request, stream=True)

    async def _send_session(self, request: SessionMessageRequest, *, stream: bool) -> DomainResult[ChatOperationData]:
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
            return await self._send_session_locked(request, state, stream=stream)

    def _session_owned(self, state: SessionData, owner: str) -> bool:
        return bool(state.account_key == owner and state.lifecycle_state is SessionLifecycleState.ACTIVE
                    and self._dependencies.account_key_provider() == owner)

    async def _send_session_locked(
        self, request: SessionMessageRequest, state: SessionData, *, stream: bool,
    ) -> DomainResult[ChatOperationData]:
        owner = state.account_key
        if not owner or not self._session_owned(state, owner):
            return self._account_failure()
        if request.recover_only:
            return await self._recover_session_pending(request, state)
        if state.pending_turn is not None:
            return self._session_pending_failure()
        if not attachments_match(request.files, request.attachment_observations):
            return self._attachment_failure()
        try:
            original = _ReplyIdentity.observed(state.session)
        except _ChatIdentityChanged:
            return self._session_pending_failure()
        prior_cid = state.upstream_chat_id if is_valid_remote_chat_id(state.upstream_chat_id) else original.cid
        if prior_cid and original.cid and prior_cid != original.cid:
            return self._session_pending_failure()
        prior_metadata = tuple(getattr(state.session, "metadata", ()) or ())
        prior_output = getattr(state.session, "last_output", None)
        if not prior_metadata and prior_cid:
            prior_metadata = (prior_cid,)

        # Authenticate first, but save any explicit retention change before
        # running the due-cleanup pass. The policy lock protects the live chat.
        prepared_client = None
        try:
            if request.prepare_client:
                prepared_client, _ = await self._prepare_client(expected_owner=owner, run_cleanup=False)
        except _ChatAccountChanged:
            return self._account_failure()
        if not self._session_owned(state, owner):
            return self._account_failure()
        if not attachments_match(request.files, request.attachment_observations):
            return self._attachment_failure()
        policy, failure = self._apply_session_policy(request, state, owner=owner)
        if failure is not None:
            return failure
        if prepared_client is not None:
            await self._dependencies.cleanup_due_remote_chats(prepared_client)
            if not self._session_owned(state, owner):
                return self._account_failure()
        # A queued send must still refer to the exact session it locked.
        current = self._dependencies.lookup_session(request.session_id)
        if current.session is not state or not self._session_owned(state, owner):
            return self._account_failure()

        request_kwargs = self._session_request_kwargs(request, state)
        observer = _FrameCleanup(self, retain_chat=state.retain_chat,
            delay=(state.delete_after_seconds if state.retain_chat else
                   max(DEFAULT_SESSION_MAX_AGE_SECONDS, state.delete_after_seconds or 0)),
            source=request.cleanup_source, owner=owner, reschedule_pending=True)

        def preserve_binding() -> None:
            if state.account_key != owner:
                return
            # The shared SDK may update its mutable local session even when
            # its returned candidate was not the requested conversation.
            state.upstream_chat_id = prior_cid
            if hasattr(state.session, "metadata"):
                state.session.metadata = list(prior_metadata)
            if hasattr(state.session, "cid") and self._response_chat_id(state.session) != prior_cid:
                state.session.cid = prior_cid or ""
            if hasattr(state.session, "last_output"):
                state.session.last_output = prior_output

        reply_callbacks = ReplyCallbackSnapshots(retain_stream=stream)

        def observe_session(value: Any, *, register: bool = True) -> None:
            if state.account_key != owner:
                return
            try:
                identity = _ReplyIdentity.observed(value)
            except _ChatIdentityChanged:
                return
            cid = identity.cid
            if not cid or (prior_cid and prior_cid != cid):
                return
            if state.pending_turn is not None and state.pending_turn[0] not in ("", cid):
                return
            if self._remember_session_turn(state, value, cid, prior_metadata):
                state.unverified_chat_ids.add(cid)
            if register:
                observer.observe(value)
                reply_callbacks.observe(value)

        send = self._dependencies.send_session_message_stream if stream else self._dependencies.send_session_message
        try:
            sent = await self._send_session_request(send, request.session_id, request_kwargs,
                                                    observe=observe_session, expected_state=state,
                                                    files=request.files, observations=request.attachment_observations)
        except _AttachmentChanged:
            return self._attachment_failure()
        except BaseException as error:
            observe_session(state.session)
            if observer.failed:
                observer.fallback(immediate=False)
            if self._ambiguous_session_error(error):
                self._protect_ambiguous_session_turn(state, prior_metadata)
                if isinstance(error, asyncio.CancelledError):
                    raise
                if not self._session_owned(state, owner):
                    return self._account_failure()
                return await self._recover_session_pending(request, state)
            if not self._session_owned(state, owner):
                return self._account_failure()
            raise

        if not sent.ok or sent.session is None:
            if not self._session_owned(state, owner):
                return self._account_failure()
            return self._copy_failure(sent)
        if sent.session is not state:
            self._protect_ambiguous_session_turn(state, prior_metadata)
            return self._account_failure()
        if stream and not isinstance(sent.response, (list, tuple)):
            self._protect_ambiguous_session_turn(state, prior_metadata)
            return self._session_pending_failure()
        responses = tuple(sent.response or ()) if stream else (sent.response,)
        final_response = responses[-1] if responses else None

        # Bind a returned terminal identity even if an older client did not
        # call the early-frame observer. Never bind an unrelated/preceding turn.
        try:
            terminal = reply_callbacks.delivered(final_response)
            returned = _ReplyIdentity.observed(terminal)
        except _ChatIdentityChanged:
            preserve_binding()
            self._protect_ambiguous_session_turn(state, prior_metadata)
            pending = state.pending_turn
            self._hold_pending_session(state, pending[0] if pending else prior_cid,
                                       owner=owner, source=request.cleanup_source)
            if not self._session_owned(state, owner):
                return self._account_failure()
            if pending and all(pending):
                return await self._recover_session_pending(request, state)
            return self._session_pending_failure()
        if prior_cid and returned.cid and returned.cid != prior_cid:
            preserve_binding()
            self._protect_ambiguous_session_turn(state, prior_metadata)
            self._hold_pending_session(state, prior_cid, owner=owner, source=request.cleanup_source)
            return self._session_pending_failure() if self._session_owned(state, owner) else self._account_failure()
        prior_rid = prior_metadata[1] if len(prior_metadata) > 1 else None
        if state.pending_turn is None and prior_rid and (not returned.rid or returned.rid == prior_rid):
            preserve_binding()
            self._protect_ambiguous_session_turn(state, prior_metadata)
            self._hold_pending_session(state, prior_cid, owner=owner, source=request.cleanup_source)
            return self._session_pending_failure() if self._session_owned(state, owner) else self._account_failure()
        observe_session(terminal, register=False)
        if not self._session_owned(state, owner):
            # The original request may have committed. Keep only its opaque
            # identity and its old-account grace period, not its private reply.
            observe_session(terminal)
            self._protect_ambiguous_session_turn(state, prior_metadata)
            return self._account_failure()
        if not self._session_reply_matches_pending(state, terminal):
            preserve_binding()
            self._hold_pending_session(state, state.pending_turn[0] if state.pending_turn else prior_cid,
                                       owner=owner, source=request.cleanup_source)
            return await self._recover_session_pending(request, state)

        try:
            matching_pairs = []
            for response in responses:
                snapshot = terminal if response is final_response else reply_callbacks.delivered(response)
                if prior_cid and snapshot.identity.cid and snapshot.identity.cid != prior_cid:
                    continue
                if self._session_reply_matches_pending(state, snapshot):
                    matching_pairs.append((response, snapshot))
            projection = collect_reply(tuple(snapshot for _, snapshot in matching_pairs), stream=stream)
        except _ChatIdentityChanged:
            preserve_binding()
            self._protect_ambiguous_session_turn(state, prior_metadata)
            self._hold_pending_session(state, prior_cid or returned.cid, owner=owner, source=request.cleanup_source)
            return self._session_pending_failure() if self._session_owned(state, owner) else self._account_failure()
        if (not projection.text.strip()
                and not any(self._session_reply_has_content(snapshot) for _, snapshot in matching_pairs)):
            observe_session(terminal if returned.cid else state.session)
            self._protect_ambiguous_session_turn(state, prior_metadata)
            if observer.failed:
                observer.fallback(immediate=False)
            return await self._recover_session_pending(request, state)
        matching = tuple(matching_pairs[index][0] for index in projection.selected_indices) if stream else ()

        cid = returned.cid or prior_cid or self._session_chat_id(state)
        pending_before = state.pending_turn
        if cid and pending_before is None:
            # Keep the original conversation protected while applying its
            # final cleanup policy, including old SDK replies without metadata.
            state.pending_turn = (cid, returned.rid or "", returned.rcid)
            state.unverified_chat_ids.add(cid)
            pending_before = state.pending_turn
        cleanup = self._completed_session_cleanup(request, state, cid, owner=owner, policy=policy,
                                                  refresh=bool(observer.observed))
        if not self._session_owned(state, owner):
            self._hold_pending_session(state, cid, owner=owner, source=request.cleanup_source)
            return self._account_failure()
        if state.pending_turn != pending_before:
            self._hold_pending_session(state, state.pending_turn[0] if state.pending_turn else cid,
                                       owner=owner, source=request.cleanup_source)
            return self._session_pending_failure()
        if cleanup.state is CleanupState.FAILED:
            self._hold_pending_session(state, cid, owner=owner, source=request.cleanup_source)
            return self._session_cleanup_failure()
        if cid:
            state.upstream_chat_id = cid
            state.unverified_chat_ids.discard(cid)
            state.pending_turn = None
        return self._session_reply_result(
            request, state, response=final_response, responses=matching,
            stream_text=projection.text if stream else "", stream=projection.stream,
            reply_collection=projection,
            remote_chat_id=cid, cleanup=cleanup, request_id=sent.meta.request_id,
            verification_status=sent.meta.verification_status,
        )

    @staticmethod
    async def _send_session_request(
        send: Callable[..., Awaitable[SessionOperationResult]], session_id: str, arguments: dict[str, Any],
        *, observe: Callable[[Any], None], expected_state: SessionData,
        files: tuple[str, ...] = (), observations: tuple[AttachmentObservation, ...] = (),
    ) -> SessionOperationResult:
        from gemini_web_core.thinking_client import strict_session_recovery_scope

        async def send_once() -> SessionOperationResult:
            if not attachments_match(files, observations):
                raise _AttachmentChanged()
            # The transport may report identity while acknowledging cancellation.
            with strict_session_recovery_scope(), observe_cleanup_frames(observe), model_policy_scope("query"):
                return await send(session_id, **arguments)

        def late(done: asyncio.Future[Any]) -> None:
            if done.cancelled() or done.exception() is not None:
                return
            result = done.result()
            if not isinstance(result, SessionOperationResult) or result.session is not expected_state:
                return
            values = result.response if isinstance(result.response, (tuple, list)) else (result.response,)
            # The terminal selected reply defines the candidate if the
            # transport did not provide an earlier identity observation.
            for value in reversed(values):
                observe(value)

        return cast(SessionOperationResult, await await_before_deadline(
            send_once(), timeout=None, on_late=late,
        ))

    @staticmethod
    def _remember_session_turn(state: SessionData, value: Any, cid: str, previous: tuple[Any, ...]) -> bool:
        try:
            observed = _ReplyIdentity.observed(value)
        except _ChatIdentityChanged:
            return False
        if observed.cid != cid:
            return False
        rid, rcid = observed.rid or "", observed.rcid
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
        else:
            return False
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
        return (isinstance(error, (TimeoutError, ConnectionError, EOFError, APIError, GeminiError, asyncio.CancelledError))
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
        try:
            observed = _ReplyIdentity.observed(response)
        except _ChatIdentityChanged:
            return False
        return bool(pending[0] and observed.cid == pending[0]
                    and (not pending[1] or observed.rid == pending[1])
                    and (pending[2] is None or observed.rcid == pending[2]))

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
        from gemini_web_core.services.web_context_transport import fetch_workflow_turn

        pending = state.pending_turn
        owner = state.account_key
        if not owner or not self._session_owned(state, owner):
            return self._account_failure()
        if not pending or not pending[0] or not pending[1] or state._send_lock.locked():
            return self._session_pending_failure()
        cid, rid, rcid = pending
        try:
            client = getattr(state.session, "geminiclient", None) or self._dependencies.client_provider()
        except Exception:
            return self._session_pending_failure() if self._session_owned(state, owner) else self._account_failure()
        if not self._session_owned(state, owner):
            return self._account_failure()
        if state.pending_turn != pending:
            return self._session_pending_failure()
        try:
            result = await fetch_workflow_turn(client, cid, rid, rcid)
        except Exception:
            return self._session_pending_failure() if self._session_owned(state, owner) else self._account_failure()
        if not self._session_owned(state, owner):
            return self._account_failure()
        if state.pending_turn != pending:
            return self._session_pending_failure()
        if (not isinstance(result, dict) or result.get("chat_id") != cid or result.get("rid") != rid
                or (rcid is not None and result.get("rcid") != rcid) or result.get("completed") is not True
                or result.get("input_required") or not isinstance(result.get("text"), str)
                or not result["text"].strip() or not isinstance(result.get("rcid"), str)
                or not result["rcid"].strip()):
            return self._session_pending_failure()
        metadata = [cid, rid, result["rcid"]]
        output = ModelOutput(metadata=metadata, candidates=[Candidate(rcid=result["rcid"], text=result["text"])])
        try:
            projection = collect_reply((snapshot_reply(output),), stream=False)
        except _ChatIdentityChanged:
            return self._session_pending_failure()
        cleanup = self._completed_session_cleanup(request, state, cid, owner=owner, policy=None, refresh=True)
        if not self._session_owned(state, owner):
            self._hold_pending_session(state, cid, owner=owner, source=request.cleanup_source)
            return self._account_failure()
        if state.pending_turn != pending:
            self._hold_pending_session(state, state.pending_turn[0] if state.pending_turn else cid,
                                       owner=owner, source=request.cleanup_source)
            return self._session_pending_failure()
        if cleanup.state is CleanupState.FAILED:
            self._hold_pending_session(state, cid, owner=owner, source=request.cleanup_source)
            return self._session_cleanup_failure()
        state.session.metadata = metadata
        state.session.last_output = output
        state.upstream_chat_id = cid
        state.pending_turn = None
        state.unverified_chat_ids.discard(cid)
        return self._session_reply_result(
            request, state, response=output, stream_text=projection.text, remote_chat_id=cid, cleanup=cleanup,
            reply_collection=projection,
            request_id=SessionOperationResult.success(state, output).meta.request_id,
            verification_status="original_session_reply_verified",
        )

    async def _prepare_client(self, *, expected_owner: str | None = None, run_cleanup: bool = True) -> tuple[Any, str]:
        initial = expected_owner if expected_owner is not None else self._dependencies.account_key_provider()

        def verify_initial() -> None:
            if initial is not None and self._dependencies.account_key_provider() != initial:
                raise _ChatAccountChanged("Conversation account changed while authenticating")

        verify_initial()
        try:
            await self._dependencies.client_initializer()
        except Exception as error:
            verify_initial()
            from gemini_web_core.services.resilience import is_transient_error, try_auto_refresh_auth
            if is_transient_error(error):
                await asyncio.sleep(0.5)
                verify_initial()
                await self._dependencies.client_initializer()
            elif not await try_auto_refresh_auth(error):
                verify_initial()
                raise
        verify_initial()
        owner = self._dependencies.account_key_provider()
        if not owner:
            raise _ChatAccountChanged("Conversation account could not be verified")
        # Authentication can replace the process-global client instance.
        client = self._dependencies.client_provider()
        if self._dependencies.account_key_provider() != owner:
            raise _ChatAccountChanged("Conversation account changed during client acquisition")
        if run_cleanup:
            await self._dependencies.cleanup_due_remote_chats(client)
            if self._dependencies.account_key_provider() != owner:
                raise _ChatAccountChanged("Conversation account changed while cleaning earlier chats")
        return client, owner

    async def _finalize_one_shot(
        self, response: Any, request: ChatRequest, *, expected_account: str, chat_id: str | None,
    ) -> CleanupObservation | str | None:
        finalize = self._dependencies.finalize_response_cleanup
        kwargs = dict(retain_chat=request.retain_chat, delete_after_seconds=request.delete_after_seconds,
                      source=request.cleanup_source)
        if finalize is not None:
            return await finalize(response, expected_account=expected_account, **kwargs)
        if chat_id:
            return self._dependencies.schedule_chat_cleanup(
                chat_id, **kwargs, reschedule_pending=True, _owner_account=expected_account)
        # Legacy response seam cannot identify a chat we have not observed.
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

    @staticmethod
    def _session_cleanup_failure() -> DomainResult[ChatOperationData]:
        return DomainResult.failure(DomainErrorCode.INTERNAL_ERROR,
            "The session reply cannot be released until its cleanup policy is saved.",
            verification_status="cleanup_policy_not_saved",
            suggested_action="Use recover_only to read the original turn; do not resend.")

    def _apply_session_policy(
        self, request: SessionMessageRequest, state: SessionData, *, owner: str,
    ) -> tuple[tuple[str, CleanupObservation] | None, DomainResult[ChatOperationData] | None]:
        """Persist the exact account/CID policy before any remote send."""
        if request.retain_chat is None and request.delete_after_seconds is None:
            return None, None
        retain = state.retain_chat if request.retain_chat is None else request.retain_chat
        ttl = state.delete_after_seconds if request.delete_after_seconds is None else max(0, request.delete_after_seconds)
        cid = self._session_chat_id(state)
        policy = None
        if cid:
            effective_ttl = DEFAULT_SESSION_MAX_AGE_SECONDS if ttl is None else ttl
            try:
                value = self._dependencies.schedule_chat_cleanup(
                    cid, retain_chat=retain, delete_after_seconds=effective_ttl,
                    source=request.cleanup_source, _owner_account=owner,
                    reschedule_pending=request.delete_after_seconds is not None,
                )
            except Exception:
                value = None
            if not self._session_owned(state, owner):
                return None, self._account_failure()
            observation = _cleanup_evidence(value, cid, retain=retain, source=request.cleanup_source)
            if observation.state is CleanupState.FAILED:
                return None, self._session_cleanup_failure()
            policy = (cid, observation)
        if not self._session_owned(state, owner):
            return None, self._account_failure()
        state.retain_chat, state.delete_after_seconds = retain, ttl
        return policy, None

    def _hold_pending_session(self, state: SessionData, cid: str | None, *, owner: str, source: str) -> None:
        """Do not leave a recoverable original turn with an expired cleanup deadline."""
        if not cid or not is_valid_remote_chat_id(cid) or state.account_key != owner:
            return
        delay = (state.delete_after_seconds if state.retain_chat else
                 max(DEFAULT_SESSION_MAX_AGE_SECONDS, state.delete_after_seconds or 0))
        observer = _FrameCleanup(self, retain_chat=state.retain_chat, delay=delay,
                                 source=source, owner=owner, reschedule_pending=True)
        observer.observe(_ReplyIdentity(cid=cid))

    def _completed_session_cleanup(
        self, request: SessionMessageRequest, state: SessionData, cid: str | None, *, owner: str,
        policy: tuple[str, CleanupObservation] | None, refresh: bool,
    ) -> CleanupObservation:
        if cid is None:
            return CleanupObservation(source=request.cleanup_source)
        if not refresh and policy is not None and cid == policy[0]:
            return policy[1]
        delay = state.delete_after_seconds if state.delete_after_seconds is not None else DEFAULT_SESSION_MAX_AGE_SECONDS
        try:
            value = self._dependencies.schedule_chat_cleanup(
                cid, retain_chat=state.retain_chat, delete_after_seconds=delay,
                source=request.cleanup_source, reschedule_pending=refresh, _owner_account=owner,
            )
        except Exception:
            value = None
        return _cleanup_evidence(value, cid, retain=state.retain_chat, source=request.cleanup_source)

    def _session_reply_result(
        self,
        request: SessionMessageRequest,
        state: SessionData,
        *,
        response: Any,
        responses: Sequence[Any] = (),
        stream_text: str = "",
        stream: StreamCollectionMetadata | None = None,
        reply_collection: CollectedReply | None = None,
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
                reply_collection=reply_collection,
            ),
            request_id=request_id,
            verification_status=verification_status,
        )

    @staticmethod
    def _session_chat_id(state: SessionData) -> str | None:
        if is_valid_remote_chat_id(state.upstream_chat_id):
            return state.upstream_chat_id
        return ChatService._response_chat_id(state.session)

    @staticmethod
    def _response_chat_id(response: Any) -> str | None:
        try:
            return _ReplyIdentity.observed(response).cid
        except _ChatIdentityChanged:
            return None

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
            upstream_chat_id=ChatService._session_chat_id(state),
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
        reply = data.reply
        selection = model_selection_from_response(reply)
        warnings: list[DomainWarning] = []
        details: dict[str, Any] = {"service": "chat", "lifecycle": data.lifecycle}
        if selection is not None:
            data = replace(data, effective_model=selection.effective_model, model_selection=selection)
            details["model_selection"] = selection
            if selection.fallback_reason:
                warnings.append(DomainWarning(code="model_fallback", message="Verified Flash quota exhaustion selected Flash-Lite for this new request."))
            if not selection.thinking_selectable:
                warnings.append(DomainWarning(code="thinking_unavailable", message="Thinking strength is fixed in quota fallback; the requested strength was not applied."))
        final_text = data.answer_text
        if is_generation_failure_reply(final_text) and not extract_response_artifacts(reply):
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
