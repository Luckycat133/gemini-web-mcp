"""Explicit Safari discovery stays local to Safari and keeps cache/account provenance."""

import json
import os
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import client_manager
from src.client_manager import ClientManager
from src.cookie_manager import BrowserCookieDiscovery, CookieManager


@pytest.fixture
def safari(monkeypatch, tmp_path):
    import browser_cookie3

    for name in ("chrome", "edge", "brave", "firefox", "opera", "safari"):
        monkeypatch.setattr(browser_cookie3, name, MagicMock(return_value=[]))
    monkeypatch.setattr(CookieManager, "_browser_base_paths", staticmethod(lambda _browser: []))
    monkeypatch.setattr(CookieManager, "_chrome_base_path", staticmethod(lambda: None))
    monkeypatch.setattr("src.cookie_manager._bounded_macos_keychain_reader", lambda *_args: nullcontext())
    for name in ("GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC", "GEMINI_BROWSER_COOKIE_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_BROWSER", "safari")
    cache = tmp_path / "session.json"
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache)
    return browser_cookie3, cache


def test_safari_autoload_reads_and_validates_without_a_prefilled_cache(safari, monkeypatch):
    readers, cache = safari
    jar = {"__Secure-1PSID": "synthetic-safari", "__Secure-1PSIDTS": "synthetic-ts"}
    readers.safari.return_value = [SimpleNamespace(name=k, value=v, domain=".google.com") for k, v in jar.items()]
    verify = MagicMock(return_value=BrowserCookieDiscovery(jar, "browser_safari"))
    monkeypatch.setattr(CookieManager, "_validate_browser_candidates", staticmethod(verify))
    keychain = MagicMock(side_effect=AssertionError("Safari must not use Keychain"))
    monkeypatch.setattr("src.cookie_manager._bounded_macos_keychain_reader", keychain)
    manager = CookieManager(auto_refresh=False)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    assert not cache.exists()
    ClientManager().ensure_browser_cookie()
    readers.safari.assert_called_once_with(domain_name="google.com")
    verify.assert_called_once_with([("browser_safari", jar)])
    keychain.assert_not_called()
    readers.chrome.assert_not_called()
    assert manager.get_cookie().source == "browser_safari"


@pytest.mark.parametrize("failure", [None, PermissionError, RuntimeError])
def test_safari_read_failure_never_falls_back_to_another_browser(safari, failure):
    readers, _cache = safari
    if failure:
        readers.safari.side_effect = failure("synthetic failure")
    result = CookieManager.discover_browser_cookies("safari")
    assert not result.cookies
    assert result.reason == ("BROWSER_COOKIE_ACCESS_DENIED" if failure is PermissionError else "BROWSER_COOKIE_NOT_FOUND")
    readers.safari.assert_called_once_with(domain_name="google.com")
    for name in ("chrome", "edge", "brave", "firefox", "opera"):
        getattr(readers, name).assert_not_called()


def test_safari_has_no_named_default_profile(safari):
    readers, _cache = safari
    assert not CookieManager.discover_browser_cookies("safari", profile="Default").cookies
    assert CookieManager.get_cookies_from_browser("safari", profile="Default") == {}
    readers.safari.assert_not_called()


def test_safari_selection_rejects_a_chrome_cache_even_with_matching_profile_metadata(safari):
    _readers, cache = safari
    cache.write_text(json.dumps({"verified_at": time.time(), "source": "browser_chrome",
                                 "profile": "", "cookies": {"__Secure-1PSID": "synthetic-chrome"}}))
    assert client_manager._load_verified_browser_session_cache() is None


def test_explicit_safari_configuration_is_shared_by_initialization_and_refresh(safari):
    assert client_manager._configured_browser_profile() == {"browser": "safari", "allow_fallback": False}


