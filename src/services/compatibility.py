"""Privacy-bounded diagnostics for the opt-in Gemini Web live canary."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from importlib.metadata import PackageNotFoundError, version
import math
import platform
import re
from typing import Any, Literal, Mapping, Sequence

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.infrastructure.rpc_contracts import (
    RPCContract,
    WEB_FEATURE_PROBE_CONTRACTS,
    execute_contract,
)
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope


REPORT_SCHEMA_VERSION = 1
DEPENDENCY_DISTRIBUTIONS = (
    "gemini-mcp-server",
    "gemini-web-core",
    "gemini-auto-approver",
    "gemini-webapi",
    "mcp",
    "mcp-types",
)

CompatibilityState = Literal["compatible", "unavailable", "drift", "failed"]
CapabilityState = Literal["available", "empty", "unavailable", "unknown"]
ProbeOutcome = Literal[
    "available",
    "empty",
    "unavailable",
    "transport_failed",
    "envelope_drift",
    "parser_drift",
]
ParserStage = Literal["transport", "envelope", "rpc", "parser", "complete"]
TerminalState = Literal["completed", "rejected", "failed"]
ReportStatus = Literal["healthy", "degraded", "drift", "failed", "not_run"]

# Only the observed deployment label shape is safe to publish; a generic
# token/path/URL-shaped client value could be an account or session identifier.
_BUILD_LABEL = re.compile(r"^boq_assistant-bard-web-server_[0-9]{8}\.[0-9]{1,4}_p[0-9]{1,4}$")
_LOCALE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$")
_COMMIT = re.compile(r"^[0-9a-fA-F]{7,64}$")
_PUBLIC_VERSION = re.compile(r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?")
_SPECIFIER = re.compile(r"(?:~=|==|!=|<=|>=|<|>)[0-9]+(?:\.[0-9]+)*(?:\.\*)?")
_ERROR_TYPES = frozenset({
    "Exception", "AuthError", "APIError", "ClientAuthenticationRequired",
    "ClientRateLimited", "ClientInitializationResetError", "UsageLimitExceeded",
    "TemporarilyBlocked", "TemporarilyBlockedError", "TimeoutError", "ReadTimeout", "ConnectTimeout",
    "ConnectionError", "ConnectError", "ConnectionRefusedError", "ConnectionResetError",
    "NetworkError", "ProxyError", "OSError", "FileNotFoundError", "PermissionError",
    "ValueError", "KeyError", "TypeError", "RuntimeError", "JSONDecodeError",
    "ValidationError", "SchemaError", "PackageNotFoundError", "CanaryError",
})
_FAILURE_STAGES = frozenset({"matrix", "opt_in", "initialization", "capability_probe", "report_schema",
                             "account", "retirement", "report", "publication"})
_ERROR_CODES = frozenset({
    "AUTHENTICATION_FAILED", "TRANSPORT_TIMEOUT", "RATE_LIMITED", "NETWORK_ERROR",
    "CONFIGURATION_ERROR", "TRANSPORT_ERROR", "HTTP_STATUS", "RPC_ENVELOPE_UNPARSEABLE",
    "RPC_BODY_MISSING", "RPC_BODY_AMBIGUOUS", "RPC_RESPONSE_TOO_LARGE", "RPC_REJECTED",
    "RPC_PARSER_CHANGED_SHAPE", "CANARY_FAILED", "LIVE_OPT_IN_REQUIRED",
    "DEDICATED_CREDENTIAL_REQUIRED", "BROWSER_FALLBACK_PRESENT", "ACCOUNT_SCOPE_CHANGED", "NO_CAPABILITIES_OBSERVED",
    "INCOMPLETE_PROBE_SET", "REPORT_SCHEMA_INVALID", "REPORT_UNAVAILABLE",
    "REPORT_OUTCOME_MISMATCH", "RETIREMENT_FAILED",
})
_REPORT_STATUSES = frozenset({"healthy", "degraded", "drift", "failed", "not_run"})
_MAX_RESPONSE_CHARS = 8 * 1024 * 1024
_PROBE_BY_KEY = {contract.key: contract for contract in WEB_FEATURE_PROBE_CONTRACTS}


def _public_int(value: Any, *, minimum: int = 0, maximum: int = _MAX_RESPONSE_CHARS) -> int | None:
    return value if type(value) is int and minimum <= value <= maximum else None


def _public_label(value: Any, pattern: re.Pattern[str], limit: int) -> str | None:
    if not isinstance(value, str) or len(value) > limit:
        return None
    return value if pattern.fullmatch(value) else None


def _probe_registry(contracts: Sequence[RPCContract]) -> tuple[RPCContract, ...]:
    """Accept only unique exact read-only contracts from the maintained canary registry."""
    resolved: list[RPCContract] = []
    seen: set[str] = set()
    for offered in contracts:
        canonical = _PROBE_BY_KEY.get(offered.key)
        if canonical is None or canonical != offered or canonical.mode != "read" or canonical.key in seen:
            raise ValueError("Invalid or duplicate canary probe contract")
        seen.add(canonical.key)
        resolved.append(canonical)
    if not resolved:
        raise ValueError("Canary requires at least one read-only probe")
    return tuple(resolved)


def _require_account(owner: str | None) -> str:
    if not owner or current_account_key() != owner:
        raise PermissionError("Canary account scope changed or is unavailable")
    return owner


def verify_probe_account(client: Any, owner: str) -> None:
    """Require the exact credential actually observed on this transport."""
    _require_account(owner)
    try:
        psid = client.cookies.get("__Secure-1PSID")
        source = getattr(client, "_cookie_source", "")
        matches = bool(isinstance(psid, str) and psid and
                       hashlib.sha256(psid.encode()).hexdigest() == owner and source != "Guest")
    except Exception:
        matches = False
    if not matches:
        raise PermissionError("Canary transport account could not be verified")
    _require_account(owner)


@dataclass(frozen=True, slots=True)
class CapabilityProbeResult:
    """One live probe outcome with no response body or account data."""

    capability: str
    surface: str
    name: str
    rpc_id: str
    source_path: str
    parser: str
    stability: str
    expected_dependency: str
    compatibility: CompatibilityState
    capability_state: CapabilityState
    outcome: ProbeOutcome
    terminal_state: TerminalState
    parser_stage: ParserStage
    status_code: int | None = None
    reject_code: int | None = None
    response_parts: int = 0
    body_count: int = 0
    warning_count: int = 0
    error_code: str | None = None
    error_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sanitized_error_type(error: BaseException) -> str:
    """Return only a bounded exception class name, never its message."""

    name = type(error).__name__
    return name if name in _ERROR_TYPES else "Exception"


def sanitized_error_code(error: BaseException) -> str:
    """Map an exception to a stable public code without serializing details."""

    lowered = sanitized_error_type(error).lower()
    if "auth" in lowered or "cookie" in lowered or "credential" in lowered:
        return "AUTHENTICATION_FAILED"
    if "timeout" in lowered:
        return "TRANSPORT_TIMEOUT"
    if "ratelimit" in lowered or "quota" in lowered or "limitexceeded" in lowered or "blocked" in lowered:
        return "RATE_LIMITED"
    if "connect" in lowered or "network" in lowered or "proxy" in lowered or "socket" in lowered:
        return "NETWORK_ERROR"
    if isinstance(error, (ValueError, KeyError)):
        return "CONFIGURATION_ERROR"
    return "TRANSPORT_ERROR"


def _base_probe(contract: RPCContract) -> dict[str, Any]:
    return {
        "capability": contract.key,
        "surface": contract.surface,
        "name": contract.name,
        "rpc_id": contract.rpc_id,
        "source_path": contract.source_path,
        "parser": contract.parser,
        "stability": contract.stability,
        "expected_dependency": contract.verified_dependency,
    }


def failed_probe(contract: RPCContract, error: BaseException) -> CapabilityProbeResult:
    """Describe a transport exception without including its message."""

    return CapabilityProbeResult(
        **_base_probe(contract),
        compatibility="failed",
        capability_state="unknown",
        outcome="transport_failed",
        terminal_state="failed",
        parser_stage="transport",
        error_code=sanitized_error_code(error),
        error_type=sanitized_error_type(error),
    )


def assess_probe_response(contract: RPCContract, response: Any) -> CapabilityProbeResult:
    """Classify the core's structural evidence, never a raw response or its value."""

    base = _base_probe(contract)
    status_code = _public_int(getattr(response, "status_code", None), minimum=100, maximum=599)
    if status_code != 200:
        return CapabilityProbeResult(
            **base, compatibility="failed", capability_state="unknown",
            outcome="transport_failed", terminal_state="failed", parser_stage="transport",
            status_code=status_code, error_code="HTTP_STATUS",
        )

    def envelope_drift(code: str, *, parts: int = 0, bodies: int = 0,
                       error: BaseException | None = None) -> CapabilityProbeResult:
        return CapabilityProbeResult(
            **base, compatibility="drift", capability_state="unknown",
            outcome="envelope_drift", terminal_state="failed", parser_stage="envelope",
            status_code=status_code, response_parts=parts, body_count=bodies,
            error_code=code, error_type=sanitized_error_type(error) if error else None,
        )

    response_text = getattr(response, "text", None)
    if not isinstance(response_text, str):
        return envelope_drift("RPC_ENVELOPE_UNPARSEABLE")
    if len(response_text) > _MAX_RESPONSE_CHARS:
        return envelope_drift("RPC_RESPONSE_TOO_LARGE")
    try:
        envelope = parse_rpc_envelope(response_text, contract.rpc_id)
        parts = _public_int(envelope.response_parts)
        bodies = len(envelope.bodies)
        reject = envelope.reject_code
        if (envelope.parsed is not True or not isinstance(envelope.bodies, tuple) or parts is None or bodies > parts
                or (reject is not None and parts == 0)
                or (reject is not None and _public_int(reject, minimum=-(2**31), maximum=2**31-1) is None)):
            return envelope_drift("RPC_ENVELOPE_UNPARSEABLE")
    except Exception as error:
        return envelope_drift("RPC_ENVELOPE_UNPARSEABLE", error=error)

    # The DTO exposes matching decoded bodies, not a count of raw matching
    # frames. Multiple bodies contradict the one-request evidence even if equal.
    if bodies > 1:
        return envelope_drift("RPC_BODY_AMBIGUOUS", parts=parts, bodies=bodies)
    if reject is not None:
        return CapabilityProbeResult(
            **base, compatibility="unavailable", capability_state="unavailable",
            outcome="unavailable", terminal_state="rejected", parser_stage="rpc",
            status_code=status_code, reject_code=reject, response_parts=parts,
            body_count=bodies, error_code="RPC_REJECTED",
        )
    if bodies != 1:
        return envelope_drift("RPC_BODY_MISSING", parts=parts, bodies=bodies)

    warnings = 0
    try:
        parsed = parse_contract_body(contract, envelope.bodies[0])
        warnings = len(parsed.warnings)
        # The core DTO retains raw undecodable body strings. No current
        # canary contract expects a scalar string, so an accepted empty string
        # cannot unambiguously establish a compatible decoded body.
        if parsed.status not in ("success", "empty") or parsed.reject_code is not None or isinstance(envelope.bodies[0], str):
            raise ValueError("RPC parser did not unambiguously accept the body")
    except Exception as error:
        return CapabilityProbeResult(
            **base, compatibility="drift", capability_state="unknown",
            outcome="parser_drift", terminal_state="failed", parser_stage="parser",
            status_code=status_code, response_parts=parts, body_count=bodies,
            warning_count=warnings, error_code="RPC_PARSER_CHANGED_SHAPE",
            error_type=sanitized_error_type(error),
        )
    capability_state: Literal["empty", "available"] = "empty" if parsed.status == "empty" else "available"
    return CapabilityProbeResult(
        **base, compatibility="compatible", capability_state=capability_state,
        outcome=capability_state, terminal_state="completed", parser_stage="complete",
        status_code=status_code, response_parts=parts, body_count=bodies, warning_count=warnings,
    )


