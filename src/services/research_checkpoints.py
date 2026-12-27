"""Cleanup checkpoint helpers for Deep Research workflows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..domain import CleanupObservation, CleanupState, OperationState
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.operation_store import OperationStore
from .research_helpers import ResearchCleanupPreconditionError, nonempty_identifier, research_chat_id as _default_research_chat_id
import sys


def _research_attr(name: str, fallback: Any) -> Any:
    mod = sys.modules.get("src.services.research")
    return getattr(mod, name, fallback) if mod is not None else fallback


RESEARCH_CLEANUP_SOURCE = "gemini_research"
RESEARCH_DEFERRED_CLEANUP_SECONDS = 1800

def research_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *,
    response: Any = None, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any],
) -> str:
    """Persist guard and cleanup queue before sending a research confirmation."""
    raw_chat_id = _research_attr("research_chat_id", _default_research_chat_id)(plan=plan, chat=chat, response=response)
    chat_id = raw_chat_id if isinstance(raw_chat_id, str) else None
    if chat_id is None:
        raise ResearchCleanupPreconditionError("No chat ID was observed before confirmation.")
    existing = store.get(operation_id)
    if not store.attach_late_chat(operation_id, chat_id):
        raise ResearchCleanupPreconditionError("Research cleanup protection is unavailable")
    if existing is not None and (existing.phase not in {"created", "plan_created", "chat_observed", "plan_outcome_unverified"}
                                 or (existing.phase == "plan_outcome_unverified" and not plan)):
        checkpoint_state, checkpoint_phase, checkpoint_verification = (
            existing.state, existing.phase, existing.verification_status,
        )
    else:
        checkpoint_state = OperationState.ACCEPTED.value
        checkpoint_phase = "plan_created" if plan else "chat_observed"
        checkpoint_verification = "plan_observed_start_not_confirmed"
    store.update(
        operation_id, state=checkpoint_state, phase=checkpoint_phase,
        upstream_chat_id=chat_id,
        upstream_operation_id=nonempty_identifier(getattr(plan, "research_id", None)),
        verification_status=checkpoint_verification,
    )
    metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    cleanup = schedule_chat_cleanup(
        chat_id, retain_chat=retain_chat,
        delete_after_seconds=(delete_after_seconds if retain_chat else
            max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
        source=source,
    )
    expected = CleanupState.RETAINED if retain_chat else CleanupState.PENDING
    if not isinstance(cleanup, CleanupObservation) or cleanup.state is not expected:
        raise ResearchCleanupPreconditionError("Research cleanup policy could not be persisted.")
    return chat_id


def research_late_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *, response: Any = None,
    retain_chat: bool, delete_after_seconds: int | None, source: str,
    schedule_chat_cleanup: Callable[..., Any],
) -> None:
    raw_chat_id = _research_attr("research_chat_id", _default_research_chat_id)(plan=plan, chat=chat, response=response)
    chat_id = raw_chat_id if isinstance(raw_chat_id, str) else None
    if not chat_id or not store.attach_late_chat(operation_id, chat_id):
        return
    existing = store.get(operation_id)
    metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    cleanup = schedule_chat_cleanup(
        chat_id, retain_chat=retain_chat,
        delete_after_seconds=(delete_after_seconds if retain_chat else
                              max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
        source=source,
    )
    expected = CleanupState.RETAINED if retain_chat else CleanupState.PENDING
    if not isinstance(cleanup, CleanupObservation) or cleanup.state is not expected:
        raise ResearchCleanupPreconditionError("Late research cleanup policy could not be persisted.")


@dataclass(frozen=True)
class ResearchCleanupCheckpoints:
    checkpoint: Callable[..., str]
    late_checkpoint: Callable[..., None]
    early_checkpoint: Callable[[Any], None]


def make_research_cleanup_checkpoints(
    store: OperationStore, record: Any, *, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any], worker_token: str | None = None,
) -> ResearchCleanupCheckpoints:
    """Bind early and late identities to the operation's account and cleanup guard."""
    operation_id = record.operation_id

    def attach_observed(plan: Any, chat: Any, response: Any = None) -> None:
        cid = _research_attr("research_chat_id", _default_research_chat_id)(plan=plan, chat=chat, response=response)
        if not cid:
            raise ResearchCleanupPreconditionError("No research chat ID was observed")
        metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
        values = metadata if isinstance(metadata, (list, tuple)) and metadata and metadata[0] == cid else ()
        rid = nonempty_identifier(values[1]) if len(values) > 1 else None
        rcid = nonempty_identifier(values[2]) if len(values) > 2 else None
        if not record.account_key or not store.attach_research_observation(
            operation_id, cid, account_key=record.account_key, response_id=rid, candidate_id=rcid,
        ):
            raise ResearchCleanupPreconditionError("Research identity could not be durably bound")

    def checkpoint(plan: Any, chat: Any, response: Any = None) -> str:
        attach_observed(plan, chat, response)
        if (not operation_account_matches(record)
                or (worker_token is not None and not store.is_worker_owner(operation_id, worker_token))):
            raise ResearchCleanupPreconditionError("Operation account changed")
        return research_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        )

    def late_checkpoint(plan: Any, chat: Any, response: Any = None) -> None:
        attach_observed(plan, chat, response)
        if (not operation_account_matches(record)
                or (worker_token is not None and not store.is_worker_owner(operation_id, worker_token))):
            return
        research_late_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        )

    def early_checkpoint(observed: Any) -> None:
        checkpoint(None, observed, None)

    return ResearchCleanupCheckpoints(checkpoint, late_checkpoint, early_checkpoint)
