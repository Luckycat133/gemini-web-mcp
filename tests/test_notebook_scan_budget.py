"""Deep history scans must budget actual per-notebook RPCs, not local slices."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gemini_web_core.infrastructure.rpc_contracts import get_contract
from mcp import Client
import pytest

from src.adapters.mcp_sdk import MCPServer
from src.onboarding import domain_result_from_call
from src.services.notebooks import NotebookChatReadError, NotebookScanCursor, fetch_notebook_chats
from src.tools import manage


def _scan(monkeypatch, sizes, *, fault=None, legacy=False, response_format="json", **options):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-owner")
    requests = []

    async def batch(calls, *, source_path, **kwargs):
        request, = calls
        if request.rpcid == get_contract("notebooks.list").rpc_id:
            body = [None, None, [[name, [name]] for name in sizes]]
        elif source_path == "/app":
            body = [None, None, []]
        else:
            limit, token, filters = json.loads(request.payload)
            notebook = filters[3]
            assert source_path == f"/notebook/{notebook}"
            start = int(token.removeprefix("cursor-")) if token else 0
            requests.append((notebook, start, limit))
            end = min(start + limit, sizes[notebook])
            rows = [[f"c_{notebook}_{index}", "synthetic-title"] for index in range(start, end)]
            next_token = f"cursor-{end}" if end < sizes[notebook] else None
            if start and fault == "duplicate_chat_id":
                rows[0][0] = f"c_{notebook}_0"
            if start and fault == "repeated_page_token":
                next_token = token
            if start and fault == "oversized_page":
                rows.append(["c_extra", "unexpected"])
            if start and fault == "account_switch":
                monkeypatch.setenv("GEMINI_PSID", "synthetic-replacement")
            body = [None, next_token, rows]
        text = json.dumps([["wrb.fr", request.rpcid, json.dumps(body)]])
        return SimpleNamespace(text=text, status_code=200)

    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setattr(manage, "get_gemini_client", lambda: SimpleNamespace(_batch_execute=batch))
    tool = "gemini_scan_chat_history_sources" if legacy else "gemini_history"
    server = MCPServer("notebook-budget")
    manage.register_history_tools(server, {tool}, compact=not legacy)
    if not legacy:
        options["action"] = "scan"

    async def run():
        async with Client(server, mode="auto", cache=None) as client:
            return await client.call_tool(tool, {
                "include_remy_goals": False, "response_format": response_format, **options,
            })

    return asyncio.run(run()), requests


@pytest.mark.parametrize("legacy", [True, False])
def test_each_notebook_has_its_own_rpc_budget_and_truncation_warning(monkeypatch, legacy):
    reply, requests = _scan(monkeypatch, {"first": 7, "second": 4}, legacy=legacy, page_size=2, max_pages_per_source=2)
    assert requests == [("first", 0, 2), ("first", 2, 2), ("second", 0, 2), ("second", 2, 2)]
    payload = json.loads(reply.content[0].text)
    assert payload["total_count"] == 8
    assert [book["fetched_count"] for book in payload["notebooks"]["items"]] == [4, 4]
    assert [(w["source"], w["stopped_reason"]) for w in payload["coverage_warnings"]] == [
        ("notebook:first", "max_pages"),
    ]
    assert "cursor-" not in str(reply)


def test_notebook_item_cap_limits_the_final_request_and_warns_in_markdown(monkeypatch):
    reply, requests = _scan(monkeypatch, {"book": 7}, page_size=3, max_items_per_source=4, response_format="markdown")
    assert requests == [("book", 0, 3), ("book", 3, 1)]
    assert "notebook:book: max_items" in reply.content[0].text


def test_deep_scan_does_not_replay_earlier_notebook_pages(monkeypatch):
    reply, requests = _scan(monkeypatch, {"book": 301})
    assert requests == [("book", start, 100) for start in (0, 100, 200, 300)]
    payload = json.loads(reply.content[0].text)
    assert payload["total_count"] == 301 and payload["coverage_warnings"] == []
    assert [page["count"] for page in payload["notebooks"]["items"][0]["pages"]] == [100, 100, 100, 1]


def test_page_limit_counts_actual_requests_even_for_large_notebooks(monkeypatch):
    reply, requests = _scan(monkeypatch, {"book": 301}, max_pages_per_source=1)
    assert requests == [("book", 0, 100)]
    payload = json.loads(reply.content[0].text)
    assert payload["total_count"] == 100
    assert payload["coverage_warnings"][0]["stopped_reason"] == "max_pages"


@pytest.mark.parametrize("fault", ["duplicate_chat_id", "repeated_page_token", "oversized_page", "account_switch"])
def test_notebook_cursor_rejects_invalid_continuations_without_returning_partial_data(monkeypatch, fault):
    reply, requests = _scan(monkeypatch, {"book": 7}, page_size=2, fault=fault)
    assert requests == [("book", 0, 2), ("book", 2, 2)]
    if fault == "account_switch":
        assert domain_result_from_call(reply)["error"]["code"] == "AUTH_REQUIRED"
    else:
        assert fault in reply.content[0].text
    assert "synthetic-title" not in str(reply)


def test_exact_item_cap_and_proven_empty_notebook_do_not_report_truncation(monkeypatch):
    reply, requests = _scan(monkeypatch, {"full": 3, "empty": 0}, page_size=2, max_items_per_source=3)
    assert requests == [("full", 0, 2), ("full", 2, 1), ("empty", 0, 2)]
    payload = json.loads(reply.content[0].text)
    assert payload["total_count"] == 3 and payload["coverage_warnings"] == []


@pytest.mark.parametrize(("notebook", "offset"), [("other", 0), ("first", 7)])
def test_inconsistent_cursor_is_refused_before_dispatch(notebook, offset):
    client = SimpleNamespace(_batch_execute=AsyncMock())
    with pytest.raises(NotebookChatReadError, match="invalid_cursor"):
        asyncio.run(fetch_notebook_chats(client, notebook, 10, offset, cursor=NotebookScanCursor("first")))
    client._batch_execute.assert_not_awaited()
