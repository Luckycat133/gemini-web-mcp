"""Verify functional/account and legacy MCP stdio entrypoints without Gemini requests."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters, stdio_client

if __package__:
    from .smoke_profiles import ACCOUNT_TOOLS, ASSIST_TOOLS, FUNCTION_TOOLS
else:
    from smoke_profiles import (  # type: ignore[import-not-found,no-redef]
        ACCOUNT_TOOLS,
        ASSIST_TOOLS,
        FUNCTION_TOOLS,
    )

ASSIST_SERVER_NAME = "gemini_assist_mcp"


def _resolve_executable(command: str) -> str:
    requested = Path(command)
    if requested.parent != Path("."):
        if not requested.is_file():
            raise RuntimeError(f"MCP smoke executable does not exist: {requested}")
        return str(requested.resolve())

    # Do not resolve the interpreter symlink: virtualenv console scripts live
    # beside the venv's Python shim, not beside the base interpreter target.
    beside_python = Path(sys.executable).parent / command
    if beside_python.is_file():
        return str(beside_python)
    resolved = shutil.which(command)
    if resolved is None:
        raise RuntimeError(f"Cannot locate MCP console entrypoint {command!r}")
    return resolved


def _safe_environment(profile: str | None, state_directory: Path | None = None) -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    for name in ("GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC", "GEMINI_API_KEY"):
        environment.pop(name, None)
    environment["GEMINI_AUTO_REFRESH"] = "false"
    environment["GEMINI_TASK_AUTO_APPROVE"] = "false"
    environment["GEMINI_TASK_WEB_APPROVALS"] = "false"
    environment["GEMINI_BROWSER_AUTO_LOAD"] = "false"
    if profile is None:
        environment.pop("GEMINI_TOOLS", None)
    else:
        environment["GEMINI_TOOLS"] = profile
    if state_directory is not None:
        environment["GEMINI_OPERATION_DB_PATH"] = str(state_directory / "operations.sqlite3")
        environment["GEMINI_CLEANUP_DB_PATH"] = str(state_directory / "cleanup.sqlite3")
    return environment


def _require_exact_tool_contract(
    command: str,
    expected_tools: frozenset[str],
    actual_tools: frozenset[str],
) -> None:
    missing = sorted(expected_tools - actual_tools)
    unexpected = sorted(actual_tools - expected_tools)
    if missing or unexpected:
        raise RuntimeError(
            f"{command} protocol tool contract drifted; missing={missing}, unexpected={unexpected}"
        )


def _structured_domain_result(structured: object) -> dict[str, Any] | None:
    """Return the ``domain_result`` payload carried by one assist structured result."""
    if not isinstance(structured, dict):
        return None
    blocks = structured.get("result")
    if not (isinstance(blocks, list) and blocks and isinstance(blocks[0], dict)):
        return None
    meta = blocks[0].get("_meta")
    if not isinstance(meta, dict):
        return None
    domain_result = meta.get("domain_result")
    return domain_result if isinstance(domain_result, dict) else None


async def _handshake(
    command: str,
    *,
    profile: str | None,
    expected_tools: frozenset[str],
    cwd: Path,
    mode: str,
) -> dict[str, object]:
    executable = _resolve_executable(command)
    parameters = StdioServerParameters(
        command=executable,
        env=_safe_environment(profile, cwd),
        cwd=cwd,
    )
    async with asyncio.timeout(30):
        async with Client(stdio_client(parameters), mode=mode, cache=None) as client:
            listed = await client.list_tools()
            actual_tools = frozenset(tool.name for tool in listed.tools)
            if "gemini_get_tool_manifest" in actual_tools:
                representative_name = "gemini_get_tool_manifest"
                representative_arguments = {"response_format": "json"}
            elif "account" in actual_tools:
                representative_name = "account"
                representative_arguments = {"action": "manifest"}
            elif "create" in actual_tools:
                representative_name = "create"
                representative_arguments = {"prompt": ""}
            elif "ask-gemini" in actual_tools:
                representative_name = "ask-gemini"
                representative_arguments = {"prompt": ""}
            elif "ask" in actual_tools:
                representative_name = "ask"
                representative_arguments = {"prompt": ""}
            elif "gemini_ask" in actual_tools:
                representative_name = "gemini_ask"
                representative_arguments = {"prompt": ""}
            elif "gemini_cleanup" in actual_tools:
                representative_name = "gemini_cleanup"
                representative_arguments = {"action": "list"}
            elif "gemini_tasks" in actual_tools:
                representative_name = "gemini_tasks"
                representative_arguments = {"action": "get", "chat_id": ""}
            else:
                raise RuntimeError(f"{command} exposes no auth-free static representative tool")
            representative = await client.call_tool(representative_name, representative_arguments)
            if expected_tools == FUNCTION_TOOLS and any(tool.output_schema is not None for tool in listed.tools):
                raise RuntimeError(f"{command} exposed a duplicate structured result on the unified tool surface")
            if expected_tools in (FUNCTION_TOOLS, ACCOUNT_TOOLS):
                if any(tool.input_schema.get("additionalProperties") is not False for tool in listed.tools):
                    raise RuntimeError(f"{command} did not publish closed input schemas")
                rejected = await client.call_tool(
                    representative_name, {**representative_arguments, "unsupported_argument": True},
                )
                if not rejected.is_error:
                    raise RuntimeError(f"{command} accepted an unsupported argument in {mode} mode")
            protocol_version = client.protocol_version
            server_name = client.server_info.name if client.server_info is not None else None

    _require_exact_tool_contract(command, expected_tools, actual_tools)
    expected_tool_error = representative_name == "ask-gemini"
    if representative.is_error != expected_tool_error or representative.result_type != "complete":
        raise RuntimeError(
            f"{command} representative call reported the wrong status in {mode} mode: "
            f"is_error={representative.is_error}, result_type={representative.result_type}"
        )
    if representative_name == "ask-gemini":
        if representative.structured_content is not None or len(representative.content) != 1:
            raise RuntimeError(f"{command} did not return exactly one ask-gemini text block in {mode} mode")
        domain = (representative.content[0].meta or {}).get("domain_result")
    else:
        if not isinstance(representative.structured_content, dict):
            raise RuntimeError(f"{command} did not return MCP v2 structured content in {mode} mode")
        domain = _structured_domain_result(representative.structured_content)
    if representative_name in {"create", "ask-gemini", "ask", "gemini_ask", "gemini_cleanup", "gemini_tasks"}:
        error = domain.get("error") if domain else None
        expected_code = "AUTH_REQUIRED" if representative_name == "gemini_cleanup" else "INVALID_ARGUMENT"
        if not domain or domain.get("ok") is not False or not isinstance(error, dict) or error.get("code") != expected_code:
            raise RuntimeError(f"{command} did not return typed {expected_code} rejection in {mode} mode")
    return {
        "command": command,
        "mode": mode,
        "profile": profile if profile is not None else "default",
        "protocol_version": protocol_version,
        "server_name": server_name,
        "representative_tool": representative_name,
        "result_type": representative.result_type,
        "tools": len(actual_tools),
    }


async def _assist_handshake(
    command: str,
    *,
    profile: str,
    cwd: Path,
    mode: str,
) -> dict[str, object]:
    """Handshake the focused assist surface and its typed blank-query rejection.

    The assist surface has no auth-free static manifest tool, so its
    representative call is the blank-query ``gemini_search`` rejection: the
    typed INVALID_ARGUMENT domain failure must ride a normal non-error MCP
    result with the domain payload preserved in structured content.
    """
    executable = _resolve_executable(command)
    parameters = StdioServerParameters(
        command=executable,
        env=_safe_environment(profile, cwd),
        cwd=cwd,
    )
    async with asyncio.timeout(30):
        async with Client(stdio_client(parameters), mode=mode, cache=None) as client:
            listed = await client.list_tools()
            actual_tools = frozenset(tool.name for tool in listed.tools)
            representative = await client.call_tool("gemini_search", {"query": ""})
            protocol_version = client.protocol_version
            server_name = client.server_info.name if client.server_info is not None else None

    _require_exact_tool_contract(command, ASSIST_TOOLS, actual_tools)
    if server_name != ASSIST_SERVER_NAME:
        raise RuntimeError(
            f"{command} introduced itself as {server_name!r}, expected {ASSIST_SERVER_NAME!r}"
        )
    if representative.is_error or representative.result_type != "complete":
        raise RuntimeError(
            f"{command} blank-query search must stay a non-error result in {mode} mode: "
            f"is_error={representative.is_error}, result_type={representative.result_type}"
        )
    domain_result = _structured_domain_result(representative.structured_content)
    error = domain_result.get("error") if domain_result is not None else None
    error_code = error.get("code") if isinstance(error, dict) else None
    if domain_result is None or domain_result.get("ok") is not False or error_code != "INVALID_ARGUMENT":
        raise RuntimeError(
            f"{command} blank-query search did not return the typed INVALID_ARGUMENT domain "
            f"failure in {mode} mode: {domain_result!r}"
        )
    return {
        "command": command,
        "mode": mode,
        "profile": profile,
        "protocol_version": protocol_version,
        "server_name": server_name,
        "representative_tool": "gemini_search",
        "result_type": representative.result_type,
        "tools": len(actual_tools),
    }


async def _run(
    function_command: str = "gemini-web-mcp",
) -> list[dict[str, object]]:
    with tempfile.TemporaryDirectory(prefix="gemini-protocol-smoke-") as directory:
        cwd = Path(directory)
        results = []
        for mode in ("auto", "legacy"):
            results.append(
                await _handshake(
                    function_command,
                    profile=None,
                    expected_tools=FUNCTION_TOOLS,
                    cwd=cwd,
                    mode=mode,
                )
            )
        return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--function-command", default="gemini-web-mcp")
    args = parser.parse_args()

    results = asyncio.run(_run(args.function_command))
    print(json.dumps({"handshakes": results, "status": "ok"}, sort_keys=True))


if __name__ == "__main__":
    main()