def validate_probe_timeout(timeout_seconds: float) -> None:
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 120):
        raise ValueError("Probe timeout must be within (0, 120]")


async def probe_live_capabilities(
    client: Any,
    *,
    contracts: Sequence[RPCContract] = WEB_FEATURE_PROBE_CONTRACTS,
    timeout_seconds: float = 20.0,
    expected_owner: str | None = None,
) -> list[CapabilityProbeResult]:
    """Run exact read-only contracts against one still-bound account, without replay."""

    resolved = _probe_registry(contracts)
    validate_probe_timeout(timeout_seconds)
    owner = _require_account(expected_owner if expected_owner is not None else current_account_key())
    verify_probe_account(client, owner)
    if getattr(client, "_running", True) is False:
        raise RuntimeError("Canary transport is not running")
    results: list[CapabilityProbeResult] = []

    async def issue(contract: RPCContract) -> Any:
        verify_probe_account(client, owner)
        if getattr(client, "_running", True) is False:
            raise RuntimeError("Canary transport is no longer running")
        return await execute_contract(client, contract.key, retry_count=0)

    for contract in resolved:
        verify_probe_account(client, owner)
        try:
            response = await await_before_deadline(issue(contract), timeout=timeout_seconds)
            verify_probe_account(client, owner)
            item = assess_probe_response(contract, response)
            verify_probe_account(client, owner)
            results.append(item)
            if item.status_code in (401, 403, 429) or getattr(client, "_running", True) is False:
                break
        except Exception as error:
            verify_probe_account(client, owner)
            results.append(failed_probe(contract, error))
            # A cancelled transport may still be unwinding. Do not issue a
            # second probe on it while the preceding call's outcome is unknown.
            if (sanitized_error_code(error) in {"TRANSPORT_TIMEOUT", "AUTHENTICATION_FAILED", "RATE_LIMITED"}
                    or sanitized_error_type(error) == "APIError" or getattr(client, "_running", True) is False):
                break
    verify_probe_account(client, owner)
    return results


