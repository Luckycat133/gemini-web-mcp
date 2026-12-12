"""Automatic auth recovery preserves the shared session until verification succeeds."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import client_manager, client_wrapper
from src.cookie_manager import BrowserCookieDiscovery, CookieManager
from src.services import resilience


@pytest.fixture
def refresh(monkeypatch, tmp_path):
    old = {"__Secure-1PSID": "bound-owner", "__Secure-1PSIDTS": "old-token"}
    fresh = {**old, "__Secure-1PSIDTS": "fresh-token"}
    cache = tmp_path / ".cli_browser_session.json"
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setenv("GEMINI_PSID", old["__Secure-1PSID"])
    monkeypatch.setenv("GEMINI_PSIDTS", old["__Secure-1PSIDTS"])
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache)
    assert client_manager._save_verified_browser_session_cache(old, "browser_cached:Default")
    cm = CookieManager(auto_refresh=False)
    cm.update_cookie(old["__Secure-1PSID"], old["__Secure-1PSIDTS"],
                     source="browser_chrome:Default", extra_cookies=old, notify=False)
    discover = MagicMock(return_value=BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED"))
    verify = AsyncMock(return_value=BrowserCookieDiscovery(cookies=fresh, source="browser_cached:Default"))
    monkeypatch.setattr(cm, "discover_browser_cookies", discover)
    monkeypatch.setattr(cm, "_verify_cookie_candidates", verify)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cm)
    transport_reset, session_reset, initialize = AsyncMock(), AsyncMock(), AsyncMock()
    manager = SimpleNamespace(
        _generation=0, _loaded_cache_sig=client_manager._verified_browser_session_cache_signature(),
        _rejected_stale_cache_sig=None, browser_auth_reason=None, _browser_retry_at=0.0,
        reset_async=transport_reset,
    )
    monkeypatch.setattr(client_wrapper, "_client_manager", manager)
    monkeypatch.setattr(client_wrapper, "reset_client_async", session_reset)
    monkeypatch.setattr(client_wrapper, "initialize_client", initialize)
    monkeypatch.setattr(client_wrapper, "ensure_web_cookie", MagicMock(side_effect=PermissionError("read denied")))
    monkeypatch.setattr(resilience, "_AUTH_REFRESH_STATE", None, raising=False)
    return SimpleNamespace(old=old, fresh=fresh, cache=cache, original=cache.read_bytes(), cookies=cm,
                           manager=manager, discover=discover, verify=verify, transport_reset=transport_reset,
                           session_reset=session_reset, initialize=initialize,
                           error=client_manager.ClientAuthenticationRequired("expired"))


def test_denied_refresh_preserves_cache_environment_and_active_sessions(refresh):
    f = refresh
    assert not asyncio.run(resilience.try_auto_refresh_auth(f.error))
    assert f.cache.read_bytes() == f.original
    assert os.environ["GEMINI_PSID"] == "bound-owner"
    assert os.environ["GEMINI_PSIDTS"] == "old-token"
    assert f.cookies.get_cookie().extra_cookies == f.old
    f.transport_reset.assert_not_awaited()
    f.session_reset.assert_not_awaited()


def test_auth_recovery_adopts_cache_published_by_permission_owning_helper(refresh, monkeypatch):
    from src.services import browser_cookie_refresh
    f = refresh

    async def helper(bound):
        assert bound == "bound-owner"
        assert client_manager._save_verified_browser_session_cache(f.fresh, "browser_chrome:Default")
        return browser_cookie_refresh.VerifiedBrowserRefresh(
            f.fresh, "browser_chrome:Default", client_manager._verified_browser_session_cache_signature(),
        )

    monkeypatch.setattr(browser_cookie_refresh, "refresh_browser_cookies_on_demand", helper)
    assert asyncio.run(resilience.try_auto_refresh_auth(f.error))
    assert f.cookies.get_cookie().extra_cookies == f.fresh
    f.discover.assert_not_called()
    f.verify.assert_not_awaited()
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()


def test_verified_browser_refresh_retires_only_transport_after_publication(refresh):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def reset():
        assert json.loads(f.cache.read_text())["cookies"] == f.fresh
        assert os.environ["GEMINI_PSID"] == "bound-owner"
        assert os.environ["GEMINI_PSIDTS"] == "fresh-token"

    f.transport_reset.side_effect = reset
    assert asyncio.run(resilience.try_auto_refresh_auth(f.error))
    f.discover.assert_called_once_with(expected_psid="bound-owner")
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()
    f.initialize.assert_awaited_once()


def test_new_disk_cache_is_verified_for_the_original_account_before_reuse(refresh):
    f = refresh
    assert client_manager._save_verified_browser_session_cache(f.fresh, "browser_cached:Default")
    assert asyncio.run(resilience.try_auto_refresh_auth(f.error))
    f.verify.assert_awaited_once_with([("browser_cached:Default", f.fresh)])
    f.discover.assert_not_called()
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()


def test_other_account_cache_is_not_published_or_used_to_reset(refresh):
    f = refresh
    different = {"__Secure-1PSID": "another-owner", "__Secure-1PSIDTS": "other-token"}
    assert client_manager._save_verified_browser_session_cache(different, "browser_cached:Default")
    saved = f.cache.read_bytes()
    assert not asyncio.run(resilience.try_auto_refresh_auth(f.error))
    assert f.cache.read_bytes() == saved
    assert os.environ["GEMINI_PSID"] == "bound-owner"
    assert os.environ["GEMINI_PSIDTS"] == "old-token"
    f.discover.assert_not_called()
    f.verify.assert_not_awaited()
    f.transport_reset.assert_not_awaited()
    f.session_reset.assert_not_awaited()


@pytest.mark.parametrize("drift", ["environment", "manager", "cache", "generation"])
def test_account_or_client_change_during_probe_cannot_publish(refresh, monkeypatch, drift):
    f = refresh

    def discover(**kwargs):
        if drift == "environment":
            monkeypatch.setenv("GEMINI_PSID", "another-owner")
        elif drift == "manager":
            f.cookies.update_cookie("another-owner", notify=False)
        elif drift == "cache":
            assert client_manager._save_verified_browser_session_cache(
                {"__Secure-1PSID": "another-owner"}, "browser_cached:Default",
            )
        else:
            f.manager._generation += 1
        return BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    f.discover.side_effect = discover
    assert not asyncio.run(resilience.try_auto_refresh_auth(f.error))
    if drift != "cache":
        assert f.cache.read_bytes() == f.original
    else:
        assert json.loads(f.cache.read_text())["cookies"]["__Secure-1PSID"] == "another-owner"
    assert os.environ["GEMINI_PSID"] == ("another-owner" if drift == "environment" else "bound-owner")
    assert os.environ["GEMINI_PSIDTS"] == "old-token"
    f.transport_reset.assert_not_awaited()
    f.session_reset.assert_not_awaited()


def test_simultaneous_refreshes_share_one_probe_and_one_transport_reset(refresh):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def run():
        return await asyncio.gather(*(resilience.try_auto_refresh_auth(f.error) for _ in range(4)))

    assert asyncio.run(run()) == [True] * 4
    assert f.discover.call_count == 1
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()


@pytest.mark.parametrize("drift", [False, True])
def test_waiter_entering_after_publication_shares_the_completed_refresh(refresh, monkeypatch, drift):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def run():
        retiring, release = asyncio.Event(), asyncio.Event()

        async def reset():
            f.manager._generation += 1
            retiring.set()
            await release.wait()

        f.transport_reset.side_effect = reset
        leader = asyncio.create_task(resilience.try_auto_refresh_auth(f.error))
        await retiring.wait()
        assert os.environ["GEMINI_PSIDTS"] == "fresh-token"
        waiter = asyncio.create_task(resilience.try_auto_refresh_auth(f.error))
        await asyncio.sleep(0)  # The waiter observes the published jar while reset is blocked.
        if drift:
            monkeypatch.setenv("GEMINI_PSID", "another-owner")
        release.set()
        return await asyncio.gather(leader, waiter)

    assert asyncio.run(run()) == [not drift, not drift]
    assert f.discover.call_count + f.verify.await_count == 1
    f.transport_reset.assert_awaited_once()
    assert f.initialize.await_count == int(not drift)
    f.session_reset.assert_not_awaited()


def test_a_new_auth_failure_after_completed_refresh_does_not_reuse_an_old_success(refresh):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def run():
        assert await resilience.try_auto_refresh_auth(f.error)
        f.verify.return_value = BrowserCookieDiscovery(reason="BROWSER_COOKIE_AUTH_REJECTED")
        assert not await resilience.try_auto_refresh_auth(f.error)

    asyncio.run(run())
    assert f.discover.call_count == 1
    f.verify.assert_awaited_once()
    f.transport_reset.assert_awaited_once()


def test_failed_refresh_is_debounced_but_a_new_verified_cache_recovers_immediately(refresh):
    f = refresh

    async def run():
        assert not await resilience.try_auto_refresh_auth(f.error)
        assert not await resilience.try_auto_refresh_auth(f.error)
        assert f.discover.call_count == 1
        assert client_manager._save_verified_browser_session_cache(f.fresh, "browser_cached:Default")
        assert await resilience.try_auto_refresh_auth(f.error)

    asyncio.run(run())
    f.verify.assert_awaited_once()
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()


def test_newer_same_account_cache_published_during_probe_is_not_overwritten(refresh):
    f = refresh
    newer = {**f.old, "__Secure-1PSIDTS": "newer-cli-token"}

    def discover(**kwargs):
        assert client_manager._save_verified_browser_session_cache(newer, "browser_cached:Default")
        return BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    f.discover.side_effect = discover
    assert not asyncio.run(resilience.try_auto_refresh_auth(f.error))
    assert json.loads(f.cache.read_text())["cookies"] == newer
    assert os.environ["GEMINI_PSIDTS"] == "old-token"
    f.transport_reset.assert_not_awaited()


def test_account_change_while_transport_retires_does_not_initialize_another_account(refresh, monkeypatch):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def reset():
        monkeypatch.setenv("GEMINI_PSID", "another-owner")

    f.transport_reset.side_effect = reset
    assert not asyncio.run(resilience.try_auto_refresh_auth(f.error))
    assert os.environ["GEMINI_PSID"] == "another-owner"
    f.initialize.assert_not_awaited()
    f.session_reset.assert_not_awaited()


def test_account_change_while_initializing_is_not_reported_as_recovery_to_waiters(refresh, monkeypatch):
    f = refresh
    f.discover.return_value = BrowserCookieDiscovery(cookies=f.fresh, source="browser_chrome:Default")

    async def initialize():
        monkeypatch.setenv("GEMINI_PSID", "another-owner")

    f.initialize.side_effect = initialize

    async def run():
        return await asyncio.gather(*(resilience.try_auto_refresh_auth(f.error) for _ in range(3)))

    assert asyncio.run(run()) == [False] * 3
    assert os.environ["GEMINI_PSID"] == "another-owner"
    assert f.discover.call_count == 1
    f.transport_reset.assert_awaited_once()
    f.session_reset.assert_not_awaited()
