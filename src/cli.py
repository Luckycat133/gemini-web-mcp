"""Zero-context-tax companion CLI for Gemini Web account and workspace management."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
import json
import logging
import os
from pathlib import Path as Path  # compatibility export for existing importers
import sys
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from . import __version__
from gemini_web_core.client_wrapper import init_startup_infrastructure, reset_client_async
from .adapters.cli_results import CLIResult, project_cli_result, strict_json_loads
from .adapters.mcp_sdk import CallToolResult, Client, InputRequiredResult
from .cli_config import CLIConfigurationError, load_mcp_env_defaults
from .domain import OperationState, result_from_exception
from .verification import reject_unsupported_verification
from .services.doctor import doctor_payload
from .surfaces.account import build_server


logger = logging.getLogger(__name__)


class CLIInputError(ValueError):
    """A locally validated argument failed before the account workflow."""


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Expected true/false boolean, got: {value!r}")


def _parse_json_object(value: str) -> dict[str, Any]:
    try:
        parsed = strict_json_loads(value)
    except (ValueError, RecursionError):
        raise argparse.ArgumentTypeError("Expected an unambiguous, finite JSON object.") from None
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("Expected a JSON object.")
    return parsed


def _restore_cli_browser_session() -> dict[str, Any] | None:
    if os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1" or os.environ.get("GEMINI_PSID"):
        return None
    from gemini_web_core.client_manager import _load_verified_browser_session_cache

    loaded = _load_verified_browser_session_cache()
    if loaded is None:
        return None
    cookies, source = loaded
    psid = cookies.get("__Secure-1PSID")
    if not isinstance(psid, str) or not psid:
        return None
    psidts = cookies.get("__Secure-1PSIDTS")
    os.environ["GEMINI_PSID"] = psid
    if isinstance(psidts, str) and psidts:
        os.environ["GEMINI_PSIDTS"] = psidts
    return {"psid": psid, "psidts": psidts if isinstance(psidts, str) else "", "source": source, "cookies": cookies}


def _apply_restored_cookie_manager(restored: dict[str, Any] | None) -> None:
    if not restored:
        return
    try:
        from gemini_web_core.cookie_manager import get_cookie_manager
        get_cookie_manager().update_cookie(
            restored["psid"],
            restored["psidts"],
            source=restored["source"],
            extra_cookies=restored["cookies"],
            notify=False,
        )
    except Exception:
        pass


def _save_cli_browser_session() -> bool | None:
    if os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return None
    try:
        from gemini_web_core.client_manager import (
            _load_verified_browser_session_cache,
            _save_verified_browser_session_cache,
        )
        from gemini_web_core.cookie_manager import get_cookie_manager

        manager = get_cookie_manager()
        cookie_data = manager.get_cookie()
    except Exception:
        return None
    if not cookie_data or not getattr(cookie_data, "psid", None):
        return None
    source = str(getattr(cookie_data, "source", "") or "")
    if not source.startswith("browser_"):
        return None
    cookies: dict[str, str] = {
        k: v
        for k, v in dict(getattr(cookie_data, "extra_cookies", None) or {}).items()
        if isinstance(k, str) and isinstance(v, str) and v
    }
    cookies.setdefault("__Secure-1PSID", str(cookie_data.psid))
    if getattr(cookie_data, "psidts", None):
        cookies.setdefault("__Secure-1PSIDTS", str(cookie_data.psidts))
    bound_psid = cookies["__Secure-1PSID"]

    def owner_current() -> bool:
        environment_psid = os.environ.get("GEMINI_PSID", "")
        current_psid = getattr(manager.get_cookie(), "psid", "")
        current_cache = _load_verified_browser_session_cache(allow_stale=True)
        cache_psid = current_cache[0].get("__Secure-1PSID", "") if current_cache else ""
        return all(not value or value == bound_psid for value in (environment_psid, current_psid, cache_psid))

    return _save_verified_browser_session_cache(cookies, source, guard=owner_current)


def _extract_domain_payload(result: CallToolResult | InputRequiredResult) -> tuple[bool, Any, list[str], Any]:
    """Compatibility accessor for the CLI's machine-readable projection."""
    projected = project_cli_result(result, allow_implicit_catalog=True)
    return projected.ok, projected.data, projected.texts, projected.error