def _safe_client_value(client: Any, attribute: str, pattern: re.Pattern[str]) -> str | None:
    try:
        value = getattr(client, attribute, None)
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    return _public_label(value, pattern, 40 if pattern is _LOCALE else 128)


def sanitized_web_metadata(client: Any) -> dict[str, str | None]:
    """Read only the allowlisted Web build and locale diagnostics."""

    return {
        "locale": _safe_client_value(client, "language", _LOCALE),
        "build_label": _safe_client_value(client, "build_label", _BUILD_LABEL),
    }


def _installed_version(distribution: str) -> str:
    try:
        raw = version(distribution)
    except PackageNotFoundError:
        return "not-installed"
    except Exception:
        return "unknown"
    if not isinstance(raw, str):
        return "unknown"
    # Local version identifiers are unconstrained strings, not release diagnostics.
    return _public_label(raw.partition("+")[0], _PUBLIC_VERSION, 80) or "unknown"


def _supported_range(name: str, value: Any, *, fallback: bool = False) -> str:
    if fallback and value == "unknown":
        return "unknown"
    if name == "gemini-mcp-server" and value == "project-version":
        return "project-version"
    if not isinstance(value, str) or not value or len(value) > 80:
        raise ValueError("Invalid compatibility matrix requirement")
    prefix = "" if name == "python" else name
    if not value.startswith(prefix):
        raise ValueError("Invalid compatibility matrix requirement")
    constraints = value[len(prefix):].split(",")
    if not constraints or not all(_SPECIFIER.fullmatch(item) for item in constraints):
        raise ValueError("Invalid compatibility matrix requirement")
    return value


