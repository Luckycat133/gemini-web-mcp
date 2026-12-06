"""Shared chat application service for the primary and compact MCP adapters."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .chat import ChatService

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


class _FrameCleanup:
    """Keep a task-local durable fallback for every observed conversation."""

    def __init__(self, service: "ChatService", *, retain_chat: bool, delay: int | None, source: str, owner: str,
                 reschedule_pending: bool = False, hold_in_flight: bool = False):
        self.service = service
        self.retain_chat = retain_chat
        self.delay = delay
        self.source = source
        self.owner = owner
        self.reschedule_pending = reschedule_pending
        self.hold_in_flight = hold_in_flight
        self.registered: set[str] = set()
        self.failed: set[str] = set()

    def observe(self, value: Any) -> None:
        cid = self.service._response_chat_id(value)
        if not cid or cid in self.registered:
            return
        try:
            options: dict[str, Any] = {
                "retain_chat": self.retain_chat or self.hold_in_flight,
                "delete_after_seconds": None if self.hold_in_flight else self.delay,
                "source": self.source,
            }
            if self.reschedule_pending:
                options["reschedule_pending"] = True
            if self.service._dependencies.account_key_provider() != self.owner:
                options["_owner_account"] = self.owner
            result = self.service._dependencies.schedule_chat_cleanup(cid, **options)
            if isinstance(result, CleanupObservation) and result.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}:
                self.failed.add(cid)
                return
        except Exception:
            self.failed.add(cid)
            return
        self.failed.discard(cid)
        self.registered.add(cid)

    def fallback(self, *, immediate: bool, delete_after_seconds: int | None = None) -> None:
        for cid in self.registered | self.failed:
            try:
                options: dict[str, Any] = {"retain_chat": self.retain_chat,
                                           "delete_after_seconds": delete_after_seconds if immediate else self.delay,
                                           "source": self.source}
                if immediate or self.reschedule_pending:
                    options["reschedule_pending"] = True
                if self.service._dependencies.account_key_provider() != self.owner:
                    options["_owner_account"] = self.owner
                result = self.service._dependencies.schedule_chat_cleanup(cid, **options)
                if isinstance(result, CleanupObservation) and result.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}:
                    self.failed.add(cid)
                else:
                    self.failed.discard(cid)
            except Exception:
                self.failed.add(cid)



__all__ = ['CleanupStrategy', 'ChatServiceDependencies', 'ChatRequest', 'StartSessionRequest', 'SessionMessageRequest', 'ChatOperationData', '_FrameCleanup']
