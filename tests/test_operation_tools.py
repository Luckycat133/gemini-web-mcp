"""Public recovery tools preserve explicit handles and typed results."""

import asyncio
import json

import pytest
from mcp import Client

from src.adapters.mcp_sdk import MCPServer
from src.domain import DomainErrorCode, DomainResult, OperationState
from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from gemini_web_core.domain.operations import OperationReadData
from src.tools import operations
from src.tools import register_tools


@pytest.mark.parametrize("name", ["gemini_get_operation_status", "gemini_get_operation_result"])
def test_recovery_tools_are_explicit_read_only_and_preserve_reports(monkeypatch, name):
    calls = []

    class Service:
        async def get_status(self, operation_id):
            calls.append(operation_id)
            return DomainResult.success(OperationReadData(
                operation_id, "gemini_research", OperationState.COMPLETED,
                True, True, "report_observed", "Verified research body.",
            ))

        get_result = get_status

    monkeypatch.setattr(operations, "_service", Service)
    mcp = MCPServer("operations-test")
    operations.register_operation_tools(mcp)

    async def run():
        tools = await mcp.list_tools()
        assert [tool.name for tool in tools] == ["gemini_get_operation_status", "gemini_get_operation_result"]
        for tool in tools:
            consumes = tool.name == "gemini_get_operation_result"
            assert tool.annotations.read_only_hint is (not consumes)
            assert tool.annotations.destructive_hint is consumes
            assert tool.annotations.open_world_hint is True
            assert tool.input_schema["required"] == ["operation_id"]
        return await mcp.call_tool(name, {"operation_id": "op_test"})

    result = asyncio.run(run())
    assert calls == ["op_test"]
    assert "Verified research body." in result.content[0].text
    assert result.content[0].meta["domain_result"]["data"]["operation_id"] == "op_test"


def test_recovery_failure_does_not_claim_report_ready(monkeypatch):
    class Service:
        async def get_result(self, operation_id, wait_seconds=None, on_progress=None):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Unknown operation handle.")

    monkeypatch.setattr(operations, "_service", Service)
    mcp = MCPServer("operations-failure")
    operations.register_operation_tools(mcp)
    result = asyncio.run(mcp.call_tool("gemini_get_operation_result", {"operation_id": "unknown"}))
    assert result.content[0].meta["domain_result"]["ok"] is False
    assert "ready" not in result.content[0].text


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize(("operation", "body_field"), [
    ("gemini_run_task", "task_response"),
    ("gemini_notebook_chat", "answer"),
    ("gemini_research", "report"),
])
def test_unified_operation_returns_text_and_artifact_once(monkeypatch, mode, operation, body_field):
    body = "Unique verified answer fragment."
    path = "/tmp/verified-report.md"
    artifact = Artifact(
        "art_test", ArtifactKind.REPORT, ArtifactState.LOCAL, uri="file://" + path, local_path=path,
        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED),
    )

    class Service:
        async def get_result(self, operation_id, wait_seconds=None, on_progress=None):
            return DomainResult.success(OperationReadData(
                operation_id, operation, OperationState.COMPLETED,
                False, operation == "gemini_research", "artifact_verified", artifacts=(artifact,), **{body_field: body},
            ))

    monkeypatch.setattr(operations, "_service", Service)
    mcp = MCPServer("lean-operations")
    operations.register_lean_operation_tool(mcp)

    async def run():
        async with Client(mcp, mode=mode, cache=None) as client:
            tool = (await client.list_tools()).tools[0]
            assert tool.output_schema is None
            assert tool.annotations.destructive_hint is True
            return await client.call_tool("get-operation", {"operation_id": "op_test"})

    result = asyncio.run(run())
    assert result.structured_content is None
    assert len(result.content) == 1
    content = result.content[0]
    assert content.text == f"Operation op_test: completed.\n\n{body}\n\nArtifacts:\n- [report] `art_test`: {path}"
    payload = content.meta["domain_result"]
    assert body not in json.dumps(payload)
    assert payload["data"]["artifacts"][0]["id"] == "art_test"


