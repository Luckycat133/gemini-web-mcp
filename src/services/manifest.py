"""Tool manifest and Web capability presentation independent of manage.py."""

from __future__ import annotations

import copy
import os
from collections.abc import Collection
from typing import Any, Literal

from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBES
from ..surfaces.catalogs import ACCOUNT_FULL_TOOLS, ACCOUNT_TOOLS, FUNCTION_FULL_TOOLS, FUNCTION_TOOLS
from ..tools.manifest_data import TOOL_MANIFEST, WEB_UI_CAPABILITIES
from ..surfaces.profiles import (
    ACCOUNT_READ_TOOLS, AVAILABILITY_PROFILES, GEM_TOOLS, HISTORY_READ_TOOLS,
    HISTORY_WRITE_TOOLS, LEGACY_INFRASTRUCTURE_TOOLS, LEGACY_PROFILES,
    NOTEBOOK_READ_TOOLS, NOTEBOOK_WRITE_TOOLS, OPERATION_TOOLS,
    SCHEDULED_READ_TOOLS, SCHEDULED_WRITE_TOOLS, ToolProfile, entrypoint_profile,
)


ManifestScope = Literal[
    "all",
    "chat",
    "core",
    "history",
    "account",
    "notebooks",
    "scheduled",
    "media",
    "files",
    "research",
    "gems",
    "cookie",
    "prompts",
]

MANIFEST_TOOL_NAMES = {"gemini_get_tool_manifest"}
HISTORY_FACADE_TOOL_NAMES = {"gemini_history"}
NOTEBOOKS_FACADE_TOOL_NAMES = {"gemini_notebooks"}
ACCOUNT_INVENTORY_TOOL_NAMES = {"gemini_account_inventory"}
HISTORY_READ_TOOL_NAMES = set(HISTORY_READ_TOOLS) - HISTORY_FACADE_TOOL_NAMES
HISTORY_WRITE_TOOL_NAMES = set(HISTORY_WRITE_TOOLS) | {"gemini_cleanup_test_artifacts"}
NOTEBOOKS_READ_TOOL_NAMES = set(NOTEBOOK_READ_TOOLS) - NOTEBOOKS_FACADE_TOOL_NAMES
NOTEBOOKS_WRITE_TOOL_NAMES = set(NOTEBOOK_WRITE_TOOLS)
ACCOUNT_READ_TOOL_NAMES = (set(ACCOUNT_READ_TOOLS) - ACCOUNT_INVENTORY_TOOL_NAMES) | NOTEBOOKS_READ_TOOL_NAMES
SCHEDULED_READ_TOOL_NAMES = set(SCHEDULED_READ_TOOLS)
SCHEDULED_WRITE_TOOL_NAMES = set(SCHEDULED_WRITE_TOOLS)
GEMS_TOOL_NAMES = set(GEM_TOOLS)
OPERATION_TOOL_NAMES = set(OPERATION_TOOLS)
BUSINESS_PROFILES = {
    "gemini-web-mcp": FUNCTION_TOOLS,
    "gemini-mcp-function": FUNCTION_TOOLS,
    "function": FUNCTION_TOOLS,
    "gemini-mcp-account": ACCOUNT_TOOLS,
    "function-full": FUNCTION_FULL_TOOLS,
    "account-full": ACCOUNT_FULL_TOOLS,
}
MANAGE_TOOL_LAYER_NAMES = {
    "history-read": HISTORY_FACADE_TOOL_NAMES,
    "history-write": HISTORY_WRITE_TOOL_NAMES,
    "history-granular": HISTORY_READ_TOOL_NAMES,
    "notebooks-read": NOTEBOOKS_FACADE_TOOL_NAMES,
    "notebooks-write": NOTEBOOKS_WRITE_TOOL_NAMES,
    "notebooks-granular": NOTEBOOKS_READ_TOOL_NAMES,
    "account-read": ACCOUNT_INVENTORY_TOOL_NAMES,
    "account-granular": ACCOUNT_READ_TOOL_NAMES | SCHEDULED_READ_TOOL_NAMES,
    "scheduled-read": SCHEDULED_READ_TOOL_NAMES,
    "scheduled-write": SCHEDULED_WRITE_TOOL_NAMES,
    "gems": GEMS_TOOL_NAMES,
}
ALL_MANAGE_TOOL_NAMES = (
    MANIFEST_TOOL_NAMES
    | HISTORY_FACADE_TOOL_NAMES
    | HISTORY_READ_TOOL_NAMES
    | HISTORY_WRITE_TOOL_NAMES
    | ACCOUNT_INVENTORY_TOOL_NAMES
    | ACCOUNT_READ_TOOL_NAMES
    | NOTEBOOKS_FACADE_TOOL_NAMES
    | SCHEDULED_READ_TOOL_NAMES
    | SCHEDULED_WRITE_TOOL_NAMES
    | NOTEBOOKS_WRITE_TOOL_NAMES
    | GEMS_TOOL_NAMES
)
MANAGE_TOOL_LAYER_NAMES["all"] = ALL_MANAGE_TOOL_NAMES

