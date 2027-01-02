"""Transactional Cookie refresh with synthetic credentials and no live browser."""

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core import client_manager
from src import cli
from gemini_web_core.cookie_manager import BrowserCookieDiscovery


@pytest.fixture
def refresh_fixture(monkeypatch, tmp_path):
    cache = tmp_path / ".cli_browser_session.json"
    old = {"__Secure-1PSID": "same-owner", "__Secure-1PSIDTS": "old-timestamp"}
    new = {"__Secure-1PSID": "same-owner", "__Secure-1PSIDTS": "fresh-timestamp"}
    monkeypatch.setenv("GEMINI_PSID", old["__Secure-1PSID"])
    monkeypatch.setenv("GEMINI_PSIDTS", old["__Secure-1PSIDTS"])
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", "Default")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache)
    client_manager._save_verified_browser_session_cache(old, "browser_cached:Default")
    original = cache.read_bytes()
    manager = SimpleNamespace(
        current=SimpleNamespace(psid="same-owner"),
        update_cookie=AsyncMock(),
        _verify_cookie_candidates=AsyncMock(
            return_value=BrowserCookieDiscovery(cookies=new, source="browser_stdin:Default")
        ),
        discover_browser_cookies=lambda **_kwargs: BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED"),
    )
    # This is synchronous in production; record calls without creating coroutines.
    updates = []

    def update(*args, **kwargs):
        if "guard" in kwargs and not kwargs["guard"]():
            return False
        updates.append((args, kwargs))
        return True

    manager.update_cookie = update
    manager.get_cookie = lambda: manager.current
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    # Also isolate the old implementation for its failing-regression check.
    from gemini_web_core import client_wrapper

    monkeypatch.setattr(client_wrapper, "reset_client_async", AsyncMock())
    monkeypatch.setattr(
        client_wrapper, "initialize_client", AsyncMock(side_effect=client_manager.ClientAuthenticationRequired())
    )
    return SimpleNamespace(cache=cache, old=old, new=new, original=original, manager=manager, updates=updates)


def test_failed_browser_refresh_preserves_verified_cache_and_bound_credentials(refresh_fixture):
    f = refresh_fixture
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies())
    assert f.cache.read_bytes() == f.original
    assert cli.os.environ["GEMINI_PSID"] == f.old["__Secure-1PSID"]
    assert cli.os.environ["GEMINI_PSIDTS"] == f.old["__Secure-1PSIDTS"]
    assert not f.updates


def test_verified_stdin_refresh_publishes_only_after_exact_jar_probe(refresh_fixture):
    f = refresh_fixture
    result = asyncio.run(cli._run_refresh_cookies(f.new))
    f.manager._verify_cookie_candidates.assert_awaited_once_with([("browser_stdin:Default", f.new)])
    assert result["ok"] and result["data"]["verified"] and result["data"]["cache_exists"]
    assert json.loads(f.cache.read_text())["cookies"] == f.new
    assert f.cache.stat().st_mode & 0o777 == 0o600
    assert cli.os.environ["GEMINI_PSIDTS"] == "fresh-timestamp"
    assert "fresh-timestamp" not in json.dumps(result)
    assert len(f.updates) == 1


def test_rejected_stdin_refresh_does_not_replace_previous_cache(refresh_fixture):
    f = refresh_fixture
    f.manager._verify_cookie_candidates.return_value = BrowserCookieDiscovery(reason="BROWSER_COOKIE_AUTH_REJECTED")
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies(f.new))
    assert f.cache.read_bytes() == f.original
    assert not f.updates


def test_stdin_refresh_cannot_switch_the_bound_account(refresh_fixture):
    f = refresh_fixture
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies({"__Secure-1PSID": "other-owner"}))
    f.manager._verify_cookie_candidates.assert_not_awaited()
    assert f.cache.read_bytes() == f.original


def test_account_change_during_verification_does_not_publish(refresh_fixture):
    f = refresh_fixture

    async def verify(_candidates):
        f.manager.current = SimpleNamespace(psid="other-owner")
        return BrowserCookieDiscovery(cookies=f.new, source="browser_stdin:Default")

    f.manager._verify_cookie_candidates.side_effect = verify
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies(f.new))
    assert f.cache.read_bytes() == f.original
    assert not f.updates


