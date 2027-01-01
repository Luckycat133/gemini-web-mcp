"""Bind the core quota workflow to one account and validate its public evidence."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import inspect
import math
from typing import Any, NoReturn, cast

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_parsers import parse_rpc_envelope
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.quota import (
    fetch_initialized_quota_summary as _fetch_initialized,
    fetch_quota_summary as _fetch_summary,
)
from gemini_webapi.constants import GRPC

from ..domain import DomainErrorCode, DomainResult
from .account import AccountRead, AccountReadError, account_failure, account_scope_error, require_account

_MAX_QUOTA_RESPONSE = 8 * 1024 * 1024
_MAX_NUMBER = 2**53 - 1
_MAX_TIME = 253402300799
_TIER_NAMES = {1: "FREE", 2: "PRO", 3: "ULTRA", 4: "PLUS", 6: "ULTRA"}
_KNOWN_TIERS = frozenset(_TIER_NAMES.values())


def _bad_quota() -> AccountReadError:
    return AccountReadError(DomainErrorCode.UPSTREAM_CHANGED, "Quota evidence could not be verified.", "quota_unverified")


def _int_or_none(value: Any, *, positive: bool = False) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not (1 if positive else 0) <= value <= _MAX_NUMBER:
        raise _bad_quota()
    return value


def _number_or_none(value: Any, maximum: float) -> float | int | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise _bad_quota()
    return cast(float | int, value)


def _read_reset(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 50 or not value:
        return None
    try:
        if value.endswith(" UTC"):
            parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        else:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed
    except (OverflowError, ValueError):
        return None


def _window(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise _bad_quota()
    remaining = _int_or_none(raw.get("remaining_credits"))
    total = _int_or_none(raw.get("total_credits"), positive=True)
    used = _int_or_none(raw.get("used_credits"))
    level = _number_or_none(raw.get("usage_level"), 1)
    percentage = _number_or_none(raw.get("usage_percentage"), 100)
    if total is not None and ((remaining is not None and remaining > total) or (used is not None and used > total)):
        raise _bad_quota()
    if remaining is not None and total is not None and used is not None and remaining + used != total:
        raise _bad_quota()
    if level is not None and percentage is not None and abs(round(level * 100, 1) - percentage) > 0.11:
        raise _bad_quota()

    ts = _number_or_none(raw.get("reset_timestamp"), _MAX_TIME)
    local = raw.get("reset_at")
    utc = raw.get("reset_time_utc")
    local_dt, utc_dt = _read_reset(local), _read_reset(utc)
    if local_dt is not None and utc_dt is not None and abs((local_dt - utc_dt).total_seconds()) > 1:
        raise _bad_quota()
    for parsed in (local_dt, utc_dt):
        if parsed is not None and ts is not None and abs(parsed.timestamp() - ts) > 1:
            raise _bad_quota()
    result = {
        "remaining_credits": remaining, "total_credits": total, "used_credits": used,
        "usage_level": level, "usage_percentage": percentage, "reset_timestamp": ts,
        "reset_at": local if local_dt is not None else None, "reset_time_utc": utc if utc_dt is not None else None,
    }
    return result if any(value is not None for value in result.values()) else None


def _verified_quota(result: DomainResult[Any]) -> DomainResult[dict[str, Any]]:
    if not result.ok:
        return result
    try:
        data = result.data
        if not isinstance(data, Mapping) or result.meta.verification_status not in {"quota_observed", "quota_cached"}:
            raise _bad_quota()
        raw_tier = data.get("tier")
        if raw_tier is None:
            raw_tier = {}
        if not isinstance(raw_tier, Mapping):
            raise _bad_quota()
        tier_id = _int_or_none(raw_tier.get("id"))
        label = raw_tier.get("label")
        if label is not None and (not isinstance(label, str) or label not in _KNOWN_TIERS or (
                tier_id in _TIER_NAMES and _TIER_NAMES[tier_id] != label)):
            raise _bad_quota()
        overage = data.get("use_overage_ai_credits")
        if overage is not None and type(overage) is not bool:
            raise _bad_quota()
        ai_remaining = _int_or_none(data.get("ai_credits_remaining"))
        current = _window(data.get("current_5h"))
        weekly = _window(data.get("weekly"))
        if current is None and weekly is None and ai_remaining is None:
            raise _bad_quota()
        safe = {
            "tier": {"id": tier_id, "label": label},
            "use_overage_ai_credits": overage, "ai_credits_remaining": ai_remaining,
            "current_5h": current, "weekly": weekly,
            "has_exact_credits": any(item is not None and item["remaining_credits"] is not None for item in (current, weekly)),
        }
        return DomainResult.success(safe, verification_status=result.meta.verification_status)
    except (AccountReadError, TypeError, ValueError, OverflowError):
        return account_failure(_bad_quota())


def _accepts(fn: Any, name: str) -> bool:
    try:
        return any(parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
                   for parameter in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False


class _QuotaTransport:
    """Expose core's normal compatibility methods, with fenced read receipts."""

    def __init__(self, account: AccountRead):
        self.account = account
        self.error: AccountReadError | None = None

    def _check(self) -> None:
        try:
            self.account.check()
        except AccountReadError as error:
            self.error = error
            raise

    def _reject(self, error: AccountReadError) -> NoReturn:
        self.error = error
        raise error

    async def _batch(self, *args: Any, **kwargs: Any) -> Any:
        self._check()
        client = self.account.client
        if getattr(client, "_running", True) is False:
            return self._reject(AccountReadError(DomainErrorCode.NETWORK_ERROR, "Quota transport is closed."))
        batch = client._batch_execute
        # The older SDK method may not accept the newer read retry options;
        # never add unsupported keywords or ask a current SDK to replay.
        if not _accepts(batch, "close_on_error"):
            kwargs.pop("close_on_error", None)
        if _accepts(batch, "current_retry"):
            kwargs["current_retry"] = 0
        try:
            response = await await_before_deadline(batch(*args, **kwargs), timeout=30)
        except Exception:
            self._check()
            raise
        self._check()
        status = getattr(response, "status_code", None)
        if type(status) is not int or status != 200:
            code = (DomainErrorCode.RATE_LIMITED if status == 429 else
                    DomainErrorCode.AUTH_REQUIRED if status in (401, 403) else DomainErrorCode.UPSTREAM_REJECTED)
            return self._reject(AccountReadError(code, "Quota HTTP response was not accepted.", "quota_unverified"))
        return response

    def _parse(self, text: str, rpcid: Any) -> list[Any]:
        self._check()
        if rpcid != GRPC.GET_USAGE_INFO or not isinstance(text, str) or len(text) > _MAX_QUOTA_RESPONSE:
            return self._reject(_bad_quota())
        try:
            envelope = parse_rpc_envelope(text, rpcid)
        except Exception:
            return self._reject(_bad_quota())
        self._check()
        if envelope.reject_code is not None or len(envelope.bodies) > 1:
            return self._reject(_bad_quota())
        # A missing fresh body may use the core's same-account cached path,
        # which is explicitly quota_cached and still must pass DTO validation.
        if envelope.parsed is not True or not envelope.bodies:
            return []
        return list(envelope.bodies)

    async def _refresh(self) -> Any:
        self._check()
        try:
            result = await await_before_deadline(self.account.client._fetch_usage_info(), timeout=30)
        except Exception:
            self._check()
            raise
        self._check()
        return result

    def __getattr__(self, name: str) -> Any:
        self._check()
        client = self.account.client
        value = getattr(client, name)
        self._check()
        if name == "_batch_execute" and callable(value):
            return self._batch
        if name == "_parse_rpc_results" and callable(value):
            return self._parse
        if name == "_fetch_usage_info" and callable(value):
            return self._refresh
        return value