@pytest.mark.parametrize("reason", ["BROWSER_COOKIE_AUTH_REJECTED", "BROWSER_COOKIE_AUTH_UNVERIFIED"])
def test_safari_validation_failure_does_not_return_unverified_cookies(safari, monkeypatch, reason):
    readers, _cache = safari
    readers.safari.return_value = [SimpleNamespace(name="__Secure-1PSID", value="synthetic", domain=".google.com")]
    verify = MagicMock(return_value=BrowserCookieDiscovery(reason=reason))
    monkeypatch.setattr(CookieManager, "_validate_browser_candidates", staticmethod(verify))
    result = CookieManager.discover_browser_cookies("safari")
    assert not result.cookies and result.reason == reason
    verify.assert_called_once()
    readers.chrome.assert_not_called()


def test_pinned_chrome_default_never_reads_safari(safari):
    readers, _cache = safari
    assert not CookieManager.discover_browser_cookies("chrome", profile="Default").cookies
    readers.safari.assert_not_called()


def test_explicit_chrome_does_not_fall_back_to_other_browsers(safari, monkeypatch):
    readers, _cache = safari
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_BROWSER", "chrome")
    manager = CookieManager(auto_refresh=False)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    with pytest.raises(client_manager.ClientAuthenticationRequired):
        ClientManager().ensure_browser_cookie()
    readers.chrome.assert_called_once()
    for name in ("edge", "brave", "firefox", "opera", "safari"):
        getattr(readers, name).assert_not_called()


def test_unconfigured_chrome_keeps_legacy_fallback_without_reading_safari(safari, monkeypatch):
    readers, _cache = safari
    monkeypatch.delenv("GEMINI_BROWSER_COOKIE_BROWSER")
    jar = {"__Secure-1PSID": "synthetic-edge"}
    readers.edge.return_value = [SimpleNamespace(name=k, value=v, domain=".google.com") for k, v in jar.items()]
    verify = MagicMock(return_value=BrowserCookieDiscovery(jar, "browser_edge"))
    monkeypatch.setattr(CookieManager, "_validate_browser_candidates", staticmethod(verify))
    manager = CookieManager(auto_refresh=False)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    ClientManager().ensure_browser_cookie()
    assert manager.get_cookie().source == "browser_edge"
    readers.chrome.assert_called_once()
    readers.edge.assert_called_once()
    readers.safari.assert_not_called()


@pytest.mark.parametrize("selected,source,browser,profile,cached_profile,accepted", [
    ("safari", "browser_chrome", "chrome", "", "", False),
    ("chrome", "browser_safari", "safari", "", "", False),
    ("", "browser_edge", None, "", "", True),
    ("", "browser_firefox", None, "", "", True),
    ("", "browser_safari", None, "", "", True),
    ("safari", "browser_safari", "chrome", "", "", False),
    ("safari", "browser_safari", None, "Default", "Default", False),
    ("", "browser_safari:Default", None, "", "Default", False),
    ("", "browser_safari", None, "Default", "Default", False),
    ("safari", "browser_safari", "safari", "", "", True),
    ("chrome", "browser_chrome:Profile 1", None, "Default", "Default", False),
    ("chrome", "browser_chrome:Default", None, "Default", "Profile 1", False),
    ("chrome", "browser_chrome:Default", None, "Default", "", True),
    ("chrome", "browser_chrome:Default", None, "Default", None, True),
    ("chrome", "browser_chrome", None, "Default", "Default", True),
    ("chrome", "browser_chrome:Default", None, "", "Profile 1", False),
    ("chrome", "browser_chrome:DEFAULT", None, "Default", "default", True),
])
def test_cli_and_client_manager_share_browser_cache_scope(
    safari, monkeypatch, selected, source, browser, profile, cached_profile, accepted,
):
    from src import cli

    _readers, cache = safari
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_BROWSER", selected)
    monkeypatch.setenv("GEMINI_BROWSER_COOKIE_PROFILE", profile)
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_session_cache_path", lambda: cache)
    payload = {"verified_at": time.time(), "source": source, "profile": cached_profile,
               "cookies": {"__Secure-1PSID": "synthetic-cache"}}
    if browser is not None:
        payload["browser"] = browser
    if cached_profile is None:
        payload.pop("profile")
    cache.write_text(json.dumps(payload))
    assert (client_manager._load_verified_browser_session_cache() is not None) is accepted
    assert (cli._restore_cli_browser_session() is not None) is accepted
    assert (os.environ.get("GEMINI_PSID") == "synthetic-cache") is accepted