def test_failed_cache_publication_cannot_report_refresh_success(refresh_fixture, monkeypatch):
    f = refresh_fixture
    monkeypatch.setattr(client_manager, "_save_verified_browser_session_cache", lambda *_args, **_kwargs: False)
    with pytest.raises(OSError, match="cache could not be updated"):
        asyncio.run(cli._run_refresh_cookies(f.new))
    assert f.cache.read_bytes() == f.original
    assert cli.os.environ["GEMINI_PSIDTS"] == "old-timestamp"
    assert not f.updates


def test_environment_account_change_during_probe_is_not_overwritten(refresh_fixture, monkeypatch):
    f = refresh_fixture

    async def verify(_candidates):
        monkeypatch.setenv("GEMINI_PSID", "other-owner")
        return BrowserCookieDiscovery(cookies=f.new, source="browser_stdin:Default")

    f.manager._verify_cookie_candidates.side_effect = verify
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies(f.new))
    assert f.cache.read_bytes() == f.original
    assert cli.os.environ["GEMINI_PSID"] == "other-owner"
    assert not f.updates


def test_account_drift_before_atomic_commit_preserves_old_cache(refresh_fixture, monkeypatch):
    f = refresh_fixture
    fsync = client_manager.os.fsync

    def drift(descriptor):
        monkeypatch.setenv("GEMINI_PSID", "other-owner")
        fsync(descriptor)

    monkeypatch.setattr(client_manager.os, "fsync", drift)
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        asyncio.run(cli._run_refresh_cookies(f.new))
    assert f.cache.read_bytes() == f.original
    assert not list(f.cache.parent.glob("*.tmp"))
    assert not f.updates


def test_same_cookie_values_still_require_successful_publication(refresh_fixture, monkeypatch):
    f = refresh_fixture
    f.manager._verify_cookie_candidates.return_value = BrowserCookieDiscovery(
        cookies=f.old, source="browser_cached:Default"
    )

    def fail_replace(*_args):
        raise PermissionError("synthetic publication failure")

    monkeypatch.setattr(client_manager.os, "replace", fail_replace)
    with pytest.raises(OSError, match="cache could not be updated"):
        asyncio.run(cli._run_refresh_cookies(f.old))
    assert f.cache.read_bytes() == f.original
    assert not f.updates


def test_refresh_entrypoint_does_not_autoload_before_its_transaction(refresh_fixture, monkeypatch, capsys):
    f = refresh_fixture

    def unexpected_startup():
        raise AssertionError("refresh must own candidate discovery and publication")

    monkeypatch.setattr(cli, "init_startup_infrastructure", unexpected_startup)
    monkeypatch.setattr(cli, "load_mcp_env_defaults", lambda: None)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(f.new)))
    with pytest.raises(SystemExit) as exited:
        cli.main(["--compact", "refresh-cookies", "--stdin"])
    captured = capsys.readouterr()
    assert exited.value.code == 0
    assert json.loads(captured.out)["data"]["verified"] is True
    assert "fresh-timestamp" not in captured.out + captured.err


def test_stdin_refresh_completes_with_the_real_cookie_manager_lock(refresh_fixture, monkeypatch):
    import threading
    from gemini_web_core.cookie_manager import CookieManager

    f = refresh_fixture
    manager = CookieManager(auto_refresh=False)
    manager.update_cookie("same-owner", "old-timestamp", notify=False)
    monkeypatch.setattr(
        manager,
        "_verify_cookie_candidates",
        AsyncMock(return_value=BrowserCookieDiscovery(cookies=f.new, source="browser_stdin:Default")),
    )
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    done = threading.Event()
    results = []
    errors = []

    def refresh():
        try:
            results.append(asyncio.run(cli._run_refresh_cookies(f.new)))
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()

    worker = threading.Thread(target=refresh, daemon=True)
    worker.start()
    assert done.wait(2), "refresh deadlocked while updating the real Cookie manager"
    worker.join()
    assert not errors
    assert results[0]["ok"]
    assert manager.get_cookie().psidts == "fresh-timestamp"


