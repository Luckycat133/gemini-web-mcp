"""Shared, account-bound, read-only inventory and capability evidence.

Wire contracts and parsers remain in gemini-web-core. This layer owns the
account fence, bounded observations, public DTO projection and coverage.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import re
import time
from typing import Any

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData, RPCContract, WEB_FEATURE_PROBE_CONTRACTS, execute_contract, get_probe,
)
from gemini_web_core.infrastructure.rpc_parsers import (
    extract_rpc_bodies,
    parse_contract_body,
    parse_library_capability,
    parse_public_link_entry,
    parse_rpc_envelope,
    parse_tool_mode_entry,
    parse_usage_entry,
    summarize_rpc_response,
)
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.history import check_account_read, paginate_items
from gemini_web_core.domain.results import classify_exception
from gemini_web_core.client_manager import ClientRateLimited
from gemini_web_core.services.resilience import format_rate_limit_guidance
from gemini_webapi.constants import AccountStatus

from ..domain import DomainErrorCode, DomainResult, OperationState
from .compatibility import assess_probe_response, failed_probe
from .web_urls import is_http_url

_READ_TIMEOUT = 30.0
_INIT_TIMEOUT = 60.0
_FEATURE_TIMEOUT = 90.0
_MAX_RESPONSE = 8 * 1024 * 1024
_MAX_ROWS = 10000
_MAX_TIME = 253402300799
_MAX_NUMBER = 2**53 - 1
_READ_CONTRACTS = {contract.key: contract for contract in WEB_FEATURE_PROBE_CONTRACTS}
_SAFE_PATHS = {"", "/app", "/account", "/usage", "/settings", "/scheduled", "/library", "/app/sharing", "/notebooks"}
_SAFE_RPC_NAMES = {"activity", "library", "sharing", "usage", "account", "models", "status", "personalization",
                   "scheduled", "tool_modes", "notebooks", "history", "remy", "import"}
_SAFE_RPC_NAMES.update(contract.name for contract in WEB_FEATURE_PROBE_CONTRACTS)
_SAFE_STATUS_FLAGS = {
    "deep_research_feature_present", "image_generation_feature_present", "video_generation_feature_present",
    "music_generation_feature_present", "canvas_feature_present", "notebook_feature_present",
    "scheduled_actions_feature_present",
}
_TIERS = {"free", "plus", "pro", "ultra", "advanced"}
_ENUM_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$")


class AccountReadError(RuntimeError):
    def __init__(self, code: DomainErrorCode, message: str, verification: str = "account_evidence_unverified"):
        self.code = code
        self.verification = verification
        super().__init__(message)


def account_scope_error() -> AccountReadError:
    return AccountReadError(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.", "account_mismatch_or_unbound")


def account_failure(error: BaseException) -> DomainResult[Any]:
    if isinstance(error, ClientRateLimited) or isinstance(error, AccountReadError) and error.code == DomainErrorCode.RATE_LIMITED:
        # Never acquire another client just to manufacture retry timing.
        # Preserve a bounded, explicitly supplied local cooldown when available.
        details: dict[str, Any] = {}
        if isinstance(error, ClientRateLimited):
            delay = error.retry_after_seconds
            if (error.quota_window == "browser_probe_cooldown" and type(delay) is int and 0 < delay <= 86400):
                timestamp = time.time() + delay
                details = {"retry_after_source": "browser_probe_cooldown", "quota_window": "browser_probe_cooldown",
                           "retry_after_seconds": delay, "reset_timestamp": timestamp,
                           "reset_at": datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="seconds")}
        message, suggested = format_rate_limit_guidance(details)
        return DomainResult.failure(DomainErrorCode.RATE_LIMITED, message, retryable=True,
                                    suggested_action=suggested, details=details, verification_status="account_rate_limited")
    if isinstance(error, AccountReadError):
        return DomainResult.failure(error.code, str(error), verification_status=error.verification)
    if isinstance(error, PermissionError):
        return account_failure(account_scope_error())
    # Classification uses a fixed public message; never serialize the raw
    # exception or the account data involved in an upstream failure.
    return classify_exception(error)


def require_account(owner: str | None) -> str:
    try:
        check_account_read()
    except PermissionError:
        raise account_scope_error() from None
    if not owner or current_account_key() != owner:
        raise account_scope_error()
    return owner


@dataclass(frozen=True, slots=True)
class AccountRead:
    client: Any
    owner: str

    def check(self) -> None:
        require_account(self.owner)
        # The current SDK supplies a cookie jar. Older compatibility clients
        # may not expose one; retain the initialized-account fence in that case.
        # Do not report credentials, even when a jar's own access raises.
        try:
            missing = object()
            cookies: Any = getattr(self.client, "cookies", missing)
            if cookies is not missing:
                psid = cookies.get("__Secure-1PSID")
                if (not isinstance(psid, str) or not psid
                        or hashlib.sha256(psid.encode()).hexdigest() != self.owner):
                    raise account_scope_error()
        except Exception:
            raise account_scope_error() from None
        require_account(self.owner)

    @classmethod
    def from_client(cls, client: Any) -> AccountRead:
        scope = cls(client, require_account(current_account_key()))
        scope.check()
        return scope

    async def rpc(self, key: str, *, timeout: float = _READ_TIMEOUT) -> Any:
        contract = _READ_CONTRACTS.get(key)
        if contract is None or contract.mode != "read":
            raise AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "Unknown read-only inventory contract.")
        if not callable(getattr(self.client, "_batch_execute", None)):
            raise AccountReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "The client does not support this read-only RPC.")
        self.check()
        if getattr(self.client, "_running", True) is False:
            raise AccountReadError(DomainErrorCode.NETWORK_ERROR, "The observed account transport is closed.")
        if timeout <= 0:
            raise TimeoutError

        async def dispatch() -> Any:
            self.check()
            return await execute_contract(self.client, contract.key, retry_count=0)
        try:
            response = await await_before_deadline(dispatch(), timeout=timeout)
        except Exception:
            self.check()
            raise
        self.check()
        return response


async def open_account_read(
    initializer: Callable[[], Awaitable[Any]], provider: Callable[[], Any],
) -> AccountRead:
    previous = current_account_key()
    if previous is not None:
        require_account(previous)
    try:
        await await_before_deadline(initializer(), timeout=_INIT_TIMEOUT)
    except Exception:
        if previous is not None:
            require_account(previous)
        raise
    owner = require_account(current_account_key())
    if previous is not None and previous != owner:
        raise account_scope_error()
    # Acquire only after initialization; it may have replaced the SDK client.
    try:
        client = provider()
    except Exception:
        require_account(owner)
        raise
    scope = AccountRead(client, owner)
    scope.check()
    return scope


def _number(value: Any, *, optional: bool = True, maximum: int | float = _MAX_NUMBER) -> bool:
    if value is None:
        return optional
    return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)


def _enum(value: Any, *, optional: bool = True, sequence: bool = False) -> bool:
    if value is None:
        return optional
    if type(value) is int:
        return -_MAX_NUMBER <= value <= _MAX_NUMBER
    if isinstance(value, str):
        return bool(_ENUM_TOKEN.fullmatch(value))
    return bool(sequence and isinstance(value, list) and 0 < len(value) <= 16
                and all(_enum(item, optional=True, sequence=False) for item in value))


def _identity(value: Any) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 256
            and all(char.isprintable() and not char.isspace() for char in value))


def _text(value: Any, *, bound: int = 4096) -> bool:
    return (isinstance(value, str) and len(value) <= bound
            and all(char.isprintable() or char in "\r\n\t" for char in value))


def _http_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _rejection(value: Any) -> int | None:
    return value if type(value) is int and -(2**31) <= value <= 2**31-1 else None


def sanitize_account_status(status: object) -> dict[str, Any]:
    """Project only known legacy status evidence and static RPC identifiers."""
    raw = status if isinstance(status, Mapping) else {}
    source = raw.get("source_path")
    path = raw.get("account_path")
    summary_raw = raw.get("summary")
    summary: dict[str, Any] = {}
    if isinstance(summary_raw, Mapping):
        tier = summary_raw.get("tier")
        if isinstance(tier, str) and tier.lower() in _TIERS:
            summary["tier"] = tier
        for name in sorted(_SAFE_STATUS_FLAGS):
            if type(summary_raw.get(name)) is bool:
                summary[name] = summary_raw[name]
        quota = summary_raw.get("quota")
        if _number(quota, optional=False) or (isinstance(quota, str) and len(quota) <= 16 and quota.isascii() and quota.isdigit()):
            summary["quota"] = quota
        status_code = summary_raw.get("account_status_code")
        try:
            member = AccountStatus(status_code) if type(status_code) is int else None
        except ValueError:
            member = None
        if member is not None and summary_raw.get("account_status", member.name) == member.name:
            summary.update(account_status=member.name, account_status_code=int(member), account_status_description=member.description)
    rpc_raw = raw.get("rpc")
    rpc: dict[str, Any] = {}
    if isinstance(rpc_raw, Mapping):
        for name in sorted(_SAFE_RPC_NAMES):
            payload = rpc_raw.get(name)
            if not isinstance(payload, Mapping):
                continue
            http = _http_status(payload.get("status_code"))
            rejection = _rejection(payload.get("reject_code"))
            rpc[name] = {
                "ok": payload.get("ok") is True and http == 200 and payload.get("reject_code") is None,
                "status_code": http, "reject_code": rejection,
            }
    if summary or rpc:
        summary["status_evidence"] = "legacy_inspection_unverified"
    return {
        "source_path": source if isinstance(source, str) and source in _SAFE_PATHS else None,
        "account_path": path if isinstance(path, str) and path in _SAFE_PATHS else None,
        "summary": summary, "rpc": rpc,
    }


async def inspect_account_status_compat(client: Any, *, scope: AccountRead | None = None) -> dict[str, Any] | None:
    """Read the legacy inspection result or the SDK's explicitly unverified cache."""
    account = scope or AccountRead.from_client(client)
    account.check()
    inspect = getattr(client, "inspect_account_status", None)
    if callable(inspect):
        try:
            status = await await_before_deadline(inspect(), timeout=_READ_TIMEOUT)
        except Exception:
            account.check()
            raise
        account.check()
        sanitized = sanitize_account_status(status)
        account.check()
        return sanitized if sanitized["summary"] or sanitized["rpc"] else None
    status = getattr(client, "account_status", None)
    account.check()
    if not isinstance(status, AccountStatus):
        return None
    return {
        "source_path": None, "account_path": None,
        "summary": {
            "account_status": status.name,
            "account_status_code": int(status),
            "account_status_description": status.description,
            "status_evidence": "sdk_cached_unverified",
        },
        "rpc": {},
    }