def validate_dependency_matrix(matrix: Mapping[str, Any], *, allow_fallback: bool = False) -> int:
    matrix_version = matrix.get("schema_version")
    if type(matrix_version) is not int or matrix_version not in ({0, 1} if allow_fallback else {1}):
        raise ValueError("Unsupported compatibility matrix version")
    dependencies = matrix.get("dependencies")
    python_entry = matrix.get("python")
    if not isinstance(dependencies, Mapping) or not isinstance(python_entry, Mapping):
        raise ValueError("Invalid compatibility matrix")
    _supported_range("python", python_entry.get("supported"), fallback=matrix_version == 0)
    for distribution in DEPENDENCY_DISTRIBUTIONS:
        entry = dependencies.get(distribution)
        if not isinstance(entry, Mapping):
            raise ValueError("Missing compatibility matrix requirement")
        _supported_range(distribution, entry.get("requirement"), fallback=matrix_version == 0)
    return matrix_version


def dependency_snapshot(matrix: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Combine safe installed release versions with reviewed, bounded ranges."""

    matrix_version = validate_dependency_matrix(matrix, allow_fallback=True)
    dependencies = matrix["dependencies"]
    snapshot = {"python": {
        "installed": _public_label(platform.python_version(), _PUBLIC_VERSION, 80) or "unknown",
        "supported": _supported_range("python", matrix["python"]["supported"], fallback=matrix_version == 0),
    }}
    for distribution in DEPENDENCY_DISTRIBUTIONS:
        snapshot[distribution] = {
            "installed": _installed_version(distribution),
            "supported": _supported_range(distribution, dependencies[distribution]["requirement"],
                                          fallback=matrix_version == 0),
        }
    return snapshot


def _safe_commit(value: Any) -> str:
    candidate = value.strip() if isinstance(value, str) and len(value) <= 80 else ""
    return candidate.lower() if _COMMIT.fullmatch(candidate) else "unknown"


def _safe_trigger(value: Any) -> str:
    return value if isinstance(value, str) and value in {"schedule", "workflow_dispatch", "manual", "test"} else "unknown"


def _summary(results: Sequence[CapabilityProbeResult]) -> dict[str, int]:
    return {
        "total": len(results),
        "available": sum(item.outcome == "available" for item in results),
        "empty": sum(item.outcome == "empty" for item in results),
        "unavailable": sum(item.outcome == "unavailable" for item in results),
        "drift": sum(item.compatibility == "drift" for item in results),
        "failed": sum(item.compatibility == "failed" for item in results),
    }


def _check_result(item: CapabilityProbeResult) -> None:
    contract = _PROBE_BY_KEY.get(item.capability)
    if contract is None or any(getattr(item, key) != value for key, value in _base_probe(contract).items()):
        raise ValueError("Canary result does not identify a maintained read-only probe")
    combinations = {
        "available": ("compatible", "available", "completed", "complete"),
        "empty": ("compatible", "empty", "completed", "complete"),
        "unavailable": ("unavailable", "unavailable", "rejected", "rpc"),
        "transport_failed": ("failed", "unknown", "failed", "transport"),
        "envelope_drift": ("drift", "unknown", "failed", "envelope"),
        "parser_drift": ("drift", "unknown", "failed", "parser"),
    }
    if combinations.get(item.outcome) != (item.compatibility, item.capability_state, item.terminal_state, item.parser_stage):
        raise ValueError("Canary result has contradictory evidence")
    if (item.status_code is not None and _public_int(item.status_code, minimum=100, maximum=599) is None
            or item.reject_code is not None and _public_int(item.reject_code, minimum=-(2**31), maximum=2**31-1) is None
            or any(_public_int(n) is None for n in (item.response_parts, item.body_count, item.warning_count))
            or item.body_count > item.response_parts
            or item.error_code is not None and item.error_code not in _ERROR_CODES
            or item.error_type is not None and item.error_type not in _ERROR_TYPES):
        raise ValueError("Canary result has invalid diagnostics")
    if item.outcome in ("available", "empty"):
        if (item.status_code != 200 or item.body_count != 1 or item.reject_code is not None
                or item.error_code is not None or item.error_type is not None):
            raise ValueError("Canary success requires one accepted body")
    elif item.outcome == "unavailable":
        if item.status_code != 200 or item.reject_code is None or item.body_count > 1 or item.error_code != "RPC_REJECTED":
            raise ValueError("Canary rejection lacks exact evidence")
    elif item.outcome == "transport_failed":
        if (item.status_code == 200 or item.reject_code is not None or item.response_parts or item.body_count
                or item.warning_count or item.error_code not in {"HTTP_STATUS", "AUTHENTICATION_FAILED", "TRANSPORT_TIMEOUT",
                                                                "RATE_LIMITED", "NETWORK_ERROR", "CONFIGURATION_ERROR",
                                                                "TRANSPORT_ERROR"}):
            raise ValueError("Canary transport failure has contradictory evidence")
    elif item.outcome == "envelope_drift":
        if (item.status_code != 200 or item.reject_code is not None or item.warning_count
                or item.error_code not in {"RPC_ENVELOPE_UNPARSEABLE", "RPC_BODY_MISSING",
                                           "RPC_BODY_AMBIGUOUS", "RPC_RESPONSE_TOO_LARGE"}):
            raise ValueError("Canary envelope failure has contradictory evidence")
    elif item.outcome == "parser_drift":
        if (item.status_code != 200 or item.reject_code is not None or item.body_count != 1
                or item.error_code != "RPC_PARSER_CHANGED_SHAPE"):
            raise ValueError("Canary parser failure has contradictory evidence")


def _checked_results(results: Sequence[CapabilityProbeResult]) -> tuple[CapabilityProbeResult, ...]:
    checked: list[CapabilityProbeResult] = []
    seen: set[str] = set()
    for item in results:
        _check_result(item)
        if item.capability in seen:
            raise ValueError("Duplicate canary result")
        seen.add(item.capability)
        checked.append(item)
    return tuple(checked)


def complete_probe_set(results: Sequence[CapabilityProbeResult]) -> bool:
    return {item.capability for item in _checked_results(results)} == set(_PROBE_BY_KEY)


def _report_status(results: Sequence[CapabilityProbeResult]) -> ReportStatus:
    if not results:
        return "not_run"
    if any(item.compatibility == "drift" for item in results):
        return "drift"
    if any(item.compatibility == "failed" for item in results):
        return "failed"
    if any(item.compatibility == "unavailable" for item in results):
        return "degraded"
    return "healthy"


def build_canary_report(
    *,
    matrix: Mapping[str, Any],
    repository_commit: str | None,
    trigger: str | None,
    client: Any | None = None,
    results: Sequence[CapabilityProbeResult] = (),
    status: ReportStatus | None = None,
    failure_stage: str | None = None,
    failure_error: BaseException | None = None,
    failure_code: str | None = None,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Build the only JSON shape the workflow is allowed to persist or publish."""

    checked = _checked_results(results)
    observed_status = _report_status(checked)
    resolved_status = status or observed_status
    if resolved_status not in _REPORT_STATUSES:
        raise ValueError("Invalid canary report status")
    if resolved_status in {"healthy", "degraded", "drift"} and resolved_status != observed_status:
        raise ValueError("Canary report status contradicts observed capability results")
    if resolved_status == "not_run" and checked:
        raise ValueError("Canary not-run report contains observed results")
    if resolved_status in {"healthy", "degraded"} and failure_stage is not None:
        raise ValueError("Canary completed report contains run failure")
    if not checked and failure_stage is None:
        failure_stage, failure_code = "capability_probe", "NO_CAPABILITIES_OBSERVED"
    if resolved_status == "failed" and observed_status != "failed" and failure_stage is None:
        raise ValueError("Canary failure requires a failure stage")
    failure: dict[str, str] | None = None
    if failure_stage is not None:
        if failure_stage not in _FAILURE_STAGES or (failure_code is not None and failure_code not in _ERROR_CODES):
            raise ValueError("Invalid canary failure diagnostic")
        failure = {
            "stage": failure_stage,
            "error_code": failure_code or (
                sanitized_error_code(failure_error) if failure_error is not None else "CANARY_FAILED"
            ),
            "error_type": sanitized_error_type(failure_error) if failure_error is not None else "CanaryError",
        }

    timestamp = generated_at or datetime.now(timezone.utc)
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "matrix_version": validate_dependency_matrix(matrix, allow_fallback=True),
        "generated_at": timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "repository_commit": _safe_commit(repository_commit),
        "trigger": _safe_trigger(trigger),
        "status": resolved_status,
        "terminal_state": "completed" if resolved_status in {"healthy", "degraded"} else "failed",
        "dependencies": dependency_snapshot(matrix),
        "web": sanitized_web_metadata(client) if client is not None else {"locale": None, "build_label": None},
        "summary": _summary(checked),
        "capabilities": [item.to_dict() for item in checked],
        "failure": failure,
        "privacy": {
            "raw_responses_included": False,
            "account_content_included": False,
            "credentials_included": False,
        },
    }


