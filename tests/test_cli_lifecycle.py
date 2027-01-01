"""Account CLI evidence, configuration and dispatch regressions (synthetic only)."""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator

from src import cli
from src.adapters.mcp_results import domain_text
from src.adapters.mcp_sdk import ImageContent, MCPServer, TextContent
from src.domain import DomainErrorCode, DomainResult, DomainWarning, OperationState
from mcp_types import CallToolResult, InputRequiredResult


def wire(text="fixture", *, typed=None, structured=None, error=False, state="complete"):
    return CallToolResult(
        content=[TextContent(type="text", text=text, _meta={"domain_result": typed} if typed is not None else None)],
        structuredContent=structured,
        isError=error,
        resultType=state,
    )


def config_file(tmp_path, entries):
    path = tmp_path / "mcp_config.json"
    path.write_text(json.dumps({"mcpServers": {name: {"env": value} for name, value in entries.items()}}))
    return path


@pytest.fixture
def isolated_config(monkeypatch):
    for key in list(os.environ):
        if key.startswith("GEMINI_"):
            monkeypatch.delenv(key, raising=False)
    # Track these even on baseline if configuration import creates them.
    for key in ["TEST_UNRELATED_SECRET", "PYTHONPATH_INJECTED"]:
        monkeypatch.delenv(key, raising=False)
    original = os.environ.copy()
    yield
    for key in set(os.environ) - original.keys():
        os.environ.pop(key, None)


def test_config_imports_only_gemini_defaults_and_never_verification_marker(isolated_config, tmp_path):
    path = config_file(tmp_path, {"gemini-web-mcp": {
        "TEST_UNRELATED_SECRET": "foreign-secret",
        "PYTHONPATH_INJECTED": "foreign-module",
        "GEMINI_MCP_OFFLINE_VERIFICATION": "1",
        "GEMINI_PROXY": "synthetic-proxy",
        "GEMINI_BROWSER_AUTO_LOAD": False,
    }})
    cli.load_mcp_env_defaults(path)
    assert "TEST_UNRELATED_SECRET" not in os.environ
    assert "PYTHONPATH_INJECTED" not in os.environ
    assert "GEMINI_MCP_OFFLINE_VERIFICATION" not in os.environ
    assert os.environ["GEMINI_PROXY"] == "synthetic-proxy"
    assert os.environ["GEMINI_BROWSER_AUTO_LOAD"] == "false"


def test_config_never_grafts_foreign_cookie_components_onto_explicit_account(isolated_config, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_PSID", "explicit-owner")
    path = config_file(tmp_path, {"gemini-web-mcp": {
        "GEMINI_PSID": "other-owner",
        "GEMINI_PSIDTS": "other-timestamp",
        "GEMINI_PSIDCC": "other-component",
        "GEMINI_BROWSER_COOKIE_PROFILE": "OtherProfile",
        "GEMINI_PROXY": "synthetic-proxy",
    }})
    cli.load_mcp_env_defaults(path)
    assert os.environ["GEMINI_PSID"] == "explicit-owner"
    assert "GEMINI_PSIDTS" not in os.environ
    assert "GEMINI_PSIDCC" not in os.environ
    assert "GEMINI_BROWSER_COOKIE_PROFILE" not in os.environ
    assert os.environ["GEMINI_PROXY"] == "synthetic-proxy"


def test_config_ambiguous_account_stanzas_are_not_implicitly_selected(isolated_config, tmp_path):
    path = config_file(tmp_path, {
        "gemini-web-mcp": {"GEMINI_PSID": "synthetic-owner-one"},
        "gemini-account": {"GEMINI_PSID": "synthetic-owner-two"},
    })
    with pytest.raises(ValueError) as caught:
        cli.load_mcp_env_defaults(path)
    assert "synthetic-owner" not in str(caught.value)
    assert "GEMINI_PSID" not in os.environ


def test_config_identical_account_defaults_do_not_merge_disjoint_stanzas(isolated_config, tmp_path):
    path = config_file(tmp_path, {
        "gemini-web-mcp": {"GEMINI_PSID": "same-owner", "GEMINI_PROXY": "first"},
        "gemini-account": {"GEMINI_PSID": "same-owner", "GEMINI_PROXY": "second"},
    })
    cli.load_mcp_env_defaults(path)
    assert os.environ["GEMINI_PSID"] == "same-owner"
    assert os.environ["GEMINI_PROXY"] == "first"


@pytest.mark.parametrize("raw", [
    b'{"mcpServers":{"gemini-web-mcp":{"env":{"GEMINI_PSID":"first","GEMINI_PSID":"second"}}}}',
    b'{"mcpServers":{"gemini-web-mcp":{"env":{"GEMINI_PSID":"private-nul\\u0000","GEMINI_PROXY":"proxy"}}}}',
    b'{"mcpServers":{"gemini-web-mcp":{"env":{"GEMINI_PROXY":NaN}}}}',
    b'\xff',
])
def test_invalid_config_fails_before_importing_any_values(isolated_config, tmp_path, raw):
    path = tmp_path / "mcp_config.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError) as caught:
        cli.load_mcp_env_defaults(path)
    assert "private-nul" not in str(caught.value)
    assert "GEMINI_PSID" not in os.environ
    assert "GEMINI_PROXY" not in os.environ


@pytest.mark.parametrize("raw", ['{"title":"first","title":"second"}', '{"duration":NaN}', '{"duration":1e999}'])
def test_json_object_arguments_reject_ambiguous_or_nonfinite_values(raw):
    with pytest.raises(argparse.ArgumentTypeError):
        cli._parse_json_object(raw)


def test_refresh_stdin_rejects_duplicate_cookie_names_without_echo(monkeypatch):
    raw = '{"__Secure-1PSID":"synthetic-a","__Secure-1PSID":"synthetic-b"}'
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(raw))
    with pytest.raises(ValueError) as caught:
        cli._read_cookie_refresh_input()
    assert "synthetic-" not in str(caught.value)


