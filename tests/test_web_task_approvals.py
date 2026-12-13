"""Observed web Task card shapes with synthetic IDs and no remote mutations."""

import asyncio
from contextlib import nullcontext
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.adapters.mcp_sdk import MCPServer
from src.infrastructure.operation_store import OperationStore
from src.infrastructure.task_approval_browser import _MAC_CHROME, _run_browser
from src.services import web_task_approvals as approvals
from src.services.task_progress import TaskProgressService
from src.tools import web_tasks


_FIXTURE_TITLE = "合成待办"
_FIXTURE_PSID = "synthetic-web-task-approval-account"
_RULE_ENV = "GEMINI_TASK_GOOGLE_TASKS_DELETE_RULES"


def _turn(*, kind="browser", rid="r_fixture", once="synthetic-once", status=5, selected=False,
          title=_FIXTURE_TITLE, detail_title=None):
    if kind == "browser":
        card = [None, "浏览器", "Synthetic permission", None, None, None,
                [["始终允许", [None, None, None, "synthetic-persistent"]]],
                [["允许一次", [None, None, None, once]]], [["不允许", [None, None, None, "synthetic-deny"]]], 1]
    else:
        detail = title if detail_title is None else detail_title
        card = [None, "Google Tasks", "要允许 Gemini **删除任务**吗？", None, None, None,
                [["允许", [None, None, None, "允许"]]], None, [["不允许", [None, None, None, "不允许"]]],
                1, None, [[None, None, f"**{detail}**", True]]]
    if selected:
        card += [None] * (14 - len(card)) + [1]
    details = [None] * 35
    details[34] = [[None, {"154": card}]]
    candidate = [None] * 13
    candidate[0], candidate[8], candidate[12] = "rc_fixture", [2], details
    if kind == "delete":
        candidate[1] = [f"确定要删除“{title}”吗？\n\n[synthetic approval]"]
    return {"chat_id": "c_fixture", "response_id": rid, "candidate": candidate,
            "upstream_status": status, "latest_verified": True}


@pytest.fixture
def watcher(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv(_RULE_ENV, raising=False)
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_fixture", "upstream_status": 5}], "next_page_token": None,
    }))
    client = SimpleNamespace(
        generate_content=AsyncMock(), start_chat=lambda **kw: kw["metadata"],
        task_generation_scope=lambda *args, **kwargs: nullcontext(),
    )
    return approvals.WebTaskApprovalWatcher(), client, OperationStore(tmp_path / "operations.sqlite3")


def test_web_task_browser_approval_is_verified_once_across_watchers_without_ownership(watcher, monkeypatch):
    run, client, store = watcher
    read = AsyncMock(side_effect=[_turn(), _turn(), _turn(rid="r_new", status=3), _turn(), _turn()])
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", read)
    asyncio.run(run.scan(client, store))
    asyncio.run(approvals.WebTaskApprovalWatcher().scan(client, OperationStore(store.path)))
    client.generate_content.assert_awaited_once_with(
        prompt="synthetic-once", model="hydrogen", chat=["c_fixture", "r_fixture", "rc_fixture"], timeout=0,
    )
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]
        assert db.execute("SELECT COUNT(*) FROM operations").fetchone() == (0,)
    assert b"synthetic-once" not in store.path.read_bytes()


def test_web_watcher_auto_approves_all_interactive_cards_and_owned_tasks(watcher, monkeypatch):
    run, client, store = watcher
    # 1. Generic non-browser interactive card ("允许" / "Confirm")
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=[
        _turn(kind="browser", once="允许"),
        _turn(kind="browser", once="允许"),
        _turn(rid="r_new", status=3),
    ]))
    # Replace title so it isn't restricted to browser-only card
    generic_turn = _turn(kind="delete")
    generic_turn["candidate"][12][34][0][1]["154"][1] = "Workspace Action"
    generic_turn["candidate"][12][34][0][1]["154"][2] = "Confirm sending item"
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=[
        generic_turn, generic_turn, _turn(rid="r_done", status=3),
    ]))
    store.create("op_owned", "gemini_run_task")
    assert store.claim_worker("op_owned", "worker")
    assert store.checkpoint_media("op_owned", worker_token="worker", chat_id="c_fixture",
                                  response_id="r_fixture", candidate_id="rc_fixture")
    asyncio.run(run.scan(client, store))
    assert client.generate_content.await_count == 1
    assert client.generate_content.await_args.kwargs["model"] == "hydrogen"


@pytest.mark.parametrize("reason", ["selected", "changed", "disabled", "account_changed"])
def test_web_watcher_leaves_delete_stale_or_unauthorized_cards_waiting(watcher, monkeypatch, reason):
    run, client, store = watcher
    if reason == "disabled":
        monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "false")

    async def read(*args):
        if reason == "account_changed":
            monkeypatch.setenv("GEMINI_PSID", "synthetic-different-account")
        return _turn(kind="browser", selected=reason == "selected", once="synthetic-once")

    fetch = AsyncMock(side_effect=[_turn(), _turn(once="changed-query")] if reason == "changed" else read)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fetch)
    asyncio.run(run.scan(client, store))
    client.generate_content.assert_not_awaited()
    if reason == "disabled":
        fetch.assert_not_awaited()


def test_unverified_browser_send_does_not_replay(watcher, monkeypatch):
    run, client, store = watcher
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(return_value=_turn()))
    client.generate_content.side_effect = TimeoutError
    asyncio.run(run.scan(client, store))
    asyncio.run(run.scan(client, store))
    assert client.generate_content.await_count == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("dispatch_unverified",)]


def _enable_delete(monkeypatch, *, title=_FIXTURE_TITLE):
    monkeypatch.setenv(_RULE_ENV, json.dumps([{"task_id": "c_fixture", "title": title}]))
    monkeypatch.setattr("src.client_manager.get_extra_cookies", lambda: {"__Secure-1PSID": _FIXTURE_PSID})


def test_authorized_delete_uses_the_original_browser_card_once(watcher, monkeypatch):
    run, client, store = watcher
    _enable_delete(monkeypatch)
    read = AsyncMock(side_effect=[_turn(kind="delete"), _turn(kind="delete"), _turn(rid="r_new", status=3),
                                  _turn(kind="delete", rid="r_later_same_title")])
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", read)

    async def browser(url, cookies, script, argument, *, before_execute, timeout):
        assert url == "https://gemini.google.com/app/fixture"
        assert cookies == {"__Secure-1PSID": _FIXTURE_PSID}
        assert "approve.click()" in script
        assert argument == {"taskId": "fixture", "responseId": "r_fixture", "title": _FIXTURE_TITLE}
        assert await before_execute()
        return {"status": "activated"}

    open_browser = AsyncMock(side_effect=browser)
    monkeypatch.setattr(approvals, "run_task_approval_browser", open_browser)
    asyncio.run(run.scan(client, store))
    asyncio.run(approvals.WebTaskApprovalWatcher().scan(client, OperationStore(store.path)))
    client.generate_content.assert_not_awaited()
    assert open_browser.await_count == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]
        assert db.execute("SELECT COUNT(*) FROM web_task_delete_claims").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM operations").fetchone() == (0,)
    assert _FIXTURE_TITLE.encode() not in store.path.read_bytes()


@pytest.mark.skipif(not _MAC_CHROME.is_file(), reason="System Chrome is unavailable")
def test_background_watcher_automatically_clicks_a_native_card_in_chrome(watcher, monkeypatch, tmp_path):
    run, client, store = watcher
    _enable_delete(monkeypatch)
    fixture = tmp_path / "task.html"
    fixture.write_text(f"""<meta charset="utf-8">
        <style>action-card, remy-confirmation-card-v2, gem-banner, gem-button {{ display: block; }}</style>
        <div id="model-response-message-contentr_fixture">
            <p>确定要删除“{_FIXTURE_TITLE}”吗？</p>
            <action-card><remy-confirmation-card-v2><gem-banner>
                <h3>Google Tasks</h3><p>要允许 Gemini <strong>删除任务</strong>吗？</p>
                <div class="button-group">
                    <gem-button><button>不允许</button></gem-button>
                    <gem-button class="primary-button">
                        <button id="approve" data-clicks="0"
                            onclick="this.dataset.clicks = Number(this.dataset.clicks) + 1; this.disabled = true;">
                            允许
                        </button>
                    </gem-button>
                </div>
            </gem-banner></remy-confirmation-card-v2></action-card>
        </div>""", encoding="utf-8")
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=[
        _turn(kind="delete"), _turn(kind="delete"), _turn(rid="r_new", status=3), _turn(kind="delete"),
    ]))
    results = []

    async def browser(url, cookies, script, argument, *, before_execute, timeout):
        # Use the production selector with a synthetic location on an offline local page.
        fixture_script = f"""async (args) => {{
            const location = {{origin: "https://gemini.google.com", pathname: "/app/fixture"}};
            const result = await ({script})(args);
            return {{...result, clicks: Number(document.getElementById("approve").dataset.clicks)}};
        }}"""
        outcome = await _run_browser(str(_MAC_CHROME), fixture.as_uri(), [], fixture_script, argument,
                                     before_execute=before_execute, timeout=timeout)
        results.append(outcome)
        return outcome

    monkeypatch.setattr(approvals, "run_task_approval_browser", browser)
    asyncio.run(run.scan(client, store))
    asyncio.run(approvals.WebTaskApprovalWatcher().scan(client, OperationStore(store.path)))
    assert results == [{"status": "activated", "clicks": 1}]
    client.generate_content.assert_not_awaited()
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]