async def _call_account_tool(tool_name: str, arguments: dict[str, Any], *, command_label: str) -> dict[str, Any]:
    # Validate the exact registered contract before discovery, cache restore,
    # or startup. Full account compatibility tools may otherwise coerce types
    # or silently discard unknown keys.
    server = build_server(full=True, cli=True)
    clean_args = {key: value for key, value in arguments.items() if value is not None}
    tool = next((item for item in await server.list_tools() if item.name == tool_name), None)
    if (tool is None or arguments.keys() - tool.input_schema.get("properties", {}).keys()
            or not Draft202012Validator(tool.input_schema).is_valid(clean_args)):
        raise CLIInputError("CLI arguments do not match the registered account tool schema.")

    projected: CLIResult | None = None
    dispatched = False
    try:
        restored = _restore_cli_browser_session()
        init_startup_infrastructure()
        _apply_restored_cookie_manager(restored)
        async with Client(server, mode="auto", cache=None) as client:
            dispatched = True
            result = await client.call_tool(tool_name, clean_args)
            projected = project_cli_result(result, include_images=clean_args.get("include_image") is True)
    except Exception as exc:
        if projected is None:
            if not dispatched:
                raise
            # Once dispatch began, a lost receipt does not prove the action
            # failed. Return an explicit unknown outcome, never replay it.
            logger.warning("Account CLI result delivery unverified error_type=%s", type(exc).__name__)
            projected = CLIResult(False, error={
                "code": "CLI_RESULT_UNVERIFIED",
                "message": "Tool outcome could not be verified. Check the existing account or operation state before retrying.",
            })
        else:
            # The tool already returned evidence. A transport teardown failure
            # cannot undo or replay its verified remote operation.
            logger.warning("Account CLI transport teardown unverified error_type=%s", type(exc).__name__)
            projected.warn("CLI_CLEANUP_UNVERIFIED", "Account tool returned, but transport teardown could not be verified.")
    else:
        if projected.ok:
            try:
                if _save_cli_browser_session() is False:
                    projected.warn("CLI_SESSION_CACHE_UNVERIFIED", "Verified browser session cache was not updated.")
            except Exception as exc:
                logger.warning("Account CLI session cache unverified error_type=%s", type(exc).__name__)
                projected.warn("CLI_SESSION_CACHE_UNVERIFIED", "Verified browser session cache could not be updated.")
    finally:
        try:
            cleanup = await reset_client_async()
            if (projected is not None and cleanup is not None
                    and (cleanup.ok is not True or cleanup.meta.operation_state != OperationState.COMPLETED)):
                projected.warn("CLI_CLEANUP_UNVERIFIED", "Client cleanup remains incomplete or unverified.")
        except Exception as exc:
            logger.warning("Account CLI cleanup unverified error_type=%s", type(exc).__name__)
            if projected is not None:
                projected.warn("CLI_CLEANUP_UNVERIFIED", "Client cleanup could not be verified.")
    assert projected is not None
    return projected.envelope(command_label, tool_name)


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
        if args.surface == "notebook_chats":
            if not args.notebook_id.strip() and not args.notebook_title.strip():
                raise CLIInputError("Notebook project ID or title is required for notebook_chats.")
            return "gemini_account_inventory", {
                "surface": "notebook_chats", "notebook_id": args.notebook_id, "notebook_title": args.notebook_title,
                "limit": args.limit, "offset": args.offset, "locale": args.locale, "response_format": "json",
            }
        if args.notebook_id or args.notebook_title:
            raise CLIInputError("Notebook project ID/title is only valid for notebook_chats.")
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
                "query": getattr(args, "query", ""),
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
    if cmd == "cleanup":
        return "gemini_cleanup", {
            "action": args.subcommand,
            "chat_id": getattr(args, "chat_id", None),
            "limit": getattr(args, "limit", 50),
            "offset": getattr(args, "offset", 0),
            "include_completed": getattr(args, "include_completed", False),
        }
    raise ValueError(f"Unsupported command: {cmd}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gemini-web-cli",
        description="Gemini Web account, workspace, notebook, gem, skill, schedule, and cleanup CLI (JSON output).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--compact", action="store_true", help="Emit single-line compact JSON.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Inspect cookie, browser profile, and runtime readiness.")
    p_doc.add_argument("--browser", default="chrome")
    p_doc.add_argument("--validate-browser", action="store_true")

    p_models = sub.add_parser("models", help="List discovered Gemini Web models.")
    p_models.add_argument("--locale", default="zh-CN")

    p_quotas = sub.add_parser("quotas", help="Inspect account usage and model quota status.")
    p_quotas.add_argument("--scope", choices=["all", "quota", "model_state"], default="all")
    p_quotas.add_argument("--locale", default="zh-CN")

    p_inv = sub.add_parser("inventory", help="Read account inventory surface.")
    p_inv.add_argument(
        "--surface",
        choices=["capabilities", "status", "features", "links", "usage", "library", "notebooks", "notebook_chats", "scheduled", "modes", "models"],
        default="capabilities",
    )
    p_inv.add_argument("--feature-surface", choices=[
        "all", "history", "library", "notebooks", "remy", "sharing", "usage",
        "personalization", "import", "scheduled", "tool_modes",
    ], default="all")
    p_inv.add_argument("--notebook-id", default="", help="Exact Gemini project ID for notebook_chats.")
    p_inv.add_argument("--notebook-title", default="", help="Gemini project title for notebook_chats.")
    p_inv.add_argument("--limit", type=int, default=20)
    p_inv.add_argument("--offset", type=int, default=0)
    p_inv.add_argument("--locale", default="zh-CN")

    p_links = sub.add_parser("public-links", help="List shared Gemini public links.")
    p_links.add_argument("--limit", type=int, default=20)
    p_links.add_argument("--offset", type=int, default=0)

    p_lib = sub.add_parser("library", help="List generated/saved library artifacts index.")
    p_lib.add_argument("--limit", type=int, default=20)
    p_lib.add_argument("--offset", type=int, default=0)

    # Notebooks
    p_nb = sub.add_parser("notebooks", help="List and manage NotebookLM notebooks and Gemini projects.")
    nb_sub = p_nb.add_subparsers(dest="subcommand", required=True)
    p_nb_list = nb_sub.add_parser("list")
    p_nb_list.add_argument("--source", choices=["notebooklm", "gemini"], default="notebooklm")
    p_nb_list.add_argument("--query", default="")
    p_nb_list.add_argument("--limit", type=int, default=20)
    p_nb_list.add_argument("--offset", type=int, default=0)
    p_nb_list.add_argument("--locale", default="zh-CN")

    p_nb_chats = nb_sub.add_parser("chats")
    p_nb_chats.add_argument("--notebook-id", default="")
    p_nb_chats.add_argument("--notebook-title", default="")
    p_nb_chats.add_argument("--source", choices=["notebooklm", "gemini"], default="gemini")
    p_nb_chats.add_argument("--limit", type=int, default=20)
    p_nb_chats.add_argument("--offset", type=int, default=0)
    p_nb_chats.add_argument("--locale", default="zh-CN")

    p_nb_create = nb_sub.add_parser("create")
    p_nb_create.add_argument("--title", required=True)

    p_nb_get = nb_sub.add_parser("get")
    p_nb_get.add_argument("--notebook-id", required=True)

    p_nb_sources = nb_sub.add_parser("sources")
    p_nb_sources.add_argument("--notebook-id", required=True)
    p_nb_sources.add_argument("--limit", type=int, default=20)
    p_nb_sources.add_argument("--offset", type=int, default=0)

    p_nb_add = nb_sub.add_parser("add-source")
    p_nb_add.add_argument("--notebook-id", required=True)
    p_nb_add.add_argument("--title")
    p_nb_add.add_argument("--text")
    p_nb_add.add_argument("--url")
    p_nb_add.add_argument("--file-path")

    p_nb_delsrc = nb_sub.add_parser("delete-source")
    p_nb_delsrc.add_argument("--notebook-id", required=True)
    p_nb_delsrc.add_argument("--source-id", required=True)

    p_nb_del = nb_sub.add_parser("delete")
    p_nb_del.add_argument("--notebook-id", required=True)

    p_nb_move = nb_sub.add_parser("move-chat")
    p_nb_move.add_argument("--chat-id", required=True)
    p_nb_move.add_argument("--notebook-id", default="")
    p_nb_move.add_argument("--notebook-title", default="")
    p_nb_move.add_argument("--locale", default="zh-CN")

    # Gems
    p_gems = sub.add_parser("gems", help="List and manage custom Gems.")
    gems_sub = p_gems.add_subparsers(dest="subcommand", required=True)
    gems_sub.add_parser("list")
    p_gc = gems_sub.add_parser("create")
    p_gc.add_argument("--name", required=True)
    p_gc.add_argument("--instructions", required=True)
    p_gc.add_argument("--description")
    p_gu = gems_sub.add_parser("update")
    p_gu.add_argument("--gem-id", required=True)
    p_gu.add_argument("--name")
    p_gu.add_argument("--instructions")
    p_gu.add_argument("--description")
    p_gd = gems_sub.add_parser("delete")
    p_gd.add_argument("--gem-id", required=True)

    # Skills
    p_skills = sub.add_parser("skills", help="List and manage Gemini Skills.")
    sk_sub = p_skills.add_subparsers(dest="subcommand", required=True)
    p_sk_list = sk_sub.add_parser("list")
    p_sk_list.add_argument("--include-instructions", action="store_true")
    p_sk_list.add_argument("--limit", type=int, default=20)
    p_sk_list.add_argument("--offset", type=int, default=0)
    p_sk_list.add_argument("--max-chars", type=int, default=4000)

    p_sk_get = sk_sub.add_parser("get")
    p_sk_get.add_argument("--skill-id", required=True)
    p_sk_get.add_argument("--include-instructions", action="store_true")
    p_sk_get.add_argument("--max-chars", type=int, default=4000)

    p_sk_c = sk_sub.add_parser("create")
    p_sk_c.add_argument("--title", required=True)
    p_sk_c.add_argument("--instructions", required=True)
    p_sk_c.add_argument("--description")

    p_sk_u = sk_sub.add_parser("update")
    p_sk_u.add_argument("--skill-id", required=True)
    p_sk_u.add_argument("--title")
    p_sk_u.add_argument("--instructions")
    p_sk_u.add_argument("--description")

    p_sk_e = sk_sub.add_parser("enable")
    p_sk_e.add_argument("--skill-id", required=True)
    p_sk_e.add_argument("--enabled", type=_parse_bool, required=True)

    p_sk_d = sk_sub.add_parser("delete")
    p_sk_d.add_argument("--skill-id", required=True)

    # Scheduled chat actions
    p_sched = sub.add_parser("scheduled", help="Manage scheduled Chat actions.")
    sc_sub = p_sched.add_subparsers(dest="subcommand", required=True)
    p_sc_l = sc_sub.add_parser("list")
    p_sc_l.add_argument("--scope", choices=["all", "active", "inactive"], default="all")
    p_sc_l.add_argument("--limit", type=int, default=20)
    p_sc_l.add_argument("--offset", type=int, default=0)

    p_sc_g = sc_sub.add_parser("get")
    p_sc_g.add_argument("--action-id", required=True)
    p_sc_g.add_argument("--max-chars-per-field", type=int, default=500)

    p_sc_c = sc_sub.add_parser("create")
    p_sc_c.add_argument("--title", required=True)
    p_sc_c.add_argument("--instructions", required=True)
    p_sc_c.add_argument("--hour", type=int, default=9)
    p_sc_c.add_argument("--timezone", default="Asia/Shanghai")
    p_sc_c.add_argument("--locale", default="zh-CN")

    p_sc_d = sc_sub.add_parser("delete")
    p_sc_d.add_argument("--action-id", required=True)

    # Tasks
    p_tasks = sub.add_parser("tasks", help="Manage Gemini Tasks, schedules, and browser approvals.")
    tk_sub = p_tasks.add_subparsers(dest="subcommand", required=True)
    p_tk_l = tk_sub.add_parser("list")
    p_tk_l.add_argument("--limit", type=int, default=20)
    p_tk_l.add_argument("--page-token")
    p_tk_l.add_argument("--max-chars", type=int, default=800)

    for act in ("get", "progress"):
        p_tka = tk_sub.add_parser(act)
        p_tka.add_argument("--chat-id", required=True)
        p_tka.add_argument("--response-id")
        p_tka.add_argument("--candidate-id")
        p_tka.add_argument("--max-chars", type=int, default=800)

    p_tk_ren = tk_sub.add_parser("rename")
    p_tk_ren.add_argument("--chat-id", required=True)
    p_tk_ren.add_argument("--title", required=True)

    for act in ("pin", "unpin", "delete"):
        p_tkm = tk_sub.add_parser(act)
        p_tkm.add_argument("--chat-id", required=True)

    p_tk_sl = tk_sub.add_parser("schedules")
    p_tk_sl.add_argument("--limit", type=int, default=20)
    p_tk_sl.add_argument("--offset", type=int, default=0)

    for act in ("get-schedule", "pause-schedule", "resume-schedule", "delete-schedule"):
        p_tks = tk_sub.add_parser(act)
        p_tks.add_argument("--schedule-id", required=True)

    p_tk_sc = tk_sub.add_parser("create-schedule")
    p_tk_sc.add_argument("--schedule", type=_parse_json_object, required=True)

    p_tk_su = tk_sub.add_parser("update-schedule")
    p_tk_su.add_argument("--schedule-id", required=True)
    p_tk_su.add_argument("--schedule", type=_parse_json_object, required=True)

    p_tk_br = tk_sub.add_parser("browser")
    p_tk_br.add_argument("--chat-id", required=True)
    p_tk_br.add_argument("--response-id")
    p_tk_br.add_argument("--candidate-id")
    p_tk_br.add_argument("--action-id")
    p_tk_br.add_argument("--expected-frame-sha256")
    p_tk_br.add_argument("--known-frame-sha256")
    p_tk_br.add_argument("--browser-input", type=_parse_json_object)
    p_tk_br.add_argument("--include-image", action="store_true")

    # History
    p_hist = sub.add_parser("history", help="List, search, read, and export conversation history.")
    hi_sub = p_hist.add_subparsers(dest="subcommand", required=True)
    for act in ("list", "scan", "search"):
        p_ha = hi_sub.add_parser(act)
        p_ha.add_argument("--query", default="", required=(act == "search"))
        p_ha.add_argument("--limit", type=int, default=10)
        p_ha.add_argument("--offset", type=int, default=0)
        p_ha.add_argument("--scan-turns", action="store_true")
        p_ha.add_argument("--turns-per-chat", type=int, default=20)
        p_ha.add_argument("--max-chars-per-turn", type=int, default=800)
        p_ha.add_argument("--exclude-notebook-chats", action="store_true")
        p_ha.add_argument("--exclude-remy-goals", action="store_true")

    for act in ("read", "export"):
        p_hr = hi_sub.add_parser(act)
        p_hr.add_argument("--chat-id", required=True)
        p_hr.add_argument("--turns-per-chat", type=int, default=20)
        p_hr.add_argument("--max-chars-per-turn", type=int, default=800)

    # Chats
    p_chats = sub.add_parser("chats", help="Rename, pin, unpin, or delete conversations.")
    ch_sub = p_chats.add_subparsers(dest="subcommand", required=True)
    p_chr = ch_sub.add_parser("rename")
    p_chr.add_argument("--chat-id", required=True)
    p_chr.add_argument("--title", required=True)
    p_chr.add_argument("--expected-title")
    for act in ("pin", "unpin", "delete"):
        p_cha = ch_sub.add_parser(act)
        p_cha.add_argument("--chat-id", required=True)

    # Preferences
    p_prefs = sub.add_parser("preferences", help="Manage Task browser and permission preferences.")
    pr_sub = p_prefs.add_subparsers(dest="subcommand", required=True)
    pr_sub.add_parser("get-browser")
    p_psb = pr_sub.add_parser("set-browser")
    p_psb.add_argument("--browser", choices=["automatic", "remote_only"], required=True)
    p_plp = pr_sub.add_parser("list-permissions")
    p_plp.add_argument("--limit", type=int, default=20)
    p_plp.add_argument("--offset", type=int, default=0)
    p_psp = pr_sub.add_parser("set-permission")
    p_psp.add_argument("--permission-id", required=True)
    p_psp.add_argument("--permission", choices=["always_ask", "always_allow"], required=True)
    p_psp.add_argument("--expected-revision")

    # Cleanup
    p_clean = sub.add_parser("cleanup", help="Inspect, retry, or recheck MCP-owned remote cleanup.")
    cl_sub = p_clean.add_subparsers(dest="subcommand", required=True)
    for act in ("list", "retry", "recheck"):
        p_ca = cl_sub.add_parser(act)
        p_ca.add_argument("--chat-id")
        p_ca.add_argument("--limit", type=int, default=50)
        p_ca.add_argument("--offset", type=int, default=0)
        p_ca.add_argument("--include-completed", action="store_true")

    # HTTP API gateway
    p_serve = sub.add_parser("serve", help="Run local Anthropic/OpenAI HTTP API over Gemini Web.")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18090)
    p_serve.add_argument("--log-level", default="info")
    p_serve.add_argument(
        "--api-key",
        default=None,
        help="Optional Bearer / x-api-key secret for gateway auth (or set GEMINI_GATEWAY_API_KEY).",
    )

    # Task auto-approval sweep
    p_approve = sub.add_parser("approve-tasks", help="Scan and auto-approve pending Gemini Web confirmation cards.")
    p_approve.add_argument("--watch", action="store_true", help="Keep scanning continuously every 15 seconds.")

    # Browser cookie cache refresh
    p_refresh = sub.add_parser(
        "refresh-cookies",
        help="Read fresh browser cookies, verify Gemini auth, and update the shared session cache for background gateways.",
    )
    p_refresh.add_argument(
        "--stdin", action="store_true",
        help="Read a cookie-name/value JSON object from standard input and verify it before replacing the shared cache.",
    )

    return parser


