"""Tests for scripts/update_local_mcp.py LaunchAgent drift detection and reload."""

from __future__ import annotations

import importlib.util
import plistlib
from pathlib import Path
from types import SimpleNamespace


def _load_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "update_local_mcp.py"
    spec = importlib.util.spec_from_file_location("update_local_mcp_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_plist(path: Path, *, label: str, program_args: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": program_args}))
    return path


def test_reload_launch_agent_uses_bootout_and_bootstrap_when_program_drifted(tmp_path, monkeypatch):
    mod = _load_module()
    label = "com.gemini-auto-approver.watch"
    studio_bin = "/Users/alice/Applications/Gemini Web Studio.app/Contents/MacOS/GeminiWebStudio"
    plist = _write_plist(
        tmp_path / f"{label}.plist",
        label=label,
        program_args=[studio_bin, "--run-approver", "--config", "/tmp/config.json"],
    )

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "\tprogram = /Users/alice/.local/bin/gemini-auto-approve\n"
                    "\targuments = {\n"
                    "\t\t/Users/alice/.local/bin/gemini-auto-approve\n"
                    "\t\twatch\n"
                    "\t}\n"
                ),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod._reload_launch_agent(501, label, launch_agents_dir=tmp_path) is True
    assert calls == [
        ["launchctl", "print", f"gui/501/{label}"],
        ["launchctl", "bootout", f"gui/501/{label}"],
        ["launchctl", "bootstrap", "gui/501", str(plist)],
    ]


def test_reload_launch_agent_uses_bootout_and_bootstrap_when_arguments_drifted(tmp_path, monkeypatch):
    mod = _load_module()
    label = "com.gemini-web-mcp.cookie-refresh"
    studio_bin = "/Users/alice/Applications/Gemini Web Studio.app/Contents/MacOS/GeminiWebStudio"
    plist = _write_plist(
        tmp_path / f"{label}.plist",
        label=label,
        program_args=[studio_bin, "--once"],
    )

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    f"\tprogram = {studio_bin}\n"
                    "\targuments = {\n"
                    f"\t\t{studio_bin}\n"
                    "\t\t--legacy-flag\n"
                    "\t}\n"
                ),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod._reload_launch_agent(501, label, launch_agents_dir=tmp_path, kickstart_if_in_sync=False) is True
    assert calls == [
        ["launchctl", "print", f"gui/501/{label}"],
        ["launchctl", "bootout", f"gui/501/{label}"],
        ["launchctl", "bootstrap", "gui/501", str(plist)],
    ]


def test_reload_launch_agent_kickstarts_when_in_sync_and_skips_one_shot_kickstart(tmp_path, monkeypatch):
    mod = _load_module()
    gateway_label = "com.gemini-web-mcp.gateway"
    _write_plist(
        tmp_path / f"{gateway_label}.plist",
        label=gateway_label,
        program_args=["/Users/alice/.local/bin/gemini-web-gateway", "--port", "18090"],
    )
    cookie_label = "com.gemini-web-mcp.cookie-refresh"
    studio_bin = "/Users/alice/Applications/Gemini Web Studio.app/Contents/MacOS/GeminiWebStudio"
    _write_plist(
        tmp_path / f"{cookie_label}.plist",
        label=cookie_label,
        program_args=[studio_bin, "--once"],
    )

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"] and cmd[2].endswith(gateway_label):
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "\tprogram = /Users/alice/.local/bin/gemini-web-gateway\n"
                    "\targuments = {\n"
                    "\t\t/Users/alice/.local/bin/gemini-web-gateway\n"
                    "\t\t--port\n"
                    "\t\t18090\n"
                    "\t}\n"
                ),
            )
        if cmd[:2] == ["launchctl", "print"] and cmd[2].endswith(cookie_label):
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    f"\tprogram = {studio_bin}\n"
                    "\targuments = {\n"
                    f"\t\t{studio_bin}\n"
                    "\t\t--once\n"
                    "\t}\n"
                ),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod._reload_launch_agent(501, gateway_label, launch_agents_dir=tmp_path, kickstart_if_in_sync=True) is True
    assert mod._reload_launch_agent(501, cookie_label, launch_agents_dir=tmp_path, kickstart_if_in_sync=False) is True
    assert calls == [
        ["launchctl", "print", f"gui/501/{gateway_label}"],
        ["launchctl", "kickstart", "-k", f"gui/501/{gateway_label}"],
        ["launchctl", "print", f"gui/501/{cookie_label}"],
    ]


def test_reload_launch_agent_retries_bootstrap_once_after_bootout_race(tmp_path, monkeypatch):
    mod = _load_module()
    label = "com.gemini-auto-approver.watch"
    studio_bin = "/Users/alice/Applications/Gemini Web Studio.app/Contents/MacOS/GeminiWebStudio"
    plist = _write_plist(
        tmp_path / f"{label}.plist",
        label=label,
        program_args=[studio_bin, "--run-approver"],
    )

    calls: list[list[str]] = []
    boot_attempts = 0

    def fake_run(cmd, **_kwargs):
        nonlocal boot_attempts
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"]:
            return SimpleNamespace(returncode=0, stdout="\tprogram = /old/bin\n")
        if cmd[:2] == ["launchctl", "bootstrap"]:
            boot_attempts += 1
            return SimpleNamespace(returncode=5 if boot_attempts == 1 else 0, stdout="")
        return SimpleNamespace(returncode=0, stdout="")

    slept: list[float] = []
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: slept.append(seconds))

    assert mod._reload_launch_agent(501, label, launch_agents_dir=tmp_path) is True
    assert slept == [0.3]
    assert calls == [
        ["launchctl", "print", f"gui/501/{label}"],
        ["launchctl", "bootout", f"gui/501/{label}"],
        ["launchctl", "bootstrap", "gui/501", str(plist)],
        ["launchctl", "bootstrap", "gui/501", str(plist)],
    ]