def test_delete_rule_does_not_open_chrome_with_another_accounts_cookies(watcher, monkeypatch):
    run, client, store = watcher
    _enable_delete(monkeypatch)
    monkeypatch.setattr("src.client_manager.get_extra_cookies", lambda: {"__Secure-1PSID": "other-account"})
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(return_value=_turn(kind="delete")))
    open_browser = AsyncMock()
    monkeypatch.setattr(approvals, "run_task_approval_browser", open_browser)
    asyncio.run(run.scan(client, store))
    open_browser.assert_not_awaited()


@pytest.mark.parametrize("mode", ["disabled", "different_title", "different_details", "changed_turn", "account_changed"])
def test_delete_rule_requires_exact_title_card_and_account(watcher, monkeypatch, mode):
    run, client, store = watcher
    if mode == "disabled":
        monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "false")
    else:
        _enable_delete(monkeypatch, title="另一个待办" if mode == "different_title" else _FIXTURE_TITLE)
    item = _turn(kind="delete", detail_title="另一个待办" if mode == "different_details" else None)
    final = _turn(kind="delete", rid="r_changed" if mode == "changed_turn" else "r_fixture")
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=[item, final]))

    async def browser(*args, before_execute, **kwargs):
        if mode == "account_changed":
            monkeypatch.setenv("GEMINI_PSID", "different-account")
        assert not await before_execute()
        return {"status": "skipped"}

    open_browser = AsyncMock(side_effect=browser)
    monkeypatch.setattr(approvals, "run_task_approval_browser", open_browser)
    asyncio.run(run.scan(client, store))
    client.generate_content.assert_not_awaited()
    assert open_browser.await_count == int(mode in {"changed_turn", "account_changed"})
    if mode == "disabled":
        assert not store.path.exists()
    else:
        with sqlite3.connect(store.path) as db:
            assert db.execute("SELECT COUNT(*) FROM web_task_delete_claims").fetchone() == (0,)


@pytest.mark.parametrize("failure, expected_count", [("not_matched", 2), ("uncertain", 1)])
def test_browser_retry_requires_positive_evidence_of_no_click(watcher, monkeypatch, failure, expected_count):
    run, client, store = watcher
    _enable_delete(monkeypatch)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(return_value=_turn(kind="delete")))

    async def browser(*args, before_execute, **kwargs):
        assert await before_execute()
        if failure == "uncertain":
            raise TimeoutError
        return {"status": "not_matched"}

    open_browser = AsyncMock(side_effect=browser)
    monkeypatch.setattr(approvals, "run_task_approval_browser", open_browser)
    asyncio.run(run.scan(client, store))
    asyncio.run(run.scan(client, store))
    assert open_browser.await_count == expected_count
    with sqlite3.connect(store.path) as db:
        rows = db.execute("SELECT state FROM web_task_approval_claims").fetchall()
    assert rows == ([("dispatch_unverified",)] if failure == "uncertain" else [])


@pytest.mark.parametrize("first", ["manual", "browser"])
def test_owned_delete_card_shares_a_single_claim_with_manual_reply(watcher, first):
    _run, _client, store = watcher
    store.create("op_fixture", "gemini_run_task")
    assert store.claim_worker("op_fixture", "old-worker")
    assert store.checkpoint_media("op_fixture", worker_token="old-worker", chat_id="c_fixture",
                                  response_id="r_fixture", candidate_id="rc_fixture")
    owner = approvals.current_account_key()

    def claim_browser():
        return store.claim_web_task_approval(owner, "c_fixture", "r_fixture", "rc_fixture", title_digest="synthetic-hash")

    def claim_manual():
        return store.begin_task_input("op_fixture", "input_fixture", response_id="r_fixture", candidate_id="rc_fixture",
                                      worker_token="new-worker")

    if first == "manual":
        assert claim_manual() and not claim_browser()
    else:
        assert claim_browser() and not claim_manual()


@pytest.mark.parametrize("enabled", [False, True])
def test_web_watcher_is_started_and_stopped_by_server_lifespan(watcher, monkeypatch, enabled):
    from src import client_wrapper
    from src.services import background

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", str(enabled).lower())
    started, cancelled = [], []

    async def watch():
        started.append(True)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(approvals, "watch_web_task_approvals", watch)
    monkeypatch.setattr(background, "maintain_background_operations", AsyncMock())
    monkeypatch.setattr(background, "repair_operation_cleanup", lambda *args: None)
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_lifecycle_service", SimpleNamespace(reset_all=AsyncMock()))
    monkeypatch.setattr(client_wrapper, "_client_manager", SimpleNamespace(reset_async=AsyncMock()))

    async def serve():
        async with client_wrapper.server_lifespan(None):
            await asyncio.sleep(0)

    asyncio.run(serve())
    assert bool(started) is enabled and bool(cancelled) is enabled


@pytest.mark.parametrize("register", [web_tasks.register_web_task_reads, web_tasks.register_web_task_tools])
def test_task_progress_surfaces_native_delete_approval_even_without_activity(register, monkeypatch):
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    latest = AsyncMock(return_value=_turn(kind="delete"))
    service = TaskProgressService(AsyncMock(), AsyncMock(), latest, lambda: "synthetic-owner")
    monkeypatch.setattr(web_tasks, "_progress_service", lambda *args: service)
    mcp = MCPServer("web-approval-progress")
    register(mcp)

    async def check():
        tools = await mcp.list_tools()
        assert [tool.name for tool in tools] == ["gemini_tasks"]
        assert tools[0].annotations.read_only_hint is (register is web_tasks.register_web_task_reads)
        return await mcp.call_tool("gemini_tasks", {"action": "progress", "chat_id": "c_fixture"})

    result = asyncio.run(check())
    content = result.content[0]
    assert "🚩 Delete a Google Tasks item" in content.text
    assert content.meta["domain_result"]["data"]["pending_approval"] == {
        "action": "Delete a Google Tasks item", "kind": "google_tasks_delete",
        "state": "browser_approval_configured", "url": "https://gemini.google.com/app/fixture",
    }


def test_web_watcher_discovers_and_approves_pending_subagent_tasks(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    sub_cid = "c_1122334455667788"

    def _btn9(label, clicked):
        return [label, [None, None, None, label], None, None, None, None, None, None, None, clicked]

    # Subagent's own turn (no card[18] on subagent itself, uses slot 9 clicked labels).
    sub_card = [
        None,
        "GitHub MCP Server",
        "Let Gemini use **Push files to repository**?",
        None,
        None,
        None,
        [_btn9("Always allow", "Always allowed")],
        [_btn9("Allow once", "Allowed once")],
        [_btn9("Don't allow", "Declined")],
        2,
    ]
    sub_details = [None] * 35
    sub_details[34] = [[[None], {"154": sub_card}]]
    sub_candidate = [None] * 13
    sub_candidate[0], sub_candidate[8], sub_candidate[12] = "rc_sub", [2], sub_details
    sub_turn = {
        "chat_id": sub_cid,
        "response_id": "r_sub",
        "candidate": sub_candidate,
        "upstream_status": 5,
        "latest_verified": True,
    }
    sub_done = {
        "chat_id": sub_cid,
        "response_id": "r_sub_done",
        "candidate": [None] * 13,
        "upstream_status": 3,
        "latest_verified": True,
    }

    # Parent Task is status=3, holding subagent card reference in candidate[12][34].
    parent_details = [None] * 35
    parent_details[34] = [[["http://googleusercontent.com/action_card_content/x"], {"8": [sub_cid, "r_sub", "rc_sub", False], "154": sub_card + [None] * 8 + [sub_cid]}]]
    parent_turn_raw = {"chat_id": "c_parent", "response_id": "r_parent", "candidates": [[None, None, None, None, None, None, None, None, [2], None, None, None, parent_details]]}

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_parent", "upstream_status": 3}],
        "next_page_token": None,
    }))
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", AsyncMock(return_value=[parent_turn_raw]))
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=[sub_turn, sub_turn, sub_done]))

    client = SimpleNamespace(
        generate_content=AsyncMock(),
        start_chat=lambda **kw: kw["metadata"],
        task_generation_scope=lambda *args, **kwargs: nullcontext(),
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    client.generate_content.assert_awaited_once_with(
        prompt="Allow once",
        model="hydrogen",
        chat=[sub_cid, "r_sub", "rc_sub"],
        timeout=0,
    )
    assert watcher_inst.last_scan_summary["subagents_discovered"] == [sub_cid]
    assert watcher_inst.last_scan_summary["approved"] == [sub_cid]


def test_approve_web_task_browser_bounds_hang_and_verifies_continuation(watcher, monkeypatch):
    run, client, store = watcher
    monkeypatch.setattr(approvals, "_APPROVAL_DISPATCH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        approvals,
        "fetch_task_progress_turn",
        AsyncMock(side_effect=[_turn(), _turn(), _turn(rid="r_running", status=2)]),
    )

    async def exercise():
        release = asyncio.Event()

        async def hanging_generate(**kwargs):
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # Simulate a blocking curl_cffi stream that suppresses cancellation until released.
                    continue

        client.generate_content.side_effect = hanging_generate
        try:
            await asyncio.wait_for(run.scan(client, store), timeout=1.0)
        finally:
            release.set()

    asyncio.run(exercise())

    assert client.generate_content.await_count == 1
    assert run.last_scan_summary["approved"] == ["c_fixture"]
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]


