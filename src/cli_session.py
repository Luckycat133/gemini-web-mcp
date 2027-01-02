"""CLI browser session and account tool helpers."""

from __future__ import annotations

from contextlib import suppress
import asyncio
import json
import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters.mcp_sdk import CallToolResult


def _cli_facade() -> Any:
    return sys.modules.get("src.cli")


def _cli_attr(name: str, default: Any) -> Any:
    facade = _cli_facade()
    if facade is not None and name in facade.__dict__:
        return facade.__dict__[name]
    return default


def _cli_sys() -> Any:
    facade = _cli_facade()
    if facade is not None and "sys" in facade.__dict__:
        return facade.__dict__["sys"]
    return sys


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


def _save_cli_browser_session() -> None:
    if os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return
    try:
        from gemini_web_core.client_manager import (
            _load_verified_browser_session_cache,
            _save_verified_browser_session_cache,
        )
        from gemini_web_core.cookie_manager import get_cookie_manager

        manager = get_cookie_manager()
        cookie_data = manager.get_cookie()
    except Exception:
        return
    if not cookie_data or not getattr(cookie_data, "psid", None):
        return
    source = str(getattr(cookie_data, "source", "") or "")
    if not source.startswith("browser_"):
        return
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

    _save_verified_browser_session_cache(cookies, source, guard=owner_current)


def _extract_domain_payload(result: CallToolResult) -> tuple[bool, Any, list[str], Any]:
    texts = [
        text
        for item in result.content
        if getattr(item, "type", None) == "text" and isinstance(text := getattr(item, "text", None), str)
    ]
    structured: dict[str, Any] | None = None
    try:
        import importlib as _importlib

        cli_mod = _importlib.import_module("src.cli")
        parsed = getattr(cli_mod, "domain_result_from_call")(result)
        if isinstance(parsed, dict):
            structured = parsed
    except Exception:
        structured = None
    raw_sc = getattr(result, "structured_content", None)
    if structured is None and isinstance(raw_sc, dict):
        structured = raw_sc.get("domain_result") if isinstance(raw_sc.get("domain_result"), dict) else raw_sc
    if structured is None:
        for text in reversed(texts):
            try:
                candidate = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and ("ok" in candidate or "items" in candidate or "error" in candidate):
                structured = candidate
                break
    is_err = bool(getattr(result, "is_error", False))
    combined = "\n\n".join(texts).strip()
    if structured is not None:
        if "ok" not in structured and (is_err or combined.lstrip().startswith("❌")):
            return False, None, texts, {"code": "TOOL_ERROR", "message": combined or "Tool call failed."}
        ok = bool(structured.get("ok", not is_err))
        if is_err:
            ok = False
        error = structured.get("error")
        if set(structured) == {"result"} and isinstance(structured.get("result"), list):
            if texts:
                try:
                    parsed_inner = json.loads(texts[-1])
                except json.JSONDecodeError:
                    parsed_inner = None
                data: Any = parsed_inner if isinstance(parsed_inner, dict) else "\n\n".join(texts)
            else:
                data = None
        else:
            data = structured.get("data", structured if "ok" not in structured else None)
        return ok, data, texts, error
    if is_err or combined.lstrip().startswith("❌"):
        return False, None, texts, {"code": "TOOL_ERROR", "message": combined or "Tool call failed."}
    return True, None, texts, None