def test_notebook_chats_routes_to_legacy_project_catalog():
    tool, args = cli._dispatch_spec(cli._build_parser().parse_args(["notebooks", "chats", "--notebook-id", "nb_fixture"]))
    assert tool == "gemini_notebooks"
    assert args["source"] == "gemini" and args["action"] == "chats"
    assert args["query"] == "" and args["notebook_id"] == "nb_fixture"


def test_inventory_notebook_chats_supports_exact_project_target():
    tool, args = cli._dispatch_spec(cli._build_parser().parse_args([
        "inventory", "--surface", "notebook_chats", "--notebook-id", "nb_fixture",
    ]))
    assert tool == "gemini_account_inventory" and args["surface"] == "notebook_chats"
    assert args["notebook_id"] == "nb_fixture"


def test_inventory_feature_scope_is_validated_by_parser():
    with pytest.raises(SystemExit) as caught:
        cli._build_parser().parse_args(["inventory", "--feature-surface", "unknown-surface"])
    assert caught.value.code == 2


@pytest.mark.parametrize("domain,structured,wire_error", [
    ({"ok": True, "data": {"state": "one"}}, {"result": [{"_meta": {"domain_result": {"ok": False, "data": {"state": "other"}}}}]}, False),
    ({"ok": "false", "data": {"state": "one"}}, None, False),
    ({"ok": True, "error": {"code": "AUTH_REQUIRED", "message": "rejected"}}, None, False),
    ({"ok": True, "meta": {"operation_state": "failed"}}, None, False),
    ({"ok": True, "data": {"state": "one"}}, None, True),
    ({"ok": False, "error": None}, None, False),
    ("not-a-domain-result", None, False),
])
def test_invalid_typed_response_is_not_interpreted_as_success_or_receipt(domain, structured, wire_error):
    result = wire(typed=domain, structured=structured, error=wire_error)
    ok, data, texts, error = cli._extract_domain_payload(result)
    assert ok is False and data is None and texts == []
    assert error["code"] == "CLI_RESULT_UNVERIFIED"


def test_legacy_sdk_wrapper_preserves_explicit_failed_status():
    payload = {"ok": False, "id": "schedule_fixture", "verification_status": "read_back_unverified"}
    text = json.dumps(payload)
    result = wire(text, structured={"result": [{"type": "text", "text": text}]})
    ok, data, _, error = cli._extract_domain_payload(result)
    assert ok is False and data == payload
    assert error["code"] == "TOOL_ERROR"


def test_legacy_direct_result_preserves_flat_evidence():
    payload = {"ok": True, "id": "schedule_fixture", "verification_status": "deleted_state_by_id"}
    result = wire(json.dumps(payload))
    ok, data, _, error = cli._extract_domain_payload(result)
    assert ok is True and data == payload and error is None