async def observe_features(account: AccountRead, surface: str) -> dict[str, Any]:
    if not callable(getattr(account.client, "_batch_execute", None)):
        raise AccountReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "The client does not support feature probes.")
    selected = [contract for contract in _READ_CONTRACTS.values() if surface in ("all", contract.surface)]
    if not selected:
        raise AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "No registered probes match this feature surface.")
    results: list[dict[str, Any]] = []
    deadline = asyncio.get_running_loop().time() + _FEATURE_TIMEOUT
    for contract in selected:
        account.check()
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        stop = False
        try:
            response = await account.rpc(contract.key, timeout=min(_READ_TIMEOUT, remaining))
            observation = assess_probe_response(contract, response)
            account.check()
            stop = observation.status_code in (401, 403, 429)
        except Exception as error:
            account.check()
            if isinstance(error, AccountReadError) and error.code == DomainErrorCode.AUTH_REQUIRED:
                raise
            observation = failed_probe(contract, error)
            # An API/network/timeout failure may have closed the SDK transport.
            # Never continue a fan-out on an uncertain connection.
            stop = True
        result = {
            "surface": contract.surface, "name": contract.name, "rpcid": contract.rpc_id,
            "source_path": contract.source_path, "observed": contract.observed,
            "ok": observation.compatibility == "compatible",
            "status_code": observation.status_code, "reject_code": observation.reject_code,
            "parsed": observation.parser_stage in {"rpc", "parser", "complete"},
            "response_parts": observation.response_parts, "body_count": observation.body_count,
            "compatibility": observation.compatibility, "outcome": observation.outcome,
            "parser_stage": observation.parser_stage, "warning_count": observation.warning_count,
        }
        if observation.error_code is not None:
            result["error_code"] = observation.error_code
        if observation.error_type is not None:
            result["error_type"] = observation.error_type
        if observation.compatibility == "compatible":
            try:
                _verify_feature_projection(contract, response)
                account.check()
            except AccountReadError as error:
                account.check()
                if error.code == DomainErrorCode.AUTH_REQUIRED:
                    raise
                result.update(ok=False, compatibility="drift", outcome="parser_drift", parser_stage="parser",
                              error_code="RPC_PARSER_CHANGED_SHAPE")
        results.append(result)
        if stop or getattr(account.client, "_running", True) is False:
            break
    account.check()
    return {
        "surface": surface, "count": len(results), "requested_count": len(selected),
        "complete": len(results) == len(selected),
        "ok_count": sum(item["ok"] is True for item in results),
        "results": results, "note": "Probe output intentionally omits raw response bodies and account content.",
    }