def test_authentication_refresh_keeps_explicit_safari_selection(safari, monkeypatch):
    from gemini_webapi.constants import AccountStatus

    monkeypatch.setenv("GEMINI_PSID", "synthetic-bound")
    manager = CookieManager(auto_refresh=False)
    jar = {"__Secure-1PSID": "synthetic-bound", "__Secure-1PSIDTS": "synthetic-fresh"}
    discover = MagicMock(return_value=BrowserCookieDiscovery(jar, "browser_safari"))
    monkeypatch.setattr(manager, "discover_browser_cookies", discover)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)
    states = iter([AccountStatus.UNAUTHENTICATED, AccountStatus.AVAILABLE])
    client = SimpleNamespace(account_status=None, close=AsyncMock(), _cookies=MagicMock(), cookies={})

    async def initialize(**_kwargs):
        client.account_status = next(states)

    client.init = AsyncMock(side_effect=initialize)
    owner = ClientManager()
    owner._client = client
    import asyncio

    asyncio.run(owner.initialize())
    discover.assert_called_once_with(browser="safari", allow_fallback=False, expected_psid="synthetic-bound")
    assert manager.get_cookie().source == "browser_safari"
    assert client.init.await_count == 2


@pytest.mark.parametrize("browser_psid,env_drift,accepted", [
    ("synthetic-other", False, False),
    ("synthetic-bound", True, False),
    ("synthetic-bound", False, True),
])
def test_already_initialized_safari_refresh_keeps_original_account(
    safari, monkeypatch, browser_psid, env_drift, accepted,
):
    import asyncio
    from gemini_webapi.constants import AccountStatus

    readers, _cache = safari
    monkeypatch.setenv("GEMINI_PSID", "synthetic-bound")
    manager = CookieManager(auto_refresh=False)
    manager.update_cookie("synthetic-bound", source="browser_safari", notify=False)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: manager)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)
    jar = {"__Secure-1PSID": browser_psid}
    readers.safari.return_value = [SimpleNamespace(name=k, value=v, domain=".google.com") for k, v in jar.items()]

    def validate(_sources):
        if env_drift:
            os.environ["GEMINI_PSID"] = "synthetic-concurrent"
        return BrowserCookieDiscovery(jar, "browser_safari")

    verify = MagicMock(side_effect=validate)
    monkeypatch.setattr(CookieManager, "_validate_browser_candidates", staticmethod(verify))
    client = SimpleNamespace(account_status=AccountStatus.UNAUTHENTICATED, close=AsyncMock(),
                             _cookies=MagicMock(), cookies={"__Secure-1PSID": "synthetic-bound"})

    async def initialize(**_kwargs):
        client.account_status = AccountStatus.AVAILABLE

    client.init = AsyncMock(side_effect=initialize)
    owner = ClientManager()
    owner._client, owner._initialized = client, True
    # Make the former reset-and-rebind path observable without constructing an SDK client.
    monkeypatch.setattr(owner, "_create_client", lambda: setattr(owner, "_client", client))
    if accepted:
        async def concurrent_initialize():
            assert all(value is client for value in await asyncio.gather(*(owner.initialize() for _ in range(3))))

        asyncio.run(concurrent_initialize())
        assert owner._initialized and manager.get_cookie().psid == "synthetic-bound"
        assert client.init.await_count == 1
    else:
        with pytest.raises(client_manager.ClientAuthenticationRequired) as caught:
            asyncio.run(owner.initialize())
        assert caught.value.browser_auth_reason == "BROWSER_COOKIE_ACCOUNT_MISMATCH"
        assert not owner._initialized and manager.get_cookie().psid == "synthetic-bound"
    assert os.environ["GEMINI_PSID"] == ("synthetic-concurrent" if env_drift else "synthetic-bound")
    if browser_psid != "synthetic-bound":
        verify.assert_not_called()