@pytest.mark.parametrize("result", [
    wire('unsupported prose'),
    wire('{"ok":true}', structured={"result": []}),
    wire('{"ok":true}', structured={"result": [{"type": "text", "text": '{"ok":false}'}]}),
    wire('{"ok":true,"ok":false}'),
    wire('{"ok":true,"remaining":NaN}'),
    wire('{"ok":true}', state="input_required"),
    CallToolResult(content=[]),
    InputRequiredResult(requestState="synthetic-pending"),
])
def test_incomplete_or_ambiguous_legacy_receipts_fail_closed(result):
    ok, data, texts, error = cli._extract_domain_payload(result)
    assert ok is False and data is None and texts == []
    assert error["code"] in {"CLI_RESULT_UNVERIFIED", "CLI_INPUT_REQUIRED"}


def test_untyped_sdk_failure_does_not_echo_upstream_exception_text():
    ok, data, texts, error = cli._extract_domain_payload(wire("synthetic-auth-secret", error=True))
    assert ok is False and data is None and texts == []
    assert "synthetic-auth-secret" not in json.dumps(error)


def test_main_catches_config_failure_and_prints_one_safe_json(monkeypatch, capsys):
    def invalid_config():
        print("config diagnostic")
        raise ValueError("synthetic-config-secret")
    monkeypatch.setattr(cli, "load_mcp_env_defaults", invalid_config)
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "doctor"])
    assert caught.value.code == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["ok"] is False
    assert "synthetic-config-secret" not in out.out + out.err


def test_main_does_not_echo_unexpected_exception_text(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_mcp_env_defaults", lambda: None)
    monkeypatch.setattr(cli, "_dispatch_args", Mock(side_effect=RuntimeError("synthetic-upstream-secret")))
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "models"])
    assert caught.value.code == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["ok"] is False
    assert "synthetic-upstream-secret" not in out.out + out.err


def test_verification_marker_refuses_account_cli_before_dispatch(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    monkeypatch.setenv("GEMINI_MCP_OFFLINE_VERIFICATION", "1")
    dispatch = Mock(return_value={"ok": True})
    monkeypatch.setattr(cli, "_dispatch_args", dispatch)
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "models"])
    assert caught.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    dispatch.assert_not_called()


@pytest.fixture
def local_account(monkeypatch):
    """Use the actual SDK/client and a registered synthetic handler, not live lifecycle."""
    server = MCPServer("synthetic-account")
    reset = AsyncMock(return_value=None)
    cache = Mock()
    startup = Mock()
    monkeypatch.setattr(cli, "build_server", lambda **_: server)
    monkeypatch.setattr(cli, "_restore_cli_browser_session", lambda: None)
    monkeypatch.setattr(cli, "init_startup_infrastructure", startup)
    monkeypatch.setattr(cli, "_apply_restored_cookie_manager", lambda _value: None)
    monkeypatch.setattr(cli, "reset_client_async", reset)
    monkeypatch.setattr(cli, "_save_cli_browser_session", cache)
    return server, startup, reset, cache


def test_real_sdk_call_preserves_partial_typed_evidence_and_single_dispatch(local_account):
    server, startup, reset, cache = local_account
    calls = []

    @server.tool()
    async def fixture(limit: int = 5) -> list[TextContent]:
        calls.append(limit)
        return domain_text(DomainResult.success(
            {"items": ["item"]}, operation_state=OperationState.PARTIAL,
            verification_status="page_partial",
            warnings=[DomainWarning(code="PAGE_PARTIAL", message="Only this page is observed.")],
        ), "fixture response", use_result_data=True)

    result = asyncio.run(cli._call_account_tool("fixture", {"limit": 2}, command_label="fixture"))
    assert result["ok"] is True and calls == [2]
    assert result["data"] == {"items": ["item"]}
    assert result["meta"]["operation_state"] == "partial"
    assert result["meta"]["verification_status"] == "page_partial"
    assert result["warnings"][0]["code"] == "PAGE_PARTIAL"
    startup.assert_called_once()
    reset.assert_awaited_once()
    cache.assert_called_once()


