"""One pure policy for legacy registration and declared profile availability.

This is tool discovery/selection, not an authorization or backend dispatch
layer. Explicitly selected maintenance scopes keep their existing tools.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .catalogs import ACCOUNT_FULL_TOOLS, FUNCTION_FULL_TOOLS, FUNCTION_TOOLS


LEGACY_INFRASTRUCTURE_TOOLS = frozenset({
    "gemini_get_tool_manifest", "gemini_doctor", "gemini_get_cookie_status",
    "gemini_list_browser_cookie_profiles", "gemini_get_cookie_from_browser",
    "gemini_reset",
})

CHAT_TOOLS = frozenset({
    "gemini_chat", "gemini_chat_stream", "gemini_start_chat", "gemini_send_message",
    "gemini_send_message_stream", "gemini_list_sessions", "gemini_reset_session",
})
MEDIA_TOOLS = frozenset({"gemini_generate_media", "gemini_generate_music"})
FILE_TOOLS = frozenset({"gemini_upload_file", "gemini_analyze_url"})
RESEARCH_TOOLS = frozenset({
    "gemini_deep_research", "gemini_list_research_report_actions", "gemini_create_from_research_report",
})
OPERATION_TOOLS = frozenset({"gemini_get_operation_status", "gemini_get_operation_result"})
HISTORY_READ_TOOLS = frozenset({
    "gemini_history", "gemini_list_chats", "gemini_scan_chat_history_sources",
    "gemini_read_chat", "gemini_search_chats", "gemini_export_chat",
})
HISTORY_WRITE_TOOLS = frozenset({"gemini_delete_chat"})
ACCOUNT_READ_TOOLS = frozenset({
    "gemini_inspect_account", "gemini_probe_web_features", "gemini_get_web_capabilities",
    "gemini_account_inventory", "gemini_list_public_links", "gemini_get_usage_limits",
    "gemini_list_library_capabilities", "gemini_get_tool_mode_status", "gemini_list_models",
})
NOTEBOOK_READ_TOOLS = frozenset({"gemini_notebooks", "gemini_list_notebooks", "gemini_list_notebook_chats"})
NOTEBOOK_WRITE_TOOLS = frozenset({"gemini_move_chat_to_notebook"})
SCHEDULED_READ_TOOLS = frozenset({"gemini_list_scheduled_actions", "gemini_get_scheduled_action"})
SCHEDULED_WRITE_TOOLS = frozenset({"gemini_create_scheduled_action", "gemini_delete_scheduled_action"})
PROMPT_TOOLS = frozenset({"gemini_manage_prompts"})
GEM_TOOLS = frozenset({"gemini_manage_gems"})

# Registration modules and exact name subsets. A management module may be
# activated for reads or writes independently without exposing the other.
CONTENT_MODULES = {
    "chat": CHAT_TOOLS,
    "media": MEDIA_TOOLS,
    "file": FILE_TOOLS,
    "research": RESEARCH_TOOLS,
    "operations": OPERATION_TOOLS,
}
MANAGEMENT_MODULES = {
    "history": HISTORY_READ_TOOLS | HISTORY_WRITE_TOOLS,
    "account": ACCOUNT_READ_TOOLS,
    "scheduled": SCHEDULED_READ_TOOLS | SCHEDULED_WRITE_TOOLS,
    "notebooks": NOTEBOOK_READ_TOOLS | NOTEBOOK_WRITE_TOOLS,
    "prompts": PROMPT_TOOLS,
    "gems": GEM_TOOLS,
}
_CORE = CHAT_TOOLS | MEDIA_TOOLS | FILE_TOOLS | RESEARCH_TOOLS | OPERATION_TOOLS
_ORGANIZE = HISTORY_READ_TOOLS | NOTEBOOK_READ_TOOLS | NOTEBOOK_WRITE_TOOLS
_SCHEDULED = SCHEDULED_READ_TOOLS | SCHEDULED_WRITE_TOOLS
_NOTEBOOKS = NOTEBOOK_READ_TOOLS | NOTEBOOK_WRITE_TOOLS
_ADMIN = (HISTORY_READ_TOOLS | HISTORY_WRITE_TOOLS | ACCOUNT_READ_TOOLS | _SCHEDULED
          | _NOTEBOOKS | PROMPT_TOOLS | GEM_TOOLS)

# All existing successful aliases remain usable. The documented read-only
# profiles/layers retain their granular read tools but never inherit writes
# merely because they share a registration module with a write scope.
LEGACY_PROFILES = {
    "model": CHAT_TOOLS,
    "chat": CHAT_TOOLS,
    "invoke": CHAT_TOOLS,
    "basic": CHAT_TOOLS,
    "media": MEDIA_TOOLS | OPERATION_TOOLS,
    "image": MEDIA_TOOLS | OPERATION_TOOLS,
    "file": FILE_TOOLS,
    "files": FILE_TOOLS,
    "research": RESEARCH_TOOLS | OPERATION_TOOLS,
    "advanced": PROMPT_TOOLS | RESEARCH_TOOLS | OPERATION_TOOLS,
    "core": _CORE,
    "history": HISTORY_READ_TOOLS,
    "history-read": HISTORY_READ_TOOLS,
    "history-organize": _ORGANIZE,
    "account": ACCOUNT_READ_TOOLS,
    "account-read": ACCOUNT_READ_TOOLS,
    "scheduled": _SCHEDULED,
    "scheduled-read": SCHEDULED_READ_TOOLS,
    "scheduled-admin": _SCHEDULED,
    "notebooks": _NOTEBOOKS,
    "prompts": PROMPT_TOOLS,
    "gems": GEM_TOOLS,
    "admin": _ADMIN,
    "all": _CORE | _ADMIN,
    "manage:history-read": HISTORY_READ_TOOLS,
    "manage:notebooks-read": NOTEBOOK_READ_TOOLS,
    "manage:notebooks-write": _NOTEBOOKS,
    "manage:account-read": ACCOUNT_READ_TOOLS,
    "manage:scheduled-read": SCHEDULED_READ_TOOLS,
    "manage:scheduled-write": _SCHEDULED,
    "manage:gems": GEM_TOOLS,
}

# Keep manifest availability readable; synonymous low-level aliases are
# represented by their canonical profile. Explicit manage: layers are listed
# because their narrower evidence/mutation subsets are meaningful.
AVAILABILITY_PROFILES = (
    "model", "chat", "media", "files", "research", "advanced", "prompts",
    "history", "history-read", "history-organize", "account-read",
    "scheduled-read", "scheduled-admin", "notebooks", "gems", "core", "admin", "all",
    "manage:history-read", "manage:notebooks-read", "manage:notebooks-write",
    "manage:account-read", "manage:scheduled-read", "manage:scheduled-write", "manage:gems",
)


@dataclass(frozen=True)
class ToolProfile:
    surface: str
    configured_groups: tuple[str, ...]
    tool_names: frozenset[str]
    unknown_groups: tuple[str, ...] = ()


def legacy_profile(groups: Sequence[str] | None = None, *, mode: str = "default") -> ToolProfile:
    # The in-process registration helper historically defaults to core (or
    # all with explicit mode=full). An explicitly empty or malformed list
    # is not a request to activate those defaults.
    source = ("core" if mode == "default" else "all",) if groups is None else groups
    configured = tuple(dict.fromkeys(str(token).strip() for token in source if str(token).strip()))
    selected = set(LEGACY_INFRASTRUCTURE_TOOLS)
    for group in configured:
        selected.update(LEGACY_PROFILES.get(group, ()))
    unknown = tuple(group for group in configured if group not in LEGACY_PROFILES)
    return ToolProfile("legacy", configured, frozenset(selected), unknown)


def entrypoint_profile(raw: str | None) -> ToolProfile:
    """Mirror the actual src.server.main routing, not the import-time mcp object."""
    requested = (raw or "").strip()
    if requested in {"", "function", "functions"}:
        return ToolProfile("function", ("function",), FUNCTION_TOOLS)
    if requested == "function-full":
        return ToolProfile("function-full", (requested,), FUNCTION_FULL_TOOLS)
    if requested == "account-full":
        return ToolProfile("account-full", (requested,), ACCOUNT_FULL_TOOLS)
    return legacy_profile(requested.split(","))
