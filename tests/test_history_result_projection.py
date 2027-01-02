"""History-result data matching and literal presentation, using synthetic DTOs only."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from src import skill_server
from src.adapters.history import compact_history_content
from src.adapters.mcp_sdk import MCPServer, TextContent
from src.tools import manage

SURFACES = ("primary", "compact_json", "skill")


def client_with(rows=(), turns=None):
    reads = turns or {}
    async def read(chat_id, *, limit):
        value = reads[chat_id]
        if isinstance(value, BaseException):
            raise value
        return value if value is None else {"cid": chat_id, "turns": value}
    return NS(list_chats=lambda: list(rows), read_chat=AsyncMock(side_effect=read))


def row(cid="c_fixture", title="Synthetic record", **extra):
    return {"cid": cid, "title": title, **extra}


def turn(text, role="model"):
    return {"role": role, "text": text}


def patch_client(monkeypatch, client):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    for module in (manage, skill_server):
        monkeypatch.setattr(module, "initialize_client", AsyncMock())
        monkeypatch.setattr(module, "get_gemini_client", lambda: client)


def result_for(monkeypatch, client, surface, action, *, arguments=None, response_format="markdown"):
    patch_client(monkeypatch, client)
    args = dict(arguments or {})
    if surface == "skill":
        args.pop("turns_per_chat", None)
        args.pop("max_chars_per_turn", None)
        args.pop("include_metadata", None)
        content = asyncio.run(skill_server.history(action=action, **args))
    else:
        server = MCPServer("synthetic-history-projection")
        manage.register_history_tools(server, {"gemini_history"})
        fmt = "compact" if surface == "compact_json" else response_format

        async def run():
            return (await server.call_tool("gemini_history", {
                "action": action, "response_format": fmt, **args,
            })).content
        content = asyncio.run(run())
    block = content[0]
    return block.meta["domain_result"], block.text


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("query", ["truncated", "...", "[truncated]"])
def test_artificial_display_truncation_marker_never_becomes_a_search_match(monkeypatch, surface, query):
    client = client_with([row()], {"c_fixture": [turn("Z" * 5000)]})
    result, text = result_for(monkeypatch, client, surface, "search", arguments={
        "query": query, "scan_turns": True, "max_chars_per_turn": 100,
    })
    assert result["ok"] and result["data"]["matches"] == []
    assert result["data"]["match_count"] == 0
    coverage = result["data"].get("diagnostic", result["data"].get("coverage"))["turn_scan"]
    assert coverage["truncated_turn_count"] == 1 and coverage["complete"] is False
    client.read_chat.assert_awaited_once()
    assert "no matches" in text.lower() or "未在当前" in text or surface == "compact_json"


@pytest.mark.parametrize("surface", SURFACES)
def test_literal_marker_in_returned_source_text_remains_searchable(monkeypatch, surface):
    client = client_with([row()], {"c_fixture": [turn("Literal ...[truncated] is original")]})
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={
        "query": "truncated", "scan_turns": True,
    })
    snippet, = result["data"]["matches"][0]["snippets"]
    assert snippet["text"] == "Literal ...[truncated] is original"
    assert not snippet.get("text_truncated")
    assert snippet["matched_in"] == ["text"]
    assert snippet["match_span"] == [12, 21]


@pytest.mark.parametrize("surface", SURFACES)
def test_synthetic_untitled_display_fallback_is_not_searchable_metadata(monkeypatch, surface):
    client = client_with([row("c_empty", ""), row("c_literal", "Untitled")])
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={"query": "untitled"})
    assert result["ok"]
    assert [item["id"] for item in result["data"]["matches"]] == ["c_literal"]
    assert result["data"]["matches"][0]["matched_fields"] == ["title"]
    client.read_chat.assert_not_awaited()


@pytest.mark.parametrize("surface", SURFACES)
def test_blank_observed_title_fallback_is_explicit_in_list_and_id_matches(monkeypatch, surface):
    client = client_with([row("c_empty", "")])
    listed, _ = result_for(monkeypatch, client, surface, "list")
    item, = listed["data"]["items"]
    assert item["title"] == "Untitled" and item["title_observed"] is False
    matched, _ = result_for(monkeypatch, client, surface, "search", arguments={"query": "empty"})
    item, = matched["data"]["matches"]
    assert item["matched_fields"] == ["id"] and item["title_observed"] is False
    client.read_chat.assert_not_awaited()


@pytest.mark.parametrize("surface", SURFACES)
def test_turn_limit_is_partial_even_when_every_returned_turn_is_verified(monkeypatch, surface):
    client = client_with([row()], {"c_fixture": [turn("Nothing inside the observed prefix")]})
    result, text = result_for(monkeypatch, client, surface, "search", arguments={
        "query": "absent", "scan_turns": True, "turns_per_chat": 1, "limit": 1,
    })
    data = result["data"]
    coverage = data.get("diagnostic", data.get("coverage"))["turn_scan"]
    assert coverage["verified_count"] == 1 and coverage["turn_limits_reached_count"] == 1
    assert coverage["complete"] is False and result["meta"]["verification_status"] == "partial_turn_scan"
    assert "turn_scan_limit_reached" in {warning["code"] for warning in result["warnings"]}
    assert "turn limit" in text.lower() or "turn 上限" in text or surface == "compact_json"


def test_mixed_search_coverage_reports_all_independent_bounds_and_no_raw_error(monkeypatch):
    client = client_with([row("c_error"), row("c_bound")], {
        "c_error": RuntimeError("synthetic-private-error-not-for-display"),
        "c_bound": [turn("needle " + "X" * 5000)],
    })
    result, text = result_for(monkeypatch, client, "primary", "search", arguments={
        "query": "needle", "scan_turns": True, "turns_per_chat": 1, "max_chars_per_turn": 100,
    })
    assert result["ok"]
    assert result["data"]["diagnostic"]["turn_scan"] == {
        "attempted_count": 2, "verified_count": 1, "unverified_count": 1,
        "truncated_turn_count": 1, "turn_limits_reached_count": 1, "complete": False,
    }
    assert {warning["code"] for warning in result["warnings"]} >= {
        "turn_scan_unverified", "turn_search_truncated", "turn_scan_limit_reached",
    }
    assert "synthetic-private-error-not-for-display" not in text
    snippet, = result["data"]["matches"][0]["snippets"]
    assert snippet["text"].endswith("\n...[truncated]") and snippet["text_truncated"] is True
    assert snippet["match_span"] == [0, 6] and snippet["matched_in"] == ["text"]


@pytest.mark.parametrize("surface", SURFACES)
def test_case_insensitive_match_evidence_uses_original_codepoint_ranges(monkeypatch, surface):
    client = client_with([row()], {"c_fixture": [turn("İx Needle preceded by Unicode")]})
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={"query": "needle", "scan_turns": True})
    snippet, = result["data"]["matches"][0]["snippets"]
    start, stop = snippet["match_span"]
    assert (start, stop) == (3, 9) and snippet["text"][start:stop] == "Needle"
    assert snippet["matched_in"] == ["text"]


@pytest.mark.parametrize("surface", SURFACES)
def test_role_only_match_does_not_forge_a_text_span(monkeypatch, surface):
    client = client_with([row()], {"c_fixture": [turn("Ordinary text unrelated to query", role="Example-special-role")]})
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={"query": "special", "scan_turns": True})
    snippet, = result["data"]["matches"][0]["snippets"]
    assert snippet["matched_in"] == ["role"] and "match_span" not in snippet


def test_compact_preview_keeps_a_real_tail_match_visible_without_extra_reads(monkeypatch):
    body = "A" * 650 + "Needle-tail" + "B" * 250
    client = client_with([row()], {"c_fixture": [turn(body)]})
    result, text = result_for(monkeypatch, client, "skill", "search", arguments={"query": "needle-tail", "scan_turns": True})
    assert result["data"]["matches"][0]["snippets"][0]["text"] == body
    assert "Needle-tail" in text and "A" * 241 not in text
    assert "…" in text
    client.read_chat.assert_awaited_once()


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("action", ["read", "export"])
def test_capped_single_history_read_reports_exact_bounded_observation(monkeypatch, surface, action):
    client = client_with([row()], {"c_fixture": [turn("First"), turn("Unrequested other turn")]})
    result, text = result_for(monkeypatch, client, surface, action, arguments={"chat_id": "c_fixture", "limit": 1})
    data = result["data"]
    assert result["ok"] and data["count"] == 1
    assert [item["text"] for item in data["turns"]] == ["First"]
    coverage = data["turn_read"]
    assert coverage["found"] is True and coverage["turn_limits_reached_count"] == 1
    assert coverage["complete"] is False and result["meta"]["verification_status"] == "partial_turn_read"
    assert "Unrequested other turn" not in text
    assert "turn limit" in text.lower() or "turn 上限" in text or surface == "compact_json"
    client.read_chat.assert_awaited_once_with("c_fixture", limit=1)


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("action", ["read", "export"])
def test_truncated_single_history_read_carries_actual_scope(monkeypatch, surface, action):
    client = client_with([row()], {"c_fixture": [turn("W" * 21000)]})
    result, text = result_for(monkeypatch, client, surface, action, arguments={
        "chat_id": "c_fixture", "limit": 10, "max_chars_per_turn": 200,
    })
    coverage = result["data"]["turn_read"]
    assert coverage["found"] is True and coverage["truncated_turn_count"] == 1
    assert result["meta"]["verification_status"] == "partial_turn_read"
    assert result["data"]["turns"][0]["text"].endswith("\n...[truncated]")
    assert "truncated" in text.lower() or "截断" in text
    client.read_chat.assert_awaited_once_with("c_fixture", limit=10)


@pytest.mark.parametrize("action", ["read", "export"])
@pytest.mark.parametrize("surface", SURFACES)
def test_not_observed_chat_remains_distinct_from_an_observed_empty_turn_list(monkeypatch, surface, action):
    unavailable = client_with([row()], {"c_fixture": None})
    result, text = result_for(monkeypatch, unavailable, surface, action, arguments={"chat_id": "c_fixture"})
    assert result["ok"] and result["meta"]["verification_status"] == "not_observed"
    assert result["data"]["turn_read"]["found"] is False
    assert result["data"]["turn_read"]["unverified_count"] == 1
    if surface == "compact_json":
        assert json.loads(text)["turn_read"]["found"] is False
    else:
        assert "not observed" in text.lower() or "未找到聊天" in text
    observed, _ = result_for(monkeypatch, client_with([row()], {"c_fixture": []}), surface, action, arguments={"chat_id": "c_fixture"})
    assert observed["ok"] and observed["meta"]["details"]["found"] is True
    assert observed["data"]["count"] == 0 and observed["meta"]["verification_status"] == "observed"


@pytest.mark.parametrize("surface", ("primary", "skill"))
def test_empty_offset_page_does_not_claim_nonempty_catalog_has_no_chats(monkeypatch, surface):
    result, text = result_for(monkeypatch, client_with([row()]), surface, "list", arguments={"offset": 5})
    assert result["data"]["total_count"] == 1 and result["data"]["offset"] == 5
    assert result["data"]["count"] == 0 and not result["data"]["has_more"]
    assert "offset=5" in text and "1" in text
    assert "page" in text.lower() or "当前页" in text


@pytest.mark.parametrize("surface", ("primary", "skill"))
def test_history_search_visible_empty_match_is_scoped_not_global(monkeypatch, surface):
    client = client_with([row()])
    result, text = result_for(monkeypatch, client, surface, "search", arguments={"query": "not-present"})
    assert result["data"]["total_count_is_exact"] is False
    assert "current" in text.lower() or "当前" in text
    assert "catalog" in text.lower() or "目录" in text
    client.read_chat.assert_not_awaited()


@pytest.mark.parametrize("surface", ("primary", "skill"))
@pytest.mark.parametrize("action", ["list", "search", "export"])
def test_observed_title_is_literal_one_row_but_typed_data_stays_exact(monkeypatch, surface, action):
    title = "Fixture\n2. Pretend row\u202e <tag> [label] " + "Z" * 3000
    client = client_with([row(title=title)], {"c_fixture": [turn("body")]})
    result, text = result_for(monkeypatch, client, surface, action, arguments={
        "query": "Fixture", "chat_id": "c_fixture",
    })
    if action == "list":
        observed = result["data"]["items"][0]
    elif action == "search":
        observed = result["data"]["matches"][0]
    else:
        observed = result["data"]["metadata"]
    assert observed["title"] == title
    assert "Fixture" in text and "\n2. Pretend row" not in text and "\u202e" not in text
    assert "<tag>" not in text and "Z" * 1025 not in text and "shortened" in text


@pytest.mark.parametrize("surface", ("primary", "skill"))
@pytest.mark.parametrize("action", ["read", "export"])
def test_turn_role_and_ambiguous_body_are_framed_without_rewriting_typed_body(monkeypatch, surface, action):
    role = "model\n2. Pretend role\u202e [label]"
    body = "Example\n### 2. Pretend heading\n```plain\nexample code\n```"
    client = client_with([row()], {"c_fixture": [turn(body, role), turn("Actual second", "user")]})
    result, text = result_for(monkeypatch, client, surface, action, arguments={"chat_id": "c_fixture", "limit": 10})
    assert result["data"]["turns"] == [turn(body, role), turn("Actual second", "user")]
    assert "\n2. Pretend role" not in text and "\u202e" not in text
    assert body in text
    assert "````\n" + body + "\n````" in text
    assert "Actual second" in text


@pytest.mark.parametrize("surface", ("primary", "skill"))
def test_export_metadata_warning_is_visible_without_losing_body(monkeypatch, surface):
    client = NS(read_chat=AsyncMock(return_value={"cid": "c_fixture", "turns": [turn("Body retained")]}),
                list_chats=lambda: (_ for _ in ()).throw(RuntimeError("private-metadata-error")))
    result, text = result_for(monkeypatch, client, surface, "export", arguments={"chat_id": "c_fixture"})
    assert result["ok"] and result["data"]["metadata"]["metadata_warning"] == "RuntimeError"
    assert "Body retained" in text and "private-metadata-error" not in text
    assert "metadata" in text.lower() and "unverified" in text.lower()


@pytest.mark.parametrize("surface", ("primary", "skill"))
def test_history_snippet_metadata_is_literal_without_losing_match(monkeypatch, surface):
    role = "role\n2. Pretend row\u202e"
    body = "Needle\rsecond\u202e <tag>"
    client = client_with([row()], {"c_fixture": [turn(body, role)]})
    result, text = result_for(monkeypatch, client, surface, "search", arguments={"query": "needle", "scan_turns": True})
    assert result["data"]["matches"][0]["snippets"][0]["text"] == body
    assert "Needle" in text and "\n2. Pretend row" not in text and "\u202e" not in text
    assert "\r" not in text and "<tag>" not in text


def test_compact_projection_does_not_alias_mutable_scan_or_export_evidence():
    for action in ("scan", "export"):
        original = {"items": [{"id": "c_fixture", "metadata_conflicts": ["title"]}],
                    "coverage_warnings": [{"source": "fixture"}], "total_count_is_exact": False}
        content = [TextContent(type="text", text="original", _meta={
            "domain_result": {"ok": True, "data": original, "meta": {"verification_status": "observed"}},
        })]
        result = compact_history_content(action, content)
        projected = result[0].meta["domain_result"]["data"]
        assert projected == original and json.loads(result[0].text) == original
        projected["items"][0]["metadata_conflicts"].append("timestamp")
        assert content[0].meta["domain_result"]["data"]["items"][0]["metadata_conflicts"] == ["title"]


def test_deep_scan_labels_goal_only_references_and_conflicts_literally(monkeypatch):
    client = NS(_batch_execute=AsyncMock())
    patch_client(monkeypatch, client)
    source = "notebook:Label\n2. Pretend source"
    rows = [
        {"name": "ui_recent", "items": [row("c_shared", "Title A")], "diagnostic": {"coverage_complete": True}},
        {"name": source, "items": [row("c_shared", "Title B")], "diagnostic": {"coverage_complete": True}},
    ]
    monkeypatch.setattr(manage, "_fetch_conversation_metadata_sources", AsyncMock(return_value=rows))
    monkeypatch.setattr(manage, "_fetch_remy_goal_conversation_refs", AsyncMock(return_value={
        "name": "remy_goals", "items": [row("c_goal", "Goal")], "diagnostic": {"coverage_complete": True},
    }))
    result, text = result_for(monkeypatch, client, "primary", "scan", arguments={"include_notebook_chats": False})
    assert result["ok"] and result["data"]["goal_reference_count"] == 1
    assert "\n2. Pretend source" not in text and "c_goal" in text
    assert "goal reference" in text.lower() or "仅引用" in text
    assert "metadata conflicts" in text.lower() or "元数据冲突" in text
    client._batch_execute.assert_not_awaited()


@pytest.mark.parametrize("surface", SURFACES)
def test_missing_title_does_not_add_a_title_match_when_real_id_matches(monkeypatch, surface):
    client = client_with([row("c_untitled", "")])
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={"query": "untitled"})
    item, = result["data"]["matches"]
    assert item["matched_fields"] == ["id"] and item["title_observed"] is False
    client.read_chat.assert_not_awaited()


@pytest.mark.parametrize("surface", SURFACES)
def test_search_preserves_page_before_filtering_and_does_not_read_other_pages(monkeypatch, surface):
    client = client_with([row("c_before", "Needle"), row("c_this", "Neutral"), row("c_after", "Needle")],
                         {"c_this": [turn("Only this page")]})
    result, _ = result_for(monkeypatch, client, surface, "search", arguments={
        "query": "needle", "scan_turns": True, "offset": 1, "limit": 1,
    })
    data = result["data"]
    assert result["ok"] and data["matches"] == [] and data["match_count"] == 0
    assert data["offset"] == 1 and data["scanned_count"] == data["count"] == 1
    assert data["has_more"] is True and data["next_offset"] == 2
    assert client.read_chat.await_args.args == ("c_this",) and client.read_chat.await_count == 1


@pytest.mark.parametrize("surface", SURFACES)
def test_export_metadata_title_fallback_is_not_an_observed_title(monkeypatch, surface):
    client = client_with([row(title="")], {"c_fixture": [turn("Body retained")]})
    result, text = result_for(monkeypatch, client, surface, "export", arguments={"chat_id": "c_fixture"})
    assert result["ok"] and result["data"]["metadata"]["title"] == "Untitled"
    assert result["data"]["metadata"]["title_observed"] is False
    assert result["data"]["turns"][0]["text"] == "Body retained"
    assert "not observed" in text.lower() or surface == "compact_json"


def test_export_metadata_warning_has_an_independent_typed_status(monkeypatch):
    client = NS(read_chat=AsyncMock(return_value={"cid": "c_fixture", "turns": [turn("Body retained")]}),
                list_chats=lambda: (_ for _ in ()).throw(RuntimeError("private-metadata-error")))
    result, text = result_for(monkeypatch, client, "primary", "export", arguments={"chat_id": "c_fixture"}, response_format="json")
    assert result["ok"] and result["meta"]["verification_status"] == "partial_export_metadata"
    assert result["data"]["metadata"]["metadata_observed"] is False
    assert "history_export_metadata_unverified" in {warning["code"] for warning in result["warnings"]}
    assert json.loads(text)["turns"][0]["text"] == "Body retained"


def test_export_without_requested_metadata_does_not_read_catalog(monkeypatch):
    reader = AsyncMock(return_value={"cid": "c_fixture", "turns": [turn("Body retained")]})
    def unwanted():
        raise AssertionError("unrequested metadata")
    result, _ = result_for(monkeypatch, NS(read_chat=reader, list_chats=unwanted), "primary", "export", arguments={
        "chat_id": "c_fixture", "include_metadata": False,
    }, response_format="json")
    assert result["ok"] and "metadata" not in result["data"]
    assert result["meta"]["verification_status"] == "observed"
    reader.assert_awaited_once()


def test_invalid_utf8_in_delivered_history_metadata_or_body_is_not_published(monkeypatch):
    from src.services.history_catalog import HistoryReadError, merge_history_sources, verified_history_row
    from src.services.history_reads import verified_read_chat
    with pytest.raises(HistoryReadError, match="changed_shape"):
        verified_history_row(row(title="not UTF-8 \ud800"))
    with pytest.raises(HistoryReadError, match="invalid_history_source"):
        merge_history_sources([{"name": "source\ud800", "items": [row()]}])
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    client = client_with([], {"c_fixture": [turn("bad\ud800")]})
    with pytest.raises(HistoryReadError, match="changed_turn_shape"):
        asyncio.run(verified_read_chat(client, "c_fixture", 10, 200))


def test_invalid_utf8_outside_the_observed_prefix_does_not_invalidate_the_prefix(monkeypatch):
    from src.services.history_reads import verified_read_chat
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    client = client_with([], {"c_fixture": [turn("F" * 201 + "\ud800")]})
    result = asyncio.run(verified_read_chat(client, "c_fixture", 10, 200))
    assert result.ok and result.data["turns"][0]["text"] == "F" * 200 + "\n...[truncated]"
    assert "\ud800" not in result.data["turns"][0]["text"]


def test_contradictory_remote_more_cannot_claim_exact_catalog_count():
    from src.services.history_reads import verified_list_chats
    result = verified_list_chats([row()], 1, 0, diagnostic={"coverage_complete": True, "has_remote_more": True})
    assert result.ok and result.data["total_count_is_exact"] is False
    assert result.data["diagnostic"]["coverage_complete"] is False
    assert result.data["has_more"] is True and result.data["next_offset"] == 1


def test_core_snippet_mismatch_does_not_publish_unbound_match(monkeypatch):
    from src.domain import DomainResult
    from src.services import history_reads
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    client = client_with([row()], {"c_fixture": [turn("Needle observed")]})

    async def mismatched(wrapped, chats, query, limit, offset, **kwargs):
        await wrapped.read_chat("c_fixture", limit=20)
        return DomainResult.success({
            "query": query, "scan_turns": True, "total_count": 1, "count": 1, "limit": limit,
            "offset": offset, "scanned_count": 1, "match_count": 1, "has_more": False, "next_offset": None,
            "diagnostic": {"coverage_complete": True},
            "matches": [{"id": "c_fixture", "title": "Synthetic record", "matched_fields": ["turn"],
                         "snippets": [{"turn_index": 1, "role": "model", "text": "Unbound evidence"}]}],
        }, verification_status="observed")

    monkeypatch.setattr(history_reads, "search_chats_result", mismatched)
    result = asyncio.run(history_reads.verified_search_chats(client, [row()], "needle", 10, 0, scan_turns=True))
    assert result.ok and result.data["matches"] == []
    assert result.data["match_count"] == 0 and result.data["diagnostic"]["snippet_projection_unverified_count"] == 1
    assert result.data["diagnostic"]["turn_scan"]["complete"] is False
    assert result.meta.verification_status == "partial_turn_scan"


def test_export_preserves_observed_metadata_conflicts_from_exact_catalog_row(monkeypatch):
    from src.services.history_reads import verified_export_chat
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    client = client_with([], {"c_fixture": [turn("Body retained")]})
    loader = AsyncMock(return_value=[row(title="Disputed title", metadata_conflicts=["title", "is_pinned"],
                                       metadata_kind="conversation")])
    result = asyncio.run(verified_export_chat(client, "c_fixture", 10, 200, metadata_loader=loader))
    assert result.ok and result.data["turns"][0]["text"] == "Body retained"
    assert result.data["metadata"]["metadata_conflicts"] == ["is_pinned", "title"]
    assert result.meta.verification_status == "partial_export_metadata"
    assert "history_export_metadata_conflicted" in {warning.code for warning in result.warnings}


def test_goal_reference_cannot_be_used_as_the_exact_exported_conversation_title(monkeypatch):
    from src.services.history_reads import verified_export_chat
    monkeypatch.setenv("GEMINI_PSID", "synthetic-history-projection-r37")
    client = client_with([], {"c_fixture": [turn("Body retained")]})
    loader = AsyncMock(return_value=[row(title="Unrelated goal title", metadata_kind="goal_reference")])
    result = asyncio.run(verified_export_chat(client, "c_fixture", 10, 200, metadata_loader=loader))
    assert result.ok and result.data["turns"][0]["text"] == "Body retained"
    assert "title" not in result.data["metadata"] and result.data["metadata"]["metadata_observed"] is False


def test_duplicate_source_blocks_cannot_silently_overwrite_source_count():
    from src.services.history_catalog import HistoryReadError, merge_history_sources
    with pytest.raises(HistoryReadError, match="duplicate_history_source"):
        merge_history_sources([{"name": "ui_recent", "items": [row("c_first")]},
                               {"name": "ui_recent", "items": [row("c_second")]}])


@pytest.mark.parametrize("surface", ("primary", "skill"))
def test_unobserved_identity_remains_literal_in_visible_not_found_message(monkeypatch, surface):
    identity = "c_[literal]"
    result, text = result_for(monkeypatch, client_with([], {identity: None}), surface, "read",
                              arguments={"chat_id": identity})
    assert result["data"]["chat_id"] == identity and not result["data"]["turn_read"]["found"]
    assert r"c_\[literal\]" in text or r"c\_\[literal\]" in text


def test_embedded_comment_cannot_swallow_the_next_visible_turn(monkeypatch):
    body = "Historical content <!-- unterminated comment"
    client = client_with([row()], {"c_fixture": [turn(body), turn("Next visible turn", "user")]})
    result, text = result_for(monkeypatch, client, "primary", "read", arguments={"chat_id": "c_fixture"})
    assert result["data"]["turns"][0]["text"] == body
    assert "```\n" + body + "\n```" in text and "### 2. user\nNext visible turn" in text
