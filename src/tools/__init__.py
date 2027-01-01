"""Select compatibility tools through the shared exact profile policy.

Importing the registration layer never initializes a Gemini account. The
primary server adds its own manifest/doctor/cookie infrastructure tools.
"""

from ..adapters.mcp_sdk import MCPServer
from ..adapters.registration import selected_tools
from ..surfaces.profiles import CONTENT_MODULES, MANAGEMENT_MODULES, legacy_profile


def groups_enable_manage(groups: list | None = None) -> bool:
    """Compatibility mode label; selection itself is determined by exact names."""
    if not groups:
        return False
    profile = legacy_profile([str(group) for group in groups])
    return any(profile.tool_names & names for names in MANAGEMENT_MODULES.values())


def _resolve_tool_selection(groups: list | None = None, mode: str = "default") -> set[str]:
    """Return the selected registration module names for compatibility callers."""
    profile = legacy_profile([str(group) for group in groups] if groups is not None else None, mode=mode)
    return {name for name, tools in {**CONTENT_MODULES, **MANAGEMENT_MODULES}.items() if profile.tool_names & tools}


def register_tools(mcp: MCPServer, groups: list[str] | None = None, mode: str = "default") -> None:
    """Register only the tool names belonging to the requested compatibility scopes."""
    selected = legacy_profile(groups, mode=mode).tool_names

    if names := selected & CONTENT_MODULES["chat"]:
        from .chat import register_chat_tools

        register_chat_tools(selected_tools(mcp, set(names)))

    if names := selected & CONTENT_MODULES["media"]:
        from .media import register_media_tools

        register_media_tools(selected_tools(mcp, set(names)))

    if names := selected & CONTENT_MODULES["file"]:
        from .file import register_file_tools

        register_file_tools(selected_tools(mcp, set(names)))

    if names := selected & CONTENT_MODULES["research"]:
        from .research import register_research_tools

        register_research_tools(selected_tools(mcp, set(names)))

    if names := selected & CONTENT_MODULES["operations"]:
        from .operations import register_operation_tools

        register_operation_tools(selected_tools(mcp, set(names)))

    if names := selected & MANAGEMENT_MODULES["history"]:
        from .manage import register_history_tools

        register_history_tools(mcp, set(names))

    if names := selected & MANAGEMENT_MODULES["account"]:
        from .manage import register_account_tools

        register_account_tools(mcp, set(names))

    if names := selected & MANAGEMENT_MODULES["scheduled"]:
        from .manage import register_scheduled_tools

        register_scheduled_tools(mcp, set(names))

    if names := selected & MANAGEMENT_MODULES["notebooks"]:
        from .manage import register_notebook_tools

        register_notebook_tools(mcp, set(names))

    if names := selected & MANAGEMENT_MODULES["prompts"]:
        from .prompts import register_prompts_tools

        register_prompts_tools(selected_tools(mcp, set(names)))

    if names := selected & MANAGEMENT_MODULES["gems"]:
        from .manage import _register_gem_tools

        _register_gem_tools(mcp, set(names))