async def read_quota_snapshot(account: AccountRead) -> DomainResult[dict[str, Any]]:
    transport = _QuotaTransport(account)
    try:
        result = await _fetch_summary(transport)
        account.check()
        if transport.error is not None:
            return account_failure(transport.error)
        verified = _verified_quota(result)
        account.check()
        return verified
    except Exception as error:
        account.check()
        return account_failure(error)


async def fetch_initialized_quota_summary(
    client_provider: Callable[[], Any], client_initializer: Callable[[], Awaitable[Any]],
    *, wait_on_cooldown: bool = True,
) -> DomainResult[dict[str, Any]]:
    """Keep core cooldown/auth recovery, but never cross an existing account."""

    owner = current_account_key()
    transports: list[_QuotaTransport] = []

    async def initialize() -> Any:
        nonlocal owner
        if owner is not None:
            require_account(owner)
        try:
            result = await await_before_deadline(client_initializer(), timeout=60)
        except Exception:
            if owner is not None:
                require_account(owner)
            raise
        observed = require_account(current_account_key())
        if owner is not None and observed != owner:
            raise account_scope_error()
        owner = observed
        return result

    def provider() -> _QuotaTransport:
        nonlocal owner
        observed = require_account(current_account_key())
        if owner is not None and observed != owner:
            raise account_scope_error()
        owner = observed
        client = client_provider()
        account = AccountRead(client, owner)
        account.check()
        transport = _QuotaTransport(account)
        transports.append(transport)
        return transport

    try:
        result = await _fetch_initialized(provider, initialize, wait_on_cooldown=wait_on_cooldown)
        if owner is not None:
            require_account(owner)
        for transport in transports:
            if transport.error is not None:
                return account_failure(transport.error)
            transport.account.check()
        if result.ok and not transports:
            return account_failure(_bad_quota())
        verified = _verified_quota(result)
        if owner is not None:
            require_account(owner)
        return verified
    except Exception as error:
        if owner is not None and current_account_key() != owner:
            return account_failure(account_scope_error())
        return account_failure(error)