def test_invalid_arguments_never_initialize_or_dispatch(local_account):
    server, startup, _reset, cache = local_account
    called = Mock()

    @server.tool()
    async def fixture(limit: int = 5) -> list[TextContent]:
        called(limit)
        return domain_text(DomainResult.success({}), "ok", use_result_data=True)

    with pytest.raises(ValueError):
        asyncio.run(cli._call_account_tool("fixture", {"limit": "5", "unknown": True}, command_label="fixture"))
    startup.assert_not_called()
    called.assert_not_called()
    cache.assert_not_called()


def test_initialization_failure_still_releases_client(local_account):
    server, startup, reset, cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        raise AssertionError("startup failure must not dispatch")

    startup.side_effect = RuntimeError("synthetic-init-failure")
    with pytest.raises(RuntimeError):
        asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    reset.assert_awaited_once()
    cache.assert_not_called()


def test_cache_failure_does_not_mask_verified_result_or_skip_reset(local_account):
    server, _startup, reset, cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        return domain_text(DomainResult.success({"changed": True}, verification_status="verified"),
                           "updated", use_result_data=True)

    cache.side_effect = OSError("synthetic-cache-secret")
    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] is True and result["data"]["changed"] is True
    assert any(item["code"] == "CLI_SESSION_CACHE_UNVERIFIED" for item in result["warnings"])
    assert "synthetic-cache-secret" not in json.dumps(result)
    reset.assert_awaited_once()


def test_cleanup_failure_after_verified_result_is_warning_not_replay(local_account):
    server, _startup, reset, cache = local_account
    calls = []

    @server.tool()
    async def fixture() -> list[TextContent]:
        calls.append(True)
        return domain_text(DomainResult.success({"changed": True}, verification_status="verified"),
                           "updated", use_result_data=True)

    reset.side_effect = OSError("synthetic-reset-secret")
    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] is True and calls == [True]
    assert any(item["code"] == "CLI_CLEANUP_UNVERIFIED" for item in result["warnings"])
    assert "synthetic-reset-secret" not in json.dumps(result)
    cache.assert_called_once()


def test_typed_failure_never_publishes_cli_cookie_cache(local_account):
    server, _startup, reset, cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        return domain_text(DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Not verified.",
                                                data={"id": "fixture"}, verification_status="mutation_unverified"),
                           "not verified", use_result_data=True)

    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] is False and result["error"]["code"] == "VERIFICATION_FAILED"
    assert result["data"] == {"id": "fixture"} and result["meta"]["verification_status"] == "mutation_unverified"
    cache.assert_not_called()
    reset.assert_awaited_once()


def test_all_parser_leaves_map_to_advertised_registered_tool_schema():
    parser = cli._build_parser()
    special = {"doctor", "serve", "approve-tasks", "refresh-cookies"}
    tools = {item.name: item for item in asyncio.run(cli.build_server(full=True, cli=True).list_tools())}
    compatibility = {item.name: item for item in asyncio.run(cli.build_server(full=True).list_tools())}
    assert set(tools) == set(compatibility)
    assert all(tools[name].input_schema == compatibility[name].input_schema
               and tools[name].annotations == compatibility[name].annotations for name in tools)

    def leaves(current, prefix=()):
        required = []
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    yield from leaves(child, (*prefix, name))
                return
            if action.required:
                value = (next(iter(action.choices)) if action.choices else
                         "true" if action.type is cli._parse_bool else
                         "{}" if action.type is cli._parse_json_object else
                         "1" if action.type is int else "fixture")
                required.extend((action.option_strings[0], str(value)))
        yield [*prefix, *required]

    seen = set()
    failures = []
    for argv in leaves(parser):
        if argv[0] in special:
            continue
        try:
            name, arguments = cli._dispatch_spec(parser.parse_args(argv))
            schema = tools[name].input_schema
            clean = {key: value for key, value in arguments.items() if value is not None}
            assert not arguments.keys() - schema["properties"].keys()
            Draft202012Validator(schema).validate(clean)
            seen.add(name)
        except Exception as exc:
            failures.append((argv[:2], type(exc).__name__))
    assert not failures
    assert seen == set(tools)