def test_compact_task_input_exposes_exact_confirmation_arguments_in_text():
    data = OperationReadData(
        "op_test", "gemini_run_task", OperationState.PARTIAL, True, False, "task_input_required",
        input_required=True, input_id="in_fixture", input_prompt="Allow access?",
        input_url="https://gemini.google.com/app/fixture",
        input_options=({"label": "Allow", "input_option_id": "opt_fixture", "prompt": "Allow this exact request."},),
    )
    content = operations._present(DomainResult.success(data), compact=True)[0]
    assert content.text.splitlines() == [
        "Operation op_test: partial.",
        "Task input required.",
        "Allow access?",
        "input_id: in_fixture",
        "Allow (input_option_id: opt_fixture): Allow this exact request.",
        "Open in Gemini: https://gemini.google.com/app/fixture",
    ]
    assert content.meta["domain_result"]["data"]["input_options"][0]["input_option_id"] == "opt_fixture"


def test_compact_rate_limited_read_preserves_retry_timing():
    data = OperationReadData(
        "op_test", "gemini_generate_image", OperationState.PARTIAL, True, False, "read_limited",
        error_code="RATE_LIMITED",
    )
    result = DomainResult.success(data, details={"retry_after_seconds": 45})
    content = operations._present(result, compact=True)[0]
    assert content.text == "Operation op_test: partial.\nRead-back rate limited. Retry after 45s. Use the same operation ID."
    assert content.meta["domain_result"]["meta"]["details"]["retry_after_seconds"] == 45


@pytest.mark.parametrize("setup_required", [False, True])
def test_compact_setup_routes_attention_to_original_task(setup_required):
    data = OperationReadData(
        "op_test", "gemini_run_task", OperationState.PARTIAL, False, False, "task_setup",
        needs_attention=True, setup_required=setup_required, setup_app_name="Fixture App",
        setup_url="https://gemini.google.com/app/fixture",
    )
    content = operations._present(DomainResult.success(data), compact=True)[0]
    action = "Connect or decline" if setup_required else "Check the previously observed app setup card"
    assert content.text == (
        f"Operation op_test: partial.\n{action} in Gemini (Fixture App): https://gemini.google.com/app/fixture"
    )
    assert content.meta["domain_result"]["data"]["setup_required"] is setup_required


@pytest.mark.parametrize("surface", ["function", "compact"])
@pytest.mark.parametrize("enabled", [False, True])
def test_task_status_marks_pending_input_and_shows_background_setting(monkeypatch, surface, enabled):
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true" if enabled else "false")
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true" if enabled else "false")

    class Service:
        async def get_status(self, operation_id):
            return DomainResult.success(OperationReadData(
                operation_id, "gemini_run_task", OperationState.PARTIAL, True, False,
                "task_input_required", input_required=True,
            ))

    if surface == "function":
        monkeypatch.setattr(operations, "_service", Service)
        mcp = MCPServer("task-approval-status")
        operations.register_operation_tools(mcp)
        result = asyncio.run(mcp.call_tool("gemini_get_operation_status", {"operation_id": "op_test"}))
        content = result.content[0]
    else:
        from src.services import operations as operation_service
        from src.skill_server import session

        monkeypatch.setattr(operation_service, "OperationService", lambda *args: Service())
        content = asyncio.run(session(action="operation_status", session_id="op_test"))[0]
    assert "🚩 The Task requires input" in content.text
    assert ("🚩 Background auto-approval is enabled" in content.text) is enabled
    assert content.meta["domain_result"]["data"]["input_required"] is True