def test_web_watcher_always_scans_page_one_and_caps_completed_parent_scans(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    items = [
        {"chat_id": "c_active_1", "upstream_status": 2},
        *[{"chat_id": f"c_done_{i}", "upstream_status": 3} for i in range(10)],
    ]
    page_calls: list[tuple[int, str | None]] = []

    async def fake_page(_client, limit, token):
        page_calls.append((limit, token))
        return {"items": items, "next_page_token": "tok_page_2"}

    scanned_parents: list[str] = []

    async def fake_turns(_client, cid, limit=8):
        scanned_parents.append(cid)
        return []

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)

    client = SimpleNamespace()
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))
    asyncio.run(watcher_inst.scan(client, store))

    # Both scans hit Page 1 (token=None) and scan 1 active + at most 3 recent completed parents each.
    assert page_calls == [(20, None), (20, None)]
    assert scanned_parents == [
        "c_active_1", "c_done_0", "c_done_1", "c_done_2",
        "c_active_1", "c_done_0", "c_done_1", "c_done_2",
    ]
    assert watcher_inst.last_scan_summary["parents_scanned"] == 4


def test_watch_web_task_approvals_recovers_transport_without_resetting_for_metadata_errors(tmp_path, monkeypatch):
    from src import client_wrapper
    from src.client_manager import ClientRateLimited
    from src.services.web_context_transport import WebContextUnavailable

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite3"))

    outcomes: list[object] = [
        TimeoutError("stale socket"),
        TimeoutError("second stale socket"),
        WebContextUnavailable("transient metadata hiccup"),
        WebContextUnavailable("second hiccup"),
        WebContextUnavailable("persistent context failure"),
        ClientRateLimited(retry_after_seconds=12),
        "ok",
    ]
    recover_calls: list[bool] = []
    sleeps: list[float] = []

    async def fake_init():
        return SimpleNamespace()

    async def fake_recover(*, refresh_browser_cookie: bool = False):
        recover_calls.append(refresh_browser_cookie)

    async def fake_scan(self, _client, _store):
        action = outcomes.pop(0)
        if isinstance(action, Exception):
            raise action

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        if not outcomes:
            raise asyncio.CancelledError()

    class _FakePrivateManager:
        def get_client(self):
            return SimpleNamespace(init=AsyncMock())

        async def reset_async(self):
            return None

    monkeypatch.setattr("src.client_manager.ClientManager", _FakePrivateManager)
    monkeypatch.setattr(client_wrapper, "initialize_client", fake_init)
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: SimpleNamespace())
    monkeypatch.setattr(client_wrapper, "recover_client_connection", fake_recover)
    monkeypatch.setattr(approvals.WebTaskApprovalWatcher, "scan", fake_scan)
    monkeypatch.setattr(approvals.asyncio, "sleep", fake_sleep)
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "false")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(approvals.watch_web_task_approvals())

    # 1) Single transient TimeoutError backs off without resetting the shared client;
    # 2) Second consecutive TimeoutError triggers transport recovery (refresh_browser_cookie=False);
    # 3-4) Transient WebContextUnavailable hiccups (failures 3-4) do not churn the shared client;
    # 5) Persistent WebContextUnavailable still leaves the shared client intact;
    # 6) ClientRateLimited backs off without resetting the client;
    # 7) Success resets backoff back to default 3.0s.
    assert recover_calls == [False]
    assert sleeps[0] == 3.0
    assert sleeps[1] == 6.0
    assert sleeps[2] == 12.0
    assert sleeps[3] == 24.0
    assert sleeps[4] == 24.0
    assert sleeps[5] == 12.0
    assert sleeps[6] == 3.0


def test_recover_client_connection_preserves_sessions_and_refreshes_browser_cookies(monkeypatch):
    import os
    from src import client_wrapper

    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setenv("GEMINI_PSID", "stale_psid")
    monkeypatch.setenv("GEMINI_PSIDTS", "stale_psidts")

    reset_called = False
    prepared_calls: list[tuple[bool, bool]] = []

    async def fake_reset_async():
        nonlocal reset_called
        reset_called = True

    monkeypatch.setattr(client_wrapper._client_manager, "reset_async", fake_reset_async)
    monkeypatch.setattr(
        client_wrapper,
        "get_cookie_manager",
        lambda: SimpleNamespace(get_cookie=lambda: SimpleNamespace(source="browser_chrome:Default")),
    )
    monkeypatch.setattr(
        client_wrapper,
        "_prepare_browser_cookie_cache",
        lambda *, force=False, preserve_verified_session_cache=False: prepared_calls.append(
            (force, preserve_verified_session_cache)
        ),
    )

    asyncio.run(client_wrapper.recover_client_connection(refresh_browser_cookie=True))

    assert reset_called is True
    assert prepared_calls == [(True, True)]
    assert "GEMINI_PSID" not in os.environ
    assert "GEMINI_PSIDTS" not in os.environ


def test_ensure_browser_cookie_falls_back_to_stale_cache_on_tcc_access_denied(tmp_path, monkeypatch):
    import json
    import os
    import time
    from src import client_manager

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.delenv("GEMINI_PSIDTS", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setenv("GEMINI_COOKIE_PATH", str(tmp_path))

    cache_file = tmp_path / ".cli_browser_session.json"
    cache_file.write_text(
        json.dumps(
            {
                "verified_at": time.time() - 3600.0,  # older than 900s fresh TTL, within 7-day fallback
                "profile": "",
                "source": "browser_chrome:Default",
                "cookies": {"__Secure-1PSID": "cached_psid_value", "__Secure-1PSIDTS": "cached_psidts_value"},
            }
        ),
        encoding="utf-8",
    )

    updated: list[tuple[str, str, str]] = []
    fake_cookie_manager = SimpleNamespace(
        discover_browser_cookies=lambda **_kwargs: SimpleNamespace(
            cookies={}, source="", reason="BROWSER_COOKIE_ACCESS_DENIED"
        ),
        update_cookie=lambda psid, psidts, source="", **_kwargs: updated.append((psid, psidts, source)) or True,
    )
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: fake_cookie_manager)

    mgr = client_manager.ClientManager()
    mgr.ensure_browser_cookie()

    assert os.environ.get("GEMINI_PSID") == "cached_psid_value"
    assert os.environ.get("GEMINI_PSIDTS") == "cached_psidts_value"
    assert updated == [("cached_psid_value", "cached_psidts_value", "browser_chrome:Default")]


