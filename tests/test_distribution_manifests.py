"""Validate public MCP Registry, Smithery, Glama, and Claude Code plugin manifests."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.release_metadata import load_release_metadata

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_mcp_registry_server_json_matches_project_metadata() -> None:
    metadata = load_release_metadata(REPO_ROOT)
    data = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))

    assert data["name"] == "io.github.luckycat133/gemini-web-mcp"
    assert data["version"] == metadata.version
    assert 1 <= len(data["description"]) <= 100
    assert data["repository"]["source"] == "github"
    assert data["repository"]["url"] == "https://github.com/Luckycat133/gemini-web-mcp"
    assert data["packages"]
    pkg = data["packages"][0]
    assert pkg["identifier"] == metadata.project_name
    assert pkg["version"] == metadata.version
    assert pkg["transport"] == {"type": "stdio"}


def test_claude_plugin_manifests_and_mcp_config() -> None:
    metadata = load_release_metadata(REPO_ROOT)
    marketplace = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    mcp_cfg = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))

    assert marketplace["name"] == "gemini-web-mcp"
    assert marketplace["plugins"][0]["name"] == "gemini-web-mcp"
    assert marketplace["plugins"][0]["version"] == metadata.version
    assert plugin["name"] == "gemini-web-mcp"
    assert plugin["version"] == metadata.version
    assert (REPO_ROOT / ".claude-plugin" / "icon.png").is_file()
    for skill_rel in plugin["skills"]:
        assert (REPO_ROOT / skill_rel / "SKILL.md").is_file()
    assert mcp_cfg["mcpServers"]["gemini-web"]["command"] == "uvx"


def test_smithery_and_glama_manifests_present() -> None:
    glama = json.loads((REPO_ROOT / "glama.json").read_text(encoding="utf-8"))
    assert "Luckycat133" in glama["maintainers"]

    smithery = (REPO_ROOT / "smithery.yaml").read_text(encoding="utf-8")
    assert "gemini-web-mcp" in smithery
    assert "src.server" not in smithery