@pytest.mark.parametrize("surface", ["unified", "function", "assist", "compact"])
def test_file_only_operation_result_keeps_verified_artifact_without_report_preview(monkeypatch, tmp_path, surface):
    path = tmp_path / "report.md"
    path.write_text("Full verified report text.", encoding="utf-8")
    artifact = Artifact(
        "art_fixture", ArtifactKind.REPORT, ArtifactState.LOCAL, local_path=str(path),
        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED),
    )

    class Service:
        async def get_result(self, operation_id, wait_seconds=None, on_progress=None):
            return DomainResult.success(OperationReadData(
                operation_id, "gemini_research", OperationState.COMPLETED, False, True,
                "research_artifact_verified", report="Full verified report text.", artifacts=(artifact,),
            ))

    monkeypatch.setattr(operations, "_service", Service)
    if surface in {"unified", "function"}:
        mcp = MCPServer("operations-file-only")
        if surface == "unified":
            operations.register_lean_operation_tool(mcp)
            tool_name = "get-operation"
        else:
            operations.register_operation_tools(mcp)
            tool_name = "gemini_get_operation_result"
        result = asyncio.run(mcp.call_tool(tool_name, {
            "operation_id": "op_test", "include_text": False,
        }))
        content = result.content[0]
    else:
        from src.services import operations as operation_service

        monkeypatch.setattr(operation_service, "OperationService", lambda *args: Service())
        if surface == "assist":
            from src.surfaces.assist import gemini_research

            content = asyncio.run(gemini_research(action="result", operation_id="op_test", include_text=False))[0]
        else:
            from src.skill_server import session

            content = asyncio.run(session(action="operation_result", session_id="op_test", include_text=False))[0]
    payload = content.meta["domain_result"]
    assert payload["ok"] and payload["data"].get("report") is None
    assert payload["data"]["artifacts"][0]["local_path"] == str(path)
    assert "Full verified report text." not in content.text
    assert (
        "Full text in the verified local artifact." if surface == "unified" else "in verified local artifact."
    ) in content.text


def test_native_app_setup_is_presented_as_attention_with_original_task_url():
    data = OperationReadData("op_setup", "gemini_run_task", OperationState.PARTIAL,
        False, False, "task_setup_required", upstream_status=8, needs_attention=True,
        setup_required=True, setup_kind="app_connection", setup_app_name="Fixture App",
        setup_url="https://gemini.google.com/app/fixture")
    content = operations._present(DomainResult.success(data))
    assert "waiting for attention" in content[0].text and "Fixture App" in content[0].text
    assert "Connect or decline" in content[0].text and "cannot connect the app or complete OAuth" in content[0].text
    assert "https://gemini.google.com/app/fixture" in content[0].text
    assert "requires explicit input" not in content[0].text
    assert "background worker" not in content[0].text
    assert content[0].meta["domain_result"]["data"]["setup_required"] is True


def test_metadata_only_previously_observed_setup_does_not_claim_the_card_is_still_pending():
    data = OperationReadData("op_setup", "gemini_run_task", OperationState.PARTIAL,
        False, False, "task_setup_previously_observed", upstream_status=8, needs_attention=True,
        setup_kind="app_connection", setup_url="https://gemini.google.com/app/fixture")
    content = operations._present(DomainResult.success(data))
    assert "previously observed" in content[0].text and "does not revalidate" in content[0].text
    assert "waiting for attention" not in content[0].text and "Connect or decline" not in content[0].text
    assert "https://gemini.google.com/app/fixture" in content[0].text
    assert content[0].meta["domain_result"]["data"]["setup_required"] is False


def test_media_only_profile_includes_shared_recovery_and_truthful_manifest(monkeypatch):
    from src.services.manifest import tool_manifest_payload

    monkeypatch.setenv("GEMINI_TOOLS", "media")
    mcp = MCPServer("media-profile")
    register_tools(mcp, ["media"])
    tools = asyncio.run(mcp.list_tools())
    names = {tool.name for tool in tools}
    assert names == {"gemini_generate_media", "gemini_generate_music", "gemini_get_operation_status", "gemini_get_operation_result"}
    metadata = tool_manifest_payload("media")
    assert {item["name"] for item in metadata["tools"] if item["current_enabled"]} == names