def test_cookie_manager_checks_bound_owner_inside_its_update_lock():
    from gemini_web_core.cookie_manager import CookieManager

    manager = CookieManager(auto_refresh=False)
    manager.update_cookie("other-owner", notify=False)
    assert manager.update_cookie("same-owner", expected_psid="same-owner", guard=lambda: True, notify=False) is False
    assert manager.get_cookie().psid == "other-owner"


def test_fresh_browser_discovery_stays_bound_to_the_configured_profile(refresh_fixture):
    f = refresh_fixture

    def discover(**kwargs):
        assert kwargs == {"expected_psid": "same-owner", "profile": "Default"}
        return BrowserCookieDiscovery(cookies=f.new, source="browser_chrome:Default")

    f.manager.discover_browser_cookies = discover
    assert asyncio.run(cli._run_refresh_cookies())["ok"]
    f.manager._verify_cookie_candidates.assert_not_awaited()


def test_verified_cache_is_replaced_atomically(refresh_fixture, monkeypatch):
    f = refresh_fixture
    replace = client_manager.os.replace
    observations = []

    def observe_replace(source, target):
        observations.append(f.cache.read_bytes())
        assert Path(source).stat().st_mode & 0o777 == 0o600
        replace(source, target)

    monkeypatch.setattr(client_manager.os, "replace", observe_replace)
    client_manager._save_verified_browser_session_cache(f.new, "browser_stdin:Default")
    assert observations == [f.original]
    assert json.loads(f.cache.read_text())["cookies"] == f.new


def test_failed_atomic_replacement_preserves_old_cache_and_removes_temp(refresh_fixture, monkeypatch):
    f = refresh_fixture

    def fail_replace(*_args):
        raise PermissionError("synthetic publication failure")

    monkeypatch.setattr(client_manager.os, "replace", fail_replace)
    client_manager._save_verified_browser_session_cache(f.new, "browser_stdin:Default")
    assert f.cache.read_bytes() == f.original
    assert not list(f.cache.parent.glob("*.tmp"))


@pytest.mark.parametrize("raw", ["[]", '{"__Secure-1PSID": 123}', '{"__Secure-1PSID":"x","other":null}', "not-json"])
def test_stdin_parser_rejects_invalid_cookie_objects_without_echoing_them(monkeypatch, raw):
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(raw))
    with pytest.raises(ValueError) as error:
        cli._read_cookie_refresh_input()
    assert raw not in str(error.value)


def test_refresh_stdin_flag_and_input(monkeypatch):
    assert cli._build_parser().parse_args(["refresh-cookies", "--stdin"]).stdin is True
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"__Secure-1PSID":"synthetic"}'))
    assert cli._read_cookie_refresh_input() == {"__Secure-1PSID": "synthetic"}


def test_browser_refresh_runs_flow_music_sync_and_isolates_failures(refresh_fixture, monkeypatch):
    from gemini_web_core.infrastructure import flow_music_cookie_sync

    f = refresh_fixture
    f.manager.discover_browser_cookies = lambda **kwargs: BrowserCookieDiscovery(
        cookies=f.new, source="browser_chrome:Default"
    )
    seen_calls: list[dict[str, object]] = []

    def _fake_sync(**kwargs):
        seen_calls.append(kwargs)
        return {"synced": True, "reason": "synced", "has_refresh_token": True, "expires_at": 1900000000.0}

    monkeypatch.setattr(flow_music_cookie_sync, "sync_flow_music_cookies_from_chrome", _fake_sync)
    result = asyncio.run(cli._run_refresh_cookies())
    assert result["ok"] is True
    assert result["data"]["verified"] is True
    assert result["data"]["flow_music_sync"]["synced"] is True
    assert seen_calls and seen_calls[0]["profile"] == "Default"

    # Failure in Flow Music sync must NEVER degrade Gemini cookie refresh
    def _failing_sync(**_kwargs):
        raise RuntimeError("synthetic flow music sync failure")

    monkeypatch.setattr(flow_music_cookie_sync, "sync_flow_music_cookies_from_chrome", _failing_sync)
    result2 = asyncio.run(cli._run_refresh_cookies())
    assert result2["ok"] is True
    assert result2["data"]["verified"] is True
    assert result2["data"]["flow_music_sync"]["synced"] is False
    assert result2["data"]["flow_music_sync"]["reason"] == "error:RuntimeError"
