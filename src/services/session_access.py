"""Account-scoped local session inventory and reset adapters.

The shared core owns the actual sessions and reset locks. The MCP surfaces
verify ownership before dispatch and deliberately discard a result after an
account change rather than exposing another account's session metadata.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.session_manager import SessionData, SessionOperationResult
from ..domain import DomainErrorCode, DomainResult, SessionLifecycleState


@dataclass(frozen=True)
class SessionInventory:
    owner: str | None
    owned: tuple[SessionData, ...]
    all_owned: bool


def session_account_failure() -> DomainResult[Any]:
    return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "The session account could not be verified.",
                                verification_status="account_mismatch_or_unbound")


def _owned(state: SessionData | None, sid: str, owner: str | None) -> bool:
    return bool(owner and state is not None and state.session_id == sid and state.account_key == owner
                and state.lifecycle_state is SessionLifecycleState.ACTIVE)


def read_session_inventory(
    list_sessions: Callable[[], Mapping[str, Any]],
    lookup_session: Callable[[str], SessionOperationResult],
) -> tuple[SessionInventory | None, DomainResult[Any] | None]:
    owner = current_account_key()
    identifiers = tuple(list_sessions())
    if current_account_key() != owner or (identifiers and not owner):
        return None, session_account_failure()
    owned: list[SessionData] = []
    all_owned = True
    for sid in identifiers:
        result = lookup_session(sid)
        if current_account_key() != owner:
            return None, session_account_failure()
        state = result.session if result.ok else None
        if state is None or not _owned(state, sid, owner):
            all_owned = False
            continue
        owned.append(state)
    return SessionInventory(owner, tuple(owned), all_owned), None


def public_session_items(inventory: SessionInventory) -> list[dict[str, Any]]:
    return [{"session_id": state.session_id, "model": state.model, "retain_chat": state.retain_chat,
             "lifecycle_state": state.lifecycle_state.value} for state in inventory.owned]


async def reset_owned_session(
    session_id: str, lookup_session: Callable[[str], SessionOperationResult],
    reset_session: Callable[[str], Awaitable[SessionOperationResult]],
) -> DomainResult[Any]:
    owner = current_account_key()
    if not owner:
        return session_account_failure()
    lookup = lookup_session(session_id)
    if current_account_key() != owner:
        return session_account_failure()
    if not lookup.ok or lookup.session is None:
        return lookup
    state = lookup.session
    if not _owned(state, session_id, owner):
        return session_account_failure()
    result = await reset_session(session_id)
    if current_account_key() != owner or (result.session is not None and result.session is not state):
        return session_account_failure()
    return result