def _changed() -> AccountReadError:
    return AccountReadError(DomainErrorCode.UPSTREAM_CHANGED, "Account inventory response could not be verified.")


def _decoded_body(contract: RPCContract, response: Any) -> Any:
    status = _http_status(getattr(response, "status_code", None))
    if status != 200:
        code = (DomainErrorCode.RATE_LIMITED if status == 429 else
                DomainErrorCode.AUTH_REQUIRED if status in (401, 403) else DomainErrorCode.UPSTREAM_REJECTED)
        raise AccountReadError(code, "Account inventory HTTP response was not accepted.")
    text = getattr(response, "text", None)
    if not isinstance(text, str) or len(text) > _MAX_RESPONSE:
        raise _changed()
    try:
        envelope = parse_rpc_envelope(text, contract.rpc_id)
    except Exception:
        raise _changed() from None
    if envelope.parsed is not True or len(envelope.bodies) > 1:
        raise _changed()
    if envelope.reject_code is not None:
        if _rejection(envelope.reject_code) is None:
            raise _changed()
        raise AccountReadError(DomainErrorCode.UPSTREAM_REJECTED, "Account inventory RPC was rejected.")
    if len(envelope.bodies) != 1:
        raise _changed()
    return envelope.bodies[0]


def _accepted_rows(contract: RPCContract, body: Any, **kwargs: Any) -> list[Any]:
    try:
        parsed = parse_contract_body(contract, body, **kwargs)
    except Exception:
        raise _changed() from None
    if (parsed.status not in ("success", "empty") or not isinstance(parsed.value, list)
            or len(parsed.value) > _MAX_ROWS
            or (parsed.status == "empty") != (len(parsed.value) == 0)):
        raise _changed()
    return parsed.value


