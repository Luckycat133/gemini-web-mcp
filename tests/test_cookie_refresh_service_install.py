"""Changing cadence reuses the existing signed permission target."""
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace
from unittest.mock import MagicMock

from scripts import install_cookie_refresh_macos as installer


def test_fresh_service_has_no_timer_or_automatic_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    runner = MagicMock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr(installer.subprocess, "run", runner)
    app = tmp_path / installer.APP_NAME
    installer.start_service(app)
    agent = tmp_path / "Library/LaunchAgents" / f"{installer.LABEL}.plist"
    payload = plistlib.loads(agent.read_bytes())
    assert payload["ProgramArguments"][-2:] == ["--args", "--once"]
    assert payload["RunAtLoad"] is False and payload["KeepAlive"] is False
    assert "StartInterval" not in payload
    assert agent.stat().st_mode & 0o777 == 0o600


def test_legacy_migration_stops_only_exact_helper_and_preserves_app_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    app = tmp_path / installer.APP_NAME
    executable = app / "Contents/MacOS" / installer.BINARY
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"original signed app bytes")
    agent = tmp_path / "Library/LaunchAgents" / f"{installer.LABEL}.plist"
    agent.parent.mkdir(parents=True)
    agent.write_bytes(plistlib.dumps({"Label": installer.LABEL,
        "ProgramArguments": ["/usr/bin/open", "-g", "-W", str(app)], "KeepAlive": True}))
    receipt = tmp_path / ".local/state/gemini-web-mcp/cookie-refresh/status.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"pid": 4242, "mode": "service"}))

    def run(command, **_kwargs):
        if command[:1] == ["/bin/ps"] and command[-1] == "command=":
            return SimpleNamespace(returncode=0, stdout=str(executable))
        return SimpleNamespace(returncode=1, stdout="")

    runner = MagicMock(side_effect=run)
    monkeypatch.setattr(installer.subprocess, "run", runner)
    kill = MagicMock()
    monkeypatch.setattr(installer.os, "kill", kill)
    installer.start_service(app)
    kill.assert_called_once_with(4242, installer.signal.SIGTERM)
    assert executable.read_bytes() == b"original signed app bytes"
    assert any(call.args[0][1] == "bootout" for call in runner.call_args_list if len(call.args[0]) > 1)
    assert not plistlib.loads(agent.read_bytes())["KeepAlive"]