@pytest.fixture
def registered_account_cli(monkeypatch):
    """The full account registration and SDK, with only synthetic dependencies."""
    from gemini_web_core import client_wrapper
    from src.tools import manage

    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_maintenance_hooks", [])
    monkeypatch.setattr(client_wrapper, "_shutdown_hooks", [])
    monkeypatch.setattr(cli, "init_startup_infrastructure", Mock())
    monkeypatch.setattr(cli, "_restore_cli_browser_session", lambda: None)
    monkeypatch.setattr(cli, "_apply_restored_cookie_manager", lambda _value: None)
    monkeypatch.setattr(cli, "reset_client_async", AsyncMock(return_value=None))
    monkeypatch.setattr(cli, "_save_cli_browser_session", Mock())
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setenv("GEMINI_PSID", "synthetic-cli-owner")
    monkeypatch.setattr(manage, "get_gemini_client", lambda: object())
    return manage


def test_default_inventory_returns_static_contract_not_unverified_prose(registered_account_cli):
    response = cli.run_cli(["inventory"])
    assert response["ok"] and response["meta"]["verification_status"] == "static_capability_catalog"
    assert response["data"]["mcp_tools"]["account"]
    assert response["data"]["feature_probes"]
    registered_account_cli.initialize_client.assert_not_awaited()


@pytest.mark.parametrize("rows", [[], [{
    "id": "gem-fixture", "name": "Fixture", "description": "Fixture description",
    "instructions": "synthetic-private-instructions",
}]])
def test_real_registered_gem_list_returns_approved_metadata_without_instructions(registered_account_cli, monkeypatch, rows):
    manage = registered_account_cli
    monkeypatch.setattr(manage, "read_custom_gems", AsyncMock(return_value=rows))
    response = cli.run_cli(["gems", "list"])
    assert response["ok"] and response["meta"]["verification_status"] == "custom_gem_catalog_verified"
    assert response["data"]["items"] == [
        {"id": row["id"], "name": row["name"], "description": row["description"]} for row in rows
    ]
    assert "synthetic-private-instructions" not in json.dumps(response)


@pytest.mark.parametrize("action,status,changed", [
    ("create", "verified", True), ("update", "verified", True),
    ("update", "verified_noop", False), ("delete", "verified_deleted", True),
])
def test_real_registered_gem_mutation_returns_exact_receipt_without_echoing_instructions(
    registered_account_cli, monkeypatch, action, status, changed,
):
    manage = registered_account_cli
    service = AsyncMock(return_value={
        "ok": True, "id": "gem-fixture", "verification_status": status, "changed": changed,
        "gem": {"id": "gem-fixture", "instructions": "synthetic-private-instructions"},
    })
    monkeypatch.setattr(manage, f"{action}_gem_service", service)
    args = ["gems", action]
    if action != "create":
        args += ["--gem-id", "gem-fixture"]
    if action != "delete":
        args += ["--name", "Fixture", "--instructions", "synthetic-private-instructions"]
    response = cli.run_cli(args)
    assert response["ok"] and response["meta"]["verification_status"] == status
    assert response["data"]["id"] == "gem-fixture" and response["data"]["changed"] is changed
    assert "synthetic-private-instructions" not in json.dumps(response)
    service.assert_awaited_once()


@pytest.mark.parametrize("payload", [
    {"ok": True, "id": "other-gem", "verification_status": "verified", "changed": True},
    {"ok": True, "id": "gem-fixture", "verification_status": "unverified", "changed": True},
    {"ok": "true", "id": "gem-fixture", "verification_status": "verified", "changed": True},
])
def test_gem_adapter_rejects_nonmatching_or_unverified_mutation_receipt(registered_account_cli, monkeypatch, payload):
    manage = registered_account_cli
    service = AsyncMock(return_value=payload)
    monkeypatch.setattr(manage, "update_gem_service", service)
    response = cli.run_cli(["gems", "update", "--gem-id", "gem-fixture", "--name", "Fixture"])
    assert not response["ok"] and response["error"]["code"] == "VERIFICATION_FAILED"
    service.assert_awaited_once()


def test_real_registered_unverified_gem_retains_exact_receipt_without_instruction(registered_account_cli, monkeypatch):
    manage = registered_account_cli
    from src.services.gems import GemMutationNotVerified
    service = AsyncMock(side_effect=GemMutationNotVerified(
        "create", gem_id="gem-fixture", verification_status="read_back_mismatch", mismatched_fields=["instructions"],
    ))
    monkeypatch.setattr(manage, "create_gem_service", service)
    response = cli.run_cli(["gems", "create", "--name", "Fixture", "--instructions", "synthetic-private-instructions"])
    assert not response["ok"] and response["error"]["code"] == "VERIFICATION_FAILED"
    assert response["meta"]["verification_status"] == "read_back_mismatch"
    assert response["data"]["id"] == "gem-fixture" and response["data"]["mismatched_fields"] == ["instructions"]
    assert "synthetic-private-instructions" not in json.dumps(response)
    service.assert_awaited_once()