def _link_rows(rows: list[Any], raw_rows: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list) or len(raw_rows) != len(rows):
        raise _changed()
    items = []
    seen: set[str] = set()
    for row, raw in zip(rows, raw_rows):
        if (not isinstance(row, Mapping) or not isinstance(raw, list)
                or not _identity(row.get("id")) or row["id"] in seen
                or not _text(row.get("title")) or not isinstance(row.get("url"), str)
                or len(row["url"]) > 4096 or (row["url"] and not is_http_url(row["url"]))):
            raise _changed()
        # The core projection coerces disabled with bool(). Preserve truth only
        # for an independently observed native boolean / 0 or 1.
        native_state = raw[2] if len(raw) > 2 else None
        disabled = bool(native_state) if type(native_state) is bool or type(native_state) is int and native_state in (0, 1) else None
        if not row["url"] and disabled is not True:
            # Absence of a locator is not evidence of an enabled public link.
            disabled = None
        seen.add(row["id"])
        items.append({"id": row["id"], "title": row["title"], "disabled": disabled,
                      "url": row["url"], "field_count": len(raw)})
    return items


def _public_links(contract: RPCContract, body: Any) -> tuple[list[dict[str, Any]], str]:
    if not isinstance(body, list):
        raise _changed()
    # The previous MCP public-links adapter received the flat row list.
    # Both layouts use the registered core parser, not an alternative decoder.
    # Only a unique valid projection is accepted; an exact canonical empty
    # list is not a malformed legacy row to be recovered.
    if body == [[]]:
        return _link_rows(_accepted_rows(contract, body), body[0]), "registered"
    checked: list[tuple[list[dict[str, Any]], str]] = []
    for candidate, raw_rows, layout in (
        (body, body[0] if body else None, "registered"),
        ([body], body, "legacy_flat"),
    ):
        try:
            rows = _accepted_rows(contract, candidate)
            checked.append((_link_rows(rows, raw_rows), layout))
        except AccountReadError:
            continue
    if len(checked) != 1:
        raise _changed()
    return checked[0]


