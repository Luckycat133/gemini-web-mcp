"""Synthetic history catalog, cursor, identity and privacy regressions."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.infrastructure.rpc_contracts import get_contract
from src.adapters.mcp_sdk import MCPServer
from src.onboarding import domain_result_from_call
from src.tools import manage
from src import skill_server


@pytest.fixture(autouse=True)
def synthetic_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-r16")


def response(key, *bodies, status=200, rejection=None):
    rpc = get_contract(key).rpc_id
    return SimpleNamespace(status_code=status, text=json.dumps([
        ["wrb.fr", rpc, json.dumps(body), None, None, [rejection] if rejection is not None else None]
        for body in bodies
    ]))


def chat_row(identity="c_one", title="Synthetic"):
    return [identity, title]


def remy_row(identity="c_goal"):
    row = [None] * 14
    row[1], row[13] = "Goal title", identity
    return row


def fetch_history(client, *, max_items=100, page_size=100, max_pages=10):
    return asyncio.run(manage._fetch_conversation_metadata_source(
        client, "ui_recent", [False, None, True], max_items=max_items, page_size=page_size, max_pages=max_pages,
    ))


@pytest.mark.parametrize("rpc", [
    response("history.page", [None, None, []], status=503),
    response("history.page", [None, None, []], rejection=7),
    response("history.page", [None, None, []], [None, None, []]),
    SimpleNamespace(status_code=200, text="no envelope"),
    response("history.page", []),
    response("history.page", [None, None, {"changed": True}]),
    response("history.page", [None, 123, []]),
    response("history.page", [None, None, [[None, "Missing ID"]]]),
    response("history.page", [None, None, [chat_row(" c_one")]]),
    response("history.page", [None, "next", []]),
], ids=["http", "reject", "duplicate-envelope", "missing-envelope", "unsupported-empty", "changed-shape",
        "invalid-cursor", "missing-id", "noncanonical-id", "empty-continuation"])
def test_history_does_not_turn_unverified_response_into_empty_catalog(rpc):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=rpc))
    with pytest.raises(RuntimeError):
        fetch_history(client)
    assert client._batch_execute.await_count == 1


@pytest.mark.parametrize("tokens", [["same", "same"], ["first", "second", "first"]])
def test_history_cursor_repetition_stops_before_another_request(tokens):
    replies = [response("history.page", [None, token, [chat_row(f"c_{i}")]]) for i, token in enumerate(tokens)]
    replies.append(response("history.page", [None, None, [chat_row("c_last")]]))
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=replies))
    with pytest.raises(RuntimeError, match="repeated_page_token"):
        fetch_history(client)
    assert client._batch_execute.await_count == len(tokens)


def test_history_direct_helper_fences_account_switch_before_next_page(monkeypatch):
    async def batch(*args, **kw):
        if client._batch_execute.await_count == 1:
            monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
            return response("history.page", [None, "next", [chat_row()]])
        return response("history.page", [None, None, [chat_row("c_foreign", "Foreign title")]])
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=batch))
    with pytest.raises(PermissionError):
        fetch_history(client)
    assert client._batch_execute.await_count == 1


def test_history_truncated_terminal_page_is_not_complete():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "history.page", [None, None, [chat_row("c_one"), chat_row("c_two"), chat_row("c_three")]],
    )))
    block = fetch_history(client, max_items=2)
    assert len(block["items"]) == 2
    assert block["diagnostic"]["stopped_reason"] == "max_items"
    assert block["diagnostic"]["has_remote_more"] is True
    assert block["diagnostic"]["coverage_complete"] is False


def test_history_exact_item_budget_with_terminal_page_is_complete():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "history.page", [None, None, [chat_row("c_one"), chat_row("c_two")]],
    )))
    block = fetch_history(client, max_items=2)
    assert len(block["items"]) == 2
    assert block["diagnostic"]["stopped_reason"] == "no_next_page_token"
    assert block["diagnostic"]["coverage_complete"] is True


def test_history_duplicate_overlap_with_continuation_is_not_complete():
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=[
        response("history.page", [None, "next", [chat_row()]]),
        response("history.page", [None, "other", [chat_row()]]),
    ]))
    block = fetch_history(client)
    assert len(block["items"]) == 1
    assert block["diagnostic"]["stopped_reason"] == "no_new_unique_items"
    assert block["diagnostic"]["coverage_complete"] is False
    _diagnostics, warnings = manage._summarize_scan_sources([block])
    assert warnings and warnings[0]["stopped_reason"] == "no_new_unique_items"


@pytest.mark.parametrize("rpc", [
    response("history.remy_goals", [[]], status=403),
    response("history.remy_goals", [[]], rejection=5),
    response("history.remy_goals", []),
    response("history.remy_goals", [[remy_row(" ")]],),
    response("history.remy_goals", [[[None, "Missing ID"]]]),
    response("history.remy_goals", [[], "next"]),
    response("history.remy_goals", [[remy_row()], 7]),
])
def test_remy_reference_catalog_rejects_unverified_schema(rpc):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=rpc))
    with pytest.raises(RuntimeError):
        asyncio.run(manage._fetch_remy_goal_conversation_refs(client, max_items=100))


def notebook_transport(count=150, *, duplicate_titles=False):
    calls = []
    async def batch(rpcs, **kwargs):
        rpc = rpcs[0]
        if rpc.rpcid == get_contract("notebooks.list").rpc_id:
            rows = [["notebooks/project", ["Math"]]]
            if duplicate_titles:
                rows.append(["notebooks/other", ["Math"]])
            return response("notebooks.list", [None, None, rows])
        assert rpc.rpcid == get_contract("notebooks.chats").rpc_id
        page_size, cursor, filters = json.loads(rpc.payload)
        notebook_id = filters[3]
        calls.append((notebook_id, cursor))
        offset = int(cursor) if cursor else 0
        rows = [chat_row(f"c_{notebook_id.split('/')[-1]}_{i}") for i in range(offset, min(count, offset + page_size))]
        return response("notebooks.chats", [None, str(offset + len(rows)) if offset + len(rows) < count else None, rows])
    return SimpleNamespace(_batch_execute=AsyncMock(side_effect=batch)), calls


def test_deep_history_notebook_scan_uses_each_cursor_once():
    client, calls = notebook_transport()
    summary, _, blocks = asyncio.run(manage._collect_notebook_chat_sources(client, 150))
    assert len(blocks[0]["items"]) == summary[0]["fetched_count"] == 150
    assert calls == [("notebooks/project", None), ("notebooks/project", "100")]


def test_deep_history_distinguishes_same_title_notebook_sources():
    client, _ = notebook_transport(1, duplicate_titles=True)
    summary, _, blocks = asyncio.run(manage._collect_notebook_chat_sources(client, 10))
    assert len(summary) == len(blocks) == 2
    assert len({block["name"] for block in blocks}) == 2
    assert all(block["diagnostic"]["notebook_id"] in block["name"] for block in blocks)


def test_history_merge_does_not_adopt_conflicting_project_identity():
    blocks = [
        {"name": "ui_recent", "items": [{"id": "c_shared", "title": "Title", "project_id": "project-a"}]},
        {"name": "notebook:Other", "items": [{"id": "c_shared", "title": "Title", "project_id": "project-b"}]},
    ]
    rows, sources = manage._merge_conversation_source_items(blocks)
    assert len(rows) == 1 and not rows[0].get("project_id")
    assert "project_id" in rows[0]["metadata_conflicts"]
    assert len(sources["c_shared"]) == 2


def test_history_merge_does_not_replace_conversation_title_with_remy_goal_title():
    blocks = [
        {"name": "remy_goals", "items": [{"id": "c_shared", "title": "Goal title"}]},
        {"name": "ui_recent", "items": [{"id": "c_shared", "title": "Conversation title", "timestamp": 1}]},
    ]
    rows, _ = manage._merge_conversation_source_items(blocks)
    assert rows[0]["title"] == "Conversation title" and rows[0]["metadata_kind"] == "conversation"


def patch_clients(monkeypatch, client):
    initialize = AsyncMock()
    for module in (manage, skill_server):
        monkeypatch.setattr(module, "initialize_client", initialize)
        monkeypatch.setattr(module, "get_gemini_client", lambda: client)
    return initialize


def primary(name="gemini_history", **kwargs):
    server = MCPServer("synthetic-history")
    manage.register_manage_tools(server, layers=["all"])
    async def run():
        return await server.call_tool(name, kwargs)
    return asyncio.run(run())


def result_from_compact(**kwargs):
    content = asyncio.run(skill_server.history(**kwargs))
    return content[0].meta["domain_result"], content[0].text


@pytest.mark.parametrize("surface", ["primary", "compact"])
@pytest.mark.parametrize("action", ["read", "export"])
@pytest.mark.parametrize("history", [
    {"cid": "c_foreign", "turns": [{"role": "model", "text": "private-foreign-marker"}]},
    {"turns": [{"role": "model", "text": "private-foreign-marker"}]},
    {"cid": "c_one", "turns": {"text": "private-foreign-marker"}},
])
def test_history_exact_read_never_returns_unverified_turn_payload(monkeypatch, surface, action, history):
    patch_clients(monkeypatch, SimpleNamespace(read_chat=AsyncMock(return_value=history), list_chats=lambda: []))
    if surface == "primary":
        reply = primary(action=action, chat_id="c_one", response_format="json")
        result, text = domain_result_from_call(reply), str(reply.content)
    else:
        result, text = result_from_compact(action=action, chat_id="c_one")
    assert isinstance(result, dict) and not result["ok"] and result["data"] is None
    assert "private-foreign-marker" not in text


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_history_body_search_marks_wrong_chat_read_as_incomplete(monkeypatch, surface):
    client = SimpleNamespace(
        list_chats=lambda: [{"cid": "c_one", "title": "Neutral"}],
        read_chat=AsyncMock(return_value={"cid": "c_foreign", "turns": [{"role": "model", "text": "private-marker"}]}),
    )
    patch_clients(monkeypatch, client)
    if surface == "primary":
        reply = primary(action="search", query="private-marker", scan_turns=True, response_format="json")
        result, text = domain_result_from_call(reply), str(reply.content)
    else:
        result, text = result_from_compact(action="search", query="private-marker", scan_turns=True)
    assert result["ok"] and result["data"]["matches"] == []
    assert result["data"]["diagnostic"]["turn_scan"]["unverified_count"] == 1
    assert result["meta"]["verification_status"] == "partial_turn_scan"
    assert "c_foreign" not in text


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_history_raw_transport_error_is_not_returned_or_logged(monkeypatch, caplog, surface):
    patch_clients(monkeypatch, SimpleNamespace(read_chat=AsyncMock(side_effect=RuntimeError("private-transport-marker"))))
    if surface == "primary":
        reply = primary(action="read", chat_id="c_one", response_format="json")
        result, text = domain_result_from_call(reply), str(reply.content)
    else:
        result, text = result_from_compact(action="read", chat_id="c_one")
    assert not result["ok"] and result["data"] is None
    assert "private-transport-marker" not in text and "private-transport-marker" not in caplog.text


def test_history_facade_initializes_once_before_private_read(monkeypatch):
    initialize = patch_clients(monkeypatch, SimpleNamespace(list_chats=lambda: [{"cid": "c_one", "title": "Synthetic"}]))
    reply = primary(action="list", response_format="json")
    assert domain_result_from_call(reply)["ok"] and initialize.await_count == 1


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_history_cache_is_not_claimed_as_exhaustive_remote_catalog(monkeypatch, surface):
    patch_clients(monkeypatch, SimpleNamespace(list_chats=lambda: []))
    if surface == "primary":
        result = domain_result_from_call(primary(action="list", response_format="json"))
    else:
        result, _ = result_from_compact(action="list")
    assert result["ok"] and result["data"]["total_count"] == 0
    assert result["data"]["total_count_is_exact"] is False
    assert result["data"]["diagnostic"]["coverage_complete"] is False


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_history_cache_invalid_or_duplicate_identity_cannot_report_success(monkeypatch, surface):
    patch_clients(monkeypatch, SimpleNamespace(list_chats=lambda: [
        {"cid": "c_one", "title": "One"}, {"cid": "c_one", "title": "Two"},
    ]))
    if surface == "primary":
        result = domain_result_from_call(primary(action="list", response_format="json"))
    else:
        result, _ = result_from_compact(action="list")
    assert not result["ok"] and result["data"] is None


def test_compact_uses_verified_fresh_catalog_when_rpc_is_available(monkeypatch):
    client = SimpleNamespace(
        list_chats=lambda: [{"cid": "c_stale", "title": "Stale"}],
        _batch_execute=AsyncMock(side_effect=[
            response("history.page", [None, None, [chat_row("c_fresh", "Fresh")]]),
            response("history.page", [None, None, []]),
        ]),
    )
    patch_clients(monkeypatch, client)
    result, _ = result_from_compact(action="list")
    assert result["ok"] and [row["id"] for row in result["data"]["items"]] == ["c_fresh"]
    assert client._batch_execute.await_count == 2


def test_history_diagnostics_do_not_publish_titles_from_unrequested_pages():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "history.page", [None, None, [chat_row("c_one"), chat_row("c_two", "private-unreturned-title")]],
    )))
    block = fetch_history(client, max_items=1)
    assert "private-unreturned-title" not in str(block["diagnostic"])
    assert len(block["items"]) == 1 and block["diagnostic"]["rows_omitted"]


def test_deep_notebook_scan_honors_shared_page_budget():
    client, calls = notebook_transport(150)
    summary, _, blocks = asyncio.run(manage._collect_notebook_chat_sources(client, 150, page_size=20, max_pages=1))
    assert len(calls) == 1 and len(blocks[0]["items"]) == 20
    assert not summary[0]["coverage_complete"] and summary[0]["stopped_reason"] == "max_pages"


def test_missing_compact_cache_capability_is_not_empty_success(monkeypatch):
    patch_clients(monkeypatch, SimpleNamespace())
    result, _ = result_from_compact(action="list")
    assert not result["ok"] and result["data"] is None and result["error"]["code"] == "CAPABILITY_UNAVAILABLE"


def test_compact_projection_preserves_cache_coverage_evidence(monkeypatch):
    patch_clients(monkeypatch, SimpleNamespace(list_chats=lambda: []))
    result = domain_result_from_call(primary(action="list", response_format="compact"))
    assert result["ok"] and result["data"]["total_count_is_exact"] is False
    assert result["data"]["coverage"]["coverage_complete"] is False


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_noncanonical_private_chat_id_rejected_before_initialization(monkeypatch, surface):
    read = AsyncMock()
    initialize = patch_clients(monkeypatch, SimpleNamespace(read_chat=read))
    if surface == "primary":
        result = domain_result_from_call(primary(action="read", chat_id="c_one\nforeign"))
    else:
        result, _ = result_from_compact(action="read", chat_id="c_one\nforeign")
    assert not result["ok"] and result["error"]["code"] == "INVALID_ARGUMENT"
    assert initialize.await_count == read.await_count == 0


def test_truncated_body_search_reports_incomplete_text_scope(monkeypatch):
    patch_clients(monkeypatch, SimpleNamespace(list_chats=lambda: [{"cid": "c_one", "title": "Neutral"}],
        read_chat=AsyncMock(return_value={"cid": "c_one", "turns": [{"role": "model", "text": "a" * 2000 + "needle"}]})))
    result = domain_result_from_call(primary(action="search", query="needle", scan_turns=True, max_chars_per_turn=100))
    assert result["ok"] and result["data"]["matches"] == []
    assert result["data"]["diagnostic"]["turn_scan"]["truncated_turn_count"] == 1
    assert result["meta"]["verification_status"] == "partial_turn_scan"


def test_deep_scan_counts_goal_references_separately_from_verified_conversation_metadata(monkeypatch):
    patch_clients(monkeypatch, SimpleNamespace(_batch_execute=AsyncMock()))
    monkeypatch.setattr(manage, "_fetch_conversation_metadata_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(manage, "_fetch_remy_goal_conversation_refs", AsyncMock(return_value={
        "name": "remy_goals", "items": [{"id": "c_goal", "title": "Goal"}],
        "diagnostic": {"coverage_complete": True, "stopped_reason": "no_next_page_token"},
    }))
    result = domain_result_from_call(primary(action="scan", include_notebook_chats=False, include_remy_goals=True))
    assert result["ok"] and result["data"]["goal_reference_count"] == 1
    assert result["data"]["items"][0]["metadata_kind"] == "goal_reference"