_SERVE_MOVED_MESSAGE = (
    "The local Anthropic/OpenAI HTTP API gateway has moved to the standalone "
    "'gemini-web-gateway' package. Run `gemini-web-gateway` instead."
)


def _dispatch_args(args: argparse.Namespace, label: str) -> dict[str, Any]:
    if args.command == "serve":
        print(_SERVE_MOVED_MESSAGE, file=sys.stderr)
        raise SystemExit(2)
    with redirect_stdout(sys.stderr):
        if args.command == "approve-tasks":
            init_startup_infrastructure()
            return asyncio.run(_run_approve_tasks(watch=bool(args.watch)))
        if args.command == "refresh-cookies":
            cookie_values = _read_cookie_refresh_input() if args.stdin else None
            return asyncio.run(_run_refresh_cookies(cookie_values))
        if args.command == "doctor":
            payload = doctor_payload(browser=args.browser, validate_browser=args.validate_browser)
            status = payload.get("overall_status")
            valid = status in ("ok", "warn", "skip", "error")
            ok = valid and status != "error"
            return {
                "ok": ok, "command": label, "tool": "gemini_doctor",
                "data": payload if valid else None, "text": None,
                "error": None if ok else {
                    "code": "DOCTOR_ERROR" if valid else "CLI_RESULT_UNVERIFIED",
                    "message": "Doctor reported a failed or unverified diagnostic result.",
                },
            }
        tool_name, tool_args = _dispatch_spec(args)
        return asyncio.run(_call_account_tool(tool_name, tool_args, command_label=label))