def _project_rows(surface: str, rows: list[Any]) -> list[dict[str, Any]]:
    projected = []
    seen: set[str] = set()
    for row in rows:
        if (not isinstance(row, Mapping) or type(row.get("field_count")) is not int
                or row["field_count"] <= 0 or "raw_type" in row):
            raise _changed()
        fields: dict[str, Any] = {"field_count": row["field_count"]}
        if surface == "library":
            aliases = row.get("aliases")
            if (not isinstance(aliases, list) or len(aliases) > 100 or any(not _identity(a) for a in aliases)
                    or len(set(aliases)) != len(aliases)
                    or not all(_text(row.get(key)) for key in ("name", "description", "details"))
                    or not (row["name"].strip() or aliases)):
                raise _changed()
            fields.update({key: row[key] for key in ("aliases", "name", "description", "details")})
            identity = json_key([row["name"], aliases])
        elif surface == "modes":
            if (not _enum(row.get("mode_id"), optional=False)
                    or row.get("available") is not None and type(row["available"]) is not bool
                    or not all(_number(row.get(key)) for key in ("quota_value", "used_value"))
                    or not _enum(row.get("state"))):
                raise _changed()
            fields.update({key: row.get(key) for key in ("mode_id", "available", "quota_value", "used_value", "state")})
            extra = row.get("reset_or_extra")
            if _number(extra) or (isinstance(extra, list) and len(extra) == 2 and all(type(v) is int and 0 <= v <= _MAX_NUMBER for v in extra)):
                fields["reset_or_extra"] = extra
            else:
                fields.update(reset_or_extra=None, extra_unprojected=True)
            identity = json_key(row["mode_id"])
        elif surface == "usage":
            if (not _enum(row.get("key"), optional=False, sequence=True)
                    or not all(_enum(row.get(key), sequence=True) for key in ("status", "tier"))
                    or not all(_number(row.get(key)) for key in ("limit_value", "remaining_value"))
                    or not _number(row.get("reset_timestamp"), maximum=_MAX_TIME)):
                raise _changed()
            reset = row.get("reset_timestamp")
            expected_time = datetime.fromtimestamp(reset, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if reset else ""
            if row.get("reset_time") != expected_time:
                raise _changed()
            fields.update({key: row.get(key) for key in (
                "key", "status", "tier", "limit_value", "remaining_value", "reset_timestamp", "reset_time",
            )})
            identity = json_key(row["key"])
        else:
            raise _changed()
        if identity in seen:
            raise _changed()
        seen.add(identity)
        projected.append(fields)
    return projected


def json_key(value: Any) -> str:
    import json
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _verify_feature_projection(contract: RPCContract, response: Any) -> None:
    """A core parser that reports success for unidentified rows is not evidence."""
    surfaces = {"usage.quota": "usage", "usage.model_state": "usage", "tool_modes.status": "modes",
                "library.locale_capabilities": "library"}
    if contract.key == "sharing.public_links":
        _public_links(contract, _decoded_body(contract, response))
    elif contract.key in surfaces:
        _project_rows(surfaces[contract.key], _accepted_rows(contract, _decoded_body(contract, response)))
    elif contract.key == "scheduled.registry":
        rows = _accepted_rows(contract, _decoded_body(contract, response))
        identities = [row.get("id") if isinstance(row, Mapping) else None for row in rows]
        if not all(_identity(value) for value in identities) or len(set(identities)) != len(identities):
            raise _changed()


async def read_inventory_page(account: AccountRead, surface: str, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    key = {"links": "sharing.public_links", "library": "library.locale_capabilities", "modes": "tool_modes.status"}.get(surface)
    if key is None:
        raise AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "Unknown account inventory surface.")
    contract = _READ_CONTRACTS[key]
    response = await account.rpc(key)
    body = _decoded_body(contract, response)
    data: dict[str, Any] = {"source_rpc": contract.rpc_id, "observed": contract.observed}
    if surface == "links":
        entries, layout = _public_links(contract, body)
        data["parser_layout"] = layout
    else:
        entries = _project_rows(surface, _accepted_rows(contract, body))
        if surface == "modes":
            data["leading_enabled"] = body[0] if body and type(body[0]) is bool else None
            data["note"] = "mode_id semantics are Web-internal and may drift; use this as a read-only availability/status surface."
    account.check()
    page, pagination = paginate_items(entries, limit, offset)
    account.check()
    return {**pagination, **data, "items": page, "verification_status": "account_page_observed",
            "coverage": "observed_response_only", "total_count_is_exact": False}


async def read_usage_inventory(account: AccountRead, scope: str) -> dict[str, Any]:
    names = {"quota": ("usage.quota",), "model_state": ("usage.model_state",),
             "all": ("usage.quota", "usage.model_state")}.get(scope)
    if not names:
        raise AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "Unknown usage inventory scope.")
    results = []
    for key in names:
        contract = _READ_CONTRACTS[key]
        response = await account.rpc(key)
        body = _decoded_body(contract, response)
        entries = _project_rows("usage", _accepted_rows(contract, body))
        if len(entries) > 200:
            raise _changed()
        account.check()
        results.append({"name": contract.name, "source_rpc": contract.rpc_id, "observed": contract.observed,
                        "entries": entries, "verification_status": "account_page_observed"})
    account.check()
    payload: dict[str, Any] = {"scope": scope, "count": len(results), "results": results}
    # Supplement quota reads only. A model-state request must not fetch a
    # different account-data surface, and missing compute evidence is explicit.
    if scope != "model_state":
        from .quota_evidence import read_quota_snapshot
        quota = await read_quota_snapshot(account)
        account.check()
        if quota.ok and quota.data is not None:
            payload["usage_info"] = quota.data
            payload["usage_info_status"] = quota.meta.verification_status
        else:
            payload["usage_info_status"] = "unavailable"
    return payload