TOOL_PROFILE_GUIDE = [
    {
        "name": "function",
        "gemini_tools": "function",
        "purpose": "Default generation surface for Chat, Task, Research, media and saved operations.",
        "writes_remote": True,
    },
    {
        "name": "function-full",
        "gemini_tools": "function-full",
        "purpose": "Previous function catalog, including separate understanding, media and session tools.",
        "writes_remote": True,
    },
    {
        "name": "account-full",
        "gemini_tools": "account-full",
        "purpose": "Previous account catalog with explicit maintenance. Use gemini-mcp-account for focused conversation management.",
        "writes_remote": True,
    },
    {
        "name": "model",
        "gemini_tools": "model",
        "purpose": "Call Gemini models only; exposes chat/session tools plus always-on manifest and cookie diagnostics.",
        "writes_remote": True,
    },
    {
        "name": "history",
        "gemini_tools": "history",
        "purpose": "Read, search, and export Gemini chat history with the facade and existing granular reads, without delete or other remote mutations.",
        "writes_remote": False,
    },
    {
        "name": "history-organize",
        "gemini_tools": "history-organize",
        "purpose": "Use gemini_history and gemini_notebooks, then move selected chats into native Gemini Web Notebooks.",
        "writes_remote": True,
    },
    {
        "name": "account-read",
        "gemini_tools": "account-read",
        "purpose": "Read account inventory through the facade and existing granular inventory tools.",
        "writes_remote": False,
    },
    {
        "name": "scheduled-read",
        "gemini_tools": "scheduled-read",
        "purpose": "Read scheduled actions with list/get only.",
        "writes_remote": False,
    },
    {
        "name": "scheduled-admin",
        "gemini_tools": "scheduled-admin",
        "purpose": "Create or delete scheduled actions after explicit user authorization.",
        "writes_remote": True,
    },
    {
        "name": "core",
        "gemini_tools": "core",
        "purpose": "Broad content work: model calls, media, file/URL analysis, and Deep Research.",
        "writes_remote": True,
    },
    {
        "name": "all",
        "gemini_tools": "all",
        "purpose": "Broad legacy content and explicit maintenance tools; not a default for ordinary agents.",
        "writes_remote": True,
    },
]