def _command_label(args: argparse.Namespace) -> str:
    return f"{args.command} {args.subcommand}" if getattr(args, "subcommand", None) else args.command


def _execute_args(args: argparse.Namespace, label: str) -> dict[str, Any]:
    # Config diagnostics and any incidental library output belong to stderr,
    # and the function-only offline mode must never reach account dispatch.
    with redirect_stdout(sys.stderr):
        try:
            reject_unsupported_verification()
        except ValueError:
            raise CLIInputError("Offline verification is supported only by the unified function entrypoint.") from None
        if args.command != "serve":
            load_mcp_env_defaults()
        return _dispatch_args(args, label)


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    args = _build_parser().parse_args(argv)
    return _execute_args(args, _command_label(args))


async def _run_approve_tasks(watch: bool = False) -> dict[str, Any]:
    from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
    from gemini_web_core.infrastructure.operation_store import OperationStore
    from gemini_web_core.services.deadlines import await_before_deadline
    from gemini_web_core.services.web_task_approvals import WebTaskApprovalWatcher, watch_web_task_approvals

    if watch:
        await watch_web_task_approvals()
        return {"ok": True, "command": "approve-tasks", "tool": None, "data": {"watched": True}, "text": None, "error": None}
    await initialize_client()
    client = get_gemini_client()
    watcher = WebTaskApprovalWatcher()
    try:
        await watcher.scan(client, OperationStore())
        summary = dict(watcher.last_scan_summary)
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                await await_before_deadline(close_fn(), timeout=5.0)
            except Exception:
                pass
    return {
        "ok": True,
        "command": "approve-tasks",
        "tool": None,
        "data": summary,
        "text": None,
        "error": None,
    }


