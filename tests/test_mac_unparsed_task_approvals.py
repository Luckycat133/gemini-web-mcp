"""Scheduled Mac Task approvals absent from the latest Web conversation turn."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.services import web_task_approvals as approvals


def _waiting_turn():
    candidate = [None] * 13
    candidate[0], candidate[8] = "rc_scheduled", [2]
    return {"chat_id": "c_scheduled", "response_id": "r_parent", "candidate": candidate,
            "latest_verified": True, "upstream_status": 5}


def _tree(title="Other", *, local=True, pending=True,
          local_phrase="Allow Gemini to run Run Script on your machine?"):
    tree = (f'- [0] AXWindow "Gemini - {title}" [actions=[raise]]\n'
            '  - [10] AXButton (“Other”，进行中) [id=sidebar.conversation.c_other actions=[press]]\n'
            '  - [11] AXButton (“Scheduled”，需要注意) [id=sidebar.conversation.c_scheduled actions=[press]]\n')
    if pending and title == "Scheduled":
        tree += '  - AXGroup (要运行“Run Script”吗？)\n'
        if local:
            tree += f'    - AXStaticText = "{local_phrase}"\n'
        tree += ('    - [20] AXButton (取消，键盘快捷键为 Escape) [id=tab_stop_取消 actions=[press]]\n'
                 '    - [21] AXButton (允许，键盘快捷键为 Command Return) [id=tab_stop_允许 actions=[press]]\n')
    return tree


@pytest.fixture
def mac_task(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-unparsed-task-account")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    monkeypatch.setenv("GEMINI_MAC_APP_RESTORE_TAB", "true")
    monkeypatch.setattr(approvals, "mac_app_approvals_enabled", lambda: True)
    state = {"title": "Other", "local": True, "pending": True, "active": False, "truncated": False}
    state["local_phrase"] = "Allow Gemini to run Run Script on your machine?"
    clicks = []
    snapshots = 0

    async def cua(tool, payload, **_kwargs):
        nonlocal snapshots
        if tool == "list_windows":
            return {"windows": [{"pid": 1, "window_id": 2, "layer": 0, "bounds": {"width": 1080}}]}
        if tool == "list_apps":
            return {"apps": [{"pid": 1, "active": state["active"]}]}
        if tool == "get_window_state":
            snapshots += 1
            tree = _tree(state["title"], local=state["local"], pending=state["pending"],
                         local_phrase=state["local_phrase"])
            terms = str(payload.get("query", "")).casefold().split("|")
            tree = '\n'.join(line for line in tree.splitlines()
                             if "AXStaticText" not in line or any(term in line.casefold() for term in terms))
            return {"snapshot_id": f"s{snapshots}", "truncated": state["truncated"],
                    "tree_markdown": tree}
        if tool == "click":
            row = int(payload["element_token"].split(":")[-1])
            clicks.append(row)
            if row == 11:
                state["title"] = "Scheduled"
            elif row == 10:
                state["title"] = "Other"
            elif row == 21:
                state["pending"] = False
            return {"effect": "confirmed"}
        raise AssertionError(tool)

    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(approvals, "_run_cua_tool", cua)
    monkeypatch.setattr(approvals.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(approvals, "fetch_task_progress_turn", AsyncMock(side_effect=lambda *_: _waiting_turn()))
    monkeypatch.setattr(approvals, "fetch_recent_task_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(approvals, "fetch_task_metadata_page", AsyncMock(return_value={
        "items": [{"chat_id": "c_scheduled", "upstream_status": 5}], "next_page_token": None,
    }))
    return state, clicks, SimpleNamespace(generate_content=AsyncMock()), OperationStore(tmp_path / "op.sqlite3")


def test_scheduled_task_missing_web_card_approves_exact_mac_conversation_and_restores(mac_task):
    state, clicks, client, store = mac_task
    assert approvals.pending_web_task_card(_waiting_turn()) is None
    run = approvals.WebTaskApprovalWatcher()
    asyncio.run(run.scan(client, store))
    assert clicks == [11, 21, 10]
    assert state["title"] == "Other" and state["pending"] is False
    assert run.last_scan_summary["approved"] == ["c_scheduled"]
    client.generate_content.assert_not_awaited()


@pytest.mark.parametrize("case", ["not_local", "truncated", "foreground_other", "account_changed", "task_continued"])
def test_unparsed_mac_task_refuses_unverified_or_stale_card(mac_task, monkeypatch, case):
    state, clicks, client, _store = mac_task
    owner = current_account_key()
    if case == "not_local":
        state["local"] = False
    elif case == "truncated":
        state["truncated"] = True
    elif case == "foreground_other":
        state["active"] = True
    else:
        reads = 0

        async def turn(*_args):
            nonlocal reads
            reads += 1
            result = _waiting_turn()
            if reads >= 2:
                if case == "account_changed":
                    monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
                else:
                    result["upstream_status"] = 2
            return result

        monkeypatch.setattr(approvals, "fetch_task_progress_turn", turn)
    assert asyncio.run(approvals._approve_mac_gemini_app_unparsed_task(client, owner, "c_scheduled")) is False
    assert 21 not in clicks
    client.generate_content.assert_not_awaited()


def test_unparsed_task_rechecks_dismissal_instead_of_claiming_click_success(mac_task, monkeypatch):
    state, _clicks, client, _store = mac_task
    state["title"] = "Scheduled"
    state["local_phrase"] = "Gemini 将在您的电脑上运行此工具"
    original = approvals._run_cua_tool

    async def ineffective_click(tool, payload, **kwargs):
        if tool == "click" and payload["element_token"].endswith(":21"):
            return {"effect": "confirmed"}
        return await original(tool, payload, **kwargs)

    monkeypatch.setattr(approvals, "_run_cua_tool", ineffective_click)
    assert asyncio.run(approvals._approve_mac_gemini_app_unparsed_task(
        client, current_account_key(), "c_scheduled",
    )) is False
    assert state["pending"] is True


def test_unparsed_task_background_job_is_deduplicated_and_cancelled(mac_task, monkeypatch):
    _state, _clicks, client, store = mac_task
    owner = current_account_key()

    async def check():
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked(*_args):
            started.set()
            await release.wait()
            return True

        monkeypatch.setattr(approvals, "_approve_mac_gemini_app_unparsed_task", blocked)
        run = approvals.WebTaskApprovalWatcher(background_mac_approvals=True)
        assert await run._process_task_chat(client, store, owner, "c_scheduled", set()) == "scheduled"
        await started.wait()
        assert await run._process_task_chat(client, store, owner, "c_scheduled", set()) == "skipped"
        jobs = list(run._inflight_mac_cards.values())
        run.cancel_inflight_mac_approvals()
        await asyncio.gather(*jobs, return_exceptions=True)
        assert not run.has_inflight_mac_approvals()

    asyncio.run(check())


def test_unparsed_task_does_not_treat_app_connection_as_tool_approval():
    turn = _waiting_turn()
    turn["candidate"] += [None] * 21
    turn["candidate"][33] = [["synthetic-setup"]]
    assert approvals._unparsed_mac_task(turn, "c_scheduled") is False
    assert approvals._mac_sidebar_title_matches('“Scheduled Other”，需要注意', "Scheduled") is False


def test_historical_local_tool_header_does_not_authorize_another_groups_buttons():
    tree = ('- AXGroup (Run Script?)\n'
            '  - AXStaticText = "Allow Gemini to run Run Script on your machine?"\n'
            '- AXGroup (Connect account?)\n'
            '  - [20] AXButton (取消) [actions=[press]]\n'
            '  - [21] AXButton (允许) [actions=[press]]\n')
    assert approvals._find_mac_app_approval_button(tree, "s1") is not None
    assert approvals._find_local_mac_app_approval_button(tree, "s1") is None
    wrapped = '- AXGroup (Conversation)\n' + '\n'.join('  ' + line for line in tree.splitlines())
    assert approvals._find_local_mac_app_approval_button(wrapped, "s1") is None
    # Query-filtered AX output repeats the same card's ancestor path.
    tree = tree.replace('AXGroup (Connect account?)', 'AXGroup (Run Script?)')
    assert approvals._find_local_mac_app_approval_button(tree, "s1") == ("s1:21", "允许")


def test_switch_to_target_whose_title_contains_current_title(mac_task, monkeypatch):
    state, clicks, client, store = mac_task
    state["title"] = "Sched"
    original = approvals._run_cua_tool

    async def prefix_title(tool, payload, **kwargs):
        result = await original(tool, payload, **kwargs)
        if tool == "get_window_state":
            result["tree_markdown"] = result["tree_markdown"].replace('“Other”', '“Sched”')
        return result

    monkeypatch.setattr(approvals, "_run_cua_tool", prefix_title)
    asyncio.run(approvals.WebTaskApprovalWatcher().scan(client, store))
    assert clicks == [11, 21, 10]
