"""Zero-context-tax companion CLI for Gemini Web account and workspace management."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
import importlib
import json
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

from . import __version__
from .cli_session import (
    _apply_restored_cookie_manager as _apply_restored_cookie_manager,
    _call_account_tool as _call_account_tool,
    _extract_domain_payload as _extract_domain_payload,
    _read_cookie_refresh_input as _read_cookie_refresh_input,
    _restore_cli_browser_session as _restore_cli_browser_session,
    _run_refresh_cookies as _run_refresh_cookies,
    _save_cli_browser_session as _save_cli_browser_session,
)

if TYPE_CHECKING:
    from gemini_web_core.client_wrapper import init_startup_infrastructure as _type_init_startup_infrastructure
    from gemini_web_core.client_wrapper import reset_client_async as _type_reset_client_async
    from .onboarding import domain_result_from_call as _type_domain_result_from_call
    from .services.doctor import doctor_payload as _type_doctor_payload
    from .surfaces.account import build_server as _type_build_server

    _ = (
        _type_init_startup_infrastructure,
        _type_reset_client_async,
        _type_domain_result_from_call,
        _type_doctor_payload,
        _type_build_server,
    )

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "init_startup_infrastructure": ("gemini_web_core.client_wrapper", "init_startup_infrastructure"),
    "reset_client_async": ("gemini_web_core.client_wrapper", "reset_client_async"),
    "domain_result_from_call": (".onboarding", "domain_result_from_call"),
    "doctor_payload": (".services.doctor", "doctor_payload"),
    "build_server": (".surfaces.account", "build_server"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr_name = target
    try:
        module = importlib.import_module(module_path, __package__ or "src")
    except KeyError as exc:
        if "__name__" not in str(exc):
            raise
        module = importlib.import_module(module_path.lstrip("."), "src")
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def load_mcp_env_defaults(config_path: Path | None = None) -> None:
    """Populate unset GEMINI_* defaults from Antigravity/Claude mcp_config.json."""
    if os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return
    candidates = (
        (config_path,)
        if config_path is not None
        else (
            Path.home() / ".gemini/config/mcp_config.json",
            Path.home() / ".gemini/antigravity/mcp_config.json",
        )
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        servers = raw.get("mcpServers") if isinstance(raw, dict) else None
        if not isinstance(servers, dict):
            continue
        for server_key in ("gemini-web-mcp", "gemini-function", "gemini-account"):
            entry = servers.get(server_key)
            env_map = entry.get("env") if isinstance(entry, dict) else None
            if not isinstance(env_map, dict):
                continue
            for key, value in env_map.items():
                if isinstance(key, str) and isinstance(value, (str, int, float, bool)):
                    os.environ.setdefault(key, str(value).lower() if isinstance(value, bool) else str(value))
            return


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Expected true/false boolean, got: {value!r}")


def _parse_json_object(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"Invalid JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("Expected a JSON object.")
    return parsed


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
    p_inv.add_argument("--feature-surface", default="all")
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
    p_nb_chats.add_argument("--source", choices=["notebooklm", "gemini"], default="notebooklm")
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


def _cli_facade() -> Any:
    return sys.modules.get(__name__) or importlib.import_module(__name__)


def _dispatch_args(args: argparse.Namespace, label: str) -> dict[str, Any]:
    facade = _cli_facade()
    if args.command == "serve":
        print(_SERVE_MOVED_MESSAGE, file=getattr(facade, "sys", sys).stderr)
        raise SystemExit(2)
    with redirect_stdout(getattr(facade, "sys", sys).stderr):
        if args.command == "approve-tasks":
            init_startup_fn = getattr(facade, "init_startup_infrastructure", None) or __getattr__("init_startup_infrastructure")
            init_startup_fn()
            run_approve_fn = getattr(facade, "_run_approve_tasks", _run_approve_tasks)
            return asyncio.run(run_approve_fn(watch=bool(args.watch)))
        if args.command == "refresh-cookies":
            read_input_fn = getattr(facade, "_read_cookie_refresh_input", _read_cookie_refresh_input)
            cookie_values = read_input_fn() if args.stdin else None
            run_refresh_fn = getattr(facade, "_run_refresh_cookies", _run_refresh_cookies)
            return asyncio.run(run_refresh_fn(cookie_values))
        if args.command == "doctor":
            doctor_fn = getattr(facade, "doctor_payload", None) or __getattr__("doctor_payload")
            payload = doctor_fn(browser=args.browser, validate_browser=args.validate_browser)
            return {
                "ok": payload.get("overall_status") != "error",
                "command": label,
                "tool": "gemini_doctor",
                "data": payload,
                "text": None,
                "error": None,
            }
        tool_name, tool_args = _dispatch_spec(args)
        call_tool_fn = getattr(facade, "_call_account_tool", _call_account_tool)
        return asyncio.run(call_tool_fn(tool_name, tool_args, command_label=label))


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = _build_parser()
    args = parser.parse_args(argv)
    facade = _cli_facade()
    load_env_fn = getattr(facade, "load_mcp_env_defaults", load_mcp_env_defaults)
    load_env_fn()
    label = f"{args.command} {args.subcommand}" if getattr(args, "subcommand", None) else args.command
    return _dispatch_args(args, label)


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


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    facade = _cli_facade()
    compact = bool(args.compact)
    load_env_fn = getattr(facade, "load_mcp_env_defaults", load_mcp_env_defaults)
    load_env_fn()
    label = f"{args.command} {args.subcommand}" if getattr(args, "subcommand", None) else args.command
    try:
        envelope = _dispatch_args(args, label)
    except Exception as exc:
        envelope = {
            "ok": False,
            "command": label,
            "tool": None,
            "data": None,
            "text": None,
            "error": {"code": type(exc).__name__, "message": str(exc)},
        }
        auth_reason = getattr(exc, "auth_reason", None)
        if args.command == "refresh-cookies" and isinstance(auth_reason, str):
            envelope["error"]["auth_reason"] = auth_reason
    indent = None if compact else 2
    out_stream = getattr(facade, "sys", sys).stdout
    out_stream.write(json.dumps(envelope, ensure_ascii=False, indent=indent) + "\n")
    out_stream.flush()
    raise SystemExit(0 if envelope.get("ok") else 1)


if __name__ == "__main__":
    main()