def _read_cookie_refresh_input() -> dict[str, str]:
    raw = sys.stdin.read(262145)
    if len(raw) > 262144:
        raise CLIInputError("Cookie input exceeds the supported size.")
    try:
        value = strict_json_loads(raw)
    except (ValueError, RecursionError):
        raise CLIInputError("Cookie input must be an unambiguous cookie-name/value JSON object.") from None
    if (not isinstance(value, dict) or not value.get("__Secure-1PSID")
            or not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())):
        raise CLIInputError("Cookie input must contain string names and values, including __Secure-1PSID.")
    return value


async def _run_refresh_cookies(cookie_values: dict[str, str] | None = None) -> dict[str, Any]:
    from gemini_web_core.client_manager import (
        ClientAuthenticationRequired,
        ClientRateLimited,
        _configured_browser_profile,
        _load_verified_browser_session_cache,
        _save_verified_browser_session_cache,
        _verified_browser_session_cache_path,
        get_cookie_manager,
    )

    manager = get_cookie_manager()
    previous = _load_verified_browser_session_cache(allow_stale=True)
    cookie_info = manager.get_cookie()
    expected_psid = (os.environ.get("GEMINI_PSID") or getattr(cookie_info, "psid", "")
                     or (previous[0].get("__Secure-1PSID", "") if previous else ""))
    if cookie_values is not None:
        if expected_psid and cookie_values.get("__Secure-1PSID") != expected_psid:
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
        profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip() or "Default"
        discovery = await manager._verify_cookie_candidates([(f"browser_stdin:{profile}", cookie_values)])
    else:
        discovery = await asyncio.to_thread(
            manager.discover_browser_cookies, expected_psid=expected_psid or None, **_configured_browser_profile(),
        )
    cookies = discovery.cookies
    if not cookies:
        if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
            raise ClientRateLimited()
        raise ClientAuthenticationRequired(auth_reason=discovery.reason or "BROWSER_COOKIE_AUTH_UNVERIFIED")
    if expected_psid and cookies.get("__Secure-1PSID") != expected_psid:
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    bound_psid = expected_psid or cookies["__Secure-1PSID"]

    def external_owner_current() -> bool:
        environment_psid = os.environ.get("GEMINI_PSID", "")
        current_cache = _load_verified_browser_session_cache(allow_stale=True)
        cache_psid = current_cache[0].get("__Secure-1PSID", "") if current_cache else ""
        return all(not value or value == bound_psid for value in (environment_psid, cache_psid))

    def owner_current() -> bool:
        current_psid = getattr(manager.get_cookie(), "psid", "")
        return (not current_psid or current_psid == bound_psid) and external_owner_current()

    if not owner_current():
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    source = discovery.source or "browser_refresh"
    # The candidate probe verifies this exact jar and user/model status without
    # falling back to the old SDK cache. Keep the old cache until publication.
    saved = _save_verified_browser_session_cache(cookies, source, guard=owner_current)
    if not saved:
        if not owner_current():
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
        raise OSError("The verified browser session cache could not be updated.")
    cache_path = _verified_browser_session_cache_path()
    published = _load_verified_browser_session_cache()
    if cache_path is None or published is None or published != (cookies, source):
        raise OSError("The verified browser session cache could not be updated.")
    if not manager.update_cookie(cookies["__Secure-1PSID"], cookies.get("__Secure-1PSIDTS", ""),
                                 source=source, extra_cookies=cookies, notify=False,
                                 expected_psid=bound_psid, guard=external_owner_current):
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    if not owner_current():
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    os.environ["GEMINI_PSID"] = cookies["__Secure-1PSID"]
    if cookies.get("__Secure-1PSIDTS"):
        os.environ["GEMINI_PSIDTS"] = cookies["__Secure-1PSIDTS"]
    else:
        os.environ.pop("GEMINI_PSIDTS", None)
    return {
        "ok": True,
        "command": "refresh-cookies",
        "tool": None,
        "data": {
            "source": source,
            "cache_path": str(cache_path) if cache_path is not None else None,
            "cache_exists": bool(cache_path is not None and cache_path.is_file()),
            "verified": True,
        },
        "text": None,
        "error": None,
    }


