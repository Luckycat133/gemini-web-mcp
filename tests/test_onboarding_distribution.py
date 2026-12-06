"""Contracts for copyable client configuration and public skill onboarding."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from scripts.release_metadata import CANONICAL_GIT_SOURCE


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLIENTS = PROJECT_ROOT / "examples" / "clients"
SKILLS_CLI = "skills@1.5.21"


def _server_from_json(name: str, root_key: str) -> tuple[dict, dict]:
    payload = json.loads((CLIENTS / name).read_text(encoding="utf-8"))
    assert set(payload[root_key]) == {"gemini"}
    server = payload[root_key]["gemini"]
    return payload, server


def _assert_function_server(server: dict) -> None:
    if "type" in server:
        assert server["type"] == "stdio"
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", CANONICAL_GIT_SOURCE, "gemini-web-mcp"]
    assert "GEMINI_TOOLS" not in server["env"]
    assert server["env"]["GEMINI_AUTO_REFRESH"] == "false"


def _normalize_shell_continuations(text: str) -> str:
    """Collapse copyable backslash-newline commands without constraining formatting."""

    return " ".join(
        token
        for line in text.splitlines()
        for token in line.removesuffix("\\").split()
    )


def test_client_launch_targets_exist_in_the_published_package() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for path in CLIENTS.glob("*"):
        if path.suffix == ".toml":
            servers = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]
        else:
            payload = json.loads(path.read_text(encoding="utf-8"))
            servers = payload.get("mcpServers") or payload["servers"]
        for server in servers.values():
            command, *args = server["args"][2:]
            if command == "python":
                assert args[:2] == ["-I", "-m"]
                assert (PROJECT_ROOT / Path(*args[2].split("."))).with_suffix(".py").is_file()
            else:
                assert command in project["project"]["scripts"]


def test_codex_configuration_parses_and_forwards_host_secrets() -> None:
    payload = tomllib.loads((CLIENTS / "codex.config.toml").read_text(encoding="utf-8"))
    assert set(payload["mcp_servers"]) == {"gemini"}
    server = payload["mcp_servers"]["gemini"]

    assert server["command"] == "uvx"
    assert server["args"] == ["--from", CANONICAL_GIT_SOURCE, "gemini-web-mcp"]
    assert server["env"] == {"GEMINI_AUTO_REFRESH": "false"}
    assert server["env_vars"] == ["GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC"]
    assert server["startup_timeout_sec"] == 60
    assert server["tool_timeout_sec"] == 720


def test_codex_optional_account_configuration_loads_only_account_tools() -> None:
    payload = tomllib.loads((CLIENTS / "codex.account.config.toml").read_text(encoding="utf-8"))
    assert set(payload["mcp_servers"]) == {"gemini_account"}
    server = payload["mcp_servers"]["gemini_account"]
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", CANONICAL_GIT_SOURCE, "python", "-I", "-m", "src.surfaces.account"]
    assert server["env"] == {"GEMINI_AUTO_REFRESH": "false"}
    assert server["env_vars"] == ["GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC"]


def test_claude_desktop_configuration_uses_explicit_local_placeholders() -> None:
    _, server = _server_from_json("claude-desktop.json", "mcpServers")

    _assert_function_server(server)
    assert server["env"]["GEMINI_PSID"] == "REPLACE_WITH_SECURE_1PSID"
    assert server["env"]["GEMINI_PSIDTS"] == "REPLACE_OR_REMOVE_IF_UNAVAILABLE"


def test_claude_code_configuration_expands_environment_variables() -> None:
    _, server = _server_from_json("claude-code.mcp.json", "mcpServers")

    _assert_function_server(server)
    assert server["env"]["GEMINI_PSID"] == "${GEMINI_PSID}"
    assert server["env"]["GEMINI_PSIDTS"] == "${GEMINI_PSIDTS:-}"
    assert server["timeout"] == 720000


def test_vscode_configuration_uses_password_inputs_and_servers_root() -> None:
    payload, server = _server_from_json("vscode.mcp.json", "servers")

    _assert_function_server(server)
    assert {item["id"] for item in payload["inputs"]} == {"gemini-psid", "gemini-psidts"}
    assert all(item["type"] == "promptString" and item["password"] is True for item in payload["inputs"])
    assert server["env"]["GEMINI_PSID"] == "${input:gemini-psid}"
    assert server["env"]["GEMINI_PSIDTS"] == "${input:gemini-psidts}"


def test_public_docs_distinguish_expected_routing_from_observation() -> None:
    client_doc = (PROJECT_ROOT / "docs" / "client-examples.md").read_text(encoding="utf-8")
    changelog = (PROJECT_ROOT / "docs" / "changelog.md").read_text(encoding="utf-8")

    for field in ("requested_model", "request_model", "effective_backend", "observed_backend"):
        assert f"`{field}`" in client_doc
    assert "not evidence" in client_doc
    assert "current Gemini behavior is never inferred from those gates" in changelog
    assert "authorized local run observed text, session, history, and delete behavior" in changelog
    assert "not recorded as a dedicated-account full canary" in changelog


def test_runtime_and_development_skills_have_distinct_roles_and_install_paths() -> None:
    runtime = (PROJECT_ROOT / ".agents" / "skills" / "gemini-web-mcp" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    development = (
        PROJECT_ROOT / ".agents" / "skills" / "gemini-web-mcp-development" / "SKILL.md"
    ).read_text(encoding="utf-8")
    normalized_development = _normalize_shell_continuations(development)
    client_doc = (PROJECT_ROOT / "docs" / "client-examples.md").read_text(encoding="utf-8")

    assert "Use this Skill to complete the user's task with Gemini" in runtime
    assert "do not use for repository implementation" in runtime.lower()
    assert "Develop, refactor, evaluate, package, and release" in development
    assert "--skill gemini-web-mcp-development --agent codex --copy --yes" in normalized_development
    assert client_doc.count(SKILLS_CLI) == 2
    assert "--skill gemini-web-mcp" in client_doc
    assert "--skill gemini-web-mcp-development" in client_doc


def test_public_onboarding_docs_do_not_depend_on_the_broken_release_url() -> None:
    paths = (
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "README.zh-CN.md",
        PROJECT_ROOT / "docs" / "quickstart.md",
        PROJECT_ROOT / "docs" / "launch-kit.md",
        PROJECT_ROOT / "docs" / "client-examples.md",
    )
    combined = "\n".join(path.read_text(encoding="utf-8") for path in paths)

    assert "releases/download/v0.2.0" not in combined
    assert combined.count(CANONICAL_GIT_SOURCE) >= len(paths)
    assert "commit SHA" in combined


def test_public_readme_badges_do_not_hardcode_volatile_test_counts() -> None:
    for path in (PROJECT_ROOT / "README.md", PROJECT_ROOT / "README.zh-CN.md"):
        text = path.read_text(encoding="utf-8")
        assert "tests-CI%20verified" in text
        assert re.search(r"tests-[0-9]+", text) is None


def test_client_document_explains_optional_account_and_offline_function_preflight() -> None:
    text = (PROJECT_ROOT / "docs" / "client-examples.md").read_text(encoding="utf-8")
    assert "gemini-web-mcp" in text and "src.surfaces.account" in text
    assert "not enabled by the supplied default files" in text
    assert "INVALID_ARGUMENT" in text and "ask-gemini" in text
    assert "MCP-owned ledger" in text and "never title matches" in text