def _read_cookie_refresh_input() -> dict[str, str]:
    raw = _cli_sys().stdin.read(262145)
    if len(raw) > 262144:
        raise ValueError("Cookie input exceeds the supported size.")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Cookie input must be a cookie-name/value JSON object.") from None
    if (
        not isinstance(value, dict)
        or not value.get("__Secure-1PSID")
        or not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())
    ):
        raise ValueError("Cookie input must contain string names and values, including __Secure-1PSID.")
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
    expected_psid = (
        os.environ.get("GEMINI_PSID")
        or getattr(cookie_info, "psid", "")
        or (previous[0].get("__Secure-1PSID", "") if previous else "")
    )
    if cookie_values is not None:
        if expected_psid and cookie_values.get("__Secure-1PSID") != expected_psid:
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
        profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip() or "Default"
        discovery = await manager._verify_cookie_candidates([(f"browser_stdin:{profile}", cookie_values)])
    else:
        discovery = await asyncio.to_thread(
            manager.discover_browser_cookies,
            expected_psid=expected_psid or None,
            **_configured_browser_profile(),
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
    saved = _save_verified_browser_session_cache(cookies, source, guard=owner_current)
    if not saved:
        if not owner_current():
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
        raise OSError("The verified browser session cache could not be updated.")
    cache_path = _verified_browser_session_cache_path()
    published = _load_verified_browser_session_cache()
    if cache_path is None or published is None or published != (cookies, source):
        raise OSError("The verified browser session cache could not be updated.")
    if not manager.update_cookie(
        cookies["__Secure-1PSID"],
        cookies.get("__Secure-1PSIDTS", ""),
        source=source,
        extra_cookies=cookies,
        notify=False,
        expected_psid=bound_psid,
        guard=external_owner_current,
    ):
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    if not owner_current():
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCOUNT_MISMATCH")
    os.environ["GEMINI_PSID"] = cookies["__Secure-1PSID"]
    if cookies.get("__Secure-1PSIDTS"):
        os.environ["GEMINI_PSIDTS"] = cookies["__Secure-1PSIDTS"]
    else:
        os.environ.pop("GEMINI_PSIDTS", None)
    flow_music_sync: dict[str, Any] = {
        "synced": False,
        "reason": "skipped_stdin_mode",
        "has_refresh_token": False,
        "expires_at": None,
    }
    if cookie_values is None:
        try:
            from gemini_web_core.infrastructure.flow_music_cookie_sync import sync_flow_music_cookies_from_chrome

            profile_cfg = _configured_browser_profile()
            fm_profile = str(profile_cfg.get("profile") or os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE") or "Default")
            fm_browser = str(profile_cfg.get("browser") or "chrome")
            flow_music_sync = await asyncio.to_thread(
                sync_flow_music_cookies_from_chrome,
                browser=fm_browser,
                profile=fm_profile,
            )
        except Exception as exc:
            flow_music_sync = {
                "synced": False,
                "reason": f"error:{type(exc).__name__}",
                "has_refresh_token": False,
                "expires_at": None,
            }
    return {
        "ok": True,
        "command": "refresh-cookies",
        "tool": None,
        "data": {
            "source": source,
            "cache_path": str(cache_path) if cache_path is not None else None,
            "cache_exists": bool(cache_path is not None and cache_path.is_file()),
            "verified": True,
            "flow_music_sync": flow_music_sync,
        },
        "text": None,
        "error": None,
    }


async def _call_account_tool(tool_name: str, arguments: dict[str, Any], *, command_label: str) -> dict[str, Any]:
    from . import ensure_runtime_hooks
    from .adapters.mcp_sdk import Client

    ensure_runtime_hooks()
    restored = _cli_attr("_restore_cli_browser_session", _restore_cli_browser_session)()
    facade = _cli_facade()
    init_startup_infrastructure = getattr(facade, "init_startup_infrastructure")
    reset_client_async = getattr(facade, "reset_client_async")
    build_server = getattr(facade, "build_server")
    init_startup_infrastructure()
    apply_restored = _cli_attr("_apply_restored_cookie_manager", _apply_restored_cookie_manager)
    apply_restored(restored)
    server = build_server(full=True)
    clean_args = {key: value for key, value in arguments.items() if value is not None}
    try:
        async with Client(server, mode="auto", cache=None) as client:
            result = await client.call_tool(tool_name, clean_args)
    finally:
        extract_payload = _cli_attr("_extract_domain_payload", _extract_domain_payload)
        ok, data, texts, error = extract_payload(result) if "result" in locals() else (False, None, [], None)
        if ok:
            save_session = _cli_attr("_save_cli_browser_session", _save_cli_browser_session)
            save_session()
        with suppress(Exception):
            await reset_client_async()
    return {
        "ok": ok,
        "command": command_label,
        "tool": tool_name,
        "data": data,
        "text": "\n\n".join(texts) if texts else None,
        "error": error,
    }
