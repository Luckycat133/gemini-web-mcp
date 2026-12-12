"""The permission-owning helper runs only for requested same-account recovery."""
import asyncio
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import client_manager
from src.services import browser_cookie_refresh as refresh


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path = tmp_path / "cache.json"
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: path)
    monkeypatch.setattr(refresh, "_installed_on_demand_helper", lambda: True)
    old = {"__Secure-1PSID": "bound", "__Secure-1PSIDTS": "old"}
    new = {**old, "__Secure-1PSIDTS": "fresh"}
    source = "browser_chrome:Default"
    assert client_manager._save_verified_browser_session_cache(old, source)
    receipt = tmp_path / ".local/state/gemini-web-mcp/cookie-refresh/status.json"

    def publish(cookies=new):
        assert client_manager._save_verified_browser_session_cache(cookies, source)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({"ok": True, "verified": True, "mode": "once"}))

    return old, new, source, receipt, publish


def test_one_shot_refresh_requires_a_new_same_account_snapshot(monkeypatch, state):
    _, new, source, _, publish = state

    async def start():
        publish()
        return True

    kick = AsyncMock(side_effect=start)
    monkeypatch.setattr(refresh, "_kickstart_helper", kick)
    result = asyncio.run(refresh.refresh_browser_cookies_on_demand("bound"))
    assert result and result.cookies == new and result.source == source
    assert result.signature == client_manager._verified_browser_session_cache_signature()
    kick.assert_awaited_once()


def test_old_success_receipt_does_not_establish_recovery(monkeypatch, state):
    _, _, _, receipt, _ = state
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"ok":true,"verified":true,"mode":"once"}')
    clock = iter([0.0, 0.0, 0.0, 96.0])
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: next(clock, 96.0)))
    kick = AsyncMock(return_value=True)
    monkeypatch.setattr(refresh, "_kickstart_helper", kick)
    assert asyncio.run(refresh.refresh_browser_cookies_on_demand("bound")) is None
    kick.assert_awaited_once()


def test_new_failure_receipt_finishes_without_destroying_cache(monkeypatch, state):
    old, _, source, receipt, _ = state

    async def start():
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text('{"ok":false,"verified":false,"mode":"once","error":"BROWSER_COOKIE_ACCESS_DENIED"}')
        return True

    monkeypatch.setattr(refresh, "_kickstart_helper", AsyncMock(side_effect=start))
    assert asyncio.run(refresh.refresh_browser_cookies_on_demand("bound")) is None
    assert client_manager._load_verified_browser_session_cache() == (old, source)


def test_account_change_during_helper_is_rejected(monkeypatch, state):
    old, new, _, _, publish = state

    async def start():
        publish({**new, "__Secure-1PSID": "another-account"})
        return True

    monkeypatch.setattr(refresh, "_kickstart_helper", AsyncMock(side_effect=start))
    assert asyncio.run(refresh.refresh_browser_cookies_on_demand(old["__Secure-1PSID"])) is None


def test_wrong_account_never_starts_helper(monkeypatch, state):
    kick = AsyncMock()
    monkeypatch.setattr(refresh, "_kickstart_helper", kick)
    assert asyncio.run(refresh.refresh_browser_cookies_on_demand("another-account")) is None
    kick.assert_not_called()


def test_concurrent_refreshes_join_one_cross_process_request_lock(monkeypatch, state):
    _, new, _, _, publish = state

    async def start():
        await asyncio.sleep(0.02)
        publish()
        return True

    kick = AsyncMock(side_effect=start)
    monkeypatch.setattr(refresh, "_kickstart_helper", kick)

    async def run():
        return await asyncio.gather(*(refresh.refresh_browser_cookies_on_demand("bound") for _ in range(3)))

    assert all(result and result.cookies == new for result in asyncio.run(run()))
    kick.assert_awaited_once()


def test_concurrent_waiters_share_one_failed_refresh(monkeypatch, state):
    _, _, _, receipt, _ = state

    async def start():
        await asyncio.sleep(0.02)
        receipt.write_text('{"ok":false,"verified":false,"mode":"once","error":"BROWSER_COOKIE_ACCESS_DENIED"}')
        return True

    kick = AsyncMock(side_effect=start)
    monkeypatch.setattr(refresh, "_kickstart_helper", kick)

    async def run():
        return await asyncio.gather(*(refresh.refresh_browser_cookies_on_demand("bound") for _ in range(3)))

    assert asyncio.run(run()) == [None, None, None]
    kick.assert_awaited_once()


def test_waiter_arriving_after_failure_receipt_joins_existing_attempt(monkeypatch, state):
    _, _, _, receipt, _ = state

    async def run():
        published, release = asyncio.Event(), asyncio.Event()

        async def start():
            receipt.write_text('{"ok":false,"verified":false,"mode":"once"}')
            published.set()
            await release.wait()
            return True

        kick = AsyncMock(side_effect=start)
        monkeypatch.setattr(refresh, "_kickstart_helper", kick)
        first = asyncio.create_task(refresh.refresh_browser_cookies_on_demand("bound"))
        await published.wait()
        second = asyncio.create_task(refresh.refresh_browser_cookies_on_demand("bound"))
        await asyncio.sleep(0.02)
        release.set()
        assert await asyncio.gather(first, second) == [None, None]
        kick.assert_awaited_once()

    asyncio.run(run())


def test_cancelled_observer_does_not_stop_helper_and_releases_request_lock(monkeypatch, state):
    _, _, _, receipt, publish = state
    started = asyncio.Event()

    async def start():
        started.set()
        return True

    monkeypatch.setattr(refresh, "_kickstart_helper", AsyncMock(side_effect=start))

    async def run():
        task = asyncio.create_task(refresh.refresh_browser_cookies_on_demand("bound"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The helper is independent and can still publish its accepted result.
        publish()

    asyncio.run(run())
    assert receipt.is_file()
    import fcntl
    import os
    fd = os.open(receipt.parent / "request.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_only_configured_one_shot_job_is_eligible(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(refresh.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    app = tmp_path / "Applications/Gemini Cookie Refresh.app"
    app.mkdir(parents=True)
    agent = tmp_path / "Library/LaunchAgents" / f"{refresh.LABEL}.plist"
    agent.parent.mkdir(parents=True)
    args = ["/usr/bin/open", "-g", "-W", str(app), "--args", "--once"]
    payload = {"Label": refresh.LABEL, "ProgramArguments": args, "KeepAlive": False}
    agent.write_bytes(plistlib.dumps(payload))
    assert refresh._installed_on_demand_helper()
    with refresh.without_browser_cookie_refresh():
        assert not refresh._installed_on_demand_helper()
    assert refresh._installed_on_demand_helper()
    payload["StartInterval"] = 300
    agent.write_bytes(plistlib.dumps(payload))
    assert not refresh._installed_on_demand_helper()