MANIFEST_WORKFLOWS: list[dict[str, Any]] = [
    {
        "name": "safe_account_audit",
        "required_tool_sets": [["gemini_get_tool_manifest", "gemini_get_web_capabilities", "gemini_inspect_account", "gemini_probe_web_features"]],
        "steps": [
            "gemini_get_tool_manifest",
            "gemini_get_web_capabilities",
            "gemini_inspect_account",
            "gemini_probe_web_features",
        ],
        "notes": "Read-only; avoids raw private RPC bodies.",
    },
    {
        "name": "chat_history_find_and_export",
        "required_tool_sets": [["gemini_history"]],
        "steps": [
            "gemini_history(action='scan') when completeness matters",
            "gemini_history(action='list'|'search')",
            "gemini_history(action='read'|'export') for one selected chat",
        ],
        "notes": "Start with metadata search. Use scan_turns=true only when the user asks to search chat text.",
    },
    {
        "name": "current_pro_generation",
        "required_tool_sets": [["gemini_list_models", "gemini_chat"]],
        "steps": [
            "gemini_list_models",
            "gemini_chat with model=pro and thinking_level=extended",
            "optional learning_mode for guided study outputs",
        ],
        "notes": "Sends user prompts to Gemini Web and may create remote chats unless temporary/cleanup settings are used.",
    },
    {
        "name": "web_surface_inventory",
        "required_tool_sets": [["gemini_account_inventory"]],
        "steps": [
            "gemini_account_inventory(surface='capabilities')",
            "gemini_account_inventory(surface='links'|'usage'|'library'|'notebooks'|'scheduled'|'modes'|'models')",
        ],
        "notes": "Read-only but may reveal account-private metadata such as links and scheduled-action titles.",
    },
    {
        "name": "chat_history_to_native_notebooks",
        "required_tool_sets": [["gemini_history", "gemini_notebooks", "gemini_manage_chat"], ["gemini_history", "gemini_notebooks", "gemini_move_chat_to_notebook"]],
        "steps": [
            "gemini_history(action='scan'|'list')",
            "gemini_notebooks(action='list', source='gemini')",
            "gemini_manage_chat(action='move_to_notebook')",
            "gemini_notebooks(action='chats', source='gemini')",
        ],
        "notes": "Use the focused account surface for an exact chat and Notebook. The legacy history-organize profile exposes gemini_move_chat_to_notebook.",
    },
    {
        "name": "scheduled_action_create_and_cleanup",
        "required_tool_sets": [["gemini_doctor", "gemini_create_scheduled_action", "gemini_get_scheduled_action", "gemini_list_scheduled_actions", "gemini_delete_scheduled_action"]],
        "steps": [
            "gemini_doctor",
            "gemini_create_scheduled_action",
            "gemini_get_scheduled_action",
            "gemini_list_scheduled_actions",
            "gemini_delete_scheduled_action",
        ],
        "notes": "Creates and then deletes a daily scheduled action; use only with explicit user authorization and a unique test title when validating.",
    },
    {
        "name": "operational_preflight",
        "required_tool_sets": [["gemini_doctor", "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles"]],
        "steps": ["gemini_doctor", "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles"],
        "notes": "Read-only local/profile diagnostics before live account workflows; use validate_browser=true only when account validation is needed.",
    },
    {
        "name": "test_artifact_cleanup",
        "required_tool_sets": [["gemini_cleanup_test_artifacts"]],
        "steps": [
            "gemini_cleanup_test_artifacts with dry_run=true",
            "review matched IDs",
            "gemini_cleanup_test_artifacts with dry_run=false",
        ],
        "notes": "Explicit compatibility-adapter registration only (not a GEMINI_TOOLS profile). Deletes only items matching explicit test markers; scan_turns=true reads private chat text and should be used narrowly.",
    },
]


def resolve_manage_tool_names(layers: list[str] | set[str] | tuple[str, ...] | None = None) -> set[str]:
    """Maintain the explicit in-process adapter; do not expand empty input to all."""
    configured = {str(layer).strip() for layer in (["all"] if layers is None else layers) if str(layer).strip()}
    enabled = set(MANIFEST_TOOL_NAMES)
    for layer in configured:
        enabled.update(MANAGE_TOOL_LAYER_NAMES.get(layer, {layer} if layer in ALL_MANAGE_TOOL_NAMES else set()))
    return enabled


def _configured_tool_groups() -> list[str]:
    return list(entrypoint_profile(os.environ.get("GEMINI_TOOLS")).configured_groups)


def _legacy_tool_availability(tool: dict[str, Any]) -> list[str]:
    name = tool["name"]
    if name in LEGACY_INFRASTRUCTURE_TOOLS:
        return ["legacy"]
    profiles = [profile for profile in AVAILABILITY_PROFILES if name in LEGACY_PROFILES[profile]]
    if not profiles and name in ALL_MANAGE_TOOL_NAMES:
        # This is a registration helper, not a supported GEMINI_TOOLS value.
        profiles.append("manage-adapter")
    return profiles


def _tool_availability(tool: dict[str, Any]) -> list[str]:
    return _legacy_tool_availability(tool) + [profile for profile, names in BUSINESS_PROFILES.items() if tool["name"] in names]


def _current_enabled_manifest_groups(
    profile: ToolProfile | None = None, *, observed_names: Collection[str] | None = None,
) -> tuple[list[str], set[str]]:
    selected = profile if profile is not None else entrypoint_profile(os.environ.get("GEMINI_TOOLS"))
    names = selected.tool_names if observed_names is None else set(observed_names)
    groups = {str(item["group"]) for item in TOOL_MANIFEST if item["name"] in names}
    if names & MANIFEST_TOOL_NAMES:
        groups.add("manifest")
    return list(selected.configured_groups), groups


