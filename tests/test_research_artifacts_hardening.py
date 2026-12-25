"""Focused security and regression tests for research artifacts and local MCP updates."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import update_local_mcp
from src.tools.research_artifacts import (
    _create_research_report_artifact,
    _format_deep_research_result,
    _walk_nested_json,
)


def test_create_research_report_artifact_refuses_symlink_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside.html"
    outside.write_text("sentinel", encoding="utf-8")
    out_dir = tmp_path / "artifacts"
    out_dir.mkdir()
    link_path = out_dir / "chat-Report-webpage.html"
    os.symlink(outside, link_path)

    report = SimpleNamespace(
        title="Report",
        report="# Report\n\nBody",
        sources=[],
        native_web_menu_observed=False,
    )
    with pytest.raises(ValueError, match="symlinked"):
        _create_research_report_artifact(report, "webpage", "chat", str(out_dir))
    assert outside.read_text(encoding="utf-8") == "sentinel"


def test_create_research_report_artifact_refuses_intra_directory_symlink_and_symlink_dir(tmp_path: Path) -> None:
    out_dir = tmp_path / "artifacts"
    out_dir.mkdir()
    sibling = out_dir / "existing-protected.html"
    sibling.write_text("do-not-overwrite", encoding="utf-8")
    intra_link = out_dir / "chat-Report-webpage.html"
    os.symlink(sibling, intra_link)

    report = SimpleNamespace(
        title="Report",
        report="# Report\n\nBody",
        sources=[],
        native_web_menu_observed=False,
    )
    with pytest.raises(ValueError, match="symlinked"):
        _create_research_report_artifact(report, "webpage", "chat", str(out_dir))
    assert sibling.read_text(encoding="utf-8") == "do-not-overwrite"

    dir_link = tmp_path / "artifacts-link"
    os.symlink(out_dir, dir_link)
    with pytest.raises(ValueError, match="symlinked"):
        _create_research_report_artifact(report, "quiz", "chat", str(dir_link))


def test_create_research_report_artifact_writes_clean_file(tmp_path: Path) -> None:
    report = SimpleNamespace(
        title="Quantum Notes",
        report="# Quantum Notes\n\n## Summary\nKey findings.",
        sources=[{"url": "https://example.com", "title": "Example"}],
        native_web_menu_observed=True,
    )
    artifact = _create_research_report_artifact(report, "quiz", "c1", str(tmp_path))
    written = Path(artifact["path"])
    assert written.is_file()
    assert not written.is_symlink()
    assert "Quantum Notes" in written.read_text(encoding="utf-8")


def test_walk_nested_json_bounds_deep_recursion() -> None:
    nested: object = ["leaf"]
    for _ in range(300):
        nested = [nested]
    # Wrap deep nesting in an embedded JSON string so both JSON-string decoding
    # and container recursion hit the depth cap without exponential quote escaping.
    payload: object = [json.dumps(nested)]
    walked = list(_walk_nested_json(payload))
    assert walked
    assert any(path == (0, "json") for path, _ in walked)
    assert max(len(path) for path, _ in walked) == 256
    assert all(item != "leaf" for _, item in walked)


def test_format_deep_research_result_partial_timeout() -> None:
    result = SimpleNamespace(
        plan=SimpleNamespace(research_id="r1", title="Draft", response_text="Partial plan"),
        statuses=[SimpleNamespace(state="RUNNING", done=False, notes=["step 1"])],
        final_output=None,
        start_output=None,
        done=False,
    )
    formatted = _format_deep_research_result("test query", result, waited_for_completion=True)
    assert "timed_out" in formatted.text.lower()
    assert "Partial plan" in formatted.text


def test_install_lock_open_does_not_truncate_before_flock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    shared = home / ".local/share/gemini-web-mcp"
    shared.mkdir(parents=True)
    lock_file = shared / "install.lock"
    lock_file.write_text("existing-lock-marker", encoding="utf-8")

    observed_content: list[str] = []
    orig_flock = fcntl.flock

    def recording_flock(fd, op):
        observed_content.append(Path(lock_file).read_text(encoding="utf-8"))
        return orig_flock(fd, op)

    monkeypatch.setattr(update_local_mcp.fcntl, "flock", recording_flock)
    monkeypatch.setattr(update_local_mcp.shutil, "which", lambda _cmd: "/usr/bin/true")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    wheel = tmp_path / "gemini_mcp_server-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"PK\x03\x04")

    monkeypatch.setattr(
        update_local_mcp,
        "install_runtime",
        lambda *args, **kwargs: (shared / "releases/0000000000000000", "deadbeef"),
    )
    monkeypatch.setattr(update_local_mcp, "_restart_gateway_if_loaded", lambda: False)
    monkeypatch.setattr(update_local_mcp, "prune_old_releases", lambda *args, **kwargs: [])
    monkeypatch.setattr("sys.argv", ["update_local_mcp.py", "--wheel", str(wheel)])

    update_local_mcp.main()
    assert observed_content == ["existing-lock-marker"]
    assert lock_file.read_text(encoding="utf-8") == "existing-lock-marker"