def test_partial_core_cleanup_after_confirmed_result_is_not_silent(local_account):
    server, _startup, reset, _cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        return domain_text(DomainResult.success({"changed": True}, verification_status="verified"),
                           "updated", use_result_data=True)

    reset.return_value = DomainResult.success(operation_state=OperationState.PARTIAL, verification_status="cleanup_pending")
    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] and any(item["code"] == "CLI_CLEANUP_UNVERIFIED" for item in result["warnings"])


def test_session_cache_declined_after_verified_result_is_not_silent(local_account):
    server, _startup, reset, cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        return domain_text(DomainResult.success({"changed": True}, verification_status="verified"),
                           "updated", use_result_data=True)

    cache.return_value = False
    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] and any(item["code"] == "CLI_SESSION_CACHE_UNVERIFIED" for item in result["warnings"])
    reset.assert_awaited_once()


def test_sdk_exit_failure_after_verified_reply_preserves_original_evidence(local_account, monkeypatch):
    server, _startup, reset, cache = local_account
    from mcp import Client as ActualClient

    @server.tool()
    async def fixture() -> list[TextContent]:
        return domain_text(DomainResult.success({"changed": True}, verification_status="verified"),
                           "updated", use_result_data=True)

    @asynccontextmanager
    async def client_with_unverified_exit(*args, **kwargs):
        async with ActualClient(*args, **kwargs) as actual:
            yield actual
        raise OSError("synthetic-exit-secret")

    monkeypatch.setattr(cli, "Client", client_with_unverified_exit)
    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert result["ok"] and result["data"]["changed"] is True
    assert any(item["code"] == "CLI_CLEANUP_UNVERIFIED" for item in result["warnings"])
    assert "synthetic-exit-secret" not in json.dumps(result)
    cache.assert_not_called()
    reset.assert_awaited_once()


def test_one_shot_cli_requires_status_even_for_legacy_items_only(local_account):
    server, _startup, reset, cache = local_account

    @server.tool()
    async def fixture() -> list[TextContent]:
        return [TextContent(type="text", text='{"items":["fixture"]}')]

    result = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert not result["ok"] and result["error"]["code"] == "CLI_RESULT_UNVERIFIED"
    cache.assert_not_called()
    reset.assert_awaited_once()


def test_requested_inline_image_is_returned_only_on_explicit_opt_in(local_account):
    server, _startup, _reset, _cache = local_account

    @server.tool()
    async def fixture(include_image: bool = True) -> list[TextContent | ImageContent]:
        output: list[TextContent | ImageContent] = list(domain_text(
            DomainResult.success({"artifact": "synthetic"}), "verified", use_result_data=True,
        ))
        if include_image:
            output.append(ImageContent(type="image", data="aW1hZ2U=", mimeType="image/png"))
        return output

    response = asyncio.run(cli._call_account_tool("fixture", {"include_image": True}, command_label="fixture"))
    assert response["ok"] and response["images"][0]["data"] == "aW1hZ2U="
    without = asyncio.run(cli._call_account_tool("fixture", {"include_image": False}, command_label="fixture"))
    assert without["ok"] and "images" not in without


def test_doctor_missing_overall_status_does_not_succeed(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    monkeypatch.setattr(cli, "doctor_payload", lambda **_kwargs: {})
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "doctor"])
    assert caught.value.code == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


