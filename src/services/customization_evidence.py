"""Application evidence shared by private Skill and Gem metadata operations."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeGuard

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.deadlines import await_before_deadline


def is_customization_id(value: object) -> TypeGuard[str]:
    return (isinstance(value, str) and 1 <= len(value) <= 256
            and all(character.isprintable() and not character.isspace() for character in value))


def account_identity(provider: Callable[[], str | None]) -> str | None:
    try:
        owner = provider()
    except Exception:
        return None
    return owner if isinstance(owner, str) and owner else None


@dataclass(frozen=True)
class CustomizationAccount:
    owner: str
    provider: Callable[[], str | None]

    def check(self) -> None:
        if not self.owner or account_identity(self.provider) != self.owner:
            raise PermissionError("Gemini account changed or is unavailable.")

    async def invoke(self, callback: Callable[..., Awaitable[Any]], *args: Any,
                     timeout: float, **kwargs: Any) -> Any:
        """Fence before creating the callback's coroutine, at dispatch and on failure."""
        async def issue() -> Any:
            self.check()
            with customization_account_scope(self):
                return await callback(*args, **kwargs)

        self.check()
        try:
            result = await await_before_deadline(issue(), timeout=timeout)
        except Exception:
            self.check()
            raise
        self.check()
        return result


_active_account: ContextVar[CustomizationAccount | None] = ContextVar("customization_account", default=None)


def current_customization_account(provider: Callable[[], str | None] = current_account_key,
                                  *, expected_account: str | None = None) -> CustomizationAccount:
    owner = expected_account or account_identity(provider)
    active = _active_account.get()
    if not owner or (active is not None and active.owner != owner):
        raise PermissionError("Gemini account changed or is unavailable.")
    account = active or CustomizationAccount(owner, provider)
    account.check()
    if account_identity(provider) != account.owner:
        raise PermissionError("Gemini account changed or is unavailable.")
    return account


@contextmanager
def customization_account_scope(account: CustomizationAccount) -> Iterator[None]:
    account.check()
    inherited = _active_account.get()
    if inherited is not None:
        inherited.check()
        if inherited.owner != account.owner:
            raise PermissionError("Gemini account changed or is unavailable.")
    token = _active_account.set(inherited or account)
    try:
        yield
    finally:
        _active_account.reset(token)
