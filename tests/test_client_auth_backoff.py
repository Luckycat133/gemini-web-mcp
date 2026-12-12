"""Authentication failures share a retry gate without blocking fresh credentials."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from gemini_webapi.constants import AccountStatus
from gemini_webapi.exceptions import AuthError

from src import client_manager
from src.client_manager import ClientAuthenticationRequired, ClientManager
from src.cookie_manager import BrowserCookieDiscovery


def auth_fixture(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "bound-account")
    monkeypatch.setenv("GEMINI_PSIDTS", "old-token")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **kwargs: None)
    monkeypatch.setattr(client_manager, "_load_verified_browser_session_cache", lambda **kwargs: None)
    signature = [None]
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_signature", lambda: signature[0])
    cookies = MagicMock()
    cookies.get_cookie.return_value = SimpleNamespace(source="browser_chrome:Default")
    cookies.discover_browser_cookies.return_value = BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED")
    cookies.update_cookie.return_value = True
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cookies)
    client = MagicMock(account_status=AccountStatus.AVAILABLE)
    client.init = AsyncMock(side_effect=AuthError("synthetic expired credential"))
    client.close = AsyncMock()
    manager = ClientManager()
    manager._client = client
    return manager, client, cookies, signature


def test_auth_failure_is_shared_by_concurrent_and_later_requests_without_cache(monkeypatch):
    manager, client, cookies, _ = auth_fixture(monkeypatch)

    async def run():
        errors = await asyncio.gather(*(manager.initialize() for _ in range(4)), return_exceptions=True)
        assert all(isinstance(error, ClientAuthenticationRequired) for error in errors)
        for _ in range(5):
            with pytest.raises(ClientAuthenticationRequired) as caught:
                await manager.initialize()
            assert caught.value.auth_reason == "GEMINI_SESSION_UNVERIFIED"
            assert caught.value.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"

    asyncio.run(run())
    assert client.init.await_count == 1
    assert client.close.await_count == 1
    assert cookies.discover_browser_cookies.call_count == 1


def test_fresh_same_account_cache_bypasses_auth_retry_gate_immediately(monkeypatch):
    manager, client, cookies, signature = auth_fixture(monkeypatch)
    signature[0] = "expired-cache"
    manager._loaded_cache_sig = signature[0]
    fresh = {"__Secure-1PSID": "bound-account", "__Secure-1PSIDTS": "fresh-token"}

    async def run():
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()
        signature[0] = "fresh-cache"
        monkeypatch.setattr(client_manager, "_load_verified_browser_session_cache", lambda **kwargs: (fresh, "browser_chrome:Default"))
        client.init.side_effect = None
        assert await manager.initialize() is client
        assert await manager.initialize() is client

    asyncio.run(run())
    assert manager.auth_status_snapshot()["auth_status"] == "ready"
    assert client.cookies == fresh
    assert client.init.await_count == 2
    assert cookies.discover_browser_cookies.call_count == 1


def test_auth_retry_gate_expires_without_sliding_on_failed_callers(monkeypatch):
    manager, client, cookies, _ = auth_fixture(monkeypatch)
    clock = client_manager.time.monotonic
    offset = [0.0]
    monkeypatch.setattr(client_manager.time, "monotonic", lambda: clock() + offset[0])

    async def run():
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()
        for _ in range(3):
            offset[0] += 8
            with pytest.raises(ClientAuthenticationRequired):
                await manager.initialize()
        assert client.init.await_count == 1
        offset[0] += 7
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()

    asyncio.run(run())
    assert client.init.await_count == 2
    assert cookies.discover_browser_cookies.call_count == 2


def test_changed_account_cache_does_not_restore_or_publish_credentials(monkeypatch):
    manager, client, cookies, signature = auth_fixture(monkeypatch)

    async def run():
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()
        signature[0] = "different-account-cache"
        monkeypatch.setattr(client_manager, "_load_verified_browser_session_cache", lambda **kwargs: (
            {"__Secure-1PSID": "different-account"}, "browser_chrome:Default",
        ))
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()

    asyncio.run(run())
    cookies.update_cookie.assert_not_called()
    client._cookies.clear.assert_not_called()


def test_cache_arriving_during_failed_probe_is_not_treated_as_rejected(monkeypatch):
    manager, client, cookies, signature = auth_fixture(monkeypatch)
    fresh = {"__Secure-1PSID": "bound-account", "__Secure-1PSIDTS": "fresh-token"}

    def probe(**kwargs):
        signature[0] = "cache-published-during-probe"
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED")

    cookies.discover_browser_cookies.side_effect = probe

    async def run():
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()
        monkeypatch.setattr(client_manager, "_load_verified_browser_session_cache", lambda **kwargs: (fresh, "browser_chrome:Default"))
        client.init.side_effect = None
        assert await manager.initialize() is client

    asyncio.run(run())
    assert client.init.await_count == 2
    assert cookies.discover_browser_cookies.call_count == 1


def test_auth_failure_close_has_a_local_deadline(monkeypatch):
    manager, client, _, _ = auth_fixture(monkeypatch)
    close_started = []
    timeouts = []
    original_wait = client_manager.await_before_deadline

    async def close():
        close_started.append(True)
        await asyncio.Event().wait()

    async def bounded_wait(awaitable, *, timeout):
        timeouts.append(timeout)
        return await original_wait(awaitable, timeout=min(timeout, 0.1))

    client.close.side_effect = close
    monkeypatch.setattr(client_manager, "await_before_deadline", bounded_wait)

    async def run():
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()
        assert manager._init_task is None
        with pytest.raises(ClientAuthenticationRequired):
            await manager.initialize()

    asyncio.run(run())
    assert close_started == [True]
    assert timeouts[-1] == 5.0


def test_auth_failure_close_deadline_survives_suppressed_cancellation(monkeypatch):
    manager, client, _, _ = auth_fixture(monkeypatch)
    original_wait = asyncio.wait_for
    original_deadline = client_manager.await_before_deadline

    async def shortened_wait(awaitable, timeout):
        return await original_wait(awaitable, timeout=0.01 if timeout == 5.0 else timeout)

    async def shortened_deadline(awaitable, *, timeout):
        return await original_deadline(awaitable, timeout=0.01 if timeout == 5.0 else timeout)

    monkeypatch.setattr(asyncio, "wait_for", shortened_wait)
    monkeypatch.setattr(client_manager, "await_before_deadline", shortened_deadline)

    async def run():
        release, cancelled = asyncio.Event(), asyncio.Event()

        async def close():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        client.close.side_effect = close
        task = asyncio.create_task(manager.initialize())
        try:
            await cancelled.wait()
            done, _ = await asyncio.wait({task}, timeout=0.05)
            assert task in done, "authentication request stayed blocked by close suppressing cancellation"
            with pytest.raises(ClientAuthenticationRequired):
                await task
            assert manager._init_task is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

    asyncio.run(run())


def test_late_auth_failure_close_cannot_close_the_recovered_client(monkeypatch):
    manager, old_client, _, signature = auth_fixture(monkeypatch)
    original_deadline = client_manager.await_before_deadline
    replacement = MagicMock(account_status=AccountStatus.AVAILABLE)
    replacement._running = True
    replacement.init = AsyncMock()
    monkeypatch.setattr(manager, "_create_client", lambda: setattr(manager, "_client", replacement))

    async def shortened_deadline(awaitable, *, timeout):
        return await original_deadline(awaitable, timeout=0.01 if timeout == 5.0 else timeout)

    monkeypatch.setattr(client_manager, "await_before_deadline", shortened_deadline)

    async def run():
        release, closed = asyncio.Event(), asyncio.Event()

        async def close():
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            old_client._running = False
            closed.set()

        old_client.close.side_effect = close
        try:
            with pytest.raises(ClientAuthenticationRequired):
                await manager.initialize()
            with pytest.raises(ClientAuthenticationRequired):
                await manager.initialize()
            assert old_client.close.await_count == 1  # The retry gate survives isolation.
            signature[0] = "new-verified-cache"
            old_client.init.side_effect = None
            assert await manager.initialize() is replacement
        finally:
            release.set()
            await closed.wait()
        assert manager._client is replacement and replacement._running

    asyncio.run(run())


def test_automatic_auth_refresh_does_not_reset_an_unchanged_failure_gate(monkeypatch):
    from src import client_wrapper
    from src.services.resilience import try_auto_refresh_auth

    manager, _, _, _ = auth_fixture(monkeypatch)
    reset = AsyncMock()
    ensure = MagicMock(side_effect=RuntimeError("browser access is still denied"))
    monkeypatch.setattr(client_wrapper, "_client_manager", manager)
    monkeypatch.setattr(client_wrapper, "reset_client_async", reset)
    monkeypatch.setattr(client_wrapper, "ensure_web_cookie", ensure)

    async def run():
        with pytest.raises(ClientAuthenticationRequired) as caught:
            await manager.initialize()
        assert not await try_auto_refresh_auth(caught.value)

    asyncio.run(run())
    reset.assert_not_awaited()
    ensure.assert_not_called()
