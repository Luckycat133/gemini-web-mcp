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

from . import __version__ as __version__
from .cli_capture_drift import run_capture_drift as run_capture_drift
from .cli_contract import (
    CLI_SCHEMA_VERSION as CLI_SCHEMA_VERSION,
    ERROR_KINDS as ERROR_KINDS,
    CliUsageError as CliUsageError,
    classify_error_kind as classify_error_kind,
    configure_stderr_logging as configure_stderr_logging,
    finalize_cli_envelope as finalize_cli_envelope,
)
from .cli_dispatch import _dispatch_spec as _dispatch_spec
from .cli_parser import (
    _build_parser as _build_parser,
    _parse_bool as _parse_bool,
    _parse_json_object as _parse_json_object,
)
from .cli_purge import run_purge as run_purge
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
            restore_fn = getattr(facade, "_restore_cli_browser_session", _restore_cli_browser_session)
            restored = restore_fn()
            init_startup_fn = getattr(facade, "init_startup_infrastructure", None) or __getattr__("init_startup_infrastructure")
            init_startup_fn()
            apply_fn = getattr(facade, "_apply_restored_cookie_manager", _apply_restored_cookie_manager)
            apply_fn(restored)
            run_approve_fn = getattr(facade, "_run_approve_tasks", _run_approve_tasks)
            return asyncio.run(run_approve_fn(watch=bool(args.watch)))
        if args.command == "refresh-cookies":
            read_input_fn = getattr(facade, "_read_cookie_refresh_input", _read_cookie_refresh_input)
            cookie_values = read_input_fn() if args.stdin else None
            run_refresh_fn = getattr(facade, "_run_refresh_cookies", _run_refresh_cookies)
            return asyncio.run(run_refresh_fn(cookie_values))
        if args.command == "purge":
            purge_fn = getattr(facade, "run_purge", run_purge)
            json_mode = bool(getattr(args, "json", False) or getattr(args, "sub_json", False))
            sys_mod = getattr(facade, "sys", sys)
            return purge_fn(
                dry_run=bool(args.dry_run),
                yes=bool(args.yes),
                json_mode=json_mode,
                max_age_hours=args.max_age_hours,
                keep_completed=args.keep_completed,
                state_dir=args.state_dir,
                stdin=sys_mod.stdin,
                stderr=sys_mod.stderr,
            )
        if args.command == "capture-drift":
            drift_fn = getattr(facade, "run_capture_drift", run_capture_drift)
            return drift_fn(
                har_path=args.har,
                wiz_file=args.wiz_file,
                cdp_url=args.cdp_url,
                output_path=args.output,
            )
        if args.command == "doctor":
            restore_fn = getattr(facade, "_restore_cli_browser_session", _restore_cli_browser_session)
            restored = restore_fn()
            apply_fn = getattr(facade, "_apply_restored_cookie_manager", _apply_restored_cookie_manager)
            apply_fn(restored)
            if restored is None and os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") != "1" and os.environ.get("GEMINI_PSID"):
                try:
                    from gemini_web_core.cookie_manager import get_cookie_manager

                    manager = get_cookie_manager()
                    if not manager.get_cookie():
                        manager.update_cookie(
                            os.environ["GEMINI_PSID"],
                            os.environ.get("GEMINI_PSIDTS", ""),
                            source="env",
                            notify=False,
                        )
                except Exception:
                    pass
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
    configure_stderr_logging()
    load_env_fn = getattr(facade, "load_mcp_env_defaults", load_mcp_env_defaults)
    load_env_fn()
    label = f"{args.command} {args.subcommand}" if getattr(args, "subcommand", None) else args.command
    return finalize_cli_envelope(_dispatch_args(args, label))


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
    configure_stderr_logging()
    compact = bool(args.compact)
    load_env_fn = getattr(facade, "load_mcp_env_defaults", load_mcp_env_defaults)
    load_env_fn()
    label = f"{args.command} {args.subcommand}" if getattr(args, "subcommand", None) else args.command
    exit_code: int | None = None
    caught_exc: BaseException | None = None
    try:
        envelope = _dispatch_args(args, label)
    except CliUsageError as exc:
        caught_exc = exc
        exit_code = exc.exit_code
        envelope = {
            "ok": False,
            "command": label,
            "tool": None,
            "data": None,
            "text": None,
            "error": {"code": exc.code, "message": str(exc), "error_kind": exc.error_kind},
        }
    except KeyboardInterrupt as exc:
        caught_exc = exc
        exit_code = 130
        envelope = {
            "ok": False,
            "command": label,
            "tool": None,
            "data": None,
            "text": None,
            "error": {"code": "INTERRUPTED", "message": "Interrupted by user.", "error_kind": "interrupted"},
        }
    except Exception as exc:
        caught_exc = exc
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
    envelope = finalize_cli_envelope(envelope, exc=caught_exc)
    indent = None if compact else 2
    out_stream = getattr(facade, "sys", sys).stdout
    out_stream.write(json.dumps(envelope, ensure_ascii=False, indent=indent) + "\n")
    out_stream.flush()
    if exit_code is None:
        exit_code = 0 if envelope.get("ok") else 1
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
