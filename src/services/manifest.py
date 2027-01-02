"""Tool manifest and Web capability presentation independent of manage.py."""

from __future__ import annotations

import copy
from functools import lru_cache
import json
import os
from typing import Any

from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBES
from ..surfaces.catalogs import (
    ACCOUNT_FULL_TOOLS as ACCOUNT_FULL_TOOLS,
    ACCOUNT_TOOLS as ACCOUNT_TOOLS,
    FUNCTION_FULL_TOOLS as FUNCTION_FULL_TOOLS,
    FUNCTION_TOOLS as FUNCTION_TOOLS,
)
from ..tools.manifest_data import TOOL_MANIFEST, WEB_UI_CAPABILITIES
from .manifest_catalog import (
    ACCOUNT_INVENTORY_TOOL_NAMES as ACCOUNT_INVENTORY_TOOL_NAMES,
    ACCOUNT_READ_TOOL_NAMES as ACCOUNT_READ_TOOL_NAMES,
    ALL_MANAGE_TOOL_NAMES as ALL_MANAGE_TOOL_NAMES,
    BUSINESS_ONLY_TOOL_NAMES as BUSINESS_ONLY_TOOL_NAMES,
    CHAT_TOOL_NAMES as CHAT_TOOL_NAMES,
    COOKIE_TOOL_NAMES as COOKIE_TOOL_NAMES,
    GEMS_TOOL_NAMES as GEMS_TOOL_NAMES,
    HISTORY_FACADE_TOOL_NAMES as HISTORY_FACADE_TOOL_NAMES,
    HISTORY_READ_TOOL_NAMES as HISTORY_READ_TOOL_NAMES,
    HISTORY_WRITE_TOOL_NAMES as HISTORY_WRITE_TOOL_NAMES,
    MANAGE_TOOL_LAYER_NAMES as MANAGE_TOOL_LAYER_NAMES,
    MANIFEST_TOOL_NAMES as MANIFEST_TOOL_NAMES,
    MANIFEST_WORKFLOWS as MANIFEST_WORKFLOWS,
    ManifestScope as ManifestScope,
    NOTEBOOKS_FACADE_TOOL_NAMES as NOTEBOOKS_FACADE_TOOL_NAMES,
    NOTEBOOKS_READ_TOOL_NAMES as NOTEBOOKS_READ_TOOL_NAMES,
    NOTEBOOKS_WRITE_TOOL_NAMES as NOTEBOOKS_WRITE_TOOL_NAMES,
    OPERATION_TOOL_NAMES as OPERATION_TOOL_NAMES,
    SCHEDULED_READ_TOOL_NAMES as SCHEDULED_READ_TOOL_NAMES,
    SCHEDULED_WRITE_TOOL_NAMES as SCHEDULED_WRITE_TOOL_NAMES,
    TOOL_GROUP_MODULES as TOOL_GROUP_MODULES,
    TOOL_PROFILE_GUIDE as TOOL_PROFILE_GUIDE,
)

BUSINESS_PROFILES = {
    "gemini-web-mcp": FUNCTION_TOOLS,
    "gemini-mcp-function": FUNCTION_TOOLS,
    "gemini-mcp-account": ACCOUNT_TOOLS,
    "function-full": FUNCTION_FULL_TOOLS,
    "account-full": ACCOUNT_FULL_TOOLS,
}


def resolve_manage_tool_names(layers: list[str] | set[str] | tuple[str, ...] | None = None) -> set[str]:
    configured = {str(layer).strip() for layer in (layers or ["all"]) if str(layer).strip()}
    if not configured:
        configured = {"all"}
    enabled = set(MANIFEST_TOOL_NAMES)
    for layer in configured:
        enabled.update(MANAGE_TOOL_LAYER_NAMES.get(layer, {layer}))
    return enabled


def _configured_tool_groups() -> list[str]:
    configured = [item.strip() for item in os.environ.get("GEMINI_TOOLS", "core").split(",") if item.strip()]
    return configured or ["core"]


def _configured_manage_layers(configured: list[str]) -> set[str]:
    layers: set[str] = set()
    profile_layers = {
        "manage": {"all"},
        "all": {"all"},
        "admin": {"all"},
        "history": {"history-read"},
        "history-read": {"history-read"},
        "history-organize": {"history-read", "notebooks-read", "notebooks-write"},
        "account-read": {"account-read"},
        "scheduled-read": {"scheduled-read"},
        "scheduled-admin": {"scheduled-read", "scheduled-write"},
        "gems": {"gems"},
    }
    for group in configured:
        if group.startswith("manage:"):
            layers.add(group.split(":", 1)[1])
        else:
            layers.update(profile_layers.get(group, set()))
    return layers