def render_report_summary(report: Mapping[str, Any]) -> str:
    """Render a bounded Markdown summary without account or response data."""

    summary_value = report.get("summary")
    summary: Mapping[str, Any] = summary_value if isinstance(summary_value, Mapping) else {}
    web_value = report.get("web")
    web: Mapping[str, Any] = web_value if isinstance(web_value, Mapping) else {}
    status = report.get("status")
    if not isinstance(status, str) or status not in _REPORT_STATUSES:
        status = "failed"
    lines = [
        "## Gemini Web compatibility canary",
        "",
        f"- Status: `{status}`",
        f"- Commit: `{_safe_commit(report.get('repository_commit'))}`",
        f"- Web build: `{_public_label(web.get('build_label'), _BUILD_LABEL, 128) or 'unavailable'}`",
        f"- Locale: `{_public_label(web.get('locale'), _LOCALE, 40) or 'unavailable'}`",
        (
            f"- Capabilities: {_public_int(summary.get('available')) or 0} available, {_public_int(summary.get('empty')) or 0} empty, "
            f"{_public_int(summary.get('unavailable')) or 0} unavailable, {_public_int(summary.get('drift')) or 0} drift, "
            f"{_public_int(summary.get('failed')) or 0} failed"
        ),
        "- Privacy: raw responses, account content, credentials, and session identifiers are omitted.",
    ]
    return "\n".join(lines) + "\n"


