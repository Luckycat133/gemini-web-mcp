"""Write/mutation operations (set_permission, set_browser) for PreferencesService."""

from __future__ import annotations

from copy import deepcopy
import sys
from typing import TYPE_CHECKING, Any

from ..domain import DomainErrorCode, DomainResult
from ..domain.preferences import PermissionRecord
from gemini_web_core.services.deadlines import await_before_deadline
from .preferences_identity import (
    STATE_ALWAYS_ASK,
    _BROWSER_MODES,
    _PERMISSIONS,
    _SETTING_EVIDENCE,
    _Records,
)

_DEFAULT_CALLBACK_SECONDS = 30
_Result = DomainResult[dict[str, Any]]

if TYPE_CHECKING:
    from .preferences import PreferencesDependencies


def _callback_seconds() -> float:
    mod = sys.modules.get("src.services.preferences")
    value = getattr(mod, "_CALLBACK_SECONDS", _DEFAULT_CALLBACK_SECONDS) if mod is not None else _DEFAULT_CALLBACK_SECONDS
    return float(value)


class _PreferencesMutationsMixin:
    _dependencies: PreferencesDependencies

    if TYPE_CHECKING:
        def _failure(
            self,
            operation: str,
            message: str,
            *,
            code: DomainErrorCode = DomainErrorCode.VERIFICATION_FAILED,
            status: str = "read_error",
            retryable: bool = False,
            mutation: bool = False,
            sent: bool | None = False,
        ) -> _Result: ...

        def _owner_failure(
            self, owner: str | None, operation: str, *, mutation: bool = False, sent: bool | None = False
        ) -> _Result | None: ...

        async def _start(self, operation: str, *, mutation: bool = False) -> tuple[str, Any] | _Result: ...
        async def _read(
            self, owner: str, client: Any, source: str, operation: str, *, mutation: bool = False, sent: bool | None = False
        ) -> _Records | _Result: ...
        async def _snapshot(self, owner: str, client: Any, operation: str, *, mutation: bool = False) -> _Records | _Result: ...
        def _browser_record_failure(self, record: PermissionRecord, operation: str, *, mutation: bool = False) -> _Result | None: ...
        def _opaque_handle(self, account_key: str, native_permission_id: list[Any]) -> str: ...
        def _revision(self, account_key: str, record: PermissionRecord) -> str: ...
        def _is_opaque64(self, value: Any) -> bool: ...
        def _state_name(self, state: int) -> str: ...
        def _is_global(self, record: PermissionRecord) -> bool: ...
        def _records_differ(self, a: PermissionRecord, b: PermissionRecord) -> bool: ...
        def _same_native(self, a: list[Any], b: list[Any]) -> bool: ...
        def _same_readback_identity(self, desired: PermissionRecord, observed: PermissionRecord) -> bool: ...
        def _is_browser_record(self, record: PermissionRecord) -> bool: ...
        def _effective_permission(self, record: PermissionRecord) -> str: ...
        def _desired_preference(
            self, record: PermissionRecord, browser: str | None, permission: str | None
        ) -> PermissionRecord: ...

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
        self,
        owner: str,
        client: Any,
        operation: str,
        before: PermissionRecord | None,
        desired: PermissionRecord,
        *,
        browser: bool = False,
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
                timeout=_callback_seconds(),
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
