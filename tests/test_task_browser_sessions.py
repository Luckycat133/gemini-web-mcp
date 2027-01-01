"""Process-local Task browser reuse without live connections."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from src.services import task_browser_sessions as sessions


def observed(*, chat='c_fixture', rid='r_fixture', candidate='rc_fixture', vm='projects/p', nonce='nonce'):
    fields = [None] * 12
    fields[4], fields[5], fields[11] = vm, 'private-host', nonce
    response = [None] * 13
    response[0], response[12] = candidate, [{'62': fields}]
    response[1] = ['PRIVATE RESPONSE CONTENT']
    return {'chat_id': chat, 'response_id': rid, 'candidate_id': candidate, 'candidate': response}


@pytest.fixture
def harness(monkeypatch):
    state = {'account': 'synthetic-account', 'entered': 0, 'closed': 0, 'snapshots': []}
    monkeypatch.setattr(sessions, 'current_account_key', lambda: state['account'])
    @asynccontextmanager
    async def connection(client, value):
        state['entered'] += 1
        state['snapshots'].append(str(value))
        try:
            yield object()
        finally:
            state['closed'] += 1
    monkeypatch.setattr(sessions, 'task_browser_connection', connection)
    return state


def test_same_key_reuses_session_and_discards_response(harness):
    async def run():
        client = object()
        async with sessions.pooled_task_browser_connection(client, observed()) as first:
            pass
        async with sessions.pooled_task_browser_connection(client, observed(nonce='refreshed')) as second:
            assert first is second
        assert harness['entered'] == 1 and harness['closed'] == 0
        assert 'PRIVATE RESPONSE CONTENT' not in harness['snapshots'][0]
        await sessions.close_task_browser_sessions()
        assert harness['closed'] == 1
    asyncio.run(run())


@pytest.mark.parametrize('change', ['vm', 'rid', 'client', 'account', 'candidate'])
def test_different_identity_never_reuses(harness, change):
    async def run():
        client = object()
        async with sessions.pooled_task_browser_connection(client, observed()) as first:
            pass
        next_client = object() if change == 'client' else client
        if change == 'account':
            harness['account'] = 'other-account'
        options = {'vm': 'projects/other'} if change == 'vm' else {'rid': 'r_other'} if change == 'rid' else {'candidate': 'rc_other'} if change == 'candidate' else {}
        async with sessions.pooled_task_browser_connection(next_client, observed(**options)) as second:
            assert first is not second
        assert harness['entered'] == 2
        await sessions.close_task_browser_sessions()
    asyncio.run(run())


def test_borrowers_serialize_and_error_invalidates(harness):
    async def run():
        client = object()
        first_entered, release = asyncio.Event(), asyncio.Event()
        order = []
        async def first():
            async with sessions.pooled_task_browser_connection(client, observed()):
                order.append('first')
                first_entered.set()
                await release.wait()
        async def second():
            await first_entered.wait()
            async with sessions.pooled_task_browser_connection(client, observed()):
                order.append('second')
        a, b = asyncio.create_task(first()), asyncio.create_task(second())
        await first_entered.wait()
        await asyncio.sleep(0)
        assert order == ['first']
        release.set()
        await asyncio.gather(a, b)
        assert order == ['first', 'second'] and harness['entered'] == 1
        with pytest.raises(RuntimeError):
            async with sessions.pooled_task_browser_connection(client, observed()):
                raise RuntimeError('synthetic')
        assert harness['closed'] == 1
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        assert harness['entered'] == 2
        await sessions.close_task_browser_sessions()
    asyncio.run(run())


def test_idle_timeout_closes_and_reopens(harness, monkeypatch):
    monkeypatch.setattr(sessions, 'IDLE_TTL_SECONDS', 0.01)
    async def run():
        client = object()
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        await asyncio.sleep(0.05)
        assert harness['closed'] == 1
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        assert harness['entered'] == 2
        await sessions.close_task_browser_sessions()
    asyncio.run(run())


def test_all_busy_rejected_and_shutdown_waits_for_borrow_exit(harness):
    async def run():
        client = object()
        gate, entered = asyncio.Event(), asyncio.Event()
        count = 0
        async def worker(i):
            nonlocal count
            async with sessions.pooled_task_browser_connection(client, observed(rid=f'r_{i}')):
                count += 1
                if count == 4:
                    entered.set()
                await gate.wait()
        tasks = [asyncio.create_task(worker(i)) for i in range(4)]
        await entered.wait()
        with pytest.raises(RuntimeError):
            async with sessions.pooled_task_browser_connection(client, observed(rid='r_extra')):
                pass
        await sessions.close_task_browser_sessions()
        assert harness['closed'] == 0
        gate.set()
        await asyncio.gather(*tasks)
        assert harness['closed'] == 4
    asyncio.run(run())


def test_account_switch_inside_borrow_invalidates(harness):
    async def run():
        with pytest.raises(ValueError):
            async with sessions.pooled_task_browser_connection(object(), observed()):
                harness['account'] = 'other-account'
        assert harness['closed'] == 1
        await sessions.close_task_browser_sessions()
    asyncio.run(run())


def test_event_loop_isolation(harness):
    client = object()
    async def run():
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        await sessions.close_task_browser_sessions()
    asyncio.run(run())
    asyncio.run(run())
    assert harness['entered'] == 2 and harness['closed'] == 2


def test_shutdown_prevents_new_borrow_until_active_owner_has_retired(harness):
    async def run():
        client = object()
        async with sessions.pooled_task_browser_connection(client, observed()):
            await sessions.close_task_browser_sessions()
            with pytest.raises(RuntimeError):
                async with sessions.pooled_task_browser_connection(client, observed()):
                    raise AssertionError("closing pool admitted another viewer")
            assert harness["entered"] == 1 and harness["closed"] == 0
        assert harness["closed"] == 1
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        assert harness["entered"] == 2
        await sessions.close_task_browser_sessions()

    asyncio.run(run())


def test_slow_eviction_cannot_open_another_viewer_before_the_old_slot_closes(harness, monkeypatch):
    monkeypatch.setattr(sessions, "MAX_CONNECTIONS", 1)

    async def run():
        client = object()
        closing, release = asyncio.Event(), asyncio.Event()
        events = []

        @asynccontextmanager
        async def connection(_client, value):
            rid = value["response_id"]
            events.append(("enter", rid))
            try:
                yield object()
            finally:
                if rid == "r_old":
                    closing.set()
                    await release.wait()
                events.append(("close", rid))

        monkeypatch.setattr(sessions, "task_browser_connection", connection)
        async with sessions.pooled_task_browser_connection(client, observed(rid="r_old")):
            pass

        async def caller(rid):
            try:
                async with sessions.pooled_task_browser_connection(client, observed(rid=rid)):
                    pass
            except RuntimeError:
                pass

        second = asyncio.create_task(caller("r_new"))
        await closing.wait()
        contender = asyncio.create_task(caller("r_new"))
        await asyncio.sleep(0.01)
        entered_while_closing = ("enter", "r_new") in events
        release.set()
        await asyncio.gather(second, contender)
        await sessions.close_task_browser_sessions()
        assert not entered_while_closing
        assert events.index(("close", "r_old")) < events.index(("enter", "r_new"))

    asyncio.run(run())


def test_cancel_resistant_close_is_bounded_and_does_not_release_slot_early(harness, monkeypatch):
    monkeypatch.setattr(sessions, "_CLOSE_TIMEOUT", 0.02)

    async def run():
        client = object()
        close_started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        entries = []

        @asynccontextmanager
        async def connection(_client, value):
            entries.append(value["response_id"])
            try:
                yield object()
            finally:
                close_started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                closed.set()

        monkeypatch.setattr(sessions, "task_browser_connection", connection)
        async with sessions.pooled_task_browser_connection(client, observed()):
            pass
        shutdown = asyncio.create_task(sessions.close_task_browser_sessions())
        await close_started.wait()
        done, _ = await asyncio.wait({shutdown}, timeout=0.1)
        bounded = shutdown in done
        if not bounded:
            release.set()
            await shutdown
        else:
            with pytest.raises(RuntimeError):
                async with sessions.pooled_task_browser_connection(client, observed()):
                    raise AssertionError("viewer reopened before old close ended")
            release.set()
            await asyncio.wait_for(closed.wait(), 1)
            await asyncio.sleep(0.01)
        assert bounded and entries == ["r_fixture"]

    asyncio.run(run())


def test_cancelled_queued_borrow_does_not_invalidate_healthy_active_viewer(harness):
    async def run():
        client = object()
        async with sessions.pooled_task_browser_connection(client, observed()) as first:
            entered = asyncio.Event()
            async def queued():
                entered.set()
                async with sessions.pooled_task_browser_connection(client, observed()):
                    raise AssertionError("cancelled waiter entered")
            waiter = asyncio.create_task(queued())
            await entered.wait()
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        async with sessions.pooled_task_browser_connection(client, observed()) as reused:
            assert reused is first
        assert harness["entered"] == 1 and harness["closed"] == 0
        await sessions.close_task_browser_sessions()

    asyncio.run(run())


def test_cancel_resistant_late_open_is_retired_without_yielding_or_reopening(harness, monkeypatch):
    monkeypatch.setattr(sessions, "_CONNECT_TIMEOUT", 0.02)
    monkeypatch.setattr(sessions, "_CLOSE_TIMEOUT", 0.02)

    async def run():
        client = object()
        started, cancelled, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
        entered = []

        @asynccontextmanager
        async def connection(_client, value):
            entered.append(value["response_id"])
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            try:
                yield object()
            finally:
                closed.set()

        monkeypatch.setattr(sessions, "task_browser_connection", connection)
        async def borrow():
            with pytest.raises(TimeoutError):
                async with sessions.pooled_task_browser_connection(client, observed()):
                    raise AssertionError("late viewer was yielded")
        task = asyncio.create_task(borrow())
        await started.wait()
        await asyncio.wait_for(cancelled.wait(), 1)
        done, _ = await asyncio.wait({task}, timeout=0.1)
        bounded = task in done
        if not bounded:
            release.set()
            await task
        else:
            await task
            assert not closed.is_set()
            with pytest.raises(RuntimeError):
                async with sessions.pooled_task_browser_connection(client, observed()):
                    raise AssertionError("another viewer opened before the late one retired")
            release.set()
            await asyncio.wait_for(closed.wait(), 1)
            await asyncio.sleep(0.01)
        await sessions.close_task_browser_sessions()
        assert bounded and entered == ["r_fixture"]

    asyncio.run(run())