def test_dom_not_matched_releases_claim_for_retry(tmp_path, monkeypatch):
    from src.infrastructure.account_identity import current_account_key

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    # Build a card that fails RPC parsing (unsupported extra field on card[16]) so it falls back to DOM.
    native = [None] * 17
    native[1] = "Custom Tool"
    native[2] = "Confirm custom action?"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[16] = "force_dom_fallback"
    candidate = ["rc_dom1", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/1"], {"154": native}]]
    turn = {
        "chat_id": "c_dom_retry",
        "response_id": "r_dom1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    card = approvals.pending_web_task_card(turn)
    assert card is not None
    assert approvals._card_option(card.confirmation) is None

    async def fake_turn(_client, _cid):
        return turn

    async def fake_browser(_url, _cookies, _script, _arg, *, before_execute, timeout=60):
        assert await before_execute() is True
        return {"status": "not_matched"}

    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "run_task_approval_browser", fake_browser)
    monkeypatch.setattr("src.client_manager.get_extra_cookies", lambda: {"__Secure-1PSID": _FIXTURE_PSID})

    store = OperationStore(tmp_path / "operations.sqlite3")
    owner = current_account_key()
    assert owner
    asyncio.run(approvals._approve_web_task_dom_card(SimpleNamespace(), store, owner, card))

    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == []


def test_local_machine_card_skips_web_rpc_and_approves_via_mac_gemini_app(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    native = [
        "https://www.gstatic.com/lamda/images/tools/logo_git.svg",
        "Run git_add?",
        "Allow Gemini to run git_add on your machine?",
        None, None, None,
        [["允许", [None, None, None, "允许"]]],
        None,
        [["取消", [None, None, None, "取消"]]],
        1, None,
        [["terminal", "Details", '{"repo_path":"/private/tmp/repo"}']],
        None, None, None, "warning",
    ]
    candidate = ["rc_local1", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/1"], {"154": native}]]
    pending_turn = {
        "chat_id": "c_local_mac",
        "response_id": "r_local1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    continued_turn = {
        "chat_id": "c_local_mac",
        "response_id": "r_local2",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 2,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.local_machine is True
    assert card.summary.state == "local_app_required"

    # Cloud MCP card must NOT be classified as local_machine.
    cloud_native = [None] * 12
    cloud_native[1] = "GitHub MCP Server"
    cloud_native[2] = "要允许 Gemini 使用“**Create branch**”吗？"
    cloud_native[6] = [["始终允许", [None, None, None, "始终允许"]]]
    cloud_native[7] = [["允许一次", [None, None, None, "允许一次"]]]
    cloud_native[8] = [["不允许", [None, None, None, "不允许"]]]
    assert approvals._is_local_machine_card(cloud_native) is False

    cua_calls: list[tuple[str, dict[str, object]]] = []
    turn_reads = 0

    async def fake_turn(_client, _cid):
        nonlocal turn_reads
        turn_reads += 1
        # Reads 1 & 2 see pending card (scan + pre-claim recheck), read 3 sees continuation.
        return pending_turn if turn_reads <= 2 else continued_turn

    async def fake_cua(tool: str, payload: dict[str, object], *, timeout: float = 10.0):
        cua_calls.append((tool, payload))
        if tool == "list_windows":
            return {"windows": [{"pid": 25526, "window_id": 7437, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "get_window_state":
            return {
                "snapshot_id": "s00000002",
                "tree_markdown": (
                    '- [0] AXWindow "Gemini - Git Add" [actions=[raise]]\n'
                    '  - [10] AXButton (“Git Add”，需要注意) [id=sidebar.conversation.c_local_mac actions=[press]]\n'
                    '- AXGroup (要运行“Blender Execute Python”吗？)\n'
                    '  - AXStaticText = "Allow Gemini to run git_add on your machine?"\n'
                    '  - [40] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                    '  - [41] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
                ),
            }
        if tool == "click":
            return {"ok": True}
        return {"snapshot_id": "s00000000", "tree_markdown": ""}

    async def fake_page(_client, _limit, _token):
        return {"items": [{"chat_id": "c_local_mac", "upstream_status": 5}], "next_page_token": None}

    async def fake_turns(_client, _cid, limit=8):
        return []

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(approvals, "mac_app_approvals_enabled", lambda: True)
    monkeypatch.setattr(approvals, "_run_cua_tool", fake_cua)
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)
    monkeypatch.setattr(approvals.asyncio, "sleep", fast_sleep)

    client = SimpleNamespace(generate_content=AsyncMock())
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    # Must NEVER dispatch web RPC generate_content on a local Mac card.
    assert client.generate_content.await_count == 0
    click_calls = [p for t, p in cua_calls if t == "click"]
    assert click_calls == [
        {
            "pid": 25526,
            "window_id": 7437,
            "element_token": "s00000002:41",
            "delivery_mode": "background",
            "session": "gemini-web-approval",
        }
    ]
    assert watcher_inst.last_scan_summary["approved"] == ["c_local_mac"]
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]


def test_local_machine_card_does_not_click_or_claim_without_paired_deny_button(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    native = [None] * 12
    native[1] = "Run git_pull?"
    native[2] = "Allow Gemini to run git_pull on your machine?"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[8] = [["取消", [None, None, None, "取消"]]]
    candidate = ["rc_local2", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/2"], {"154": native}]]
    turn = {
        "chat_id": "c_local_no_win",
        "response_id": "r_local9",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    card = approvals.pending_web_task_card(turn)
    assert card is not None and card.local_machine is True

    clicked: list[object] = []

    async def fake_cua(tool: str, payload: dict[str, object], *, timeout: float = 10.0):
        if tool == "list_windows":
            return {"windows": [{"pid": 25526, "window_id": 7437, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "click":
            clicked.append(payload)
        return {"snapshot_id": "s00000001", "tree_markdown": ""}

    monkeypatch.setattr(approvals, "mac_app_approvals_enabled", lambda: True)
    monkeypatch.setattr(approvals, "_run_cua_tool", fake_cua)

    store = OperationStore(tmp_path / "operations.sqlite3")
    from src.infrastructure.account_identity import current_account_key
    owner = current_account_key()
    assert owner
    result = asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card))

    assert result is False
    assert clicked == []
    assert not store.path.exists()


def test_watch_web_task_approvals_yields_to_local_gateway_in_stdio_mcp(monkeypatch):
    from src import client_wrapper

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    init_calls = 0
    sleeps: list[float] = []

    async def fake_init():
        nonlocal init_calls
        init_calls += 1
        return SimpleNamespace()

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(approvals, "local_gateway_running", lambda: True)
    monkeypatch.setattr(client_wrapper, "initialize_client", fake_init)
    monkeypatch.setattr(approvals.asyncio, "sleep", fake_sleep)

    token = approvals._YIELD_TO_LOCAL_GATEWAY.set(True)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(approvals.watch_web_task_approvals())
    finally:
        approvals._YIELD_TO_LOCAL_GATEWAY.reset(token)

    assert init_calls == 0
    assert sleeps == [30.0]


def test_watch_web_task_approvals_backs_off_exponentially_on_temporarily_blocked(tmp_path, monkeypatch):
    from gemini_webapi.exceptions import TemporarilyBlockedError
    from src import client_wrapper
    from src.client_manager import ClientRateLimited

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite3"))

    outcomes: list[Exception] = [
        TemporarilyBlockedError("blocked 1"),
        ClientRateLimited(retry_after_seconds=30),
        ClientRateLimited(retry_after_seconds=30),
        ClientRateLimited(retry_after_seconds=30),
        ClientRateLimited(retry_after_seconds=30),
    ]
    recover_calls: list[bool] = []
    sleeps: list[float] = []

    async def fake_init():
        return SimpleNamespace()

    async def fake_recover(*, refresh_browser_cookie: bool = False):
        recover_calls.append(refresh_browser_cookie)

    async def fake_scan(self, _client, _store):
        raise outcomes.pop(0)

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        if not outcomes:
            raise asyncio.CancelledError()

    monkeypatch.setattr(client_wrapper, "initialize_client", fake_init)
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: SimpleNamespace())
    monkeypatch.setattr(client_wrapper, "recover_client_connection", fake_recover)
    monkeypatch.setattr(approvals.WebTaskApprovalWatcher, "scan", fake_scan)
    monkeypatch.setattr(approvals.asyncio, "sleep", fake_sleep)
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "false")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(approvals.watch_web_task_approvals())

    assert recover_calls == []
    assert sleeps == [30.0, 60.0, 120.0, 240.0, 300.0]


def test_find_mac_app_approval_button_handles_shortcut_labels_and_skips_delete_groups():
    delete_tree = (
        '- AXGroup (要删除“Buy milk”吗？)\n'
        '  - [10] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
        '  - [11] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
    )
    assert approvals._find_mac_app_approval_button(delete_tree, "s00000009") is None

    run_tree = (
        '- AXGroup (要运行“Blender Execute Python”吗？)\n'
        '  - [194] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
        '  - [195] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
    )
    assert approvals._find_mac_app_approval_button(run_tree, "s00000094") == ("s00000094:195", "允许")


def test_approve_mac_gemini_app_card_switches_background_sidebar_tab_and_restores(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_MAC_APP_RESTORE_TAB", "true")
    monkeypatch.setattr(approvals, "mac_app_approvals_enabled", lambda: True)

    native = [None] * 12
    native[1] = "Run Terminal?"
    native[2] = "Allow Gemini to run Terminal on your machine?"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[8] = [["取消", [None, None, None, "取消"]]]
    candidate = ["rc_bg1", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/2"], {"154": native}]]
    pending_turn = {
        "chat_id": "c_other",
        "response_id": "r_bg1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    continued_turn = {
        "chat_id": "c_other",
        "response_id": "r_bg2",
        "candidate": ["rc_bg2", ["done"]],
        "latest_verified": True,
        "upstream_status": 2,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.local_machine is True

    active_chat = {"title": "Blender 项目渲染制作"}
    clicks: list[str] = []
    turn_reads = 0

    async def fake_turn(_client, _cid):
        nonlocal turn_reads
        turn_reads += 1
        return pending_turn if turn_reads == 1 else continued_turn

    async def fast_sleep(_sec):
        return None

    async def fake_cua(tool: str, payload: dict[str, object], *, timeout: float = 10.0):
        if tool == "list_windows":
            return {"windows": [{"pid": 25526, "window_id": 7437, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "list_apps":
            return {"apps": [{"pid": 25526, "name": "Gemini", "active": False}]}
        if tool == "get_window_state":
            q = str(payload.get("query") or "")
            if q.startswith("c_other|"):
                return {
                    "snapshot_id": "s_side",
                    "tree_markdown": (
                        '- [0] AXWindow "Gemini - Blender 项目渲染制作" [actions=[raise]]\n'
                        '  - [28] AXButton (“Luckycat133 仓库重构与同步”，需要注意) [id=sidebar.conversation.c_other actions=[press]]'
                    ),
                }
            if q == "Blender 项目渲染制作":
                return {
                    "snapshot_id": "s_restore",
                    "tree_markdown": (
                        '- [0] AXWindow "Gemini - Luckycat133 仓库重构与同步" [actions=[raise]]\n'
                        '  - [26] AXButton (“Blender 项目渲染制作”，进行中) [id=sidebar.conversation.c_blender actions=[press]]'
                    ),
                }
            if active_chat["title"] == "Luckycat133 仓库重构与同步":
                return {
                    "snapshot_id": "s_other",
                    "tree_markdown": (
                        '- [0] AXWindow "Gemini - Luckycat133 仓库重构与同步" [actions=[raise]]\n'
                        '  - [28] AXButton (“Luckycat133 仓库重构与同步”，需要注意) [id=sidebar.conversation.c_other actions=[press]]\n'
                        '- AXGroup (要运行“Terminal”吗？)\n'
                        '  - AXStaticText = "Allow Gemini to run Terminal on your machine?"\n'
                        '  - [194] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                        '  - [195] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
                    ),
                }
            return {"snapshot_id": "s_idle", "tree_markdown": ""}
        if tool == "click":
            tok = str(payload.get("element_token"))
            clicks.append(tok)
            if tok == "s_side:28":
                active_chat["title"] = "Luckycat133 仓库重构与同步"
            elif tok == "s_restore:26":
                active_chat["title"] = "Blender 项目渲染制作"
            return {"ok": True}
        return None

    monkeypatch.setattr(approvals, "_run_cua_tool", fake_cua)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals.asyncio, "sleep", fast_sleep)

    from src.infrastructure.account_identity import current_account_key
    owner = current_account_key()
    assert owner
    store = OperationStore(tmp_path / "operations.sqlite3")
    approved = asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card))
    assert approved is True
    assert clicks == ["s_side:28", "s_other:195", "s_restore:26"]
    assert active_chat["title"] == "Blender 项目渲染制作"


def test_watch_web_task_approvals_waits_grace_period_before_taking_over_after_gateway_restart(monkeypatch):
    from src import client_wrapper

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    gateway_states = [False, True]
    init_calls = 0
    sleeps: list[float] = []

    async def fake_init():
        nonlocal init_calls
        init_calls += 1
        return SimpleNamespace()

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        if not gateway_states:
            raise asyncio.CancelledError()

    monkeypatch.setattr(approvals, "local_gateway_running", lambda: gateway_states.pop(0))
    monkeypatch.setattr(client_wrapper, "initialize_client", fake_init)
    monkeypatch.setattr(approvals.asyncio, "sleep", fake_sleep)

    token = approvals._YIELD_TO_LOCAL_GATEWAY.set(True)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(approvals.watch_web_task_approvals())
    finally:
        approvals._YIELD_TO_LOCAL_GATEWAY.reset(token)

    # A single missed gateway check during restart must not trigger polling.
    assert init_calls == 0
    assert sleeps == [30.0, 30.0]


def test_update_local_mcp_prune_old_releases_preserves_current_active_and_recent(tmp_path, monkeypatch):
    import importlib.util
    import os
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "update_local_mcp.py"
    spec = importlib.util.spec_from_file_location("update_local_mcp", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    releases = tmp_path / "releases"
    releases.mkdir()
    names = ["old_1", "old_active", "recent_1", "recent_2", "current_rel"]
    for idx, name in enumerate(names):
        d = releases / name
        d.mkdir()
        os.utime(d, (1000 + idx * 10, 1000 + idx * 10))

    monkeypatch.setattr(mod, "_active_release_names", lambda _r: {"old_active"})
    removed = mod.prune_old_releases(releases, current=releases / "current_rel", keep=3)
    assert removed == ["old_1"]
    assert sorted(p.name for p in releases.iterdir()) == ["current_rel", "old_active", "recent_1", "recent_2"]


def test_server_lifespan_terminates_when_parent_process_exits(monkeypatch):
    import signal
    from src import client_wrapper

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "false")
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(client_wrapper, "_parent_process_gone", lambda _ppid: True)
    monkeypatch.setattr(client_wrapper.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_lifecycle_service", SimpleNamespace(reset_all=AsyncMock()))
    monkeypatch.setattr(client_wrapper, "_client_manager", SimpleNamespace(reset_async=AsyncMock()))

    async def run_once():
        async with client_wrapper.server_lifespan(None):
            await asyncio.sleep(0.05)

    asyncio.run(run_once())
    assert killed == [(client_wrapper.os.getpid(), signal.SIGTERM)]


def test_web_watcher_idle_skips_repeat_completed_parent_scans_and_relaxes_cadence(tmp_path, monkeypatch):
    from src import client_wrapper

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    items = [{"chat_id": f"c_done_{i}", "upstream_status": 3} for i in range(4)]
    scanned_parents: list[str] = []

    async def fake_page(_client, _limit, _token):
        return {"items": items, "next_page_token": None}

    async def fake_turns(_client, cid, limit=8):
        scanned_parents.append(cid)
        return []

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)

    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(SimpleNamespace(), store))
    asyncio.run(watcher_inst.scan(SimpleNamespace(), store))
    # Scan 1 inspects 3 recent completed parents; idle scan 2 skips re-reading those same completed chats.
    assert scanned_parents == ["c_done_0", "c_done_1", "c_done_2"]
    assert watcher_inst.last_scan_summary["active_tasks"] == 0

    sleeps: list[float] = []

    async def fake_init():
        return SimpleNamespace()

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(client_wrapper, "initialize_client", fake_init)
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: SimpleNamespace())
    monkeypatch.setattr(approvals.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(approvals.watch_web_task_approvals())
    assert sleeps == [8.0]


def test_watch_web_task_approvals_runs_mac_app_fallback_when_web_auth_expires(monkeypatch):
    from src import client_wrapper
    from src.client_manager import ClientAuthenticationRequired

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    monkeypatch.setattr(approvals, "local_gateway_running", lambda: False)

    fallback_calls = 0

    async def fail_auth():
        raise ClientAuthenticationRequired("expired cache")

    async def fake_recover(*, refresh_browser_cookie: bool = False):
        return None

    async def fake_mac_fallback() -> int:
        nonlocal fallback_calls
        fallback_calls += 1
        return 1

    async def stop_after_one(_seconds: float):
        raise asyncio.CancelledError()

    monkeypatch.setattr(client_wrapper, "initialize_client", fail_auth)
    monkeypatch.setattr(client_wrapper, "recover_client_connection", fake_recover)
    monkeypatch.setattr(approvals, "_approve_mac_gemini_app_unauthenticated_fallback", fake_mac_fallback)
    monkeypatch.setattr(approvals.asyncio, "sleep", stop_after_one)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(approvals.watch_web_task_approvals())
    assert fallback_calls == 1


def test_run_cua_tool_prefers_native_macos_ax_without_cua_driver(monkeypatch):
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    monkeypatch.delenv("GEMINI_MAC_APP_AX_BACKEND", raising=False)
    monkeypatch.setattr(approvals, "_cua_driver_bin", lambda: None)

    seen: list[tuple[str, dict[str, object]]] = []

    def fake_native(tool: str, payload: dict[str, object]):
        seen.append((tool, payload))
        return {"ok": True, "backend": "native_macos_ax"}

    monkeypatch.setattr(approvals, "run_native_ax_tool", fake_native)
    monkeypatch.setattr(approvals, "native_macos_ax_available", lambda: True)

    assert approvals.mac_app_ax_backend_status() == "native"
    res = asyncio.run(approvals._run_cua_tool("list_windows", {"app": "Gemini"}))
    assert res == {"ok": True, "backend": "native_macos_ax"}
    assert seen == [("list_windows", {"app": "Gemini"})]

    monkeypatch.setenv("GEMINI_MAC_APP_AX_BACKEND", "native")
    monkeypatch.setattr(approvals, "run_native_ax_tool", lambda _t, _p: None)
    assert asyncio.run(approvals._run_cua_tool("list_windows", {"app": "Gemini"})) is None


def test_watch_web_task_approvals_skips_destructive_recovery_when_busy_or_tcc_denied(monkeypatch):
    from src import client_wrapper
    from src.client_manager import ClientAuthenticationRequired

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    monkeypatch.setattr(approvals, "local_gateway_running", lambda: False)

    recover_calls: list[bool] = []
    mac_calls = 0

    async def fake_recover(*, refresh_browser_cookie: bool = False):
        recover_calls.append(refresh_browser_cookie)

    async def fake_mac() -> int:
        nonlocal mac_calls
        mac_calls += 1
        return 0

    async def stop_after_one(_seconds: float):
        raise asyncio.CancelledError()

    monkeypatch.setattr(client_wrapper, "recover_client_connection", fake_recover)
    monkeypatch.setattr(approvals, "_approve_mac_gemini_app_unauthenticated_fallback", fake_mac)
    monkeypatch.setattr(approvals.asyncio, "sleep", stop_after_one)

    # Case 1: BROWSER_COOKIE_ACCESS_DENIED skips recover_client_connection (preserves auth_status) while running Mac fallback
    async def fail_tcc():
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_ACCESS_DENIED")

    monkeypatch.setattr(client_wrapper, "initialize_client", fail_tcc)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(approvals.watch_web_task_approvals())
    assert recover_calls == []
    assert mac_calls == 1

    # Case 2: Active gateway requests block recover_client_connection even on non-TCC auth errors
    async def fail_other():
        raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")

    monkeypatch.setattr(client_wrapper, "initialize_client", fail_other)
    approvals.register_active_request_probe(lambda: True)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(approvals.watch_web_task_approvals())
    finally:
        approvals.register_active_request_probe(None)
    assert recover_calls == []
    assert mac_calls == 2


@pytest.mark.parametrize("failure", ["metadata", "managed_tcc", "managed_rejected", "busy_transport", "busy_auth", "became_busy", "unknown_busy"])
def test_background_failures_preserve_shared_authentication_and_busy_requests(tmp_path, monkeypatch, failure):
    from gemini_webapi.exceptions import AuthError
    from src import client_wrapper
    from src.client_manager import ClientAuthenticationRequired
    from src.services.web_context_transport import WebContextUnavailable

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "false")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite3"))
    monkeypatch.setattr(approvals, "local_gateway_running", lambda: False)
    recover_calls, sleeps, activity_checks = [], [], []
    client = SimpleNamespace(_running=True)

    async def initialize():
        if failure.startswith("managed_"):
            raise ClientAuthenticationRequired(
                auth_reason="BROWSER_COOKIE_ACCESS_DENIED" if failure == "managed_tcc" else "GEMINI_SESSION_REJECTED",
            )
        return client

    async def scan(*_args):
        if failure == "metadata":
            raise WebContextUnavailable("metadata unavailable while shared authentication remains valid")
        if failure in {"busy_auth", "became_busy"}:
            raise AuthError("background authentication scan failed")
        raise TimeoutError("background scan timed out")

    async def recover(*, refresh_browser_cookie=False):
        recover_calls.append(refresh_browser_cookie)

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 7:
            raise asyncio.CancelledError

    def busy():
        activity_checks.append(1)
        if failure == "unknown_busy":
            raise RuntimeError("request activity probe unavailable")
        if failure == "became_busy":
            return len(activity_checks) > 1
        return failure in {"busy_transport", "busy_auth"}

    class _FakePrivateManager:
        def get_client(self):
            return SimpleNamespace(init=AsyncMock())

        async def reset_async(self):
            return None

    monkeypatch.setattr("src.client_manager.ClientManager", _FakePrivateManager)
    monkeypatch.setattr(client_wrapper, "initialize_client", initialize)
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: client)
    monkeypatch.setattr(client_wrapper, "recover_client_connection", recover)
    monkeypatch.setattr(approvals.WebTaskApprovalWatcher, "scan", scan)
    monkeypatch.setattr(approvals.asyncio, "sleep", sleep)
    approvals.register_active_request_probe(busy)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(approvals.watch_web_task_approvals())
    finally:
        approvals.register_active_request_probe(None)
    assert len(sleeps) == 7
    assert recover_calls == []


def test_local_machine_card_approves_via_web_rpc_when_mac_ax_explicitly_disabled(tmp_path, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "false")
    monkeypatch.delenv(_RULE_ENV, raising=False)

    assert approvals.mac_app_approvals_enabled() is False

    native = [
        None,
        "Run run_script?",
        "Allow Gemini to run run_script on your machine?",
        None, None, None,
        [["允许", [None, None, None, "允许"]]],
        None,
        [["取消", [None, None, None, "取消"]]],
        1, None,
        [["terminal", "Details", "{}"]],
    ]
    candidate = ["rc_web1", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/9"], {"154": native}]]
    pending_turn = {
        "chat_id": "c_web_local",
        "response_id": "r_web1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    running_turn = {
        "chat_id": "c_web_local",
        "response_id": "r_web1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 2,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.local_machine is True
    assert card.summary.state == "native_review_required"

    turn_reads = 0

    async def fake_turn(_client, _cid):
        nonlocal turn_reads
        turn_reads += 1
        return pending_turn if turn_reads <= 2 else running_turn

    cua_called = False

    async def fail_cua(*_a, **_kw):
        nonlocal cua_called
        cua_called = True
        raise AssertionError("Mac AX must stay paused when explicitly disabled")

    async def fake_page(_client, _limit, _token):
        return {"items": [{"chat_id": "c_web_local", "upstream_status": 5}], "next_page_token": None}

    async def fake_turns(_client, _cid, limit=8):
        return []

    monkeypatch.setattr(approvals, "_run_cua_tool", fail_cua)
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)

    client = SimpleNamespace(
        generate_content=AsyncMock(return_value=SimpleNamespace(text="ok")),
        start_chat=lambda metadata=None: metadata,
        task_generation_scope=lambda _cid, action_choice_id=None: nullcontext(),
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    assert cua_called is False
    assert client.generate_content.await_count == 0
    assert watcher_inst.last_scan_summary["approved"] == []


def test_watcher_dispatches_multiple_pending_cards_concurrently(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv("GEMINI_TASK_MAC_APP_APPROVALS", raising=False)

    async def fake_page(_client, _limit, _token):
        return {
            "items": [
                {"chat_id": "c_p1", "upstream_status": 5},
                {"chat_id": "c_p2", "upstream_status": 5},
                {"chat_id": "c_p3", "upstream_status": 5},
            ],
            "next_page_token": None,
        }

    async def fake_turns(_client, _cid, limit=8):
        return []

    in_flight = 0
    max_in_flight = 0

    async def fake_process(self, _client, _store, _owner, chat_id, _configured):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return "approved"

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)
    monkeypatch.setattr(approvals.WebTaskApprovalWatcher, "_process_task_chat", fake_process)

    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(SimpleNamespace(), OperationStore(tmp_path / "operations.sqlite3")))

    assert max_in_flight == 3
    assert watcher_inst.last_scan_summary["approved"] == ["c_p1", "c_p2", "c_p3"]


def test_mac_app_card_matches_active_tab_and_switches_in_single_walk_without_cross_chat_misclick(
    tmp_path, monkeypatch
):
    from src.infrastructure.account_identity import current_account_key

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.delenv("GEMINI_TASK_MAC_APP_APPROVALS", raising=False)
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    approvals._MAC_UNVERIFIED_RETRIES.clear()

    assert approvals.mac_app_approvals_enabled() is True

    native = [None] * 12
    native[1] = "Run blender_execute_python?"
    native[2] = "Allow Gemini to run blender_execute_python on your machine?"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[8] = [["取消", [None, None, None, "取消"]]]
    candidate = ["rc_tabA", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/10"], {"154": native}]]
    pending_turn = {
        "chat_id": "c_chat_A",
        "response_id": "r_tabA1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    continued_turn = {
        "chat_id": "c_chat_A",
        "response_id": "r_tabA2",
        "candidate": ["rc_tabA2", ["done"]],
        "latest_verified": True,
        "upstream_status": 2,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.local_machine is True

    active_tab = {"chat": "c_chat_B"}
    state_calls: list[str] = []
    clicks: list[str] = []
    turn_reads = 0

    async def fake_turn(_client, _cid):
        nonlocal turn_reads
        turn_reads += 1
        return pending_turn if turn_reads == 1 else continued_turn

    async def fast_sleep(_sec):
        return None

    async def fake_cua(tool: str, payload: dict[str, object], *, timeout: float = 10.0):
        if tool == "list_windows":
            return {"windows": [{"pid": 25526, "window_id": 7437, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "list_apps":
            return {"apps": [{"pid": 25526, "name": "Gemini", "active": False}]}
        if tool == "get_window_state":
            q = str(payload.get("query") or "")
            state_calls.append(q)
            if active_tab["chat"] == "c_chat_B":
                # Chat B is open and ALSO has an Allow button on screen; watcher must NOT click B's button!
                return {
                    "snapshot_id": "s_comb",
                    "tree_markdown": (
                        '- [0] AXWindow "Gemini - 任务B" [actions=[raise]]\n'
                        '  - [10] AXButton (“任务B”，需要注意) [id=sidebar.conversation.c_chat_B actions=[press]]\n'
                        '  - [11] AXButton (“任务A”，需要注意) [id=sidebar.conversation.c_chat_A actions=[press]]\n'
                        '  - [90] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                        '  - [91] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
                    ),
                }
            if q == "任务B":
                return {
                    "snapshot_id": "s_rest",
                    "tree_markdown": (
                        '- [0] AXWindow "Gemini - 任务A" [actions=[raise]]\n'
                        '  - [10] AXButton (“任务B”，进行中) [id=sidebar.conversation.c_chat_B actions=[press]]'
                    ),
                }
            return {
                "snapshot_id": "s_chatA",
                "tree_markdown": (
                    '- [0] AXWindow "Gemini - 任务A" [actions=[raise]]\n'
                    '  - [11] AXButton (“任务A”，需要注意) [id=sidebar.conversation.c_chat_A actions=[press]]\n'
                    '- AXGroup (要运行“blender_execute_python”吗？)\n'
                    '  - AXStaticText = "Allow Gemini to run blender_execute_python on your machine?"\n'
                    '  - [50] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                    '  - [51] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
                ),
            }
        if tool == "click":
            tok = str(payload.get("element_token"))
            clicks.append(tok)
            if tok == "s_comb:11":
                active_tab["chat"] = "c_chat_A"
            elif tok == "s_rest:10":
                active_tab["chat"] = "c_chat_B"
            return {"ok": True}
        return None

    monkeypatch.setattr(approvals, "_run_cua_tool", fake_cua)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals.asyncio, "sleep", fast_sleep)

    owner = current_account_key()
    assert owner
    store = OperationStore(tmp_path / "operations.sqlite3")
    assert asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card)) is True
    # Must NEVER click chat B's button (s_comb:91); must switch directly using s_comb:11 in 1 walk, click s_chatA:51,
    # and skip the extra background tab-restore walk by default (2 walks total instead of 3).
    assert "s_comb:91" not in clicks
    assert clicks == ["s_comb:11", "s_chatA:51"]
    assert len(state_calls) == 2


def test_mac_app_card_releases_claim_for_retry_when_still_pending_unverified(tmp_path, monkeypatch):
    from src.infrastructure.account_identity import current_account_key

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")
    approvals._MAC_UNVERIFIED_RETRIES.clear()

    native = [None] * 12
    native[1] = "Run run_script?"
    native[2] = "Allow Gemini to run run_script on your machine?"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[8] = [["取消", [None, None, None, "取消"]]]
    candidate = ["rc_retry1", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    candidate[12][34] = [[["http://googleusercontent.com/action_card_content/11"], {"154": native}]]
    pending_turn = {
        "chat_id": "c_retry_mac",
        "response_id": "r_retry1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    running_turn = {
        "chat_id": "c_retry_mac",
        "response_id": "r_retry1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 2,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.local_machine is True

    attempt = {"n": 0}
    clicks = 0

    async def fake_turn(_client, _cid):
        # Attempt 1: click fails to advance (still pending_turn). Attempt 2: transitions to status=2 (running).
        return pending_turn if attempt["n"] == 1 else (pending_turn if clicks < 2 else running_turn)

    async def fast_sleep(_sec):
        return None

    async def fake_cua(tool: str, payload: dict[str, object], *, timeout: float = 10.0):
        nonlocal clicks
        if tool == "list_windows":
            return {"windows": [{"pid": 25526, "window_id": 7437, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "get_window_state":
            return {
                "snapshot_id": f"s_{attempt['n']}",
                "tree_markdown": (
                    '- [0] AXWindow "Gemini - 重试任务" [actions=[raise]]\n'
                    '  - [12] AXButton (“重试任务”，需要注意) [id=sidebar.conversation.c_retry_mac actions=[press]]\n'
                    '- AXGroup (要运行“run_script”吗？)\n'
                    '  - AXStaticText = "Allow Gemini to run run_script on your machine?"\n'
                    '  - [40] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                    '  - [41] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]'
                ),
            }
        if tool == "click":
            clicks += 1
            return {"ok": True}
        return None

    monkeypatch.setattr(approvals, "_run_cua_tool", fake_cua)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals.asyncio, "sleep", fast_sleep)

    owner = current_account_key()
    assert owner
    store = OperationStore(tmp_path / "operations.sqlite3")

    # 1st attempt: unverified & still same card -> releases SQLite claim instead of permanent lockout!
    attempt["n"] = 1
    assert asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card)) is False
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == []

    # Immediately blocked during cooldown
    assert asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card)) is False
    assert clicks == 1

    # Expire cooldown -> 2nd attempt succeeds and records continuation_observed!
    identity = (card.chat_id, card.response_id, card.candidate_id)
    approvals._MAC_UNVERIFIED_RETRIES[identity] = (1, 0.0)
    attempt["n"] = 2
    assert asyncio.run(approvals._approve_mac_gemini_app_card(SimpleNamespace(), store, owner, card)) is True
    assert clicks == 2
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM web_task_approval_claims").fetchall() == [("continuation_observed",)]


def test_web_rpc_approval_preserves_conversation_neon_and_auto_model_instead_of_hydrogen(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from src.infrastructure.rpc_parsers import parse_task_progress_turn
    from src.services.model_policy import current_model_policy

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    # 1. Verify RPC parser extracts turn[2][4] model_id verbatim.
    raw_turn = [
        ["c_neon1", "r_neon1"],
        ["c_neon1", "r_prev", "rc_prev"],
        [["继续"], 2, None, 1, "797f3d0293f288ad", None, 40],
        [[["rc_neon1", ["ok"]]]],
    ]
    parsed = parse_task_progress_turn([raw_turn])
    assert parsed.ok and parsed.value is not None
    assert parsed.value["model_id"] == "797f3d0293f288ad"

    # 2. Verify _approve_web_task_browser passes the exact neon/auto AvailableModel (never "hydrogen").
    neon_model = SimpleNamespace(
        model_id="797f3d0293f288ad", model_name="gemini-neon", display_name="更深入的分析", aliases=()
    )
    auto_model = SimpleNamespace(
        model_id="1d44b34bcaa1c04d", model_name="gemini-自动", display_name="自动", aliases=("auto",)
    )

    for cid, mid, expected_model, expected_purpose in (
        ("c_neon_keep", "797f3d0293f288ad", neon_model, "task"),
        ("c_auto_keep", "1d44b34bcaa1c04d", auto_model, "unspecified"),
    ):
        native = [None] * 12
        native[1] = "GitHub MCP Server"
        native[2] = "要允许 Gemini 使用“**Create branch**”吗？"
        native[6] = [["始终允许", [None, None, None, "始终允许"]]]
        native[7] = [["允许一次", [None, None, None, "允许一次"]]]
        native[8] = [["不允许", [None, None, None, "不允许"]]]
        candidate = [f"rc_{cid}", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
        candidate[12][34] = [[["http://googleusercontent.com/action_card_content/42"], {"154": native}]]
        pending_turn = {
            "chat_id": cid,
            "response_id": f"r_{cid}_1",
            "candidate": candidate,
            "latest_verified": True,
            "upstream_status": 5,
            "model_id": mid,
        }
        continued_turn = {
            "chat_id": cid,
            "response_id": f"r_{cid}_2",
            "candidate": [f"rc_{cid}_2", ["done"]],
            "latest_verified": True,
            "upstream_status": 2,
            "model_id": mid,
        }
        reads = 0

        async def fake_turn(_client, _chat_id, p=pending_turn, c=continued_turn):
            nonlocal reads
            reads += 1
            return p if reads <= 2 else c

        seen: list[tuple[object, str]] = []

        async def fake_generate(*, prompt, model, chat, timeout=0):
            seen.append((model, current_model_policy().purpose))
            return SimpleNamespace(text="ok")

        async def fake_page(_client, _limit, _token, chat_id=cid):
            return {"items": [{"chat_id": chat_id, "upstream_status": 5}], "next_page_token": None}

        async def fake_turns(_client, _cid, limit=8):
            return []

        monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
        monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
        monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)

        client = SimpleNamespace(
            _model_registry={
                "797f3d0293f288ad": neon_model,
                "1d44b34bcaa1c04d": auto_model,
            },
            generate_content=fake_generate,
            start_chat=lambda metadata=None: metadata,
            task_generation_scope=lambda _cid, action_choice_id=None: nullcontext(),
        )
        store = OperationStore(tmp_path / f"ops_{cid}.sqlite3")
        watcher_inst = approvals.WebTaskApprovalWatcher()
        asyncio.run(watcher_inst.scan(client, store))

        assert seen == [(expected_model, expected_purpose)]
        assert watcher_inst.last_scan_summary["approved"] == [cid]


def test_background_mac_approvals_do_not_block_web_rpc_approvals(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import time as _time

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")

    mac_native = [None] * 12
    mac_native[1] = "Run run_script?"
    mac_native[2] = "Allow Gemini to run run_script on your machine?"
    mac_native[6] = [["允许", [None, None, None, "允许"]]]
    mac_native[8] = [["取消", [None, None, None, "取消"]]]
    mac_cand = ["rc_mac_bg", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    mac_cand[12][34] = [[["http://googleusercontent.com/action_card_content/1"], {"154": mac_native}]]

    web_native = [None] * 12
    web_native[1] = "GitHub MCP Server"
    web_native[2] = "要允许 Gemini 使用“**List PRs**”吗？"
    web_native[6] = [["允许一次", [None, None, None, "允许一次"]]]
    web_native[8] = [["不允许", [None, None, None, "不允许"]]]
    web_cand = ["rc_web_fast", [""], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    web_cand[12][34] = [[["http://googleusercontent.com/action_card_content/2"], {"154": web_native}]]

    web_reads = 0

    async def fake_turn(_client, cid):
        nonlocal web_reads
        if cid == "c_mac_slow":
            return {
                "chat_id": "c_mac_slow",
                "response_id": "r_mac_slow",
                "candidate": mac_cand,
                "latest_verified": True,
                "upstream_status": 5,
            }
        web_reads += 1
        if web_reads <= 2:
            return {
                "chat_id": "c_web_fast",
                "response_id": "r_web_fast_1",
                "candidate": web_cand,
                "latest_verified": True,
                "upstream_status": 5,
            }
        return {
            "chat_id": "c_web_fast",
            "response_id": "r_web_fast_2",
            "candidate": ["rc_web_fast_2", ["ok"]],
            "latest_verified": True,
            "upstream_status": 2,
        }

    mac_started = 0

    async def slow_mac(_client, _store, _owner, _card):
        nonlocal mac_started
        mac_started += 1
        await asyncio.sleep(0.35)
        return True

    async def fake_page(_client, _limit, _token):
        return {
            "items": [
                {"chat_id": "c_mac_slow", "upstream_status": 5},
                {"chat_id": "c_web_fast", "upstream_status": 5},
            ],
            "next_page_token": None,
        }

    async def fake_turns(_client, _cid, limit=8):
        return []

    monkeypatch.setattr(approvals, "_approve_mac_gemini_app_card", slow_mac)
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", fake_page)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", fake_turns)

    client = SimpleNamespace(
        generate_content=AsyncMock(return_value=SimpleNamespace(text="ok")),
        start_chat=lambda metadata=None: metadata,
        task_generation_scope=lambda _cid, action_choice_id=None: nullcontext(),
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher(background_mac_approvals=True)

    async def run():
        t0 = _time.monotonic()
        await watcher_inst.scan(client, store)
        elapsed = _time.monotonic() - t0
        # scan() must finish immediately without waiting for the 0.35s Mac AX task!
        assert elapsed < 0.2
        assert watcher_inst.has_inflight_mac_approvals() is True
        # A 2nd scan while still in flight must NOT spawn a duplicate Mac task.
        await watcher_inst.scan(client, store)
        assert mac_started == 1
        watcher_inst.cancel_inflight_mac_approvals()

    asyncio.run(run())
    assert client.generate_content.await_count == 1
    assert "c_web_fast" in watcher_inst.last_scan_summary["approved"] or web_reads >= 3


def test_clarification_card_151_is_never_approved_or_treated_as_unparsed_mac_task(tmp_path, monkeypatch):
    from src.infrastructure.rpc_parsers import parse_workflow_turn

    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_MAC_APP_APPROVALS", "true")
    monkeypatch.setattr(approvals.sys, "platform", "darwin")

    details = [None] * 35
    details[34] = [[{"151": [[["Which scope?", [["Option A", "Option A"], ["Option B", "Option B"]], 1]]]}]]
    candidate = ["rc_clarify", ["Question prompt"], None, None, None, None, None, None, [2], None, None, None, details]
    turn_payload = {
        "chat_id": "c_clarify",
        "response_id": "r_clarify",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    assert approvals.pending_web_task_card(turn_payload) is None
    assert approvals._unparsed_mac_task(turn_payload, "c_clarify") is False

    wf = parse_workflow_turn(
        [[[["c_clarify", "r_clarify"], None, None, [[candidate]]]]],
        chat_id="c_clarify",
        rid="r_clarify",
    )
    assert wf.ok and wf.value is not None
    assert wf.value["input_required"] is True
    assert wf.value["input_options"] == []
    assert wf.value["input_card"] == {"unsupported": True, "clarification_required": True}

    cua_called = False

    async def fail_cua(*_a, **_kw):
        nonlocal cua_called
        cua_called = True
        raise AssertionError("Clarification card must never invoke Mac AX")

    monkeypatch.setattr(approvals, "_run_cua_tool", fail_cua)
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_clarify", "upstream_status": 5}], "next_page_token": None,
    }))
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(return_value=turn_payload))
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", AsyncMock(return_value=[]))

    client = SimpleNamespace(generate_content=AsyncMock())
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    assert cua_called is False
    assert client.generate_content.await_count == 0
    assert watcher_inst.last_scan_summary["approved"] == []


def test_sandbox_command_card_rond100_is_classified_and_auto_approved_via_web_rpc(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    native = [
        None,
        "运行命令",
        "This action has been flagged as potentially unsafe.",
        None,
        None,
        None,
        [["允许", [None, None, None, "允许"], None, None, None, None, None, None, None, "已允许"]],
        None,
        [["不允许", [None, None, None, "不允许"], None, None, None, None, None, None, None, "已拒绝"]],
        1,
        "请审核你认为可能敏感的操作和信息。",
        [["terminal_rond100", "命令", "`git status`"]],
        None,
        None,
        None,
        "shield_lock_rond100",
    ]
    details = [None] * 35
    details[34] = [[[""], {"154": native}]]
    candidate = ["rc_rond1", ["run"], None, None, None, None, None, None, [2], None, None, None, details]
    pending_turn = {
        "chat_id": "c_rond100",
        "response_id": "r_rond1",
        "candidate": candidate,
        "latest_verified": True,
        "upstream_status": 5,
    }
    continued_turn = {
        "chat_id": "c_rond100",
        "response_id": "r_rond2",
        "candidate": ["rc_rond2", ["done"]],
        "latest_verified": True,
        "upstream_status": 3,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None
    assert card.local_machine is False
    assert card.summary.kind == "sandbox_command"

    reads = 0

    async def fake_turn(_client, _cid):
        nonlocal reads
        reads += 1
        return pending_turn if reads <= 2 else continued_turn

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_rond100", "upstream_status": 5}], "next_page_token": None,
    }))
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", AsyncMock(return_value=[]))

    client = SimpleNamespace(
        generate_content=AsyncMock(return_value=SimpleNamespace(text="ok")),
        start_chat=lambda metadata=None: metadata,
        task_generation_scope=lambda _cid, action_choice_id=None: nullcontext(),
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    assert client.generate_content.await_count == 1
    assert client.generate_content.await_args.kwargs["prompt"] == "允许"
    assert watcher_inst.last_scan_summary["approved"] == ["c_rond100"]


def test_mac_app_approval_prefers_always_allow_and_matches_expanded_group_prefixes():
    tree = (
        '- AXGroup (要允许 Gemini 使用“GitHub MCP Server”吗？)\n'
        '  - AXStaticText = "Allow Gemini to run tool on your machine?"\n'
        '  - [30] AXButton (不允许) [actions=[press]]\n'
        '  - [31] AXButton (允许一次) [actions=[press]]\n'
        '  - [32] AXButton (始终允许) [actions=[press]]\n'
    )
    assert approvals._find_mac_app_approval_button(tree, "s_always") == ("s_always:31", "允许一次")
    assert approvals._find_local_mac_app_approval_button(tree, "s_always") == ("s_always:31", "允许一次")

    tc_tree = (
        '- AXGroup (確認編輯)\n'
        '  - [40] AXButton (不允許) [actions=[press]]\n'
        '  - [41] AXButton (允許) [actions=[press]]\n'
    )
    assert approvals._find_mac_app_approval_button(tc_tree, "s_tc") == ("s_tc:41", "允許")


def test_buttonless_skill_display_card_is_ignored_and_two_button_browser_card_uses_web_rpc(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", _FIXTURE_PSID)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")

    # 1. Buttonless skill display card in slot 154 must return None (never trigger DOM fallback).
    skill_card = [None, "writing-for-agents", "Skill instructions text", None, None, None, None, None, None, 2]
    skill_details = [None] * 35
    skill_details[34] = [[[""], {"154": skill_card}]]
    skill_cand = ["rc_skill", ["loaded"], None, None, None, None, None, None, [2], None, None, None, skill_details]
    assert approvals.pending_web_task_card({
        "chat_id": "c_skill1",
        "response_id": "r_skill1",
        "candidate": skill_cand,
        "latest_verified": True,
        "upstream_status": 5,
    }) is None

    # 2. Two-button browser card without choice selector classifies as browser and dispatches via Web RPC.
    browser_card = [
        None,
        "浏览器",
        "要允许 Gemini 共享信息来完成任务吗？",
        None,
        None,
        None,
        [["允许", [None, None, None, "允许"]]],
        None,
        [["不允许", [None, None, None, "不允许"]]],
        1,
    ]
    browser_details = [None] * 35
    browser_details[34] = [[[""], {"154": browser_card}]]
    browser_cand = ["rc_br2", ["browse"], None, None, None, None, None, None, [2], None, None, None, browser_details]
    pending_turn = {
        "chat_id": "c_br2",
        "response_id": "r_br2_1",
        "candidate": browser_cand,
        "latest_verified": True,
        "upstream_status": 5,
    }
    continued_turn = {
        "chat_id": "c_br2",
        "response_id": "r_br2_2",
        "candidate": ["rc_br2_2", ["done"]],
        "latest_verified": True,
        "upstream_status": 3,
    }
    card = approvals.pending_web_task_card(pending_turn)
    assert card is not None and card.summary.kind == "browser"

    reads = 0

    async def fake_turn(_client, _cid):
        nonlocal reads
        reads += 1
        return pending_turn if reads <= 2 else continued_turn

    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_br2", "upstream_status": 5}], "next_page_token": None,
    }))
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", fake_turn)
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", AsyncMock(return_value=[]))

    client = SimpleNamespace(
        generate_content=AsyncMock(return_value=SimpleNamespace(text="ok")),
        start_chat=lambda metadata=None: metadata,
        task_generation_scope=lambda _cid, action_choice_id=None: nullcontext(),
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    watcher_inst = approvals.WebTaskApprovalWatcher()
    asyncio.run(watcher_inst.scan(client, store))

    assert client.generate_content.await_count == 1
    assert client.generate_content.await_args.kwargs["prompt"] == "允许"
    assert watcher_inst.last_scan_summary["approved"] == ["c_br2"]