def _enabled_manifest_tool_names(configured: list[str], enabled_groups: set[str]) -> set[str]:
    if configured in (["function"], ["functions"]):
        return set(FUNCTION_TOOLS)
    if len(configured) == 1 and configured[0] in {"function-full", "account-full"}:
        return set(BUSINESS_PROFILES[configured[0]])

    enabled_tools = set(MANIFEST_TOOL_NAMES) | set(COOKIE_TOOL_NAMES)
    if enabled_groups & {"media", "research"}:
        enabled_tools.update(OPERATION_TOOL_NAMES)
    manage_layers = _configured_manage_layers(configured)
    if manage_layers:
        enabled_tools.update(resolve_manage_tool_names(manage_layers))
    for item in TOOL_MANIFEST:
        if item["name"] in BUSINESS_ONLY_TOOL_NAMES:
            continue
        group = item["group"]
        if group == "prompts":
            if "prompts" in enabled_groups:
                enabled_tools.add(item["name"])
            continue
        if group in {"history", "account", "gems", "cookie"}:
            continue
        if item["name"] in CHAT_TOOL_NAMES:
            if any(name in {"model", "chat", "invoke", "basic"} for name in configured):
                enabled_tools.add(item["name"])
            elif group in enabled_groups:
                enabled_tools.add(item["name"])
            continue
        if group in enabled_groups:
            enabled_tools.add(item["name"])
    return enabled_tools


def _legacy_tool_availability(tool: dict[str, Any]) -> list[str]:
    if tool["name"] == "gemini_get_tool_manifest":
        return ["always"]
    name = tool["name"]
    group = tool["group"]
    if name in OPERATION_TOOL_NAMES:
        return ["media", "image", "research", "core", "all"]
    if name in CHAT_TOOL_NAMES:
        return ["model", "chat", "core", "all"]
    if group in {"media", "files", "research"}:
        return ["core", "all"]
    if name in HISTORY_FACADE_TOOL_NAMES:
        return ["history", "history-organize", "manage", "all"]
    if name in NOTEBOOKS_FACADE_TOOL_NAMES:
        return ["history-organize", "account-read", "manage", "all"]
    if name in ACCOUNT_INVENTORY_TOOL_NAMES:
        return ["account-read", "manage", "all"]
    if name in HISTORY_READ_TOOL_NAMES:
        return ["manage", "all"]
    if name in HISTORY_WRITE_TOOL_NAMES:
        return ["admin", "manage", "all"]
    if name in NOTEBOOKS_READ_TOOL_NAMES:
        return ["manage", "all"]
    if name in NOTEBOOKS_WRITE_TOOL_NAMES:
        return ["history-organize", "admin", "manage", "all"]
    if name in SCHEDULED_READ_TOOL_NAMES:
        return ["scheduled-read", "scheduled-admin", "manage", "all"]
    if name in SCHEDULED_WRITE_TOOL_NAMES:
        return ["scheduled-admin", "admin", "manage", "all"]
    if name in ACCOUNT_READ_TOOL_NAMES:
        return ["manage", "all"]
    if name in GEMS_TOOL_NAMES:
        return ["admin", "manage", "all"]
    if group == "cookie":
        return ["always"]
    if group == "prompts":
        return ["prompts"]
    return []


def _tool_availability(tool: dict[str, Any]) -> list[str]:
    name = tool["name"]
    dedicated = [profile for profile, names in BUSINESS_PROFILES.items() if name in names]
    return dedicated if name in BUSINESS_ONLY_TOOL_NAMES else _legacy_tool_availability(tool) + dedicated


@lru_cache(maxsize=16)
def _scoped_manifest_entries(
    filter_scope: str,
) -> tuple[tuple[dict[str, Any], ...], dict[str, int]]:
    notebook_names = NOTEBOOKS_READ_TOOL_NAMES | NOTEBOOKS_WRITE_TOOL_NAMES
    scheduled_names = SCHEDULED_READ_TOOL_NAMES | SCHEDULED_WRITE_TOOL_NAMES
    entries: list[dict[str, Any]] = []
    groups: dict[str, int] = {}
    for item in TOOL_MANIFEST:
        name = item["name"]
        group = item["group"]
        if not (
            filter_scope == "all"
            or group == filter_scope
            or (filter_scope == "media" and name in OPERATION_TOOL_NAMES)
            or (filter_scope == "core" and group == "core")
            or (filter_scope == "notebooks" and name in notebook_names)
            or (filter_scope == "scheduled" and name in scheduled_names)
        ):
            continue
        entries.append({**item, "availability": _tool_availability(item)})
        groups[group] = groups.get(group, 0) + 1
    return tuple(entries), groups