def test_full_account_inventory_notebook_chats_uses_project_catalog(registered_account_cli, monkeypatch):
    from types import SimpleNamespace
    manage = registered_account_cli
    client = SimpleNamespace(_batch_execute=AsyncMock())
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    catalog = AsyncMock(return_value=([{"id": "nb_fixture", "title": "Fixture project"}], {}))
    chats = AsyncMock(return_value=([{"id": "c_fixture", "title": "Fixture chat"}], {
        "offset": 0, "count": 1, "has_more": False, "next_offset": None, "diagnostic": {"fetched_count": 1},
    }))
    monkeypatch.setattr(manage, "_fetch_native_notebooks", catalog)
    monkeypatch.setattr(manage, "_fetch_notebook_chats", chats)
    response = cli.run_cli(["inventory", "--surface", "notebook_chats", "--notebook-id", "nb_fixture"])
    assert response["ok"] and response["data"]["items"][0]["id"] == "c_fixture"
    assert response["tool"] == "gemini_account_inventory"
    catalog.assert_awaited_once()
    chats.assert_awaited_once()
    args = chats.await_args.args
    assert getattr(args[0], "_wrapped", None) is client  # actual account-read fence
    assert args[1:] == ("nb_fixture", 20, 0)


@pytest.mark.parametrize("defect", ["http_error", "duplicate", "rejected"])
def test_scheduled_cli_read_does_not_treat_invalid_rpc_envelope_as_exact_receipt(
    registered_account_cli, monkeypatch, defect,
):
    from types import SimpleNamespace
    from tests._account_inventory_fixtures import account_wire, scheduled_rows

    manage = registered_account_cli
    body = scheduled_rows([{"id": "schedule_fixture", "title": "fixture", "enabled": True}])[0]
    answer = account_wire("scheduled.get", body, status=503 if defect == "http_error" else 200,
                          reject=403 if defect == "rejected" else None)
    if defect == "duplicate":
        rows = json.loads(answer.text)
        answer.text = json.dumps(rows + rows)
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=answer))
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    response = cli.run_cli(["scheduled", "get", "--action-id", "schedule_fixture"])
    assert not response["ok"]
    assert response["error"]["code"] != "CLI_RESULT_UNVERIFIED"  # producer reports typed failure
    assert client._batch_execute.await_count == 1


def test_scheduled_cli_reads_initialized_client_and_fences_account_change(registered_account_cli, monkeypatch):
    from types import SimpleNamespace
    from tests._account_inventory_fixtures import account_wire, scheduled_rows

    manage = registered_account_cli
    stale = SimpleNamespace(_batch_execute=AsyncMock())
    answer = account_wire("scheduled.get", scheduled_rows([{
        "id": "schedule_fixture", "title": "old-account-private-title", "enabled": True,
    }])[0])
    async def read(*_args, **_kwargs):
        monkeypatch.setenv("GEMINI_PSID", "replacement-synthetic-account")
        return answer
    fresh = SimpleNamespace(_batch_execute=AsyncMock(side_effect=read))
    current = [stale]

    async def initialize():
        current[0] = fresh

    monkeypatch.setattr(manage, "initialize_client", initialize)
    monkeypatch.setattr(manage, "get_gemini_client", lambda: current[0])
    response = cli.run_cli(["scheduled", "get", "--action-id", "schedule_fixture"])
    assert not response["ok"] and response["error"]["code"] == "AUTH_REQUIRED"
    assert "old-account-private-title" not in json.dumps(response)
    stale._batch_execute.assert_not_awaited()
    fresh._batch_execute.assert_awaited_once()


def test_scheduled_cli_verified_read_preserves_exact_item_and_readback_status(registered_account_cli, monkeypatch):
    from types import SimpleNamespace
    from tests._account_inventory_fixtures import account_wire, scheduled_rows

    manage = registered_account_cli
    answer = account_wire("scheduled.get", scheduled_rows([{
        "id": "schedule_fixture", "title": "Fixture title", "enabled": True,
    }])[0])
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=answer))
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    response = cli.run_cli(["scheduled", "get", "--action-id", "schedule_fixture"])
    assert response["ok"] and response["data"]["item"]["id"] == "schedule_fixture"
    assert response["meta"]["verification_status"] == "scheduled_by_id_verified"
    assert client._batch_execute.await_count == 1


def test_scheduled_cli_raw_exception_is_not_printed_or_logged(registered_account_cli, monkeypatch, capsys, caplog):
    from types import SimpleNamespace
    manage = registered_account_cli
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=RuntimeError("synthetic-scheduled-private-token")))
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "scheduled", "get", "--action-id", "schedule_fixture"])
    assert caught.value.code == 1
    out = capsys.readouterr()
    assert not json.loads(out.out)["ok"]
    assert "synthetic-scheduled-private-token" not in out.out + out.err + caplog.text


