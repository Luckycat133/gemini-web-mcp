"""Smoke an installed wheel from outside the source tree without live Gemini calls."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import distribution, entry_points, version
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

from src.verification import VERIFICATION_ENV, VERIFICATION_SERVER_NAME, offline_environment
if __package__:
    from .smoke_profiles import PRIMARY_PROFILE_TOOLS, COMPACT_TOOLS, ASSIST_TOOLS
else:
    from smoke_profiles import PRIMARY_PROFILE_TOOLS, COMPACT_TOOLS, ASSIST_TOOLS  # type: ignore[import-not-found,no-redef]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_ENTRY_POINTS = {
    "gemini-web-mcp": "src.surfaces.function:main",
    "gemini-web-cli": "src.cli:main",
}
SERVER_ENTRY_POINTS = ("gemini-web-mcp",)


def _assert_installed_import() -> Path:
    import src

    package_path = Path(src.__file__).resolve()
    if package_path == PROJECT_ROOT or PROJECT_ROOT in package_path.parents:
        raise RuntimeError(f"Smoke imported the source checkout instead of the installed wheel: {package_path}")
    return package_path


def _check_package_data() -> dict[str, Any]:
    for browser_script in ("task_delete_approval.js", "task_card_approval.js"):
        if not files("gemini_web_core").joinpath("data", browser_script).is_file():
            raise RuntimeError(f"Installed gemini-web-core is missing data/{browser_script}")
    if not files("src").joinpath("data", "native_media_browser.js").is_file():
        raise RuntimeError("Installed wheel is missing src/data/native_media_browser.js")
    resource = files("src").joinpath("data", "prompts_default.json")
    if not resource.is_file():
        raise RuntimeError("Installed wheel is missing src/data/prompts_default.json")
    payload = json.loads(resource.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("Installed default prompt catalog must be a JSON object")
    prompts = payload.get("prompts")
    if not isinstance(prompts, dict) or not prompts:
        raise RuntimeError("Installed default prompt catalog is empty or malformed")
    return cast(dict[str, Any], payload)


def _check_entry_point_metadata() -> None:
    owned = [item for item in distribution("gemini-mcp-server").entry_points if item.group == "console_scripts"]
    if len(owned) != len(EXPECTED_ENTRY_POINTS) or {item.name: item.value for item in owned} != EXPECTED_ENTRY_POINTS:
        raise RuntimeError("Installed distribution console entrypoint metadata drifted")
    discovered = list(entry_points(group="console_scripts"))
    for entry_point in owned:
        matching = [item for item in discovered if item.name == entry_point.name]
        if len(matching) != 1 or matching[0].value != entry_point.value:
            raise RuntimeError(f"Console entrypoint {entry_point.name!r} is unavailable or ambiguous")
        if not callable(entry_point.load()):
            raise TypeError(f"Console entrypoint {entry_point.name!r} does not resolve to a callable")


async def _check_tool_surfaces() -> tuple[int, int, int]:
    os.environ["GEMINI_TOOLS"] = "model"
    from src.server import mcp as primary_mcp
    from src.skill_server import mcp as compact_mcp
    from src.surfaces.assist import mcp as assist_mcp
    from src.surfaces.function import mcp as function_mcp
    from src.surfaces.account import mcp as account_mcp
    from src.surfaces.catalogs import FUNCTION_TOOLS, ACCOUNT_TOOLS

    primary_tools = {tool.name for tool in await primary_mcp.list_tools()}
    compact_tools = {tool.name for tool in await compact_mcp.list_tools()}
    assist_tools = {tool.name for tool in await assist_mcp.list_tools()}
    if {tool.name for tool in await function_mcp.list_tools()} != FUNCTION_TOOLS:
        raise RuntimeError("Installed function catalog drifted")
    if {tool.name for tool in await account_mcp.list_tools()} != ACCOUNT_TOOLS:
        raise RuntimeError("Installed account catalog drifted")
    if primary_tools != PRIMARY_PROFILE_TOOLS["model"]:
        raise RuntimeError(f"Primary installed surface is incomplete: {sorted(primary_tools)}")
    if compact_tools != COMPACT_TOOLS:
        raise RuntimeError(f"Compact installed surface is incomplete: {sorted(compact_tools)}")
    if assist_tools != ASSIST_TOOLS:
        raise RuntimeError(f"Assist installed surface is incomplete: {sorted(assist_tools)}")
    from src.adapters.mcp_sdk import MCPServer
    from src.tools import register_tools

    recovery_mcp = MCPServer("installed-recovery-smoke")
    register_tools(recovery_mcp, ["research"])
    recovery_tools = {tool.name for tool in await recovery_mcp.list_tools()}
    if not {"gemini_get_operation_status", "gemini_get_operation_result"} <= recovery_tools:
        raise RuntimeError("Installed wheel is missing research operation recovery")
    media_mcp = MCPServer("installed-media-recovery-smoke")
    register_tools(media_mcp, ["media"])
    media_tools = {tool.name for tool in await media_mcp.list_tools()}
    if media_tools != {"gemini_generate_media", "gemini_generate_music", "gemini_get_operation_status", "gemini_get_operation_result"}:
        raise RuntimeError("Installed media profile is missing operation recovery")
    return len(primary_tools), len(compact_tools), len(assist_tools)


def _start_console_entrypoints() -> None:
    # This is deliberately the NORMAL product startup/EOF smoke, separate
    # from the auth-free verification-only protocol. Preserve the real
    # lifecycle here, but give it no user credentials or state files.
    with tempfile.TemporaryDirectory(prefix="gemini-wheel-smoke-") as directory:
        smoke_cwd = Path(directory)
        environment = offline_environment(profile="model", state_directory=smoke_cwd, verification_only=False)
        for name in SERVER_ENTRY_POINTS:
            executable = shutil.which(name, path=str(Path(sys.executable).parent))
            if executable is None:
                raise RuntimeError(f"Cannot locate installed console entrypoint {name!r}")
            try:
                completed = subprocess.run(
                    [executable],
                    cwd=smoke_cwd,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"Console entrypoint {name!r} did not stop after stdio EOF") from exc
            if completed.returncode != 0:
                raise RuntimeError(
                    f"Console entrypoint {name!r} exited {completed.returncode}:\n"
                    f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
                )


def _check_cli_entrypoint() -> dict[str, Any]:
    """Exercise the actual installed local CLI; do not enter account lifecycle."""
    from src.adapters.cli_results import strict_json_loads

    executable = shutil.which("gemini-web-cli", path=str(Path(sys.executable).parent))
    if executable is None:
        raise RuntimeError("Cannot locate installed account CLI")
    with tempfile.TemporaryDirectory(prefix="gemini-cli-smoke-") as directory:
        environment = offline_environment(profile="model", state_directory=Path(directory), verification_only=False)

        def run(*args: str, verification: bool = False) -> subprocess.CompletedProcess[str]:
            env = dict(environment)
            if verification:
                env[VERIFICATION_ENV] = "1"
            return subprocess.run(
                [executable, *args], cwd=directory, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=20, check=False,
            )

        def response(completed: subprocess.CompletedProcess[str], expected_exit: int) -> dict[str, Any]:
            if completed.returncode != expected_exit:
                raise RuntimeError("Installed account CLI returned an unexpected exit status")
            try:
                payload = strict_json_loads(completed.stdout)
            except (ValueError, RecursionError):
                raise RuntimeError("Installed account CLI did not produce one valid JSON result") from None
            if not isinstance(payload, dict):
                raise RuntimeError("Installed account CLI returned a malformed JSON result")
            return payload

        version_result = run("--version")
        if version_result.returncode != 0 or version_result.stdout.strip() != f"gemini-web-cli {version('gemini-mcp-server')}":
            raise RuntimeError("Installed account CLI version does not match its owning distribution")
        help_result = run("--help")
        if help_result.returncode != 0 or not all(
            name in help_result.stdout for name in ("doctor", "inventory", "notebooks", "gems", "tasks", "cleanup")
        ):
            raise RuntimeError("Installed account CLI help does not expose its expected commands")

        doctor = response(run("--compact", "doctor", "--browser", ""), 0)
        data = doctor.get("data")
        if (doctor.get("ok") is not True or doctor.get("command") != "doctor" or doctor.get("tool") != "gemini_doctor"
                or doctor.get("error") is not None or not isinstance(data, dict) or data.get("safe") is not True
                or data.get("validate_browser") is not False or data.get("browser") != ""
                or data.get("overall_status") not in {"ok", "warn", "skip"} or data.get("browser_profiles") != []):
            raise RuntimeError("Installed account CLI local doctor did not preserve its no-browser diagnostic contract")
        checks = data.get("checks")
        if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
            raise RuntimeError("Installed account CLI doctor returned malformed diagnostic checks")
        statuses = {check.get("name"): check.get("status") for check in checks}
        if statuses.get("cookie_status") != "warn" or statuses.get("browser_profiles") != "skip":
            raise RuntimeError("Installed account CLI local doctor observed unexpected cookie or browser state")

        malformed = run("tasks", "create-schedule", "--schedule", '{"title":"one","title":"two"}')
        if malformed.returncode != 2 or malformed.stdout.strip() or "unambiguous" not in malformed.stderr:
            raise RuntimeError("Installed account CLI accepted ambiguous JSON input")
        moved = run("serve")
        if moved.returncode != 2 or moved.stdout.strip() or "gemini-web-gateway" not in moved.stderr:
            raise RuntimeError("Installed account CLI did not preserve its moved-gateway sentinel")
        refused = response(run("--compact", "models", verification=True), 1)
        error = refused.get("error")
        if (refused.get("ok") is not False or refused.get("data") is not None or not isinstance(error, dict)
                or error.get("domain_code") != "INVALID_ARGUMENT" or "only by the unified function" not in str(error.get("message", ""))):
            raise RuntimeError("Installed account CLI accepted the function-only verification marker")

    return {"status": "passed", "doctor_status": data["overall_status"], "browser_validation": False,
            "version": True, "help": True, "ambiguous_input_refused": True, "gateway_moved": True,
            "function_verification_refused": True}


def _call_offline_text_tool() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="gemini-onboarding-smoke-") as directory:
        environment = offline_environment(profile=None, state_directory=Path(directory), verification_only=False)
        completed = subprocess.run(
            [sys.executable, "-m", "src.onboarding"],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    if completed.returncode != 0:
        raise RuntimeError(
            "Installed onboarding preflight failed:\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Onboarding preflight returned invalid JSON: {completed.stdout!r}") from exc
    if (payload.get("status") != "ok" or payload.get("text_tool") != "ask-gemini"
            or payload.get("profile") != "function" or payload.get("enabled_tools") != 8):
        raise RuntimeError(f"Onboarding preflight did not call the expected text tool: {payload!r}")
    if (payload.get("credentials_accessed") is not False or payload.get("mode") != "offline"
            or payload.get("verification_only") is not True or payload.get("server_name") != VERIFICATION_SERVER_NAME):
        raise RuntimeError(f"Onboarding preflight did not preserve its offline boundary: {payload!r}")
    return cast(dict[str, Any], payload)


def _main() -> None:
    os.environ["GEMINI_TOOLS"] = "model"
    package_path = _assert_installed_import()
    from src.surfaces.catalogs import FUNCTION_TOOLS, ACCOUNT_TOOLS
    prompt_payload = _check_package_data()
    _check_entry_point_metadata()
    primary_count, compact_count, assist_count = asyncio.run(_check_tool_surfaces())
    _start_console_entrypoints()
    cli_smoke = _check_cli_entrypoint()
    onboarding = _call_offline_text_tool()
    print(
        json.dumps(
            {
                "distribution": "gemini-mcp-server",
                "version": version("gemini-mcp-server"),
                "package_path": str(package_path),
                "default_prompts": len(prompt_payload["prompts"]),
                "primary_tools": primary_count,
                "compact_tools": compact_count,
                "assist_tools": assist_count,
                "function_tools": len(FUNCTION_TOOLS),
                "account_tools": len(ACCOUNT_TOOLS),
                "entrypoints_verified": sorted(EXPECTED_ENTRY_POINTS),
                "entrypoints_started": sorted(SERVER_ENTRY_POINTS),
                "normal_startup_smoke": "passed",
                "cli_local_smoke": cli_smoke,
                "onboarding_verification_only": onboarding["verification_only"],
                "onboarding_text_tool": onboarding["text_tool"],
                "onboarding_mode": onboarding["mode"],
                "status": "ok",
            },
            sort_keys=True,
        )
    )



def main() -> None:
    original = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="gemini-installed-discovery-") as directory:
        try:
            os.environ.clear()
            os.environ.update(offline_environment(
                profile="model", state_directory=Path(directory), verification_only=False, inherited=original,
            ))
            _main()
        finally:
            os.environ.clear()
            os.environ.update(original)


if __name__ == "__main__":
    main()
