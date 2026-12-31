"""Application-level identity and account evidence shared by Notebook operations.

This module validates already-parsed DTOs, not RPC wire layouts. Native
Notebook project IDs are also interpolated into a transport path; picker and
source IDs are opaque and are never normalized into a different identity.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from gemini_web_core.infrastructure.account_identity import current_account_key


def is_notebook_identity(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 256
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value))


def is_native_notebook_identity(value: object) -> bool:
    return (isinstance(value, str) and is_notebook_identity(value)
            and not any(c in value for c in "\\?#%")
            and all(part not in {"", ".", ".."} for part in value.split("/")))


class NotebookChatReadError(RuntimeError):
    """A Notebook catalog or chat listing could not be verified."""

    def __init__(self, status: str):
        self.status = status
        super().__init__(f"Notebook read-back unavailable: {status}")


@dataclass(frozen=True)
class NotebookAccount:
    owner: str | None
    provider: Callable[[], str | None]

    def check(self) -> None:
        if not self.owner or self.provider() != self.owner:
            raise PermissionError("Gemini account changed or is unavailable.")


_active_account: ContextVar[NotebookAccount | None] = ContextVar("notebook_account", default=None)


@contextmanager
def notebook_account_scope(
    expected_account: str | None = None,
    provider: Callable[[], str | None] | None = None,
) -> Iterator[NotebookAccount]:
    """Reuse the original owner through nested catalog, pagination and read-back."""
    inherited = _active_account.get()
    if inherited is not None:
        inherited.check()
        if expected_account is not None and expected_account != inherited.owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        if provider is not None and provider() != inherited.owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        account = inherited
    else:
        effective_provider = provider or current_account_key
        account = NotebookAccount(expected_account or effective_provider(), effective_provider)
    token = _active_account.set(account)
    try:
        account.check()
        try:
            yield account
        except Exception:
            account.check()
            raise
        account.check()
    finally:
        _active_account.reset(token)


def verify_project_catalog(rows: Any) -> list[dict[str, Any]]:
    """All identities must be canonical and unique before selection or absence."""
    if not isinstance(rows, list):
        raise NotebookChatReadError("changed_shape")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not is_native_notebook_identity(row.get("id")):
            raise NotebookChatReadError("changed_shape")
        if row["id"] in seen:
            raise NotebookChatReadError("duplicate_notebook_id")
        seen.add(row["id"])
        if "title" in row and not isinstance(row["title"], str):
            raise NotebookChatReadError("changed_shape")
        if any(row.get(key) is not None and type(row[key]) is not int
               for key in ("project_type", "project_subtype", "source_count")):
            raise NotebookChatReadError("changed_shape")
        if row.get("source_count") is not None and row["source_count"] < 0:
            raise NotebookChatReadError("changed_shape")
    return rows


def verify_chat_rows(rows: Any, notebook_id: str) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        raise NotebookChatReadError("changed_shape")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not is_notebook_identity(row.get("id")):
            raise NotebookChatReadError("changed_shape")
        if row["id"] in seen:
            raise NotebookChatReadError("duplicate_chat_id")
        seen.add(row["id"])
        if row.get("project_id") not in (None, "", notebook_id):
            raise NotebookChatReadError("chat_project_mismatch")
    return rows
