"""Synthetic lifecycle and evidence regressions for public onboarding."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from mcp_types import CallToolResult, TextContent

from src import onboarding
from src.domain import ArtifactKind, ArtifactResultData, ArtifactState
from src.services import artifact_from_local_path, artifact_result
from src.surfaces.catalogs import FUNCTION_TOOLS


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAABAQMAAADO7O3JAAAAIGNIUk0AAHomAACAhAAA+gAAAIDoAAB1MAAA6mAAADqYAAAXcJy6UTwAAAAGUExURf8AAP///0EdNBEAAAABYktHRAH/Ai3eAAAAB3RJTUUH6ggDByA1n7aAbwAAAApJREFUCNdjYAAAAAIAAeIhvDMAAAAASUVORK5CYII=")

HANDLE = "op_" + "a" * 32
OTHER = "op_" + "b" * 32
VERIFY_NAME = "gemini-web-mcp-offline-verification"


def wire(domain, *, is_error=False, structured=None):
    return CallToolResult(
        isError=is_error,
        content=[TextContent(type="text", text="fixture", _meta={"domain_result": domain})],
        structuredContent=structured,
    )


def blank_failure():
    return wire({"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "prompt must not be blank."}}, is_error=True)


def install_fake_client(monkeypatch, handler, *, names=FUNCTION_TOOLS, name=VERIFY_NAME, delay=False):
    calls = []

    @asynccontextmanager
    async def fake_client(**_kwargs):
        async def list_tools():
            if delay:
                await asyncio.sleep(0.1)
            return SimpleNamespace(tools=[
                SimpleNamespace(name=tool_name, input_schema={"additionalProperties": False}, output_schema=None)
                for tool_name in names
            ])

        async def call_tool(tool_name, arguments):
            calls.append((tool_name, dict(arguments)))
            return handler(tool_name, arguments)

        yield SimpleNamespace(
            list_tools=list_tools, call_tool=call_tool, protocol_version="2026-07-28",
            server_info=SimpleNamespace(name=name, version="0.25.37"),
        )

    monkeypatch.setattr(onboarding, "_installed_client", fake_client)
    return calls


def make_image(path):
    path.write_bytes(PNG)
    artifact = artifact_from_local_path(ArtifactKind.IMAGE, str(path), requested_backend="helium")
    data = artifact_result(ArtifactResultData(
        state=ArtifactState.LOCAL, artifacts=(artifact,), media_type="image",
    )).to_dict()["data"]
    return data


def operation(state, *, handle=HANDLE, op="gemini_generate_image", media_type="image", artifact=None):
    return {"ok": True, "data": {
        "operation_id": handle, "operation": op, "media_type": media_type, "state": state,
        **({"artifacts": artifact["artifacts"], "artifact_state": "local"} if artifact else {}),
    }}


def test_offline_child_does_not_inherit_secrets_or_state_configuration(monkeypatch):
    monkeypatch.setenv("GEMINI_COOKIE_PATH", "/synthetic/foreign-cookies")
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", "/synthetic/foreign-cache")
    monkeypatch.setenv("GEMINI_MCP_WEB_APPROVAL_WATCHER", "true")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/synthetic/foreign-key")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-foreign-secret")
    env = onboarding._server_environment(profile="function", allow_live_account=False)
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert "OPENAI_API_KEY" not in env
    assert env.get("GEMINI_COOKIE_PATH") != "/synthetic/foreign-cookies"
    assert env.get("GEMINI_SHARED_COOKIE_CACHE_DIR") != "/synthetic/foreign-cache"
    assert env["GEMINI_MCP_WEB_APPROVAL_WATCHER"] == "false"


@pytest.mark.parametrize("bad_name", ["gemini-web-mcp", None])
def test_preflight_never_dispatches_to_unverified_server_mode(monkeypatch, bad_name):
    calls = install_fake_client(monkeypatch, lambda *_: blank_failure(), name=bad_name)
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_preflight())
    assert calls == []


def test_preflight_rejects_duplicate_catalog_before_call(monkeypatch):
    calls = install_fake_client(monkeypatch, lambda *_: blank_failure(), names=[*FUNCTION_TOOLS, "ask-gemini"])
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_preflight())
    assert not calls


def test_preflight_has_bounded_handshake_time(monkeypatch):
    monkeypatch.setattr(onboarding, "PREFLIGHT_TIMEOUT_SECONDS", 0.02, raising=False)
    calls = install_fake_client(monkeypatch, lambda *_: blank_failure(), delay=True)
    with pytest.raises((onboarding.OnboardingError, TimeoutError)):
        asyncio.run(onboarding.run_preflight())
    assert not calls


def test_domain_result_conflicting_wire_mirror_is_not_selected():
    a = {"ok": True, "data": {"state": "running"}}
    b = {"ok": True, "data": {"state": "completed"}}
    result = wire(a, structured={"result": [{"_meta": {"domain_result": b}}]})
    with pytest.raises(onboarding.OnboardingError):
        onboarding.domain_result_from_call(result)


def test_duplicate_domain_blocks_are_ambiguous():
    domain = {"ok": True, "data": {"state": "running"}}
    result = CallToolResult(content=[
        TextContent(type="text", text="one", _meta={"domain_result": domain}),
        TextContent(type="text", text="two", _meta={"domain_result": domain}),
    ])
    with pytest.raises(onboarding.OnboardingError):
        onboarding.domain_result_from_call(result)


@pytest.mark.parametrize("defect", ["alias", "hardlink", "bool_dimension", "duplicate", "missing_id"])
def test_image_verification_rejects_unverified_identity_and_file_alias(tmp_path, defect):
    path = tmp_path / "image.png"
    data = make_image(path)
    candidate = data["artifacts"][0]
    if defect == "alias":
        path.rename(tmp_path / "actual.png")
        path.symlink_to(tmp_path / "actual.png")
    elif defect == "hardlink":
        (tmp_path / "another.png").hardlink_to(path)
    elif defect == "bool_dimension":
        candidate["height"] = True
    elif defect == "duplicate":
        data["artifacts"].append(dict(candidate))
    else:
        candidate["id"] = ""
    with pytest.raises(onboarding.OnboardingError):
        onboarding.verify_local_image_artifacts({"ok": True, "data": data}, output_dir=tmp_path)


@pytest.mark.parametrize("defect", ["handle", "operation", "media_type"])
def test_image_result_from_other_operation_is_rejected(monkeypatch, tmp_path, defect):
    def handler(name, _arguments):
        if name == "generate-image":
            return wire(operation("accepted"))
        data = make_image(tmp_path / "new.png")
        kwargs = {"handle": OTHER} if defect == "handle" else (
            {"op": "gemini_generate_music"} if defect == "operation" else {"media_type": "audio"}
        )
        return wire(operation("completed", artifact=data, **kwargs))

    calls = install_fake_client(monkeypatch, handler)
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_image("fixture", output_dir=tmp_path))
    assert [name for name, _ in calls] == ["generate-image", "get-operation"]


def test_image_start_with_invalid_handle_is_not_polled(monkeypatch, tmp_path):
    def handler(name, _arguments):
        if name == "generate-image":
            return wire(operation("accepted", handle="not-an-operation"))
        return wire(operation("completed", handle="not-an-operation", artifact=make_image(tmp_path / "result.png")))

    calls = install_fake_client(monkeypatch, handler)
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_image("fixture", output_dir=tmp_path))
    assert [name for name, _ in calls] == ["generate-image"]


def test_existing_image_cannot_be_claimed_as_new_generation(monkeypatch, tmp_path):
    old = tmp_path / "old.png"
    data = make_image(old)
    calls = install_fake_client(monkeypatch, lambda name, _: wire(
        operation("accepted") if name == "generate-image" else operation("completed", artifact=data)
    ))
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_image("fixture", output_dir=tmp_path))
    assert old.read_bytes() == PNG
    assert [name for name, _ in calls] == ["generate-image", "get-operation"]


def test_image_explicit_unsupported_model_is_not_silently_ignored(monkeypatch, tmp_path):
    def handler(name, _arguments):
        return wire(operation("accepted") if name == "generate-image" else
                    operation("completed", artifact=make_image(tmp_path / "result.png")))

    calls = install_fake_client(monkeypatch, handler)
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_image("fixture", output_dir=tmp_path, model="neon"))
    assert calls == []


def test_blank_live_chat_is_rejected_without_dispatch(monkeypatch):
    calls = []

    async def fake(*args, **kwargs):
        calls.append(args)
        return wire({"ok": True, "data": {"answer": "fixture"}}), "protocol", "version"

    monkeypatch.setattr(onboarding, "_call_installed_tool", fake)
    with pytest.raises(onboarding.OnboardingError):
        asyncio.run(onboarding.run_chat("", model="helium", thinking_level="medium"))
    assert not calls


def test_verification_entrypoint_never_initializes_credentials(monkeypatch):
    from src.surfaces import function
    calls = []
    monkeypatch.setenv("GEMINI_MCP_OFFLINE_VERIFICATION", "1")
    monkeypatch.setattr(function, "init_startup_infrastructure", lambda: pytest.fail("credential startup"))
    monkeypatch.setattr(function, "build_server", lambda **kwargs: SimpleNamespace(run=lambda: calls.append(kwargs)))
    function.main()
    assert calls == [{"verification_only": True}]


def test_verification_server_refuses_nonblank_or_other_calls_before_backend(monkeypatch):
    from src.surfaces import function
    from mcp.server.mcpserver.exceptions import ToolError

    server = function.build_server(verification_only=True)
    monkeypatch.setattr("src.surfaces.assist._ask_text", lambda *_a, **_k: pytest.fail("live handler"))
    async def run():
        assert {tool.name for tool in await server.list_tools()} == FUNCTION_TOOLS
        response = await server.call_tool("ask-gemini", {"prompt": ""})
        assert response.is_error
        for name, arguments in (("ask-gemini", {"prompt": "live"}), ("generate-image", {"prompt": "live"}),
                                ("check-quota", {}), ("get-operation", {"operation_id": HANDLE})):
            with pytest.raises(ToolError):
                await server.call_tool(name, arguments)
    asyncio.run(run())


def test_normal_entrypoint_retains_production_startup_and_server(monkeypatch):
    from src.surfaces import function

    calls = []
    monkeypatch.delenv("GEMINI_MCP_OFFLINE_VERIFICATION", raising=False)
    monkeypatch.setattr(function, "init_startup_infrastructure", lambda: calls.append("startup"))
    monkeypatch.setattr(function.mcp, "run", lambda: calls.append("normal-stdio"))
    monkeypatch.setattr(function, "build_server", lambda **_: pytest.fail("verification mode was not requested"))
    function.main()
    assert calls == ["startup", "normal-stdio"]


def test_verification_marker_cannot_start_legacy_full_or_account_lifecycle(monkeypatch):
    from src.surfaces import account, function

    monkeypatch.setenv("GEMINI_MCP_OFFLINE_VERIFICATION", "1")
    monkeypatch.setattr(function, "init_startup_infrastructure", lambda: pytest.fail("normal startup"))
    monkeypatch.setattr(account, "init_startup_infrastructure", lambda: pytest.fail("normal account startup"))
    with pytest.raises(ValueError):
        function.main(full=True)
    with pytest.raises(ValueError):
        account.main(full=True)


def test_normal_installed_startup_smoke_preserves_real_entrypoint_command(monkeypatch):
    from scripts import smoke_installed_wheel

    monkeypatch.setenv("GEMINI_PSID", "synthetic-private")
    monkeypatch.setenv("GEMINI_MCP_OFFLINE_VERIFICATION", "1")
    monkeypatch.setattr(smoke_installed_wheel.shutil, "which", lambda *_a, **_k: "/synthetic/bin/gemini-web-mcp")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        env = kwargs["env"]
        assert "GEMINI_MCP_OFFLINE_VERIFICATION" not in env
        assert "GEMINI_PSID" not in env
        assert env["HOME"] != "/synthetic/user-home"
        assert env["HOME"].startswith(str(kwargs["cwd"]))
        assert env["GEMINI_OPERATION_DB_PATH"].startswith(str(kwargs["cwd"]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(smoke_installed_wheel.subprocess, "run", run)
    smoke_installed_wheel._start_console_entrypoints()
    assert calls == [["/synthetic/bin/gemini-web-mcp"]]


def test_installed_client_has_private_home_cache_and_ledger(monkeypatch, tmp_path):
    observed = {}
    monkeypatch.setenv("HOME", str(tmp_path / "synthetic-user-home"))
    monkeypatch.setenv("GEMINI_COOKIE_PATH", str(tmp_path / "synthetic-user-cookies"))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "synthetic-user-secret"))
    monkeypatch.setattr(onboarding, "_resolve_server_command", lambda _: "/synthetic/bin/gemini-web-mcp")

    def parameters(**kwargs):
        observed.update(kwargs)
        return kwargs

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr(onboarding, "StdioServerParameters", parameters)
    monkeypatch.setattr(onboarding, "stdio_client", lambda _: object())
    monkeypatch.setattr(onboarding, "Client", lambda *_a, **_k: FakeClient())

    async def run():
        async with onboarding._installed_client(profile="function", allow_live_account=False):
            environment = observed["env"]
            cwd = observed["cwd"]
            assert Path(environment["HOME"]).parent == cwd
            assert Path(environment["GEMINI_COOKIE_PATH"]).parent == Path(environment["HOME"])
            assert Path(environment["GEMINI_SHARED_COOKIE_CACHE_DIR"]).parent == Path(environment["HOME"])
            assert Path(environment["GEMINI_OPERATION_DB_PATH"]).parent == cwd
            assert Path(environment["GEMINI_CLEANUP_DB_PATH"]).parent == cwd
            assert environment["GEMINI_MCP_OFFLINE_VERIFICATION"] == "1"
            assert "GOOGLE_APPLICATION_CREDENTIALS" not in environment
    from pathlib import Path
    asyncio.run(run())
    assert not observed["cwd"].exists()


def test_image_poll_error_preserves_original_handle_without_leaking_exception(monkeypatch, tmp_path):
    def handler(name, _arguments):
        if name == "generate-image":
            return wire(operation("accepted"))
        raise RuntimeError("synthetic private payload")

    calls = install_fake_client(monkeypatch, handler)
    with pytest.raises(onboarding.OnboardingError, match=HANDLE) as error:
        asyncio.run(onboarding.run_image("fixture", output_dir=tmp_path))
    assert "synthetic private payload" not in str(error.value)
    assert [name for name, _ in calls] == ["generate-image", "get-operation"]


def test_output_directory_replacement_invalidates_completed_image(monkeypatch, tmp_path):
    root = tmp_path / "output"
    root.mkdir()

    def handler(name, _arguments):
        if name == "generate-image":
            return wire(operation("accepted"))
        root.rename(tmp_path / "earlier-directory")
        root.mkdir()
        return wire(operation("completed", artifact=make_image(root / "new.png")))

    calls = install_fake_client(monkeypatch, handler)
    with pytest.raises(onboarding.OnboardingError, match=HANDLE):
        asyncio.run(onboarding.run_image("fixture", output_dir=root))
    assert [name for name, _ in calls] == ["generate-image", "get-operation"]


def test_real_verification_server_refuses_business_calls_over_stdio():
    """Actual installed entrypoint, marker checked before any nonblank probe."""
    from pathlib import Path
    import sys

    command = str(Path(sys.executable).parent / "gemini-web-mcp")

    async def run():
        async with asyncio.timeout(45):
            async with onboarding._installed_client(profile="function", allow_live_account=False,
                                                   server_command=command) as client:
                onboarding.verification_server_identity(client)
                onboarding.verify_function_catalog((await client.list_tools()).tools)
                onboarding.verify_offline_text_result(await client.call_tool("ask-gemini", {"prompt": ""}))
                for name, arguments in (
                    ("ask-gemini", {"prompt": "verification must refuse this nonblank input"}),
                    ("generate-image", {"prompt": "verification must refuse creation"}),
                    ("check-quota", {}),
                    ("get-operation", {"operation_id": HANDLE}),
                ):
                    result = await client.call_tool(name, arguments)
                    assert result.is_error is True
                    assert "verification-only server accepts only" in result.content[0].text.lower()

    asyncio.run(run())
