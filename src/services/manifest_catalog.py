"""Static tool-group, profile, and workflow catalog constants for manifest presentation."""

from __future__ import annotations

from typing import Literal

from ..surfaces.catalogs import ACCOUNT_FULL_TOOLS, ACCOUNT_TOOLS, FUNCTION_FULL_TOOLS, FUNCTION_TOOLS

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

TOOL_GROUP_MODULES = {
    "core": {"core", "media", "files", "research"},
    "basic": {"core"},
    "model": {"core"},
    "chat": {"core"},
    "invoke": {"core"},
    "media": {"media"},
    "image": {"media"},
    "advanced": {"prompts", "research"},
    "manage": {"history", "account", "gems"},
    "history": {"history"},
    "history-read": {"history"},
    "history-organize": {"history", "account"},
    "account-read": {"account"},
    "scheduled-read": {"account"},
    "scheduled-admin": {"account"},
    "gems": {"gems"},
    "admin": {"history", "account", "gems"},
    "file": {"files"},
    "files": {"files"},
    "research": {"research"},
    "prompts": {"prompts"},
    "all": {"core", "media", "files", "research", "history", "account", "gems"},
}

COOKIE_TOOL_NAMES = {
    "gemini_doctor",
    "gemini_get_cookie_status",
    "gemini_list_browser_cookie_profiles",
    "gemini_get_cookie_from_browser",
    "gemini_reset",
}
MANIFEST_TOOL_NAMES = {"gemini_get_tool_manifest"}
HISTORY_FACADE_TOOL_NAMES = {"gemini_history"}
NOTEBOOKS_FACADE_TOOL_NAMES = {"gemini_notebooks"}
ACCOUNT_INVENTORY_TOOL_NAMES = {"gemini_account_inventory"}
CHAT_TOOL_NAMES = {
    "gemini_chat",
    "gemini_chat_stream",
    "gemini_start_chat",
    "gemini_send_message",
    "gemini_send_message_stream",
    "gemini_list_sessions",
    "gemini_reset_session",
}
OPERATION_TOOL_NAMES = {"gemini_get_operation_status", "gemini_get_operation_result"}
BUSINESS_PROFILES = {
    "gemini-web-mcp": FUNCTION_TOOLS,
    "gemini-mcp-function": FUNCTION_TOOLS,
    "gemini-mcp-account": ACCOUNT_TOOLS,
    "function-full": FUNCTION_FULL_TOOLS,
    "account-full": ACCOUNT_FULL_TOOLS,
}
BUSINESS_ONLY_TOOL_NAMES = {
    "ask-gemini", "generate-image", "generate-video", "generate-music",
    "run-research", "run-task", "get-operation", "check-quota",
    "gemini_ask", "gemini_understand", "gemini_understand_image", "gemini_research",
    "gemini_generate_image", "gemini_edit_image", "gemini_generate_video",
    "gemini_run_task", "gemini_manage_chat", "gemini_tasks", "gemini_task_browser",
    "gemini_preferences", "gemini_skills", "gemini_manage_notebook", "gemini_cleanup",
}
HISTORY_READ_TOOL_NAMES = {
    "gemini_list_chats",
    "gemini_scan_chat_history_sources",
    "gemini_search_chats",
    "gemini_read_chat",
    "gemini_export_chat",
}
HISTORY_WRITE_TOOL_NAMES = {"gemini_cleanup_test_artifacts", "gemini_delete_chat"}
NOTEBOOKS_READ_TOOL_NAMES = {"gemini_list_notebooks", "gemini_list_notebook_chats"}
NOTEBOOKS_WRITE_TOOL_NAMES = {"gemini_move_chat_to_notebook"}
ACCOUNT_READ_TOOL_NAMES = {
    "gemini_inspect_account",
    "gemini_probe_web_features",
    "gemini_get_web_capabilities",
    "gemini_list_public_links",
    "gemini_get_usage_limits",
    "gemini_list_library_capabilities",
    "gemini_get_tool_mode_status",
    "gemini_list_models",
    *NOTEBOOKS_READ_TOOL_NAMES,
}
SCHEDULED_READ_TOOL_NAMES = {"gemini_list_scheduled_actions", "gemini_get_scheduled_action"}
SCHEDULED_WRITE_TOOL_NAMES = {"gemini_create_scheduled_action", "gemini_delete_scheduled_action"}
GEMS_TOOL_NAMES = {"gemini_manage_gems"}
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
        "purpose": "Read, search, and export Gemini chat history through the gemini_history facade without delete, scheduled actions, or Gems.",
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
        "purpose": "Read account inventory through the gemini_account_inventory facade.",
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
        "purpose": "Full maintenance and verification surface; not recommended as a default for general agents.",
        "writes_remote": True,
    },
]

MANIFEST_WORKFLOWS = [
    {
        "name": "safe_account_audit",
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
        "steps": [
            "gemini_history(action='scan') when completeness matters",
            "gemini_history(action='list'|'search')",
            "gemini_history(action='read'|'export') for one selected chat",
        ],
        "notes": "Start with metadata search. Use scan_turns=true only when the user asks to search chat text.",
    },
    {
        "name": "current_pro_generation",
        "steps": [
            "gemini_list_models",
            "gemini_chat with model=pro and thinking_level=extended",
            "optional learning_mode for guided study outputs",
        ],
        "notes": "Sends user prompts to Gemini Web and may create remote chats unless temporary/cleanup settings are used.",
    },
    {
        "name": "web_surface_inventory",
        "steps": [
            "gemini_account_inventory(surface='capabilities')",
            "gemini_account_inventory(surface='links'|'usage'|'library'|'notebooks'|'scheduled'|'modes'|'models')",
        ],
        "notes": "Read-only but may reveal account-private metadata such as links and scheduled-action titles.",
    },
    {
        "name": "chat_history_to_native_notebooks",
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
        "steps": ["gemini_doctor", "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles"],
        "notes": "Read-only local/profile diagnostics before live account workflows; use validate_browser=true only when account validation is needed.",
    },
    {
        "name": "test_artifact_cleanup",
        "steps": [
            "gemini_cleanup_test_artifacts with dry_run=true",
            "review matched IDs",
            "gemini_cleanup_test_artifacts with dry_run=false",
        ],
        "notes": "Deletes only chats and scheduled actions matching explicit test markers; scan_turns=true reads private chat text and should be used narrowly.",
    },
]