def test_dispatch_transport_failure_reports_unknown_delivery_without_replay(local_account, monkeypatch):
    server, _startup, reset, cache = local_account
    calls = []

    @server.tool()
    async def fixture() -> list[TextContent]:
        raise AssertionError("synthetic client substitutes transport only")

    @asynccontextmanager
    async def disconnected_client(*_args, **_kwargs):
        from types import SimpleNamespace
        async def call_tool(name, arguments):
            calls.append((name, arguments))
            raise ConnectionError("synthetic-after-dispatch-secret")
        yield SimpleNamespace(call_tool=call_tool)

    monkeypatch.setattr(cli, "Client", disconnected_client)
    response = asyncio.run(cli._call_account_tool("fixture", {}, command_label="fixture"))
    assert not response["ok"] and response["error"]["code"] == "CLI_RESULT_UNVERIFIED"
    assert "before retrying" in response["error"]["message"]
    assert "synthetic-after-dispatch-secret" not in json.dumps(response)
    assert calls == [("fixture", {})]
    reset.assert_awaited_once()
    cache.assert_not_called()


@pytest.mark.parametrize("metadata_location", ["decoded_only", "mirrored_only"])
def test_compatible_sdk_minor_can_omit_optional_metadata_from_one_mirror(metadata_location):
    domain = DomainResult.success({"items": ["fixture"]}, verification_status="verified_catalog").to_dict()
    decoded = TextContent(type="text", text="fixture",
                          _meta={"domain_result": domain} if metadata_location == "decoded_only" else None)
    mirrored = {"type": "text", "text": "fixture"}
    if metadata_location == "mirrored_only":
        mirrored["_meta"] = {"domain_result": domain}
    result = CallToolResult(content=[decoded], structuredContent={"result": [mirrored]})
    ok, data, _texts, error = cli._extract_domain_payload(result)
    assert ok and error is None and data == {"items": ["fixture"]}


def test_config_invalid_unicode_value_cannot_partially_import_previous_entries(isolated_config, tmp_path):
    path = config_file(tmp_path, {"gemini-web-mcp": {
        "GEMINI_PROXY": "synthetic-proxy", "GEMINI_PSID": "\ud800",
    }})
    with pytest.raises(ValueError):
        cli.load_mcp_env_defaults(path)
    assert "GEMINI_PROXY" not in os.environ and "GEMINI_PSID" not in os.environ


def test_first_recognized_empty_config_does_not_select_account_from_fallback(isolated_config, monkeypatch, tmp_path):
    primary = tmp_path / ".gemini/config/mcp_config.json"
    secondary = tmp_path / ".gemini/antigravity/mcp_config.json"
    primary.parent.mkdir(parents=True)
    secondary.parent.mkdir(parents=True)
    primary.write_text(json.dumps({"mcpServers": {"gemini-web-mcp": {"env": {}}}}))
    secondary.write_text(json.dumps({"mcpServers": {"gemini-account": {"env": {
        "GEMINI_PSID": "synthetic-fallback-owner",
    }}}}))
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _cls: tmp_path))
    cli.load_mcp_env_defaults()
    assert "GEMINI_PSID" not in os.environ


def test_unknown_null_argument_cannot_be_silently_discarded_before_dispatch(local_account):
    server, startup, _reset, cache = local_account

    @server.tool()
    async def fixture(limit: int = 5) -> list[TextContent]:
        raise AssertionError("unexpected account dispatch")

    with pytest.raises(ValueError):
        asyncio.run(cli._call_account_tool("fixture", {"unknown": None}, command_label="fixture"))
    startup.assert_not_called()
    cache.assert_not_called()


def test_real_cli_account_sdk_uncaught_handler_failure_is_sanitized_before_sdk_logging(
    registered_account_cli, monkeypatch, caplog, capsys,
):
    manage = registered_account_cli
    monkeypatch.setattr(manage, "initialize_client", AsyncMock(side_effect=RuntimeError("synthetic-sdk-private-token")))
    with pytest.raises(SystemExit) as caught:
        cli.main(["--compact", "gems", "list"])
    assert caught.value.code == 1
    captured = capsys.readouterr()
    response = json.loads(captured.out)
    assert response["ok"] is False and response["error"]["code"] == "VERIFICATION_FAILED"
    assert response["meta"]["verification_status"] == "cli_tool_outcome_unverified"
    assert "synthetic-sdk-private-token" not in captured.out + captured.err + caplog.text
