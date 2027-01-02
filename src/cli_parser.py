"""Argument parser construction for gemini-web-cli."""

from __future__ import annotations

import argparse
import json
from typing import Any

from .cli_contract import SchemaVersionAction


class _LazyVersionAction(argparse.Action):
    def __init__(self, option_strings: list[str], dest: str = argparse.SUPPRESS, default: Any = argparse.SUPPRESS, help: str = "show program's version number and exit") -> None:
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None) -> None:
        from . import __version__

        parser.exit(message=f"{parser.prog} {__version__}\n")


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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gemini-web-cli",
        description="Gemini Web account, workspace, notebook, gem, skill, schedule, and cleanup CLI (JSON output).",
    )
    parser.add_argument("--version", action=_LazyVersionAction)
    parser.add_argument("--compact", action="store_true", help="Emit single-line compact JSON.")
    parser.add_argument("--json", action="store_true", help="Emit pure machine-readable JSON on stdout (diagnostics to stderr).")
    parser.add_argument(
        "--json-schema-version",
        action=SchemaVersionAction,
        help="Print the CLI JSON envelope schema version and exit 0.",
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        metavar=(
            "{doctor,models,quotas,inventory,public-links,library,notebooks,"
            "gems,skills,scheduled,tasks,history,search-conversations,devices,"
            "storage-quota,artifacts,mcp-servers,chats,preferences,cleanup,"
            "purge,capture-drift,approve-tasks,refresh-cookies}"
        ),
    )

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

    # Extended read-only account & Canvas diagnostics (Wave 4)
    p_search = sub.add_parser("search-conversations", help="Search remote Gemini conversations via qNCTkf.")
    p_search.add_argument("query", help="Search query string.")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--page-token", default="")

    sub.add_parser("devices", help="List registered devices and Mac Gemini.app bridge controlling devices.")
    sub.add_parser("storage-quota", help="Inspect Gemini account storage quota via yrsZZd.")

    p_art = sub.add_parser("artifacts", help="Inspect Canvas/Immersive artifact versions.")
    art_sub = p_art.add_subparsers(dest="subcommand", required=True)
    p_art_ver = art_sub.add_parser("versions", help="List versions for an artifact ID.")
    p_art_ver.add_argument("--artifact-id", required=True)
    p_art_get = art_sub.add_parser("get", help="Fetch one artifact version by version ID.")
    p_art_get.add_argument("--version-id", required=True)

    p_mcps = sub.add_parser("mcp-servers", help="List Gemini Web native custom MCP servers (read-only).")
    p_mcps.add_argument("--page-size", type=int, default=100)
    p_mcps.add_argument("--page-token", default="")
    p_mcps.add_argument("--active-only", action="store_true")

    # Safe local state purge
    p_purge = sub.add_parser("purge", help="Safely inspect or prune stale local api-media, locks, and expired SQLite rows.")
    p_purge.add_argument("--dry-run", action="store_true", help="Preview candidates without deleting anything.")
    p_purge.add_argument("--yes", action="store_true", help="Confirm deletion without interactive TTY prompt.")
    p_purge.add_argument("--json", action="store_true", dest="sub_json", help="Emit machine-readable JSON (requires --yes or --dry-run).")
    p_purge.add_argument("--max-age-hours", type=float, default=24.0, help="Minimum file/row age in hours before purging (default: 24).")
    p_purge.add_argument("--keep-completed", type=int, default=1000, help="Number of recent completed cleanup rows to retain (default: 1000).")
    p_purge.add_argument("--state-dir", default=None, help="Override gemini-web-mcp state directory path.")

    # Masked protocol-drift capture
    p_drift = sub.add_parser("capture-drift", help="Capture or diff redacted Gemini Web protocol metadata (HAR / WIZ / CDP).")
    p_drift.add_argument("--har", default=None, help="Path to a recorded HAR file to scrub and diff.")
    p_drift.add_argument("--wiz-file", default=None, help="Path to a saved WIZ_global_data JSON or HTML file.")
    p_drift.add_argument("--cdp-url", default=None, help="Chrome DevTools HTTP endpoint (e.g. http://127.0.0.1:9222).")
    p_drift.add_argument("--output", default=None, help="Write 0o600 O_NOFOLLOW redacted JSON report to this path.")
    p_drift.add_argument("--json", action="store_true", dest="sub_json", help="Emit pure machine-readable JSON on stdout.")

    # Retired HTTP API gateway redirect (hidden from --help, exits 2 with migration hint)
    p_serve = sub.add_parser("serve")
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
