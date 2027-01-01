"""Snapshot representative primary and compact tool surfaces without live calls."""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PRIMARY_PROFILE_TOOLS = {
    "media": frozenset({
        "gemini_generate_media", "gemini_generate_music", "gemini_get_operation_status", "gemini_get_operation_result",
        "gemini_doctor", "gemini_get_cookie_from_browser", "gemini_get_cookie_status", "gemini_get_tool_manifest",
        "gemini_list_browser_cookie_profiles", "gemini_reset",
    }),
    "core": frozenset(
        {
            "gemini_analyze_url",
            "gemini_chat",
            "gemini_chat_stream",
            "gemini_create_from_research_report",
            "gemini_deep_research",
            "gemini_doctor",
            "gemini_generate_media",
            "gemini_generate_music",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_tool_manifest",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_research_report_actions",
            "gemini_get_operation_status",
            "gemini_get_operation_result",
            "gemini_list_sessions",
            "gemini_reset",
            "gemini_reset_session",
            "gemini_send_message",
            "gemini_send_message_stream",
            "gemini_start_chat",
            "gemini_upload_file",
        }
    ),
    "model": frozenset(
        {
            "gemini_chat",
            "gemini_chat_stream",
            "gemini_doctor",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_tool_manifest",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_sessions",
            "gemini_reset",
            "gemini_reset_session",
            "gemini_send_message",
            "gemini_send_message_stream",
            "gemini_start_chat",
        }
    ),
    "history": frozenset(
        {
            "gemini_doctor",
            "gemini_export_chat",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_tool_manifest",
            "gemini_history",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_chats",
            "gemini_read_chat",
            "gemini_reset",
            "gemini_scan_chat_history_sources",
            "gemini_search_chats",
        }
    ),
    "history-organize": frozenset(
        {
            "gemini_doctor",
            "gemini_export_chat",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_tool_manifest",
            "gemini_history",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_chats",
            "gemini_list_notebook_chats",
            "gemini_list_notebooks",
            "gemini_move_chat_to_notebook",
            "gemini_notebooks",
            "gemini_read_chat",
            "gemini_reset",
            "gemini_scan_chat_history_sources",
            "gemini_search_chats",
        }
    ),
    "account-read": frozenset(
        {
            "gemini_account_inventory",
            "gemini_doctor",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_tool_manifest",
            "gemini_get_tool_mode_status",
            "gemini_get_usage_limits",
            "gemini_get_web_capabilities",
            "gemini_inspect_account",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_library_capabilities",
            "gemini_list_models",
            "gemini_list_public_links",
            "gemini_probe_web_features",
            "gemini_reset",
        }
    ),
    "scheduled-read": frozenset({
        "gemini_doctor", "gemini_get_cookie_from_browser", "gemini_get_cookie_status",
        "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles", "gemini_reset",
        "gemini_list_scheduled_actions", "gemini_get_scheduled_action",
    }),
    "manage:notebooks-read": frozenset({
        "gemini_doctor", "gemini_get_cookie_from_browser", "gemini_get_cookie_status",
        "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles", "gemini_reset",
        "gemini_notebooks", "gemini_list_notebooks", "gemini_list_notebook_chats",
    }),
    "manage:": frozenset({
        "gemini_doctor", "gemini_get_cookie_from_browser", "gemini_get_cookie_status",
        "gemini_get_tool_manifest", "gemini_list_browser_cookie_profiles", "gemini_reset",
    }),
    "scheduled-admin": frozenset(
        {
            "gemini_create_scheduled_action",
            "gemini_delete_scheduled_action",
            "gemini_doctor",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_scheduled_action",
            "gemini_get_tool_manifest",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_scheduled_actions",
            "gemini_reset",
        }
    ),
    "all": frozenset(
        {
            "gemini_account_inventory",
            "gemini_analyze_url",
            "gemini_chat",
            "gemini_chat_stream",
            "gemini_create_from_research_report",
            "gemini_create_scheduled_action",
            "gemini_deep_research",
            "gemini_delete_chat",
            "gemini_delete_scheduled_action",
            "gemini_doctor",
            "gemini_export_chat",
            "gemini_generate_media",
            "gemini_generate_music",
            "gemini_get_cookie_from_browser",
            "gemini_get_cookie_status",
            "gemini_get_scheduled_action",
            "gemini_get_tool_manifest",
            "gemini_get_tool_mode_status",
            "gemini_get_usage_limits",
            "gemini_get_web_capabilities",
            "gemini_history",
            "gemini_inspect_account",
            "gemini_list_browser_cookie_profiles",
            "gemini_list_chats",
            "gemini_list_library_capabilities",
            "gemini_list_models",
            "gemini_list_notebook_chats",
            "gemini_list_notebooks",
            "gemini_list_public_links",
            "gemini_list_research_report_actions",
            "gemini_get_operation_status",
            "gemini_get_operation_result",
            "gemini_list_scheduled_actions",
            "gemini_list_sessions",
            "gemini_manage_prompts",
            "gemini_manage_gems",
            "gemini_move_chat_to_notebook",
            "gemini_notebooks",
            "gemini_probe_web_features",
            "gemini_read_chat",
            "gemini_reset",
            "gemini_reset_session",
            "gemini_scan_chat_history_sources",
            "gemini_search_chats",
            "gemini_send_message",
            "gemini_send_message_stream",
            "gemini_start_chat",
            "gemini_upload_file",
        }
    ),
}

COMPACT_TOOLS = frozenset(
    {
        "chat",
        "create",
        "edit",
        "session",
    }
)

