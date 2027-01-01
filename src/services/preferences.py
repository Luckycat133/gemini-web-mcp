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


class PreferencesService(_PreferencesIdentityMixin):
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

    def _stale(self, operation: str) -> _Result:
        return self._failure(
            operation,
            "The preference changed before dispatch; read it again.",
            code=DomainErrorCode.UPSTREAM_CHANGED,
            status="upstream_changed",
            mutation=True,
        )

    async def _preflight(
        self, owner: str, client: Any, operation: str, target: PermissionRecord | None, *, browser: bool = False
    ) -> PermissionRecord | None | _Result:
        fresh = await self._snapshot(owner, client, operation, mutation=True)
        if isinstance(fresh, DomainResult):
            return fresh
        candidates = [
            record
            for record in fresh
            if (
                self._is_browser_record(record)
                if browser
                else target is not None and self._same_native(record.native_permission_id, target.native_permission_id)
            )
        ]
        if target is None:
            return self._stale(operation) if candidates else None
        if len(candidates) != 1 or self._records_differ(target, candidates[0]):
            return self._stale(operation)
        return candidates[0]

    async def _mutate(
        self, owner: str, client: Any, operation: str, before: PermissionRecord | None,
        desired: PermissionRecord, *, browser: bool = False,
    ) -> _Result:
        if (
            before is not None
            and before.source == "stored"
            and self._same_native(before.native_permission_id, desired.native_permission_id)
            and before.state == desired.state
        ):
            return DomainResult.success(
                {
                    "changed": False,
                    "mutation_sent": False,
                    "verified": True,
                    "revision": self._revision(owner, before),
                    "permission_preference": self._effective_permission(before) if browser else self._state_name(before.state),
                    **_SETTING_EVIDENCE,
                },
                verification_status="no_op",
                details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
            )
        sent: bool | None = False
        try:
            returned = await await_before_deadline(
                self._dependencies.write_permission(
                    client, desired, state=desired.state, native_permission_id=deepcopy(desired.native_permission_id)
                ),
                timeout=_CALLBACK_SECONDS,
            )
            sent = True if returned is None else None
        except Exception as exc:
            evidence = getattr(exc, "mutation_sent", None)
            sent = evidence if type(evidence) is bool else None
        failure = self._owner_failure(owner, operation, mutation=True, sent=sent)
        if failure is not None:
            return failure
        if sent is False:
            return self._failure(operation, "The preference write was rejected before dispatch.", mutation=True, sent=False)
        rows = await self._read(owner, client, "stored", operation, mutation=True, sent=sent)
        if isinstance(rows, DomainResult):
            return rows
        candidates = [
            record
            for record in rows
            if (self._is_browser_record(record) if browser else self._same_readback_identity(desired, record))
        ]
        observed = candidates[0] if len(candidates) == 1 else None
        verified = (
            observed is not None
            and observed.source == "stored"
            and self._is_global(observed)
            and observed.scope == 2
            and self._same_readback_identity(desired, observed)
            and observed.state == desired.state
        )
        if (
            verified
            and observed is not None
            and before is not None
            and before.grant_id
            and self._same_native(before.native_permission_id, desired.native_permission_id)
        ):
            verified = observed.grant_id == before.grant_id and (
                not before.native_grant_identity
                or self._same_native(observed.native_grant_identity, before.native_grant_identity)
            )
        if verified and browser and observed is not None:
            verified = (
                self._browser_record_failure(observed, operation) is None
                and self._effective_permission(observed) == self._effective_permission(desired)
            )
        if not verified or observed is None:
            return self._failure(
                operation, "The independent read-back did not verify the exact preference change.", mutation=True, sent=sent
            )
        return DomainResult.success(
            {
                "changed": True,
                "mutation_sent": sent,
                "verified": True,
                "revision": self._revision(owner, observed),
                "permission_preference": self._effective_permission(observed) if browser else self._state_name(observed.state),
                **_SETTING_EVIDENCE,
            },
            verification_status="verified",
            details={"service": "preferences", "operation": operation, **_SETTING_EVIDENCE},
        )

    async def set_permission(self, permission_id: Any, permission: Any, expected_revision: Any = None) -> _Result:
        operation = "set_permission"
        if (
            not self._is_opaque64(permission_id)
            or not isinstance(permission, str)
            or permission not in _PERMISSIONS
            or (expected_revision is not None and not self._is_opaque64(expected_revision))
        ):
            return self._failure(
                operation,
                "Invalid permission handle, choice, or revision.",
                code=DomainErrorCode.INVALID_ARGUMENT,
                status="invalid_request",
                mutation=True,
            )
        session = await self._start(operation, mutation=True)
        if isinstance(session, DomainResult):
            return session
        owner, client = session
        rows = await self._snapshot(owner, client, operation, mutation=True)
        if isinstance(rows, DomainResult):
            return rows
        matches = [record for record in rows if self._opaque_handle(owner, record.native_permission_id) == permission_id]
        if len(matches) != 1 or not self._is_global(matches[0]) or not matches[0].tool_name or not matches[0].function_name:
            return self._failure(
                operation,
                "No unique global action matches the permission handle.",
                code=DomainErrorCode.INVALID_ARGUMENT,
                status="verification_failed",
                mutation=True,
            )
        target = matches[0]
        if expected_revision is not None and self._revision(owner, target) != expected_revision:
            return self._stale(operation)
        is_browser = self._is_browser_record(target)
        if is_browser:
            failure = self._browser_record_failure(target, operation, mutation=True)
            if failure is not None:
                return failure
        try:
            desired = self._desired_preference(target, None, permission)
        except ValueError:
            return self._failure(operation, "The preference attributes are not safely editable.", mutation=True)
        preflight = await self._preflight(owner, client, operation, target, browser=is_browser)
        if isinstance(preflight, DomainResult):
            return preflight
        return await self._mutate(owner, client, operation, preflight, desired, browser=is_browser)

    async def set_browser(self, browser: Any = None, permission: Any = None, expected_revision: Any = None) -> _Result:
        operation = "set_browser"
        if (
            (browser is None and permission is None)
            or (browser is not None and (not isinstance(browser, str) or browser not in _BROWSER_MODES))
            or (permission is not None and (not isinstance(permission, str) or permission not in _PERMISSIONS))
            or (expected_revision is not None and not self._is_opaque64(expected_revision))
        ):
            return self._failure(
                operation,
                "Invalid browser choice, permission, or revision.",
                code=DomainErrorCode.INVALID_ARGUMENT,
                status="invalid_request",
                mutation=True,
            )
        session = await self._start(operation, mutation=True)
        if isinstance(session, DomainResult):
            return session
        owner, client = session
        rows = await self._snapshot(owner, client, operation, mutation=True)
        if isinstance(rows, DomainResult):
            return rows
        browsers = [record for record in rows if self._is_browser_record(record)]
        if len(browsers) > 1:
            return self._failure(operation, "Multiple browser preference identities were observed.", mutation=True)
        target = browsers[0] if browsers else None
        if expected_revision is not None and (target is None or self._revision(owner, target) != expected_revision):
            return self._stale(operation)
        if target is not None:
            failure = self._browser_record_failure(target, operation, mutation=True)
            if failure is not None:
                return failure
        base = target or PermissionRecord(
            native_permission_id=[["web_browser_agent", "actuate"]],
            grant_id="",
            scope=2,
            context=None,
            state=STATE_ALWAYS_ASK,
            label="Browser",
            category=None,
        )
        try:
            desired = self._desired_preference(base, browser if target is not None else browser or "automatic", permission)
        except ValueError:
            return self._failure(operation, "The browser attributes or state are not safely editable.", mutation=True)
        preflight = await self._preflight(owner, client, operation, target, browser=True)
        if isinstance(preflight, DomainResult):
            return preflight
        return await self._mutate(owner, client, operation, preflight, desired, browser=True)


__all__ = ["PreferencesDependencies", "PreferencesService"]
