"""Wave 4 Phase B integration tests: extended RPC tools/CLI, 17-element oMH3Zd create_gem, BardErrorCode, drift canary."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src import cli, cli_capture_drift, cli_contract
from src.adapters.mcp_sdk import MCPServer
from src.services import doctor, gems as gems_service
from src.tools import manage


def _rpc_envelope(rpc_id: str, body: object) -> SimpleNamespace:
    inner = json.dumps(body, ensure_ascii=False)
    frame = json.dumps([["wrb.fr", rpc_id, inner, None, None, None, "generic"]])
    return SimpleNamespace(text=f")]}}'\n\n{frame}\n")


def _build_mock_rpc_client(dispatch: dict[str, object]):
    calls: list[tuple[str, str, str]] = []

    async def _batch_execute(items, *, source_path="/app", close_on_error=False):
        item = items[0]
        calls.append((item.rpcid, item.payload, source_path))
        return _rpc_envelope(item.rpcid, dispatch[item.rpcid])

    return SimpleNamespace(_batch_execute=_batch_execute, calls=calls)


def test_wave4_extended_mcp_surfaces_and_remote_search(monkeypatch):
    client = _build_mock_rpc_client({
        "qNCTkf": [[["c_abc123", "Quarterly Review", "Matched snippet text"]], "tok_next_1"],
        "jhFLFf": [[["dev_mac_1", "MacBook Pro", "macOS"]]],
        "mQBswd": [[["ctrl_bridge_1", "Gemini.app Mac Bridge", "active"]]],
        "yrsZZd": [1048576, 10485760],
        "VNbbrc": [[["ver_001", "Draft v1", "2027-01-01"], ["ver_002", "Final v2", "2027-01-02"]]],
        "vCj0tc": ["Final v2", "Full markdown artifact body text for version 2"],
        "SFvMZb": [[["mcp_1", "Local Tools", "https://mcp.example.org/sse", "active"]], None],
    })
    monkeypatch.setenv("GEMINI_PSID", "synthetic-wave4-test")
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setattr(manage, "_ensure_manage_client", AsyncMock(return_value=None))
    monkeypatch.setattr(manage, "current_account_key", lambda: "acc_1")
    monkeypatch.setattr("gemini_web_core.infrastructure.account_identity.current_account_key", lambda: "acc_1")
    monkeypatch.setattr("gemini_web_core.services.history.current_account_key", lambda: "acc_1")
    monkeypatch.setattr("gemini_web_core.client_wrapper.initialize_client", AsyncMock())

    server = MCPServer("Wave4Test")
    manage.register_account_tools(server, {"gemini_account_inventory"})
    manage.register_history_tools(server, {"gemini_history"})

    async def _run_all():
        res_search = await server.call_tool(
            "gemini_history",
            {"action": "remote_search", "query": "Quarterly", "limit": 5, "response_format": "json"},
        )
        res_devices = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "devices", "response_format": "json"},
        )
        res_devices_md = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "devices", "response_format": "markdown"},
        )
        res_quota = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "storage_quota", "response_format": "json"},
        )
        res_vers = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "artifact_versions", "artifact_id": "art_42", "response_format": "json"},
        )
        res_ver_get = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "artifact_version", "version_id": "ver_002", "response_format": "json"},
        )
        res_mcps = await server.call_tool(
            "gemini_account_inventory",
            {"surface": "custom_mcp_servers", "response_format": "json"},
        )
        return res_search, res_devices, res_devices_md, res_quota, res_vers, res_ver_get, res_mcps

    r_search, r_dev, r_dev_md, r_quota, r_vers, r_ver_get, r_mcps = asyncio.run(_run_all())

    search_data = json.loads(r_search.content[0].text)
    assert search_data["query"] == "Quarterly"
    assert search_data["items"][0]["chat_id"] == "c_abc123"
    assert search_data["next_page_token"] == "tok_next_1"

    dev_data = json.loads(r_dev.content[0].text)
    assert dev_data["registered_count"] == 1
    assert dev_data["controlling_count"] == 1
    assert dev_data["mac_bridge_connected"] is True
    assert "Mac bridge connected: yes" in r_dev_md.content[0].text

    quota_data = json.loads(r_quota.content[0].text)
    assert quota_data["used_bytes"] == 1048576
    assert quota_data["limit_bytes"] == 10485760
    assert quota_data["percent_used"] == 10.0

    vers_data = json.loads(r_vers.content[0].text)
    assert vers_data["artifact_id"] == "art_42"
    assert vers_data["count"] == 2

    ver_data = json.loads(r_ver_get.content[0].text)
    assert ver_data["version_id"] == "ver_002"
    assert "Full markdown artifact body text" in ver_data["content"]

    mcps_data = json.loads(r_mcps.content[0].text)
    assert mcps_data["count"] == 1
    assert mcps_data["servers"][0]["url"] == "https://mcp.example.org/sse"


def test_wave4_cli_dispatch_for_extended_subcommands():
    parser = cli._build_parser()
    assert cli._dispatch_spec(parser.parse_args(["search-conversations", "roadmap", "--limit", "15"])) == (
        "gemini_history",
        {"action": "remote_search", "query": "roadmap", "limit": 15, "page_token": "", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["devices"])) == (
        "gemini_account_inventory",
        {"surface": "devices", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["storage-quota"])) == (
        "gemini_account_inventory",
        {"surface": "storage_quota", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["artifacts", "versions", "--artifact-id", "art_1"])) == (
        "gemini_account_inventory",
        {"surface": "artifact_versions", "artifact_id": "art_1", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["artifacts", "get", "--version-id", "ver_1"])) == (
        "gemini_account_inventory",
        {"surface": "artifact_version", "version_id": "ver_1", "response_format": "json"},
    )
    assert cli._dispatch_spec(parser.parse_args(["mcp-servers", "--active-only"])) == (
        "gemini_account_inventory",
        {
            "surface": "custom_mcp_servers",
            "limit": 100,
            "page_token": "",
            "include_inactive": False,
            "response_format": "json",
        },
    )


def test_create_gem_uses_core_17_element_omh3zd_payload(monkeypatch):
    from gemini_web_core import thinking_client
    from gemini_web_core.thinking_client_transport import ThinkingClientTransportMixin

    monkeypatch.setattr(thinking_client, "current_account_key", lambda: "acc_1")
    monkeypatch.setattr(
        gems_service,
        "read_custom_gems",
        AsyncMock(return_value=[{"id": "gem_created_17", "name": "Writer", "description": "Drafts", "instructions": "Write cleanly"}]),
    )

    class _FakeThinkingClient(ThinkingClientTransportMixin):
        def __init__(self):
            self.calls = []
            self._gems = {}

        async def _batch_execute(self, items, *, source_path="/app", close_on_error=False):
            item = items[0]
            self.calls.append((item.rpcid, json.loads(item.payload), source_path))
            return _rpc_envelope("oMH3Zd", ["gem_created_17"])

        async def fetch_gems(self, include_hidden=False):
            gem = SimpleNamespace(id="gem_created_17", name="Writer", description="Drafts", prompt="Write cleanly")
            return {"gem_created_17": gem}

    client = _FakeThinkingClient()
    result = asyncio.run(
        gems_service.create_gem(
            client,
            name="Writer",
            description="Drafts",
            instructions="Write cleanly",
            expected_account="acc_1",
            account_key_provider=lambda: "acc_1",
        )
    )
    assert result["ok"] is True
    assert result["id"] == "gem_created_17"
    assert len(client.calls) == 1
    rpc_id, payload, source_path = client.calls[0]
    assert rpc_id == "oMH3Zd"
    assert source_path == "/gems/create"
    assert len(payload[0]) == 17
    assert payload[0][16] == [1]


def test_doctor_protocol_readiness_and_bard_error_code_cli_classification(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    payload = doctor.doctor_payload(
        browser="",
        validate_browser=False,
        cookie_status_provider=lambda: {"available": True, "has_cookie": True, "needs_refresh": False},
        profile_provider=lambda *_a, **_k: [],
    )
    proto = next(c for c in payload["checks"] if c["name"] == "protocol_readiness")
    assert proto["status"] == "ok"
    assert proto["details"]["build_label"] == "boq_gemini-web-uiserver_20261218.13_p0"
    assert proto["details"]["known_bard_error_codes"] >= 50
    assert proto["details"]["drift_canary_available"] is True

    assert cli_contract.classify_error_kind(exc=RuntimeError("Bard error_code=1016 UNAUTHENTICATED")) == "auth_expired"
    assert cli_contract.classify_error_kind(exc=RuntimeError("Upstream error code 1088")) == "rate_limited"
    assert cli_contract.classify_error_kind(exc=RuntimeError("Upstream error code 1056")) == "rate_limited"
    assert cli_contract.classify_error_kind(exc=RuntimeError("Upstream error code 1041")) == "permission_denied"
    assert cli_contract.classify_error_kind(exc=RuntimeError("Upstream error code 1162")) == "network"

    wiz = tmp_path / "wiz.json"
    wiz.write_text(json.dumps({"cfb2h": "boq_gemini-web-uiserver_20261218.13_p0", "flag": True}), encoding="utf-8")
    drift = cli_capture_drift.run_capture_drift(wiz_file=str(wiz))
    assert drift["data"]["build_label_drifted"] is False
    assert isinstance(drift["data"]["wiz_drift_shape"], dict)
    assert drift["data"]["wiz_drift_shape"]["shape_version"] == 1


def test_extended_handlers_cold_start_initializes_before_reading_client(monkeypatch):
    from src.tools import manage_extended

    ready_client = _build_mock_rpc_client({
        "qNCTkf": [[["c_cold_1", "Cold Title", "Cold snippet"]], None],
        "yrsZZd": [2048, 4096],
    })
    state: dict[str, object] = {"client": None}

    async def fake_ensure(_tool_name: str):
        state["client"] = ready_client
        return None

    monkeypatch.setattr(manage, "get_gemini_client", lambda: state["client"])
    monkeypatch.setattr(manage, "_ensure_manage_client", fake_ensure)

    async def _run():
        r1 = await manage_extended.handle_remote_search_conversations(query="Cold", response_format="json")
        state["client"] = None
        r2 = await manage_extended.handle_extended_inventory_surface("storage_quota", response_format="json")
        return r1, r2

    r1, r2 = asyncio.run(_run())
    assert json.loads(r1[0].text)["items"][0]["chat_id"] == "c_cold_1"
    assert json.loads(r2[0].text)["used_bytes"] == 2048
