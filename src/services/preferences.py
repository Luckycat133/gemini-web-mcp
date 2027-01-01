"""Account-bound permission preferences with single writes and exact read-back.

Only returned native actions and the observed browser identity are writable.
Catalog defaults are distinct from stored grants, and no native identity or
callback exception text is included in public results or logs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from gemini_web_core.client_manager import ClientAuthenticationRequired, ClientRateLimited
from ..domain import DomainErrorCode, DomainResult
from ..domain.preferences import PermissionRecord
from gemini_web_core.domain.results import classify_exception
from gemini_web_core.services.deadlines import await_before_deadline
from .preferences_identity import (
    ATTR_REMY_CHOICE_ID as ATTR_REMY_CHOICE_ID,
    ATTR_USER_CONSENT_STATE as ATTR_USER_CONSENT_STATE,
    BROWSER_ATTRIBUTE_INDEX as BROWSER_ATTRIBUTE_INDEX,
    CHOICE_AUTOMATIC_CANONICAL as CHOICE_AUTOMATIC_CANONICAL,
    CHOICE_AUTOMATIC_PREFIX as CHOICE_AUTOMATIC_PREFIX,
    CHOICE_REMOTE_ONLY as CHOICE_REMOTE_ONLY,
    DEFAULT_LIMIT as DEFAULT_LIMIT,
    MAX_LABEL as MAX_LABEL,
    MAX_LIMIT as MAX_LIMIT,
    MAX_OFFSET as MAX_OFFSET,
    MIN_LIMIT as MIN_LIMIT,
    MIN_OFFSET as MIN_OFFSET,
    STATE_ALWAYS_ALLOW as STATE_ALWAYS_ALLOW,
    STATE_ALWAYS_ASK as STATE_ALWAYS_ASK,
    _BROWSER_MODES as _BROWSER_MODES,
    _BROWSER_TOOL_FUNCTION as _BROWSER_TOOL_FUNCTION,
    _HEX64 as _HEX64,
    _PERMISSIONS as _PERMISSIONS,
    _SETTING_EVIDENCE as _SETTING_EVIDENCE,
    _STATE_NAMES as _STATE_NAMES,
    _PreferencesIdentityMixin,
    _Records,
)

from .preferences_mutations import _PreferencesMutationsMixin

_CALLBACK_SECONDS = 30
_Result = DomainResult[dict[str, Any]]


@dataclass(frozen=True)
class PreferencesDependencies:
    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    read_permissions: Callable[..., Awaitable[_Records]]
    read_catalog: Callable[[Any, str], Awaitable[_Records]]
    write_permission: Callable[..., Awaitable[None]]
    account_key_provider: Callable[[], str | None]


class PreferencesService(_PreferencesIdentityMixin, _PreferencesMutationsMixin):
    """Four account operations; callback waits and failure handling are shared."""

    def __init__(self, dependencies: PreferencesDependencies) -> None:
        self._dependencies = dependencies

    def _account_identity(self) -> str | None:
        try:
            value = self._dependencies.account_key_provider()
            return value if isinstance(value, str) and value else None
        except Exception:
            return None

    def _account_matches(self, owner: str | None) -> bool:
        return owner is not None and self._account_identity() == owner

    @staticmethod
    def _failure(
        operation: str,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.VERIFICATION_FAILED,
        status: str = "read_error",
        retryable: bool = False,
        mutation: bool = False,
        sent: bool | None = False,
    ) -> _Result:
        data = (
            {"changed": False if sent is False else None, "mutation_sent": sent, "verified": False, **_SETTING_EVIDENCE}
            if mutation
            else None
        )
        return DomainResult.failure(
            code,
            message,
            retryable=retryable,
            verification_status=status,
            data=data,
            details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
        )

    def _owner_failure(
        self, owner: str | None, operation: str, *, mutation: bool = False, sent: bool | None = False
    ) -> _Result | None:
        if self._account_matches(owner):
            return None
        return self._failure(
            operation,
            "The preference account changed or is unavailable.",
            code=DomainErrorCode.AUTH_REQUIRED,
            status="account_mismatch",
            mutation=mutation,
            sent=sent,
        )

    async def _start(self, operation: str, *, mutation: bool = False) -> tuple[str, Any] | _Result:
        original = self._account_identity()
        failed = False
        auth_required = False
        rate_limited = False
        try:
            await await_before_deadline(self._dependencies.client_initializer(), timeout=_CALLBACK_SECONDS)
        except ClientAuthenticationRequired:
            auth_required = True
        except ClientRateLimited:
            rate_limited = True
        except Exception as err:
            if classify_exception(err).error_code == "RATE_LIMITED":
                rate_limited = True
            else:
                failed = True
        if rate_limited:
            return self._failure(
                operation,
                "The upstream service temporarily limited requests.",
                code=DomainErrorCode.RATE_LIMITED,
                status="rate_limited",
                retryable=True,
                mutation=mutation,
            )
        owner = self._account_identity()
        if owner is None or (original is not None and owner != original):
            return self._failure(
                operation,
                "Gemini account initialization was not verified.",
                code=DomainErrorCode.AUTH_REQUIRED,
                status="account_required" if owner is None else "account_mismatch",
                mutation=mutation,
            )
        if auth_required:
            return self._failure(
                operation,
                "Gemini authentication is required.",
                code=DomainErrorCode.AUTH_REQUIRED,
                status="authentication_required",
                mutation=mutation,
            )
        if failed:
            return self._failure(operation, "The preference client could not be initialized.", mutation=mutation)
        try:
            client = self._dependencies.client_provider()
        except Exception:
            return self._failure(operation, "The preference client is unavailable.", mutation=mutation)
        failure = self._owner_failure(owner, operation, mutation=mutation)
        return failure if failure is not None else (owner, client)

    async def _read(
        self, owner: str, client: Any, source: str, operation: str, *, mutation: bool = False, sent: bool | None = False
    ) -> _Records | _Result:
        failure = self._owner_failure(owner, operation, mutation=mutation, sent=sent)
        if failure is not None:
            return failure
        records: Any = None
        failed = False
        rate_limited = False
        try:
            request = (
                self._dependencies.read_permissions(client)
                if source == "stored"
                else self._dependencies.read_catalog(client, "zh-CN")
            )
            records = await await_before_deadline(request, timeout=_CALLBACK_SECONDS)
        except ClientRateLimited:
            rate_limited = True
        except Exception as exc:
            if classify_exception(exc).error_code == "RATE_LIMITED":
                rate_limited = True
            else:
                failed = True
        failure = self._owner_failure(owner, operation, mutation=mutation, sent=sent)
        if failure is not None:
            return failure
        if rate_limited:
            return self._failure(
                operation,
                "The upstream service temporarily limited requests.",
                code=DomainErrorCode.RATE_LIMITED,
                status="rate_limited",
                retryable=True,
                mutation=mutation,
                sent=sent,
            )
        if failed or not isinstance(records, tuple) or any(
            not isinstance(record, PermissionRecord) or record.source != source for record in records
        ):
            return self._failure(operation, "The preference metadata read was not verified.", mutation=mutation, sent=sent)
        return deepcopy(records)

    async def _snapshot(self, owner: str, client: Any, operation: str, *, mutation: bool = False) -> _Records | _Result:
        stored = await self._read(owner, client, "stored", operation, mutation=mutation)
        if isinstance(stored, DomainResult):
            return stored
        catalog = await self._read(owner, client, "catalog", operation, mutation=mutation)
        if isinstance(catalog, DomainResult):
            return catalog
        merged = self._merge(stored, catalog)
        if merged is None:
            return self._failure(
                operation, "Conflicting preference identities were observed.", status="verification_failed", mutation=mutation
            )
        return merged

    def _browser_record_failure(self, record: PermissionRecord, operation: str, *, mutation: bool = False) -> _Result | None:
        attributes = self._browser_attributes(record.native_permission_id)
        if not self._is_global(record) or any(
            self._has_duplicate_attr(attributes, key) for key in (ATTR_REMY_CHOICE_ID, ATTR_USER_CONSENT_STATE)
        ):
            return self._failure(
                operation,
                "The browser preference identity is ambiguous or not global.",
                status="verification_failed",
                mutation=mutation,
            )
        return None

    async def get_browser(self) -> _Result:
        operation = "get_browser"
        session = await self._start(operation)
        if isinstance(session, DomainResult):
            return session
        owner, client = session
        rows = await self._snapshot(owner, client, operation)
        if isinstance(rows, DomainResult):
            return rows
        browsers = [record for record in rows if self._is_browser_record(record)]
        if len(browsers) > 1:
            return self._failure(operation, "Multiple browser preference identities were observed.")
        if not browsers:
            return DomainResult.success(
                {
                    "browser": "automatic",
                    "permission_preference": "always_ask",
                    "effective_permission": "unknown",
                    "observed": False,
                    "revision": None,
                    **_SETTING_EVIDENCE,
                },
                verification_status="unverified_default",
                details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
            )
        record = browsers[0]
        failure = self._browser_record_failure(record, operation)
        if failure is not None:
            return failure
        observed = record.source == "stored"
        return DomainResult.success(
            {
                "browser": self._browser_mode(record.attributes) or "unknown",
                "permission_preference": self._effective_permission(record),
                "effective_permission": "unknown",
                "observed": observed,
                "revision": self._revision(owner, record),
                **_SETTING_EVIDENCE,
            },
            verification_status="verified" if observed else "unverified_default",
            details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
        )

    async def list_permissions(self, limit: int = DEFAULT_LIMIT, offset: int = 0) -> _Result:
        operation = "list_permissions"
        if not self._valid_limit(limit) or not self._valid_offset(offset):
            return self._failure(
                operation, "Invalid preference page bounds.", code=DomainErrorCode.INVALID_ARGUMENT, status="invalid_request"
            )
        session = await self._start(operation)
        if isinstance(session, DomainResult):
            return session
        owner, client = session
        rows = await self._snapshot(owner, client, operation)
        if isinstance(rows, DomainResult):
            return rows
        page = [
            {
                "permission_id": self._opaque_handle(owner, record.native_permission_id),
                "tool": record.tool_name,
                "function": record.function_name,
                "label": self._truncate_label(record.label),
                "category": record.category,
                "state": (
                    self._effective_permission(record)
                    if self._is_browser_record(record) and record.state in (1, 2)
                    else self._state_name(record.state)
                ),
                "revision": self._revision(owner, record),
            }
            for record in rows[offset : offset + limit]
        ]
        for item, record in zip(page, rows[offset : offset + limit]):
            item.update(permission_preference=item["state"], source=record.source, observed=record.source == "stored")
        end = offset + limit
        return DomainResult.success(
            {"permissions": page, "next_offset": end if end < len(rows) else None, **_SETTING_EVIDENCE},
            verification_status="verified",
            details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
        )


__all__ = ["PreferencesDependencies", "PreferencesService"]
