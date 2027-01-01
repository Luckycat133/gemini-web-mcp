"""Offline registration, manifest and diagnostics contract for compatibility profiles."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from src.adapters import MCPServer
from src.services.manifest import tool_manifest_payload
from src.surfaces.catalogs import FUNCTION_TOOLS
from src.tools import register_tools


INFRA = {
    "gemini_get_tool_manifest", "gemini_doctor", "gemini_get_cookie_status",
    "gemini_list_browser_cookie_profiles", "gemini_get_cookie_from_browser", "gemini_reset",
}
NARROW_HISTORY = {
    "gemini_history", "gemini_list_chats", "gemini_scan_chat_history_sources",
    "gemini_read_chat", "gemini_search_chats", "gemini_export_chat",
}
NARROW_NOTEBOOKS = {"gemini_notebooks", "gemini_list_notebooks", "gemini_list_notebook_chats"}
NARROW_SCHEDULED = {"gemini_list_scheduled_actions", "gemini_get_scheduled_action"}


def registered(groups):
    server = MCPServer("synthetic registration")
    register_tools(server, groups)
    return {tool.name for tool in asyncio.run(server.list_tools())}


def enabled(payload):
    return {item["name"] for item in payload["tools"] if item["current_enabled"]}


@pytest.mark.parametrize(("groups", "expected"), [
    (["history"], NARROW_HISTORY),
    (["history-read"], NARROW_HISTORY),
    (["manage:history-read"], NARROW_HISTORY),
    (["history-organize"], NARROW_HISTORY | NARROW_NOTEBOOKS | {"gemini_move_chat_to_notebook"}),
    (["manage:notebooks-read"], NARROW_NOTEBOOKS),
    (["scheduled-read"], NARROW_SCHEDULED),
    (["manage:scheduled-read"], NARROW_SCHEDULED),
    (["history", "scheduled-read", "manage:notebooks-read"], NARROW_HISTORY | NARROW_SCHEDULED | NARROW_NOTEBOOKS),
])
def test_narrow_profiles_never_register_unrequested_remote_mutations(groups, expected):
    assert registered(groups) == expected


@pytest.mark.parametrize("profile", [
    "history", "history-organize", "account-read", "scheduled-read", "all",
    "advanced", "admin", "notebooks", "manage:notebooks-read", "manage:scheduled-read",
    "manage:", "unknown-fixture",
])
def test_manifest_current_enabled_matches_registered_legacy_tools(monkeypatch, profile):
    monkeypatch.setenv("GEMINI_TOOLS", profile)
    catalog = tool_manifest_payload("all")
    actual = registered(profile.split(",")) | INFRA
    assert enabled(catalog) == actual
    assert catalog["current_enabled_count"] == len(actual)


def test_manifest_unset_predicts_actual_default_function_entrypoint(monkeypatch):
    monkeypatch.delenv("GEMINI_TOOLS", raising=False)
    assert enabled(tool_manifest_payload("all")) == FUNCTION_TOOLS


def load_primary(monkeypatch, profile):
    monkeypatch.setenv("GEMINI_TOOLS", profile)
    path = Path(__file__).resolve().parents[1] / "src/server.py"
    spec = importlib.util.spec_from_file_location("src._synthetic_profile_server", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_running_server_manifest_uses_own_registration_not_changed_environment(monkeypatch):
    server = load_primary(monkeypatch, "model")
    actual = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    monkeypatch.setenv("GEMINI_TOOLS", "all")
    result = asyncio.run(server.mcp.call_tool("gemini_get_tool_manifest", {"response_format": "json"}))
    data = json.loads(result.content[0].text)
    assert enabled(data) == actual
    assert data["current_tool_groups"] == ["model"]


def test_explicit_manage_adapter_manifest_uses_its_actual_registered_subset(monkeypatch):
    from src.tools.manage import register_manage_tools

    monkeypatch.setenv("GEMINI_TOOLS", "all")
    server = MCPServer("synthetic compatibility adapter")
    register_manage_tools(server, layers={"history-read"})
    actual = {tool.name for tool in asyncio.run(server.list_tools())}
    result = asyncio.run(server.call_tool("gemini_get_tool_manifest", {"response_format": "json"}))
    data = json.loads(result.content[0].text)
    assert enabled(data) == actual


def test_manifest_availability_contains_actual_granular_read_profiles(monkeypatch):
    monkeypatch.setenv("GEMINI_TOOLS", "history")
    items = {item["name"]: item for item in tool_manifest_payload("all")["tools"]}
    assert "history" in items["gemini_list_chats"]["availability"]
    assert "history-organize" in items["gemini_list_notebooks"]["availability"]
    assert "account-read" in items["gemini_list_public_links"]["availability"]
    assert "all" in items["gemini_manage_prompts"]["availability"]
    assert "scheduled-read" not in items["gemini_create_scheduled_action"]["availability"]
    assert "history" not in items["gemini_delete_chat"]["availability"]


def test_notebook_manifest_scope_includes_facade_and_admin():
    names = {item["name"] for item in tool_manifest_payload("notebooks")["tools"]}
    assert names == NARROW_NOTEBOOKS | {"gemini_move_chat_to_notebook", "gemini_manage_notebook"}


def test_manifest_payload_is_independent_snapshot():
    first = tool_manifest_payload("all")
    first["profiles"][0]["purpose"] = "synthetic corruption"
    first["workflows"][0]["steps"].append("synthetic corruption")
    second = tool_manifest_payload("all")
    assert "synthetic corruption" not in json.dumps(second)


def test_all_supported_legacy_aliases_match_exact_registration_and_manifest(monkeypatch):
    from src.surfaces.profiles import LEGACY_PROFILES

    # Registration and manifest must remain equal for all successful aliases,
    # including obscure layer aliases, not just the recommended profile table.
    for profile in LEGACY_PROFILES:
        monkeypatch.setenv("GEMINI_TOOLS", profile)
        data = tool_manifest_payload("all")
        actual = registered([profile]) | INFRA
        assert enabled(data) == actual, profile
        assert data["current_surface_tools"] == sorted(actual), profile
        assert data["unknown_tool_groups"] == [], profile


@pytest.mark.parametrize("profile", [
    "core", "media", "model", "history", "history-organize", "account-read",
    "scheduled-read", "scheduled-admin", "manage:notebooks-read", "manage:", "all",
])
def test_real_primary_registration_matches_independent_smoke_snapshots(monkeypatch, profile):
    from scripts.smoke_profiles import PRIMARY_PROFILE_TOOLS

    server = load_primary(monkeypatch, profile)
    actual = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert actual == PRIMARY_PROFILE_TOOLS[profile]
    result = asyncio.run(server.mcp.call_tool("gemini_get_tool_manifest", {"response_format": "json"}))
    data = json.loads(result.content[0].text)
    assert enabled(data) == actual
    assert data["availability_source"] == "registered"
    assert data["configured_selection_matches_registration"] is True
    assert data["current_surface_tool_count"] == len(actual)
    assert data["unlisted_enabled_tools"] == []


@pytest.mark.parametrize("input_groups", [[], [""], [" ", "\t"], ["unknown"], ["manage:"]])
def test_explicit_empty_unknown_configuration_cannot_expand_full_mode(input_groups):
    server = MCPServer("synthetic empty configuration")
    register_tools(server, input_groups, mode="full")
    assert asyncio.run(server.list_tools()) == []


@pytest.mark.parametrize("layers", [[], [""], [" ", "\t"], ["unknown"]])
def test_explicit_empty_manage_adapter_never_falls_back_to_mutations(layers):
    from src.tools.manage import register_manage_tools

    server = MCPServer("synthetic empty adapter")
    register_manage_tools(server, layers)
    assert {tool.name for tool in asyncio.run(server.list_tools())} == {"gemini_get_tool_manifest"}


def test_explicit_authorized_maintenance_names_remain_registered():
    from src.tools.manage import register_manage_tools

    server = MCPServer("synthetic named adapter")
    register_manage_tools(server, layers=["gemini_delete_chat", "gemini_create_scheduled_action"])
    assert {tool.name for tool in asyncio.run(server.list_tools())} == {
        "gemini_get_tool_manifest", "gemini_delete_chat", "gemini_create_scheduled_action",
    }
    assert {"gemini_delete_chat", "gemini_create_scheduled_action", "gemini_delete_scheduled_action",
            "gemini_move_chat_to_notebook", "gemini_manage_gems", "gemini_manage_prompts"} <= registered(["all"])


def test_workflow_availability_does_not_recommend_unregistered_mutations(monkeypatch):
    monkeypatch.setenv("GEMINI_TOOLS", "history")
    data = tool_manifest_payload("all")
    workflows = {item["name"]: item for item in data["workflows"]}
    assert workflows["chat_history_find_and_export"]["current_enabled"] is True
    assert workflows["chat_history_to_native_notebooks"]["current_enabled"] is False
    assert workflows["test_artifact_cleanup"]["current_enabled"] is False
    assert workflows["scheduled_action_create_and_cleanup"]["current_enabled"] is False
    monkeypatch.setenv("GEMINI_TOOLS", "history-organize")
    workflows = {item["name"]: item for item in tool_manifest_payload("all")["workflows"]}
    assert workflows["chat_history_to_native_notebooks"]["current_enabled"] is True


def test_doctor_reports_running_profile_and_actual_tool_count(monkeypatch):
    from src.services.doctor import doctor_payload

    server = load_primary(monkeypatch, "scheduled-read")
    actual = {tool.name for tool in asyncio.run(server.mcp.list_tools())}

    def synthetic_doctor(**kwargs):
        return doctor_payload(
            **kwargs,
            cookie_status_provider=lambda: {"available": True, "has_cookie": True},
            profile_provider=lambda *_args, **_kw: [],
        )

    monkeypatch.setattr(server, "_doctor_payload", synthetic_doctor)
    monkeypatch.setenv("GEMINI_TOOLS", "all")
    result = asyncio.run(server.mcp.call_tool("gemini_doctor", {"browser": "", "response_format": "json"}))
    data = json.loads(result.content[0].text)
    detail = next(check["details"] for check in data["checks"] if check["name"] == "tool_surface")
    assert detail["current_tool_groups"] == ["scheduled-read"]
    assert detail["current_enabled_count"] == detail["current_surface_tool_count"] == len(actual)
    assert detail["availability_source"] == "registered"
    assert detail["configured_selection_matches_registration"] is True


def test_unrecognized_configuration_is_diagnostic_warning_without_expansion(monkeypatch):
    from src.services.doctor import doctor_payload

    monkeypatch.setenv("GEMINI_TOOLS", "manage:")
    data = doctor_payload(
        browser="", cookie_status_provider=lambda: {"available": True, "has_cookie": True},
        profile_provider=lambda *_args, **_kwargs: [],
    )
    check = next(check for check in data["checks"] if check["name"] == "tool_surface")
    assert check["status"] == "warn"
    assert "not expanded" in check["message"]
    assert check["details"]["availability_source"] == "configured"
    assert check["details"]["unknown_tool_groups"] == ["manage:"]
    assert check["details"]["current_surface_tool_count"] == len(INFRA)


def test_compact_manifest_discloses_actual_non_primary_tool_names(monkeypatch):
    monkeypatch.setenv("GEMINI_SKILL_MODE", "full")
    monkeypatch.setenv("GEMINI_TOOLS", "all")
    path = Path(__file__).resolve().parents[1] / "src/skill_server.py"
    spec = importlib.util.spec_from_file_location("src._synthetic_compact_profile", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = {tool.name for tool in asyncio.run(module.mcp.list_tools())}
    assert names == {"chat", "create", "edit", "session", "history", "account", "scheduled", "prompts"}
    response = asyncio.run(module.mcp.call_tool("account", {"action": "manifest"}))
    text = response.content[0].text
    assert "Surface: compact · tool count: 8 (registered)" in text
    assert "Current surface tools outside this catalog: " + ", ".join(sorted(names)) in text
    assert "Current enabled: 0" in text


def test_profile_smoke_child_environment_has_no_inherited_credentials(monkeypatch, tmp_path):
    from scripts.smoke_profiles import _safe_environment

    monkeypatch.setenv("GEMINI_PSID", "synthetic-credential")
    monkeypatch.setenv("GEMINI_PSIDTS", "synthetic-credential")
    monkeypatch.setenv("GEMINI_CONFIG_DIR", "/synthetic/foreign-config")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_SKILL_MODE", "full")
    monkeypatch.setenv("PYTHONPATH", "/synthetic/checkout")
    env = _safe_environment("history", tmp_path)
    assert "GEMINI_PSID" not in env and "GEMINI_PSIDTS" not in env
    assert "GEMINI_SKILL_MODE" not in env and "PYTHONPATH" not in env
    assert Path(env["HOME"]).parent == tmp_path
    assert Path(env["GEMINI_CONFIG_DIR"]).parent == Path(env["HOME"])
    assert env["GEMINI_TASK_AUTO_APPROVE"] == "false"
    assert env["GEMINI_TOOLS"] == "history"


def test_filtered_manifest_count_and_registered_drift_remain_distinct():
    from src.services.doctor import doctor_payload
    from src.services.manifest import format_tool_manifest_markdown
    from src.surfaces.profiles import legacy_profile

    profile = legacy_profile(["all"])
    actual = INFRA | NARROW_HISTORY
    data = tool_manifest_payload("history", profile=profile, observed_names=actual)
    assert data["current_enabled_count"] == len(NARROW_HISTORY)
    assert data["current_surface_tool_count"] == len(actual)
    assert data["configured_selection_matches_registration"] is False
    assert "Actual registration differs" in format_tool_manifest_markdown(data)
    result = doctor_payload(
        browser="", profile=profile, observed_names=actual,
        cookie_status_provider=lambda: {"available": True, "has_cookie": True},
    )
    check = next(item for item in result["checks"] if item["name"] == "tool_surface")
    assert check["status"] == "warn"
    assert "actual registration differs" in check["message"]


@pytest.mark.parametrize(("value", "expected"), [
    (None, ("function", False)), ("", ("function", False)), ("functions", ("function", False)),
    ("function-full", ("function", True)), ("account-full", ("account", True)),
    ("core", ("legacy", False)), ("function,", ("legacy", False)),
])
def test_legacy_main_routes_to_the_existing_business_entrypoints(monkeypatch, value, expected):
    from src.surfaces import account, function

    server = load_primary(monkeypatch, value if value is not None else "core")
    if value is None:
        monkeypatch.delenv("GEMINI_TOOLS", raising=False)
    calls = []
    monkeypatch.setattr(function, "main", lambda *, full=False: calls.append(("function", full)))
    monkeypatch.setattr(account, "main", lambda *, full=False: calls.append(("account", full)))
    monkeypatch.setattr(server, "init_startup_infrastructure", lambda: None)
    monkeypatch.setattr(server, "_doctor_payload", lambda **_: {})
    monkeypatch.setattr(server.mcp, "run", lambda: calls.append(("legacy", False)))
    server.main()
    assert calls == [expected]
