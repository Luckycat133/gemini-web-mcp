"""Tests for the zero-context-tax gemini-web-cli companion CLI."""

from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock

import pytest

from src import cli


def test_load_mcp_env_defaults_respects_no_config_and_existing_env(monkeypatch, tmp_path):
    config = tmp_path / "mcp_config.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "gemini-web-mcp": {
                        "env": {
                            "GEMINI_COOKIE_PATH": "/tmp/from-config",
                            "GEMINI_BROWSER_COOKIE_PROFILE": "Default",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("GEMINI_COOKIE_PATH", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", "Work")
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    cli.load_mcp_env_defaults(config)
    assert "GEMINI_COOKIE_PATH" not in os.environ

    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG")
    cli.load_mcp_env_defaults(config)
    assert os.environ["GEMINI_COOKIE_PATH"] == "/tmp/from-config"
    assert os.environ["GEMINI_BROWSER_COOKIE_PROFILE"] == "Work"


def test_cli_dispatch_spec_routes_all_resource_families():
    parser = cli._build_parser()

    assert cli._dispatch_spec(parser.parse_args(["models"])) == (
        "gemini_account_inventory",
        {"surface": "models", "locale": "zh-CN", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["notebooks", "list", "--source", "gemini"]))[0] == "gemini_notebooks"
    assert cli._dispatch_spec(parser.parse_args(["gems", "create", "--name", "N", "--instructions", "I"])) == (
        "gemini_manage_gems",
        {"action": "create", "gem_id": None, "name": "N", "description": None, "instructions": "I"},
    )
    assert cli._dispatch_spec(parser.parse_args(["skills", "enable", "--skill-id", "sk1", "--enabled", "false"])) == (
        "gemini_skills",
        {
            "action": "enable",
            "skill_id": "sk1",
            "include_instructions": False,
            "limit": 20,
            "offset": 0,
            "max_chars": 4000,
            "title": None,
            "description": None,
            "instructions": None,
            "enabled": False,
        },
    )
    assert cli._dispatch_spec(parser.parse_args(["cleanup", "retry", "--chat-id", "c_1"])) == (
        "gemini_cleanup",
        {"action": "retry", "chat_id": "c_1", "limit": 50, "offset": 0, "include_completed": False},
    )


def test_cli_main_doctor_and_failure_exit_codes(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    monkeypatch.setattr(
        cli,
        "doctor_payload",
        lambda **_k: {"overall_status": "ok", "checks": [], "browser_profiles": [], "recommendations": []},
    )
    with pytest.raises(SystemExit) as exc_ok:
        cli.main(["--compact", "doctor"])
    assert exc_ok.value.code == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True and out_ok["command"] == "doctor"

    monkeypatch.setattr(
        cli,
        "_call_account_tool",
        AsyncMock(return_value={"ok": False, "command": "gems list", "tool": "gemini_manage_gems", "data": None, "text": None, "error": {"code": "AUTH_REQUIRED"}}),
    )
    with pytest.raises(SystemExit) as exc_fail:
        cli.main(["gems", "list"])
    assert exc_fail.value.code == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False and out_fail["error"]["code"] == "AUTH_REQUIRED"


def test_cli_redirects_inner_stdout_to_stderr_and_unwraps_sdk_result(monkeypatch, capsys):
    from mcp_types import CallToolResult, TextContent

    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")

    def noisy_doctor(**_k):
        print("noisy init message that must not hit stdout")
        return {"overall_status": "ok", "checks": [], "browser_profiles": [], "recommendations": []}

    monkeypatch.setattr(cli, "doctor_payload", noisy_doctor)
    with pytest.raises(SystemExit) as exc_ok:
        cli.main(["--compact", "doctor"])
    assert exc_ok.value.code == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["ok"] is True
    assert "noisy init message" in captured.err

    wrapped = CallToolResult(
        content=[TextContent(type="text", text='{"a": 1, "items": ["x"]}')],
        structuredContent={"result": [{"type": "text", "text": '{"a": 1, "items": ["x"]}'}]},
        isError=False,
    )
    ok, data, _texts, error = cli._extract_domain_payload(wrapped)
    assert ok is True and error is None and data == {"a": 1, "items": ["x"]}


def test_load_mcp_env_defaults_falls_back_to_antigravity_config(monkeypatch, tmp_path):
    antigravity_cfg = tmp_path / ".gemini" / "antigravity" / "mcp_config.json"
    antigravity_cfg.parent.mkdir(parents=True)
    antigravity_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "gemini-web-mcp": {
                        "env": {"GEMINI_COOKIE_PATH": "/tmp/from-antigravity"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.delenv("GEMINI_COOKIE_PATH", raising=False)

    cli.load_mcp_env_defaults()
    assert os.environ["GEMINI_COOKIE_PATH"] == "/tmp/from-antigravity"


def test_cli_browser_session_delegates_to_core_atomic_cache(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from gemini_web_core import client_manager, cookie_manager

    cache_file = tmp_path / ".cli_browser_session.json"
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.delenv("GEMINI_PSIDTS", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", "Default")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)

    replace_calls = []
    real_replace = client_manager.os.replace

    def spy_replace(src, dst):
        replace_calls.append((src, dst))
        real_replace(src, dst)

    monkeypatch.setattr(client_manager.os, "replace", spy_replace)
    fake_cookie = SimpleNamespace(
        psid="psid-atomic",
        psidts="psidts-atomic",
        source="browser_chrome:Default",
        extra_cookies={"__Secure-1PSID": "psid-atomic", "__Secure-1PSIDTS": "psidts-atomic"},
    )
    monkeypatch.setattr(cookie_manager, "get_cookie_manager", lambda: SimpleNamespace(get_cookie=lambda: fake_cookie))

    cli._save_cli_browser_session()
    assert len(replace_calls) == 1
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert saved["profile"] == "Default"
    assert saved["source"] == "browser_chrome:Default"
    assert saved["cookies"]["__Secure-1PSID"] == "psid-atomic"

    restored = cli._restore_cli_browser_session()
    assert restored is not None
    assert restored["psid"] == "psid-atomic"
    assert restored["psidts"] == "psidts-atomic"
    assert restored["source"] == "browser_chrome:Default"
    assert os.environ["GEMINI_PSID"] == "psid-atomic"
    assert os.environ["GEMINI_PSIDTS"] == "psidts-atomic"


def test_save_cli_browser_session_does_not_overwrite_newer_account_cache(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from gemini_web_core import client_manager, cookie_manager

    cache_file = tmp_path / ".cli_browser_session.json"
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", "Default")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)

    newer_cookies = {"__Secure-1PSID": "psid-newer", "__Secure-1PSIDTS": "ts-newer"}
    assert client_manager._save_verified_browser_session_cache(newer_cookies, "browser_stdin:Default") is True
    original_bytes = cache_file.read_bytes()

    stale_cookie = SimpleNamespace(
        psid="psid-stale",
        psidts="ts-stale",
        source="browser_chrome:Default",
        extra_cookies={"__Secure-1PSID": "psid-stale", "__Secure-1PSIDTS": "ts-stale"},
    )
    monkeypatch.setattr(cookie_manager, "get_cookie_manager", lambda: SimpleNamespace(get_cookie=lambda: stale_cookie))

    cli._save_cli_browser_session()
    assert cache_file.read_bytes() == original_bytes
    assert json.loads(cache_file.read_text(encoding="utf-8"))["cookies"] == newer_cookies


def test_run_cli_dispatches_serve_approve_tasks_and_refresh_cookies(monkeypatch, capsys):
    import io

    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")

    with pytest.raises(SystemExit) as exc_serve:
        cli.run_cli(["serve"])
    assert exc_serve.value.code == 2
    assert "gemini-web-gateway" in capsys.readouterr().err

    startup_calls = []
    monkeypatch.setattr(cli, "init_startup_infrastructure", lambda: startup_calls.append(True))
    approve_mock = AsyncMock(return_value={"ok": True, "command": "approve-tasks", "tool": None, "data": {"scanned": 1}, "text": None, "error": None})
    monkeypatch.setattr(cli, "_run_approve_tasks", approve_mock)
    res_approve = cli.run_cli(["approve-tasks", "--watch"])
    assert res_approve["ok"] is True
    assert startup_calls == [True]
    approve_mock.assert_awaited_once_with(watch=True)

    startup_calls.clear()
    refresh_mock = AsyncMock(return_value={"ok": True, "command": "refresh-cookies", "tool": None, "data": {"verified": True}, "text": None, "error": None})
    monkeypatch.setattr(cli, "_run_refresh_cookies", refresh_mock)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"__Secure-1PSID": "synthetic-psid"}'))
    res_refresh = cli.run_cli(["refresh-cookies", "--stdin"])
    assert res_refresh["ok"] is True
    assert startup_calls == []
    refresh_mock.assert_awaited_once_with({"__Secure-1PSID": "synthetic-psid"})


def test_cli_help_hides_retired_serve_subcommand():
    import re

    help_text = cli._build_parser().format_help()
    assert re.search(r"\bserve\b", help_text) is None
    assert "==SUPPRESS==" not in help_text
    assert "doctor" in help_text
    assert "refresh-cookies" in help_text


def test_cli_doctor_hydrates_verified_browser_session_cache_read_only(monkeypatch, tmp_path):
    from gemini_web_core import browser_session_cache, client_manager, cookie_manager

    cache_file = tmp_path / ".cli_browser_session.json"
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.delenv("GEMINI_PSIDTS", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", "Default")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_mcp_env_defaults", lambda: None)
    monkeypatch.setattr(browser_session_cache, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)

    assert client_manager._save_verified_browser_session_cache(
        {"__Secure-1PSID": "psid-doc", "__Secure-1PSIDTS": "psidts-doc"},
        "browser_chrome:Default",
    ) is True

    fresh_manager = cookie_manager.CookieManager()
    monkeypatch.setattr(cookie_manager, "get_cookie_manager", lambda: fresh_manager)
    import gemini_web_core.client_wrapper as cw

    monkeypatch.setattr(cw, "get_cookie_manager", lambda: fresh_manager)
    startup_calls = []
    monkeypatch.setattr(cli, "init_startup_infrastructure", lambda: startup_calls.append(True))

    res = cli.run_cli(["doctor", "--browser", ""])
    assert res["ok"] is True
    assert startup_calls == []
    cookie_check = next(c for c in res["data"]["checks"] if c["name"] == "cookie_status")
    assert cookie_check["status"] == "ok"
    assert cookie_check["details"]["source"] == "browser_chrome:Default"
    assert cookie_check["details"]["cache_path"] == str(cache_file)
    media_check = next(c for c in res["data"]["checks"] if c["name"] == "generated_media_dir")
    assert media_check["status"] == "ok"
    assert media_check["details"]["creatable"] is True


def test_cli_approve_tasks_hydrates_verified_browser_session_cache(monkeypatch):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    events: list[str] = []
    sentinel = {"psid": "p", "psidts": "t", "source": "browser_chrome:Default", "cookies": {"__Secure-1PSID": "p"}}
    monkeypatch.setattr(cli, "_restore_cli_browser_session", lambda: (events.append("restore"), sentinel)[1])
    monkeypatch.setattr(cli, "init_startup_infrastructure", lambda: events.append("init"))
    monkeypatch.setattr(cli, "_apply_restored_cookie_manager", lambda r: events.append(f"apply:{r is sentinel}"))
    approve_mock = AsyncMock(return_value={"ok": True, "command": "approve-tasks", "tool": None, "data": {}, "text": None, "error": None})
    monkeypatch.setattr(cli, "_run_approve_tasks", approve_mock)

    res = cli.run_cli(["approve-tasks"])
    assert res["ok"] is True
    assert events == ["restore", "init", "apply:True"]