async def read_scheduled_page(account: AccountRead, scope: str, *, limit: int = 20, offset: int = 0,
                              max_chars: int = 500) -> dict[str, Any]:
    """Read-only scheduled-action inventory; mutation verification is separate."""
    if scope not in ("all", "active", "inactive"):
        raise AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "Unknown scheduled-action scope.")
    contract = _READ_CONTRACTS["scheduled.registry"]
    response = await account.rpc(contract.key)
    rows = _accepted_rows(contract, _decoded_body(contract, response), max_chars=min(max(max_chars, 40), 4000))
    entries = []
    seen: set[str] = set()
    for row in rows:
        if (not isinstance(row, Mapping) or not _identity(row.get("id")) or row["id"] in seen
                or any(not _text(row.get(key)) for key in ("title", "instructions", "schedule_label", "timezone_name",
                                                           "task_state", "source_chat_id", "created_time", "updated_time"))
                or row.get("enabled") is not None and type(row["enabled"]) is not bool
                or row.get("hour") is not None and not (type(row["hour"]) is int and 0 <= row["hour"] <= 23)
                or not all(_number(row.get(key), maximum=_MAX_TIME) for key in ("created_timestamp", "updated_timestamp"))
                or row.get("task_state_id") is not None and type(row["task_state_id"]) is not int
                or type(row.get("is_deleted")) is not bool):
            raise _changed()
        seen.add(row["id"])
        entries.append({key: row.get(key) for key in (
            "id", "title", "instructions", "schedule_label", "enabled", "task_state_id", "task_state", "is_deleted",
            "hour", "timezone_name", "source_chat_id", "created_timestamp", "created_time", "updated_timestamp", "updated_time",
            "metadata_field_count", "field_count",
        )})
    account.check()
    diagnostic = {"source_rpc": contract.rpc_id, "observed": contract.observed, "status_code": 200,
                  "body_present": True, "raw_entry_count": len(entries),
                  "unknown_enabled_count": sum(item["enabled"] is None for item in entries)}
    if not entries:
        diagnostic["empty_hint"] = "The observed scheduled-action registry is empty; remote coverage is not independently established."
    if scope != "all":
        entries = [item for item in entries if item["enabled"] is (scope == "active")]
    page, pagination = paginate_items(entries, limit, offset)
    account.check()
    return {
        "scope": scope, "count": 1,
        "results": [{"name": contract.name, "source_rpc": contract.rpc_id, "observed": contract.observed,
                     **pagination, "items": page, "diagnostic": diagnostic,
                     "coverage": "observed_response_only", "total_count_is_exact": False}],
    }