@lru_cache(maxsize=32)
def _enabled_manifest_state_for_env(raw_env: str) -> tuple[tuple[str, ...], frozenset[str], frozenset[str]]:
    configured = [item.strip() for item in raw_env.split(",") if item.strip()] or ["core"]
    enabled = {"cookie"}
    for group in configured:
        enabled.update(TOOL_GROUP_MODULES.get(group, {group}))
    enabled.add("manifest")
    enabled_tools = _enabled_manifest_tool_names(configured, enabled)
    return tuple(configured), frozenset(enabled), frozenset(enabled_tools)


def _current_enabled_manifest_groups() -> tuple[list[str], set[str]]:
    configured, enabled, _ = _enabled_manifest_state_for_env(os.environ.get("GEMINI_TOOLS", "core"))
    return list(configured), set(enabled)


def tool_manifest_payload(scope: ManifestScope = "all") -> dict[str, Any]:
    configured_tuple, _enabled_groups, enabled_tool_names = _enabled_manifest_state_for_env(
        os.environ.get("GEMINI_TOOLS", "core")
    )
    current_tool_groups = list(configured_tuple)
    filter_scope = "core" if scope == "chat" else scope
    base_entries, base_groups = _scoped_manifest_entries(filter_scope)
    enabled_count = 0
    tools: list[dict[str, Any]] = []
    for entry in base_entries:
        is_enabled = entry["name"] in enabled_tool_names
        if is_enabled:
            enabled_count += 1
        tools.append({**entry, "availability": list(entry["availability"]), "current_enabled": is_enabled})
    return {
        "server": "gemini_web_mcp",
        "observed_web_ui": WEB_UI_CAPABILITIES["observed_at"],
        "scope": scope,
        "total_count": len(tools),
        "current_tool_groups": current_tool_groups,
        "current_enabled_count": enabled_count,
        "groups": dict(base_groups),
        "profiles": TOOL_PROFILE_GUIDE,
        "tools": tools,
        "workflows": MANIFEST_WORKFLOWS
        if filter_scope in {"all", "core", "history", "account", "notebooks", "scheduled"}
        else [],
        "safety_notes": [
            "Annotations and manifest metadata are planning hints, not a permission system.",
            "Tools marked privacy=reads_private_chat_text return private Gemini chat content.",
            "Tools marked destructive=true can delete or overwrite remote or local user data.",
            "Probe tools intentionally omit raw response bodies.",
        ],
    }


def format_tool_manifest_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "## Gemini MCP Tool Manifest",
        (
            f"Scope: {payload['scope']} · Tools: {payload['total_count']} · "
            f"Current enabled: {payload['current_enabled_count']} · "
            f"Observed Web UI: {payload['observed_web_ui']}"
        ),
        f"Current GEMINI_TOOLS: {', '.join(payload['current_tool_groups'])}",
        "",
        "### Groups",
    ]
    for group, count in sorted(payload["groups"].items()):
        lines.append(f"- {group}: {count}")
    if payload.get("profiles"):
        lines.extend(["", "### Recommended Profiles"])
        for profile in payload["profiles"]:
            write_note = "writes remote data" if profile["writes_remote"] else "read-only"
            lines.append(f"- `{profile['gemini_tools']}` ({write_note}): {profile['purpose']}")
    lines.extend(["", "### Tools"])
    for item in payload["tools"]:
        flags = ["read-only" if item["read_only"] else "writes"]
        if item["destructive"]:
            flags.append("destructive")
        if item["pagination"]:
            flags.append("paginated")
        lines.append(f"- `{item['name']}` [{item['group']}; {', '.join(flags)}]: {item['purpose']}")
        lines.append(f"  privacy: {item['privacy']}")
        lines.append(f"  availability: {', '.join(item['availability']) or 'custom'}")
        if item.get("profile_annotations"):
            lines.append("  gemini-mcp-account: read-only Task metadata and progress")
        lines.append(f"  current_enabled: {item['current_enabled']}")
    if payload["workflows"]:
        lines.extend(["", "### Recommended Workflows"])
        for workflow in payload["workflows"]:
            lines.append(f"- {workflow['name']}: {' -> '.join(workflow['steps'])}")
            lines.append(f"  {workflow['notes']}")
    lines.extend(["", "### Safety Notes"])
    lines.extend(f"- {note}" for note in payload["safety_notes"])
    return "\n".join(lines)


