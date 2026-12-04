"""Shared account inventory and feature-probe services."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from ..infrastructure.rpc_contracts import RawRPCData, get_probe
from ..infrastructure.rpc_parsers import (
    extract_rpc_bodies,
    parse_library_capability,
    parse_public_link_entry,
    parse_tool_mode_entry,
    parse_usage_entry,
    summarize_rpc_response,
)

ProbeLookup = Callable[[str, str], dict[str, str]]
ExecuteObservedRPC = Callable[[Any, dict[str, str]], Awaitable[Any]]
ExtractBodies = Callable[[str, str], list[Any]]
EntryParser = Callable[[Any], dict[str, Any]]
SummarizeProbeResponse = Callable[[str, str], dict[str, Any]]


def sanitize_account_status(status: object) -> dict[str, Any]:
    if not isinstance(status, dict):
        return {"status": str(status)}
    summary_raw = status.get("summary")
    summary = summary_raw if isinstance(summary_raw, dict) else {}
    rpc_raw = status.get("rpc")
    rpc = rpc_raw if isinstance(rpc_raw, dict) else {}
    rpc_status: dict[str, dict[str, Any]] = {}
    for name, payload in rpc.items():
        if not isinstance(payload, dict):
            rpc_status[name] = {"ok": bool(payload)}
            continue
        rpc_status[name] = {
            "ok": bool(payload.get("ok")),
            "status_code": payload.get("status_code"),
            "reject_code": payload.get("reject_code"),
        }
    return {
        "source_path": status.get("source_path"),
        "account_path": status.get("account_path"),
        "summary": summary,
        "rpc": rpc_status,
    }


async def inspect_account_status_compat(client: Any) -> dict[str, Any] | None:
    """Read the legacy inspection result or the newer SDK's cached status.

    The SDK initializes its enum to AVAILABLE even when the status RPC yields
    no parseable body, so this fallback cannot prove a fresh authenticated
    observation. Do not infer tier, features, or quota from the enum.
    """
    inspect = getattr(client, "inspect_account_status", None)
    if callable(inspect):
        return sanitize_account_status(await inspect())

    try:
        from gemini_webapi.constants import AccountStatus
    except ImportError:
        return None
    status = getattr(client, "account_status", None)
    if not isinstance(status, AccountStatus):
        return None
    return {
        "source_path": None,
        "account_path": None,
        "summary": {
            "account_status": status.name,
            "account_status_code": int(status),
            "account_status_description": status.description,
            "status_evidence": "sdk_cached_unverified",
        },
        "rpc": {},
    }


async def execute_observed_rpc(client: Any, probe: dict[str, str]) -> Any:
    """Execute a registry-derived probe; custom probes remain testable."""

    return await client._batch_execute(
        [RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )


async def probe_single_web_feature(
    client: Any,
    probe: dict[str, str],
    *,
    summarize_fn: SummarizeProbeResponse = summarize_rpc_response,
) -> dict[str, Any]:
    """Execute one feature probe and summarize HTTP/reject status without leaking body text."""
    response = await client._batch_execute(
        [RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )
    summary = summarize_fn(response.text, probe["rpcid"])
    reject_code = summary.get("reject_code")
    ok = response.status_code == 200 and reject_code is None
    return {
        "ok": ok,
        "status_code": response.status_code,
        **summary,
    }


async def fetch_public_link_entries(
    client: Any,
    *,
    limit: int | None = None,
    get_probe_fn: ProbeLookup = get_probe,
    execute_rpc_fn: ExecuteObservedRPC = execute_observed_rpc,
    extract_bodies_fn: ExtractBodies = extract_rpc_bodies,
    parse_entry_fn: EntryParser = parse_public_link_entry,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    probe = get_probe_fn("sharing", "public_links_index")
    response = await execute_rpc_fn(client, probe)
    bodies = extract_bodies_fn(response.text, probe["rpcid"])
    raw_entries = bodies[0] if bodies and isinstance(bodies[0], list) else []
    selected = raw_entries[:limit] if limit is not None else raw_entries
    return probe, [parse_entry_fn(item) for item in selected]


async def fetch_usage_probe_entries(
    client: Any,
    probe_name: str,
    *,
    get_probe_fn: ProbeLookup = get_probe,
    execute_rpc_fn: ExecuteObservedRPC = execute_observed_rpc,
    extract_bodies_fn: ExtractBodies = extract_rpc_bodies,
    parse_entry_fn: EntryParser = parse_usage_entry,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    probe = get_probe_fn("usage", probe_name)
    response = await execute_rpc_fn(client, probe)
    bodies = extract_bodies_fn(response.text, probe["rpcid"])
    entries: list[dict[str, Any]] = []
    if bodies and isinstance(bodies[0], list) and bodies[0]:
        first = bodies[0][0]
        if isinstance(first, list):
            entries = [parse_entry_fn(item) for item in first]
    return probe, entries


async def fetch_library_capability_entries(
    client: Any,
    *,
    get_probe_fn: ProbeLookup = get_probe,
    execute_rpc_fn: ExecuteObservedRPC = execute_observed_rpc,
    extract_bodies_fn: ExtractBodies = extract_rpc_bodies,
    parse_entry_fn: EntryParser = parse_library_capability,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    probe = get_probe_fn("library", "library_locale_capabilities")
    response = await execute_rpc_fn(client, probe)
    bodies = extract_bodies_fn(response.text, probe["rpcid"])
    entries: list[dict[str, Any]] = []
    if bodies and isinstance(bodies[0], list) and bodies[0]:
        first = bodies[0][0]
        if isinstance(first, list):
            entries = [parse_entry_fn(item) for item in first]
    return probe, entries


async def fetch_tool_mode_entries(
    client: Any,
    *,
    get_probe_fn: ProbeLookup = get_probe,
    execute_rpc_fn: ExecuteObservedRPC = execute_observed_rpc,
    extract_bodies_fn: ExtractBodies = extract_rpc_bodies,
    parse_entry_fn: EntryParser = parse_tool_mode_entry,
) -> tuple[dict[str, str], bool | None, list[dict[str, Any]]]:
    probe = get_probe_fn("tool_modes", "tool_mode_status")
    response = await execute_rpc_fn(client, probe)
    bodies = extract_bodies_fn(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    leading_enabled: bool | None = None
    entries: list[dict[str, Any]] = []
    if isinstance(body, list):
        leading_enabled = body[0] if body and isinstance(body[0], bool) else None
        if len(body) > 1 and isinstance(body[1], list):
            entries = [parse_entry_fn(item) for item in body[1]]
    return probe, leading_enabled, entries


# Compatibility aliases for existing in-process callers.
_sanitize_account_status = sanitize_account_status
_get_probe = get_probe
_execute_observed_rpc = execute_observed_rpc
_extract_rpc_bodies = extract_rpc_bodies
_summarize_probe_response = summarize_rpc_response
_parse_public_link_entry = parse_public_link_entry
_parse_usage_entry = parse_usage_entry
_parse_library_capability = parse_library_capability
_parse_tool_mode_entry = parse_tool_mode_entry
