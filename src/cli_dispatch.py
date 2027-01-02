"""Command-to-MCP-tool dispatch mapping for gemini-web-cli."""

from __future__ import annotations

import argparse
from typing import Any


def _dispatch_spec(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    cmd = args.command
    if cmd == "models":
        return "gemini_account_inventory", {
            "surface": "models", "locale": args.locale, "response_format": "json",
        }
    if cmd == "quotas":
        return "gemini_account_inventory", {
            "surface": "usage", "usage_scope": args.scope, "locale": args.locale, "response_format": "json",
        }
    if cmd == "inventory":
        return "gemini_account_inventory", {
            "surface": args.surface,
            "feature_surface": args.feature_surface,
            "limit": args.limit,
            "offset": args.offset,
            "locale": args.locale,
            "response_format": "json",
        }
    if cmd == "public-links":
        return "gemini_account_inventory", {
            "surface": "links", "limit": args.limit, "offset": args.offset, "response_format": "json",
        }
    if cmd == "library":
        return "gemini_account_inventory", {
            "surface": "library", "limit": args.limit, "offset": args.offset, "response_format": "json",
        }
    if cmd == "notebooks":
        sub = args.subcommand
        if sub in {"list", "chats"}:
            return "gemini_notebooks", {
                "action": sub,
                "source": args.source,
                "query": args.query,
                "notebook_id": getattr(args, "notebook_id", "") or "",
                "notebook_title": getattr(args, "notebook_title", "") or "",
                "limit": args.limit,
                "offset": args.offset,
                "locale": args.locale,
                "response_format": "json",
            }
        if sub == "move-chat":
            return "gemini_move_chat_to_notebook", {
                "chat_id": args.chat_id,
                "notebook_id": getattr(args, "notebook_id", "") or "",
                "notebook_title": getattr(args, "notebook_title", "") or "",
                "locale": args.locale,
                "response_format": "json",
            }
        action_map = {"sources": "list_sources", "add-source": "add_source", "delete-source": "delete_source"}
        return "gemini_manage_notebook", {
            "action": action_map.get(sub, sub),
            "notebook_id": getattr(args, "notebook_id", None),
            "source_id": getattr(args, "source_id", None),
            "title": getattr(args, "title", None),
            "text": getattr(args, "text", None),
            "url": getattr(args, "url", None),
            "file_path": getattr(args, "file_path", None),
            "limit": getattr(args, "limit", 20),
            "offset": getattr(args, "offset", 0),
        }
    if cmd == "gems":
        return "gemini_manage_gems", {
            "action": args.subcommand,
            "gem_id": getattr(args, "gem_id", None),
            "name": getattr(args, "name", None),
            "description": getattr(args, "description", None),
            "instructions": getattr(args, "instructions", None),
        }
    if cmd == "skills":
        return "gemini_skills", {
            "action": args.subcommand,
            "skill_id": getattr(args, "skill_id", None),
            "include_instructions": getattr(args, "include_instructions", False),
            "limit": getattr(args, "limit", 20),
            "offset": getattr(args, "offset", 0),
            "max_chars": getattr(args, "max_chars", 4000),
            "title": getattr(args, "title", None),
            "description": getattr(args, "description", None),
            "instructions": getattr(args, "instructions", None),
            "enabled": getattr(args, "enabled", None),
        }
    if cmd == "scheduled":
        sub = args.subcommand
        if sub == "list":
            return "gemini_list_scheduled_actions", {
                "scope": args.scope, "limit": args.limit, "offset": args.offset, "response_format": "json",
            }
        if sub == "get":
            return "gemini_get_scheduled_action", {
                "action_id": args.action_id, "max_chars_per_field": args.max_chars_per_field, "response_format": "json",
            }
        if sub == "create":
            return "gemini_create_scheduled_action", {
                "title": args.title,
                "instructions": args.instructions,
                "hour": args.hour,
                "timezone_name": args.timezone,
                "locale": args.locale,
                "response_format": "json",
            }
        if sub == "delete":
            return "gemini_delete_scheduled_action", {"action_id": args.action_id, "response_format": "json"}
    if cmd == "tasks":
        sub = args.subcommand
        if sub == "browser":
            return "gemini_task_browser", {
                "chat_id": args.chat_id,
                "response_id": args.response_id,
                "candidate_id": args.candidate_id,
                "browser_input": args.browser_input,
                "action_id": args.action_id,
                "expected_frame_sha256": args.expected_frame_sha256,
                "known_frame_sha256": args.known_frame_sha256,
                "include_image": args.include_image,
            }
        sub_action_map = {
            "schedules": "list_schedules",
            "get-schedule": "get_schedule",
            "create-schedule": "create_schedule",
            "update-schedule": "update_schedule",
            "pause-schedule": "pause_schedule",
            "resume-schedule": "resume_schedule",
            "delete-schedule": "delete_schedule",
        }
        return "gemini_tasks", {
            "action": sub_action_map.get(sub, sub),
            "chat_id": getattr(args, "chat_id", None),
            "limit": getattr(args, "limit", 20),
            "page_token": getattr(args, "page_token", None),
            "max_chars": getattr(args, "max_chars", 800),
            "schedule_id": getattr(args, "schedule_id", None),
            "schedule": getattr(args, "schedule", None),
            "offset": getattr(args, "offset", 0),
            "response_id": getattr(args, "response_id", None),
            "candidate_id": getattr(args, "candidate_id", None),
            "title": getattr(args, "title", None),
        }
    if cmd == "history":
        return "gemini_history", {
            "action": args.subcommand,
            "chat_id": getattr(args, "chat_id", ""),
            "query": getattr(args, "query", ""),
            "limit": getattr(args, "limit", 10),
            "offset": getattr(args, "offset", 0),
            "scan_turns": getattr(args, "scan_turns", False),
            "turns_per_chat": getattr(args, "turns_per_chat", 20),
            "max_chars_per_turn": getattr(args, "max_chars_per_turn", 800),
            "include_notebook_chats": not getattr(args, "exclude_notebook_chats", False),
            "include_remy_goals": not getattr(args, "exclude_remy_goals", False),
            "response_format": "json",
        }
    if cmd == "chats":
        if args.subcommand == "delete":
            return "gemini_delete_chat", {"chat_id": args.chat_id}
        return "gemini_manage_chat", {
            "action": args.subcommand,
            "chat_id": args.chat_id,
            "title": getattr(args, "title", None),
            "expected_title": getattr(args, "expected_title", None),
        }
    if cmd == "preferences":
        action_map = {
            "get-browser": "get_browser",
            "set-browser": "set_browser",
            "list-permissions": "list_permissions",
            "set-permission": "set_permission",
        }
        return "gemini_preferences", {
            "action": action_map[args.subcommand],
            "browser": getattr(args, "browser", None),
            "permission": getattr(args, "permission", None),
            "permission_id": getattr(args, "permission_id", None),
            "expected_revision": getattr(args, "expected_revision", None),
            "limit": getattr(args, "limit", 20),
            "offset": getattr(args, "offset", 0),
        }
    if cmd == "search-conversations":
        return "gemini_history", {
            "action": "remote_search",
            "query": args.query,
            "limit": args.limit,
            "page_token": getattr(args, "page_token", "") or "",
            "response_format": "json",
        }
    if cmd == "devices":
        return "gemini_account_inventory", {"surface": "devices", "response_format": "json"}
    if cmd == "storage-quota":
        return "gemini_account_inventory", {"surface": "storage_quota", "response_format": "json"}
    if cmd == "artifacts":
        if args.subcommand == "versions":
            return "gemini_account_inventory", {
                "surface": "artifact_versions",
                "artifact_id": args.artifact_id,
                "response_format": "json",
            }
        return "gemini_account_inventory", {
            "surface": "artifact_version",
            "version_id": args.version_id,
            "response_format": "json",
        }
    if cmd == "mcp-servers":
        return "gemini_account_inventory", {
            "surface": "custom_mcp_servers",
            "limit": args.page_size,
            "page_token": getattr(args, "page_token", "") or "",
            "include_inactive": not getattr(args, "active_only", False),
            "response_format": "json",
        }
    if cmd == "cleanup":
        return "gemini_cleanup", {
            "action": args.subcommand,
            "chat_id": getattr(args, "chat_id", None),
            "limit": getattr(args, "limit", 50),
            "offset": getattr(args, "offset", 0),
            "include_completed": getattr(args, "include_completed", False),
        }
    raise ValueError(f"Unsupported command: {cmd}")