async def read_models(account: AccountRead) -> list[dict[str, Any]] | None:
    account.check()
    listing = getattr(account.client, "list_models", None)
    if not callable(listing):
        return None
    try:
        models = listing()
    except Exception:
        account.check()
        raise
    account.check()
    if models is None:
        return None
    if not isinstance(models, (list, tuple)) or len(models) > 200:
        raise _changed()
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for model in models:
        name = getattr(model, "model_name", None)
        display = getattr(model, "display_name", "") or ""
        description = getattr(model, "description", "") or ""
        available = getattr(model, "is_available", None)
        if not isinstance(name, str) or not _identity(name) or name in seen or not _text(display, bound=512) or not _text(description):
            raise _changed()
        seen.add(name)
        rows.append({"model_name": name, "display_name": display or "Unnamed", "description": description,
                     "is_available": available if type(available) is bool else None})
    account.check()
    return rows


def inventory_success(payload: dict[str, Any], verification: str, *, partial: bool = False) -> DomainResult[dict[str, Any]]:
    return DomainResult.success(payload, verification_status=verification,
                                operation_state=OperationState.PARTIAL if partial else OperationState.COMPLETED)


async def execute_observed_rpc(client: Any, probe: dict[str, str]) -> Any:
    """Legacy registry helper retained for existing scheduled lifecycle callers."""
    return await client._batch_execute(
        [RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"], close_on_error=False,
    )


# Compatibility aliases for existing in-process callers. New inventory service
# dispatches only actual registered contracts.
_sanitize_account_status = sanitize_account_status
_get_probe = get_probe
_execute_observed_rpc = execute_observed_rpc
_extract_rpc_bodies = extract_rpc_bodies
_summarize_probe_response = summarize_rpc_response
_parse_public_link_entry = parse_public_link_entry
_parse_usage_entry = parse_usage_entry
_parse_library_capability = parse_library_capability
_parse_tool_mode_entry = parse_tool_mode_entry