ASSIST_TOOLS = frozenset(
    {"gemini_ask", "gemini_research", "gemini_search", "gemini_understand", "gemini_understand_image"}
)

FUNCTION_TOOLS = frozenset({
    "ask-gemini",
    "generate-image",
    "generate-video",
    "generate-music",
    "run-research",
    "run-task",
    "get-operation",
    "check-quota",
})
ACCOUNT_TOOLS = frozenset({
    "gemini_history", "gemini_manage_chat", "gemini_delete_chat",
    "gemini_notebooks", "gemini_manage_notebook", "gemini_tasks",
})

FUNCTION_FULL_TOOLS = frozenset({
    "gemini_ask", "gemini_understand_image", "gemini_understand", "gemini_research",
    "gemini_start_chat", "gemini_send_message", "gemini_list_sessions", "gemini_reset_session",
    "gemini_generate_image", "gemini_edit_image", "gemini_generate_video", "gemini_generate_music",
    "gemini_get_operation_status", "gemini_get_operation_result",
    "gemini_list_research_report_actions", "gemini_create_from_research_report", "gemini_run_task",
})

ACCOUNT_FULL_TOOLS = frozenset({
    "gemini_history", "gemini_delete_chat", "gemini_notebooks", "gemini_move_chat_to_notebook",
    "gemini_account_inventory", "gemini_list_scheduled_actions", "gemini_get_scheduled_action",
    "gemini_create_scheduled_action", "gemini_delete_scheduled_action", "gemini_manage_gems", "gemini_cleanup",
    "gemini_manage_chat", "gemini_tasks", "gemini_task_browser", "gemini_preferences",
    "gemini_skills", "gemini_manage_notebook",
})


async def _list_module_tools(module_name: str) -> list[str]:
    module = importlib.import_module(module_name)
    profile = os.environ.get("GEMINI_TOOLS", "")
    full = (module_name, profile) in {
        ("src.surfaces.function", "function-full"),
        ("src.surfaces.account", "account-full"),
    }
    server = module.build_server(full=True) if full else module.mcp
    return sorted(tool.name for tool in await server.list_tools())


def _probe(module_name: str) -> None:
    print(json.dumps(asyncio.run(_list_module_tools(module_name))))


def _safe_environment(profile: str, directory: Path) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "LANG", "TZ", "TERM", "SYSTEMROOT", "WINDIR"}
                   or key.startswith("LC_")}
    home = directory / "home"
    home.mkdir(mode=0o700)
    environment.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
        "GEMINI_CONFIG_DIR": str(home / "gemini"), "GEMINI_COOKIE_PATH": str(home / "cookies"),
        "GEMINI_SHARED_COOKIE_CACHE_DIR": str(home / "shared"),
        "GEMINI_OPERATION_DB_PATH": str(home / "operations.sqlite3"),
        "GEMINI_CLEANUP_DB_PATH": str(home / "cleanup.sqlite3"),
        "GEMINI_AUTO_REFRESH": "false", "GEMINI_BROWSER_AUTO_LOAD": "false",
        "GEMINI_TASK_AUTO_APPROVE": "false", "GEMINI_TASK_WEB_APPROVALS": "false",
        "GEMINI_MCP_WEB_APPROVAL_WATCHER": "false", "GEMINI_TOOLS": profile,
    })
    return environment


def _installed_surface(module_name: str, profile: str) -> frozenset[str]:
    with tempfile.TemporaryDirectory(prefix="gemini-profile-smoke-") as directory:
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe", module_name],
            cwd=directory,
            env=_safe_environment(profile, Path(directory)),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    if completed.returncode != 0:
        raise RuntimeError(
            f"Could not list {module_name} tools for profile {profile!r}:\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    try:
        return frozenset(json.loads(completed.stdout))
    except (json.JSONDecodeError, TypeError) as exc:
        raise RuntimeError(
            f"Invalid profile probe output for {module_name} / {profile}: {completed.stdout!r}"
        ) from exc


def _require_exact_surface(label: str, actual: frozenset[str], expected: frozenset[str]) -> None:
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing or unexpected:
        raise RuntimeError(f"{label} tool contract drifted; missing={missing}, unexpected={unexpected}")
    print(f"{label}: {len(actual)} tools ({', '.join(sorted(actual))})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", metavar="MODULE", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.probe:
        _probe(args.probe)
        return

    jobs = [
        (f"primary/{profile}", "src.server", profile, expected)
        for profile, expected in PRIMARY_PROFILE_TOOLS.items()
    ]
    jobs.extend(
        [
            ("compact", "src.skill_server", "model", COMPACT_TOOLS),
            ("assist", "src.surfaces.assist", "model", ASSIST_TOOLS),
            ("function", "src.surfaces.function", "function", FUNCTION_TOOLS),
            ("account", "src.surfaces.account", "account", ACCOUNT_TOOLS),
            ("function-full", "src.surfaces.function", "function-full", FUNCTION_FULL_TOOLS),
            ("account-full", "src.surfaces.account", "account-full", ACCOUNT_FULL_TOOLS),
        ]
    )
    # Profile probes use separate interpreters to preserve import-time tool
    # registration. Run a bounded number together so the contract check stays
    # practical on slower development machines without changing isolation.
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(_installed_surface, module, profile) for _, module, profile, _ in jobs]
        for (label, _module, _profile, expected), future in zip(jobs, futures):
            _require_exact_surface(label, future.result(), expected)
    print("Representative profile contracts: OK")


if __name__ == "__main__":
    main()