def tool_manifest_payload(
    scope: ManifestScope = "all", *, profile: ToolProfile | None = None,
    observed_names: Collection[str] | None = None,
) -> dict[str, Any]:
    selected = profile if profile is not None else entrypoint_profile(os.environ.get("GEMINI_TOOLS"))
    enabled_tool_names = set(selected.tool_names if observed_names is None else observed_names)
    filter_scope = "core" if scope == "chat" else scope
    notebooks = NOTEBOOK_READ_TOOLS | NOTEBOOK_WRITE_TOOLS | {"gemini_manage_notebook"}
    tools = [
        {
            **copy.deepcopy(item),
            "availability": _tool_availability(item),
            "current_enabled": item["name"] in enabled_tool_names,
        }
        for item in TOOL_MANIFEST
        if filter_scope == "all"
        or item["group"] == filter_scope
        or (filter_scope == "media" and item["name"] in OPERATION_TOOL_NAMES)
        or (filter_scope == "notebooks" and item["name"] in notebooks)
        or (filter_scope == "scheduled" and item["name"] in SCHEDULED_READ_TOOL_NAMES | SCHEDULED_WRITE_TOOL_NAMES)
    ]
    groups: dict[str, int] = {}
    for tool in tools:
        groups[tool["group"]] = groups.get(tool["group"], 0) + 1
    workflows: list[dict[str, Any]] = []
    if filter_scope in {"all", "core", "history", "account", "notebooks", "scheduled"}:
        for workflow in MANIFEST_WORKFLOWS:
            projected = copy.deepcopy(workflow)
            projected["current_enabled"] = any(set(required) <= enabled_tool_names for required in workflow["required_tool_sets"])
            workflows.append(projected)
    known_names = {item["name"] for item in TOOL_MANIFEST}
    return {
        "server": "gemini_web_mcp",
        "observed_web_ui": WEB_UI_CAPABILITIES["observed_at"],
        "scope": scope,
        "surface": selected.surface,
        "availability_source": "registered" if observed_names is not None else "configured",
        "configured_selection_matches_registration": None if observed_names is None else enabled_tool_names == selected.tool_names,
        "total_count": len(tools),
        "current_tool_groups": list(selected.configured_groups),
        "unknown_tool_groups": list(selected.unknown_groups),
        "current_enabled_count": sum(1 for item in tools if item["current_enabled"]),
        "current_surface_tool_count": len(enabled_tool_names),
        "current_surface_tools": sorted(enabled_tool_names),
        "unlisted_enabled_tools": sorted(enabled_tool_names - known_names),
        "groups": groups,
        "profiles": copy.deepcopy(TOOL_PROFILE_GUIDE),
        "tools": tools,
        "workflows": workflows,
        "safety_notes": [
            "Annotations and manifest metadata are planning hints, not a permission system.",
            "Availability labels describe canonical profiles; legacy means infrastructure tools on explicitly selected legacy surfaces, not the default function surface. manage-adapter is an explicit in-process compatibility registration, not a GEMINI_TOOLS value. The gemini-mcp-function/account labels identify historical dedicated surfaces; the current installed entrypoints are gemini-web-mcp and gemini-web-cli.",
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
        f"Surface: {payload['surface']} · tool count: {payload['current_surface_tool_count']} ({payload['availability_source']})",
        "",
        "### Groups",
    ]
    for group, count in sorted(payload["groups"].items()):
        lines.append(f"- {group}: {count}")
    if payload.get("unknown_tool_groups"):
        lines.append(f"Unrecognized groups (not expanded): {', '.join(payload['unknown_tool_groups'])}")
    if payload["surface"] == "legacy" and not payload["current_tool_groups"]:
        lines.append("No legacy business group selected; not expanded to a maintenance profile.")
    if payload.get("configured_selection_matches_registration") is False:
        lines.append("Actual registration differs from the configured selection; use the observed tools.")
    if payload.get("unlisted_enabled_tools"):
        lines.append(f"Current surface tools outside this catalog: {', '.join(payload['unlisted_enabled_tools'])}")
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
            lines.append(
                f"- {workflow['name']} (current_enabled={workflow['current_enabled']}): {' -> '.join(workflow['steps'])}"
            )
            lines.append(f"  {workflow['notes']}")
    lines.extend(["", "### Safety Notes"])
    lines.extend(f"- {note}" for note in payload["safety_notes"])
    return "\n".join(lines)


def web_capabilities_payload() -> dict[str, Any]:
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
    return payload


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