def _exception_envelope(exc: Exception, label: str, *, refresh: bool) -> dict[str, Any]:
    result = result_from_exception(exc, logger=logger, operation="account_cli")
    payload = result.to_dict()
    error = dict(payload["error"])
    # Preserve the historical exception-class code used by CLI consumers,
    # adding the typed category rather than exposing arbitrary exception text.
    error["domain_code"] = error["code"]
    error["code"] = type(exc).__name__
    if isinstance(exc, (CLIInputError, CLIConfigurationError)):
        error["message"] = str(exc)  # locally generated, fixed messages only
    if refresh:
        reason = result.meta.details.get("auth_reason")
        if isinstance(reason, str):
            error["auth_reason"] = reason
    return {
        "ok": False, "command": label, "tool": None, "data": None, "text": None,
        "error": error, "meta": payload["meta"], "warnings": payload["warnings"],
    }


def main(argv: list[str] | None = None) -> None:
    args = _build_parser().parse_args(argv)
    label = _command_label(args)
    indent = None if args.compact else 2
    try:
        envelope = _execute_args(args, label)
        output = json.dumps(envelope, ensure_ascii=False, indent=indent, allow_nan=False)
    except Exception as exc:
        envelope = _exception_envelope(exc, label, refresh=args.command == "refresh-cookies")
        output = json.dumps(envelope, ensure_ascii=False, indent=indent, allow_nan=False)
    sys.stdout.write(output + "\n")
    sys.stdout.flush()
    raise SystemExit(0 if envelope.get("ok") is True else 1)


if __name__ == "__main__":
    main()