@lru_cache(maxsize=1)
def _web_capabilities_json() -> str:
    payload: dict[str, Any] = copy.deepcopy(WEB_UI_CAPABILITIES)
    payload["feature_probes"] = [
        {
            "surface": probe["surface"],
            "name": probe["name"],
            "rpcid": probe["rpcid"],
            "source_path": probe["source_path"],
            "observed": probe["observed"],
        }
        for probe in WEB_FEATURE_PROBES
    ]
    payload["mcp_tools"] = {
        "chat": ["gemini_chat", "gemini_chat_stream", "gemini_start_chat", "gemini_send_message"],
        "history": [
            "gemini_history",
            "gemini_cleanup_test_artifacts",
            "gemini_list_chats",
            "gemini_scan_chat_history_sources",
            "gemini_search_chats",
            "gemini_read_chat",
            "gemini_export_chat",
            "gemini_delete_chat",
        ],
        "account": [
            "gemini_skills",
            "gemini_manage_notebook",
            "gemini_manage_chat",
            "gemini_tasks",
            "gemini_task_browser",
            "gemini_preferences",
            "gemini_account_inventory",
            "gemini_inspect_account",
            "gemini_get_tool_manifest",
            "gemini_get_web_capabilities",
            "gemini_probe_web_features",
            "gemini_list_public_links",
            "gemini_get_usage_limits",
            "gemini_notebooks",
            "gemini_list_notebooks",
            "gemini_list_notebook_chats",
            "gemini_move_chat_to_notebook",
            "gemini_list_library_capabilities",
            "gemini_list_scheduled_actions",
            "gemini_get_scheduled_action",
            "gemini_create_scheduled_action",
            "gemini_delete_scheduled_action",
            "gemini_get_tool_mode_status",
            "gemini_list_models",
        ],
        "media": ["gemini_generate_media", "gemini_generate_music", *sorted(OPERATION_TOOL_NAMES)],
        "files": ["gemini_upload_file", "gemini_analyze_url"],
        "research": [
            "gemini_deep_research",
            "gemini_get_operation_status",
            "gemini_get_operation_result",
            "gemini_list_research_report_actions",
            "gemini_create_from_research_report",
        ],
        "gems": ["gemini_manage_gems"],
        "cookie": [
            "gemini_doctor",
            "gemini_get_cookie_status",
            "gemini_list_browser_cookie_profiles",
            "gemini_get_cookie_from_browser",
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def web_capabilities_payload() -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(_web_capabilities_json())
    return parsed


def format_web_capabilities_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "## Gemini Web Pro 能力清单",
        f"观察日期: {payload['observed_at']} · 账号层级: {payload['account_tier']} · Locale: {payload['locale']}",
        "",
        "### 模型",
    ]
    for model in payload["models"]:
        advanced = "Pro/高级" if model.get("advanced_only") else "通用"
        lines.append(
            "- {alias}: {display_name} ({description}) · thinking_mode_id={mode} · {advanced}".format(
                alias=model["alias"],
                display_name=model["display_name"],
                description=model["description"],
                mode=model["thinking_mode_id"],
                advanced=advanced,
            )
        )
    lines.extend(["", "### 思考等级"])
    for level in payload["thinking_levels"]:
        lines.append(
            f"- {level['id']}: {level['display_name']} ({level['description']}) · level_id={level['level_id']}"
        )
    lines.extend(["", "### 网页工具菜单"])
    for item in payload["tool_menu"]:
        lines.append(f"- {item['label']} ({item['name']}): {item['coverage']}")
    lines.extend(["", "### 设置入口"])
    for item in payload["settings_menu"]:
        lines.append(f"- {item['label']} ({item['name']}): {item['coverage']}")
    lines.extend(["", "### 可探测 RPC"])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for probe in payload["feature_probes"]:
        grouped.setdefault(probe["surface"], []).append(probe)
    for surface, probes in grouped.items():
        names = ", ".join(f"{probe['name']}={probe['rpcid']}" for probe in probes)
        lines.append(f"- {surface}: {names}")
    lines.extend(["", "### MCP 工具覆盖"])
    for group, tools in payload["mcp_tools"].items():
        lines.append(f"- {group}: {', '.join(tools)}")
    lines.extend(["", "### 说明"])
    lines.extend(f"- {note}" for note in payload["notes"])
    return "\n".join(lines)


_tool_manifest_payload = tool_manifest_payload
_format_tool_manifest_markdown = format_tool_manifest_markdown
_web_capabilities_payload = web_capabilities_payload
_format_web_capabilities_markdown = format_web_capabilities_markdown
