"""Pure synthetic evidence tests for primary/compact account metadata surfaces."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.infrastructure.rpc_contracts import get_contract
from gemini_webapi.constants import GRPC
from src import skill_server
from src.adapters.mcp_sdk import MCPServer
from src.services.account import sanitize_account_status
from src.surfaces import function
from src.tools import manage


@pytest.fixture(autouse=True)
def own_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-a")


def wire(key, body, *, status=200, reject=None, duplicate=False):
    rpcid = get_contract(key).rpc_id if key != "compute_quota" else GRPC.GET_USAGE_INFO
    frame = ["wrb.fr", rpcid, json.dumps(body), None, None, [reject] if reject is not None else None, "generic"]
    return SimpleNamespace(status_code=status, text=json.dumps([frame, frame] if duplicate else [frame]))


def fake_client(*responses):
    return SimpleNamespace(_batch_execute=AsyncMock(side_effect=responses))


def patch_client(monkeypatch, client, *, initializer=None):
    for module in (manage, skill_server, function):
        monkeypatch.setattr(module, "get_gemini_client", lambda: client)
        monkeypatch.setattr(module, "initialize_client", initializer or AsyncMock(return_value=None))


def primary(surface, **kwargs):
    async def run():
        server = MCPServer("inventory-fixture")
        manage.register_manage_tools(server, layers={"all"})
        result = await server.call_tool("gemini_account_inventory", {"surface": surface, **kwargs})
        return result.content[0]
    return asyncio.run(run())


def compact(action):
    return asyncio.run(skill_server.account(action=action))[0]


def typed(item):
    return item.meta["domain_result"]


@pytest.mark.parametrize("surface", ["status", "features", "links", "usage", "library", "modes", "models"])
def test_primary_account_switch_during_initialization_dispatches_nothing(monkeypatch, surface):
    client = fake_client(wire("sharing.public_links", [["id", "synthetic-private", False, None, "https://example.test"]]))
    client.inspect_account_status = AsyncMock(return_value={"summary": {"tier": "plus"}})
    client.list_models = lambda: [SimpleNamespace(model_name="synthetic-private-model", is_available=True)]

    async def switch():
        monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-b")

    patch_client(monkeypatch, client, initializer=switch)
    result = primary(surface)
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    client._batch_execute.assert_not_awaited()
    client.inspect_account_status.assert_not_awaited()
    assert "synthetic-private" not in str(result)


@pytest.mark.parametrize("action", ["status", "features", "links", "usage", "library", "modes", "models"])
def test_compact_account_switch_during_initialization_dispatches_nothing(monkeypatch, action):
    client = fake_client(wire("sharing.public_links", [["id", "synthetic-private", False, None, "https://example.test"]]))
    client.inspect_account_status = AsyncMock(return_value={"summary": {"tier": "plus"}})
    client.list_models = lambda: [SimpleNamespace(model_name="synthetic-private-model", is_available=True)]

    async def switch():
        monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-b")

    patch_client(monkeypatch, client, initializer=switch)
    result = compact(action)
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    client._batch_execute.assert_not_awaited()
    client.inspect_account_status.assert_not_awaited()
    assert "synthetic-private" not in str(result)


def test_getter_runs_after_initialization_and_only_fresh_client_is_read(monkeypatch):
    old = SimpleNamespace(inspect_account_status=AsyncMock(return_value={"summary": {"tier": "free"}}))
    new = SimpleNamespace(inspect_account_status=AsyncMock(return_value={"summary": {"tier": "plus"}}))
    initialized = False

    async def init():
        nonlocal initialized
        initialized = True
        return new

    monkeypatch.setattr(manage, "initialize_client", init)
    monkeypatch.setattr(manage, "get_gemini_client", lambda: new if initialized else old)
    result = primary("status", response_format="json")
    assert json.loads(result.text)["summary"]["tier"] == "plus"
    old.inspect_account_status.assert_not_awaited()


@pytest.mark.parametrize("bad", ["missing", "duplicate", "rejected", "http", "shape"])
def test_feature_probe_does_not_count_missing_or_rejected_evidence_as_reachable(monkeypatch, bad):
    reply = {"missing": SimpleNamespace(status_code=200, text="not JSON"),
             "duplicate": wire("tool_modes.status", [True, []], duplicate=True),
             "rejected": wire("tool_modes.status", [], reject=7),
             "http": wire("tool_modes.status", [True, []], status=503),
             "shape": wire("tool_modes.status", {"unexpected": "synthetic-private"})}[bad]
    client = fake_client(reply)
    patch_client(monkeypatch, client)
    result = primary("features", feature_surface="tool_modes", response_format="json")
    payload = json.loads(result.text)
    assert payload["ok_count"] == 0
    assert payload["results"][0]["ok"] is False
    assert "synthetic-private" not in str(result)


@pytest.mark.parametrize(("surface", "key"), [
    ("links", "sharing.public_links"), ("library", "library.locale_capabilities"),
    ("modes", "tool_modes.status"), ("usage", "usage.quota"),
])
@pytest.mark.parametrize("rejected", [False, True])
def test_missing_or_rejected_inventory_is_not_reported_as_empty(monkeypatch, surface, key, rejected):
    reply = wire(key, [], reject=7) if rejected else SimpleNamespace(status_code=200, text="not JSON")
    client = fake_client(reply)
    patch_client(monkeypatch, client)
    kwargs = {"usage_scope": "quota"} if surface == "usage" else {}
    result = primary(surface, **kwargs)
    payload = typed(result)
    assert not payload["ok"]
    assert "暂无" not in result.text


def test_account_switch_after_first_usage_rpc_discards_prior_rows_and_stops(monkeypatch):
    client = SimpleNamespace()
    calls = []

    async def batch(*args, **kwargs):
        calls.append(args)
        monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-b")
        return wire("usage.quota", [[["private-marker", "ok", "free", None, 100, 80]]])

    client._batch_execute = batch
    patch_client(monkeypatch, client)
    result = primary("usage", usage_scope="all", response_format="json")
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    assert "private-marker" not in str(result)
    assert len(calls) == 1


def test_legacy_inspection_does_not_project_unknown_fields_or_nonboolean_rpc_ok():
    value = sanitize_account_status({
        "source_path": "/app/synthetic-private",
        "account_path": "opaque-secret-account",
        "summary": {"tier": "plus", "raw_token": "synthetic-private", "deep_research_feature_present": "yes"},
        "rpc": {"activity": {"ok": "false", "status_code": 200}, "synthetic-private": {"ok": True}},
    })
    assert "synthetic-private" not in json.dumps(value)
    assert "opaque-secret-account" not in json.dumps(value)
    assert value["summary"]["tier"] == "plus"
    assert value["rpc"]["activity"]["ok"] is not True


@pytest.mark.parametrize("surface", ["status", "links"])
def test_upstream_exception_text_is_not_in_public_result_or_logs(monkeypatch, caplog, surface):
    client = SimpleNamespace(
        inspect_account_status=AsyncMock(side_effect=RuntimeError("synthetic-private-account-value")),
        _batch_execute=AsyncMock(side_effect=RuntimeError("synthetic-private-account-value")),
    )
    patch_client(monkeypatch, client)
    result = primary(surface)
    assert "synthetic-private-account-value" not in str(result) + caplog.text
    assert not typed(result)["ok"]


def test_library_rejects_unidentified_parsed_rows(monkeypatch):
    client = fake_client(wire("library.locale_capabilities", [[{}, []]]))
    patch_client(monkeypatch, client)
    result = primary("library", response_format="json")
    assert not typed(result)["ok"]


@pytest.mark.parametrize("bad_rows", [
    [["same", "one", False, None, "https://example.test/one"], ["same", "two", False, None, "https://example.test/two"]],
    [["id", "one", False, None, "https://user:pass@example.test/"]],
])
def test_public_link_inventory_rejects_conflicting_ids_and_unusable_urls(monkeypatch, bad_rows):
    patch_client(monkeypatch, fake_client(wire("sharing.public_links", bad_rows)))
    result = primary("links", response_format="json")
    assert not typed(result)["ok"]
    assert "user:pass" not in str(result)


def test_mode_dto_does_not_export_unknown_nested_field(monkeypatch):
    patch_client(monkeypatch, fake_client(wire("tool_modes.status", [True, [[1, True, 100, 20, {"raw": "synthetic-private"}, 2]]])))
    result = primary("modes", response_format="json")
    assert "synthetic-private" not in str(result)


def test_runtime_model_availability_missing_is_not_assumed_true(monkeypatch):
    patch_client(monkeypatch, SimpleNamespace(list_models=lambda: [
        SimpleNamespace(display_name="Model", model_name="synthetic-model"),
    ]))
    for result in (primary("models"), compact("models")):
        assert "unknown" in result.text or "未知" in result.text
        assert "(available)" not in result.text and "(可用)" not in result.text


def test_quota_account_change_invalidates_observed_balance(monkeypatch):
    async def batch(*args, **kwargs):
        monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-b")
        return wire("compute_quota", [3, [[876543, 0.1, 1, [[1781794431, 0]], None, None, 1000000]], False])
    client = SimpleNamespace(_batch_execute=batch, _parse_rpc_results=lambda *_: [
        [3, [[876543, 0.1, 1, [[1781794431, 0]], None, None, 1000000]], False]
    ])
    patch_client(monkeypatch, client)
    result = asyncio.run(function.check_quota())[0]
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    assert "876543" not in str(result) and "876,543" not in str(result)


def test_quota_malformed_window_cannot_be_exact_credit_evidence(monkeypatch):
    body = [3, [[-9, float("nan"), 1, [], None, None, 100]], False]
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=wire("compute_quota", body)),
                             _parse_rpc_results=lambda *_: [body])
    patch_client(monkeypatch, client)
    result = asyncio.run(function.check_quota())[0]
    assert not typed(result)["ok"]


def test_feature_does_not_treat_core_raw_type_projection_as_positive(monkeypatch):
    client = fake_client(wire("tool_modes.status", [True, ["not a mode row"]]))
    patch_client(monkeypatch, client)
    result = json.loads(primary("features", feature_surface="tool_modes", response_format="json").text)
    assert result["ok_count"] == 0
    assert result["results"][0]["outcome"] == "parser_drift"


@pytest.mark.parametrize("layout", ["registered", "legacy_flat"])
def test_exact_public_link_layouts_keep_identity_unknown_state_and_page_bounds(monkeypatch, layout):
    rows = [["id-1", "first", "false", None, "https://example.test/one"],
            ["id-2", "other-page-private-title", False, None, "https://example.test/two"]]
    body = [rows] if layout == "registered" else rows
    patch_client(monkeypatch, fake_client(wire("sharing.public_links", body), wire("sharing.public_links", body)))
    for result in (primary("links", limit=1, response_format="json"),):
        payload = json.loads(result.text)
        assert payload["parser_layout"] == layout and payload["items"][0]["id"] == "id-1"
        assert payload["items"][0]["disabled"] is None
        assert payload["has_more"] and payload["next_offset"] == 1
        assert payload["total_count_is_exact"] is False
        assert "other-page-private-title" not in str(result)


def test_account_client_with_foreign_actual_cookie_jar_never_dispatches(monkeypatch):
    client = fake_client(wire("tool_modes.status", [False, []]))
    client.cookies = {"__Secure-1PSID": "synthetic-foreign-transport"}
    patch_client(monkeypatch, client)
    result = primary("modes")
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    client._batch_execute.assert_not_awaited()


def test_scheduled_inventory_account_switch_discards_entire_registry(monkeypatch):
    from tests._account_inventory_fixtures import scheduled_rows
    async def switch(*_args, **_kwargs):
        monkeypatch.setenv("GEMINI_PSID", "synthetic-inventory-b")
        return wire("scheduled.registry", scheduled_rows([{"id": "private-schedule-id", "title": "private-title"}]))
    patch_client(monkeypatch, SimpleNamespace(_batch_execute=switch))
    result = primary("scheduled")
    assert typed(result)["error"]["code"] == "AUTH_REQUIRED"
    assert "private-title" not in str(result)


@pytest.mark.parametrize("bad", ["duplicate", "rejected", "http"])
def test_compute_quota_cannot_promote_unaccepted_response_even_with_cached_balance(monkeypatch, bad):
    body = [3, [[9, 0.1, 1, [], None, None, 100]], False]
    reply = {"duplicate": wire("compute_quota", body, duplicate=True), "rejected": wire("compute_quota", body, reject=7),
             "http": wire("compute_quota", body, status=503)}[bad]
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=reply), _parse_rpc_results=lambda *_: [body],
                             usage_info={"current_5h": {"remaining_credits": 9}})
    patch_client(monkeypatch, client)
    result = asyncio.run(function.check_quota())[0]
    assert not typed(result)["ok"]
    assert typed(result)["data"] is None


def test_missing_quota_body_can_only_use_valid_same_account_marked_cache(monkeypatch):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=SimpleNamespace(status_code=200, text="missing")),
                             _parse_rpc_results=lambda *_: [],
                             usage_info={"current_5h": {"remaining_credits": 9, "total_credits": 100}})
    patch_client(monkeypatch, client)
    result = asyncio.run(function.check_quota())[0]
    receipt = typed(result)
    assert receipt["ok"] and receipt["meta"]["verification_status"] == "quota_cached"
    assert receipt["data"]["current_5h"]["remaining_credits"] == 9
    assert "Quota is cached" in result.text


def test_account_rate_limited_preserves_explicit_local_cooldown_without_acquiring_client(monkeypatch):
    from gemini_web_core.client_manager import ClientRateLimited
    failure = ClientRateLimited(retry_after_seconds=12, quota_window="browser_probe_cooldown")
    initializer = AsyncMock(side_effect=failure)
    provider = AsyncMock()
    monkeypatch.setattr(manage, "initialize_client", initializer)
    monkeypatch.setattr(manage, "get_gemini_client", provider)
    receipt = typed(primary("status"))
    assert receipt["error"]["code"] == "RATE_LIMITED"
    assert receipt["meta"]["details"]["retry_after_seconds"] == 12
    provider.assert_not_called()


def test_compact_schedule_summary_does_not_hide_private_saved_instructions_in_metadata(monkeypatch):
    from tests._account_inventory_fixtures import scheduled_rows
    body = scheduled_rows([{"id": "scheduled-summary", "title": "summary", "instructions": "synthetic-private-instructions",
                            "schedule_label": "Every day", "enabled": True}])
    patch_client(monkeypatch, fake_client(wire("scheduled.registry", body)))
    result = compact("scheduled")
    assert typed(result)["ok"]
    assert "summary (scheduled-summary) Every day" in result.text
    assert "synthetic-private-instructions" not in str(result)
    assert "instructions" not in typed(result)["data"]["results"][0]["items"][0]