def validate_official_report(
    report: Mapping[str, Any],
    *,
    expected_commit: str | None = None,
    expected_trigger: str | None = None,
    expected_outcome: str | None = None,
    now: datetime | None = None,
) -> None:
    """Check semantic evidence in addition to the backwards-compatible JSON schema.

    Historical MCP cohort reports also use schema v1. They must never be
    reinterpreted as official canary runs, so the registry/coverage rules live
    at the canary publication boundary rather than rewriting those artifacts.
    """
    try:
        if type(report["schema_version"]) is not int or report["schema_version"] != REPORT_SCHEMA_VERSION:
            raise ValueError
        matrix_version = report["matrix_version"]
        if type(matrix_version) is not int or matrix_version not in (0, 1):
            raise ValueError
        status = report["status"]
        if status not in _REPORT_STATUSES:
            raise ValueError
        if report["repository_commit"] != _safe_commit(report["repository_commit"]):
            raise ValueError
        if expected_commit is not None and report["repository_commit"] != _safe_commit(expected_commit):
            raise ValueError
        if report["trigger"] != _safe_trigger(report["trigger"]):
            raise ValueError
        if expected_trigger is not None and report["trigger"] != _safe_trigger(expected_trigger):
            raise ValueError
        timestamp = datetime.fromisoformat(report["generated_at"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None or not report["generated_at"].endswith("Z"):
            raise ValueError
        if now is not None and not -60 <= (now - timestamp).total_seconds() <= 3600:
            raise ValueError
        results = _checked_results(tuple(CapabilityProbeResult(**item) for item in report["capabilities"]))
        full = complete_probe_set(results)
        if report["summary"] != _summary(results):
            raise ValueError
        observed = _report_status(results)
        failure = report["failure"]
        completed = status in {"healthy", "degraded"}
        if report["terminal_state"] != ("completed" if completed else "failed"):
            raise ValueError
        if expected_outcome is not None and (expected_outcome == "success") != completed:
            raise ValueError
        if status in ("healthy", "degraded", "drift") and (not full or status != observed or matrix_version != 1):
            raise ValueError
        if completed and failure is not None:
            raise ValueError
        if status == "not_run" and (results or failure is None):
            raise ValueError
        if status == "failed" and (not full or observed != "failed") and failure is None:
            raise ValueError
        if failure is not None and (
            failure["stage"] not in _FAILURE_STAGES or failure["error_code"] not in _ERROR_CODES
            or failure["error_type"] not in _ERROR_TYPES
        ):
            raise ValueError
        dependencies = report["dependencies"]
        for name in ("python", *DEPENDENCY_DISTRIBUTIONS):
            installed = dependencies[name]["installed"]
            if (installed not in ("not-installed", "unknown")
                    and _public_label(installed, _PUBLIC_VERSION, 80) is None):
                raise ValueError
            _supported_range(name, dependencies[name]["supported"], fallback=matrix_version == 0)
        web = report["web"]
        for key, pattern, limit in (("locale", _LOCALE, 40), ("build_label", _BUILD_LABEL, 128)):
            if web[key] is not None and _public_label(web[key], pattern, limit) is None:
                raise ValueError
        if report["privacy"] != {
            "raw_responses_included": False, "account_content_included": False, "credentials_included": False,
        }:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("Official canary report evidence could not be verified") from None


def render_issue_diagnostics(report: Mapping[str, Any]) -> str:
    """Render validated official evidence; no unreviewed fields or raw bodies."""
    validate_official_report(report)
    lines = [render_report_summary(report).rstrip(), "", "### Dependency matrix", "",
             "| Dependency | Installed | Supported |", "|---|---:|---|"]
    # Explicit names from the registry, not an arbitrary object key.
    for name in ("python", *DEPENDENCY_DISTRIBUTIONS):
        entry = report["dependencies"][name]
        lines.append(f"| {name} | {entry['installed']} | {entry['supported']} |")
    lines.extend(("", "### Actionable capability failures", ""))
    finding_count = 0
    for item in report["capabilities"]:
        if item["compatibility"] in {"drift", "failed"}:
            lines.append(
                f"- {item['capability']} (RPC {item['rpc_id']}): {item['error_code']}; "
                f"stage={item['parser_stage']}; HTTP={item['status_code']}; reject={item['reject_code']}"
            )
            finding_count += 1
    if not finding_count:
        lines.append("- None")
    failure = report["failure"]
    if failure is not None:
        lines.append(f"- Report failure: {failure['error_code']} at {failure['stage']}")
    return "\n".join(lines) + "\n"
