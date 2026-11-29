"""Trigger-boundary content and packaging contracts for the ``gemini-assist`` runtime Skill.

The Skill description is the trigger boundary (see
``.agents/skills/gemini-web-mcp-development/references/tool-design.md``).
These tests are offline trigger-boundary content contracts — vocabulary and
routing-table presence checks against the description and body — not real
trigger evaluations:

- positive assistance intents are covered by the description's routing
  vocabulary and each has exactly one owning tool in the documented routing
  table;
- near-miss negatives — pure generation, Gemini account administration, and
  repository development — are explicitly routed away in the description, and
  the assist catalog itself contains no creation, account, or maintenance
  tool.

Real trigger evaluation with paraphrases, mixed languages, and multi-intent
requests remains future live/agent-use evaluation and is not claimed here.

The packaging contracts mirror ``tests/test_skill_packaging.py`` for the
compatibility Skill: an exact file set, complete frontmatter, a body under 500
lines, and a documented tool catalog that matches the real
``gemini_assist_mcp`` surface snapshot.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.release_metadata import CANONICAL_GIT_SOURCE, load_release_metadata
from scripts.smoke_profiles import ASSIST_TOOLS

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ASSIST_SKILL_DIR = PROJECT_ROOT / ".agents" / "skills" / "gemini-assist"
EXPECTED_FILES = {
    Path("SKILL.md"),
    Path("agents/openai.yaml"),
}
ASSIST_SERVER_NAME = "gemini_assist_mcp"
ASSIST_ENTRYPOINT_COMMAND = f"uvx --from {CANONICAL_GIT_SOURCE} python -I -m src.surfaces.assist"

# The five assist positives from tool-design.md, each mapped to the activation
# term that must appear in the trigger description and the owning tool that
# must be documented in the Skill body. These are offline vocabulary checks on
# the trigger boundary, not real trigger evaluations.
ASSIST_POSITIVE_INTENTS = {
    "Check the latest framework documentation and give me sourced migration advice.": (
        "current-web search that names its sources",
        "gemini_search",
    ),
    "Explain the error in this screenshot and tell me what code to change.": (
        "image or screenshot understanding",
        "gemini_understand_image",
    ),
    "Compare these two UI screenshots with the implementation.": (
        "file, URL, or mixed-input understanding",
        "gemini_understand",
    ),
    "Ask another strong model to criticize this architecture.": (
        "second opinion",
        "gemini_ask",
    ),
    "Research this technical market and produce a sourced report.": (
        "Deep Research",
        "gemini_research",
    ),
}

# The three assist near-miss negatives from tool-design.md, each mapped to the
# exclusion term that must appear in the trigger description. Again, these are
# offline vocabulary checks, not real trigger evaluations.
ASSIST_NEGATIVE_INTENTS = {
    "Generate a hero image for this landing page.": "pure image, video, or music generation",
    "Delete my old Gemini conversations.": "Gemini account administration",
    "Refactor the MCP repository.": "repository development",
}


def _files(root: Path) -> set[Path]:
    return {path.relative_to(root) for path in root.rglob("*") if path.is_file()}


def _skill_text() -> str:
    return (ASSIST_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def _frontmatter_and_body() -> tuple[str, str]:
    lines = _skill_text().splitlines()
    assert lines[0] == "---"
    closing_index = lines[1:].index("---") + 1
    return "\n".join(lines[1:closing_index]), "\n".join(lines[closing_index + 1 :])


# ---------------------------------------------------------------------------
# Trigger boundary: positive assistance intents
# ---------------------------------------------------------------------------


def test_description_contains_the_assistance_intent_vocabulary() -> None:
    frontmatter, _ = _frontmatter_and_body()
    description = re.search(r"^description: (.+)$", frontmatter, re.MULTILINE)
    assert description is not None

    for activation_term in (
        "second opinion",
        "critique",
        "code or design review",
        "current-web search that names its sources",
        "image or screenshot understanding",
        "file, URL, or mixed-input understanding",
        "Deep Research",
    ):
        assert activation_term in description.group(1)


def test_positive_assistance_intents_have_description_vocabulary_and_documented_tools() -> None:
    frontmatter, body = _frontmatter_and_body()
    description = re.search(r"^description: (.+)$", frontmatter, re.MULTILINE)
    assert description is not None

    for intent, (activation_term, owning_tool) in ASSIST_POSITIVE_INTENTS.items():
        # The description's activation term covers the intent's task language.
        assert activation_term in description.group(1), intent
        # The owning tool is a real assist-surface tool and is documented.
        assert owning_tool in ASSIST_TOOLS, intent
        assert f"`{owning_tool}`" in body, intent


def test_description_names_the_compatibility_sibling_and_states_the_preference() -> None:
    frontmatter, _ = _frontmatter_and_body()
    description = re.search(r"^description: (.+)$", frontmatter, re.MULTILINE)
    assert description is not None
    description_text = description.group(1)

    # The compatibility Skill claims the same assistance lanes, so this
    # description must disambiguate by naming the sibling and preferring this
    # focused product for assistance-only workloads.
    assert "gemini-web-mcp" in description_text
    assert (
        "Prefer this focused skill over the gemini-web-mcp compatibility skill"
        " for pure assistance and understanding workloads" in description_text
    )


def test_skill_routes_each_assistance_intent_to_exactly_one_tool() -> None:
    _, body = _frontmatter_and_body()
    routing_table = body.split("## Choose The Tool", 1)[1].split("##", 1)[0]

    data_rows = []
    for line in routing_table.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or stripped.startswith(("| ---", "| User intent")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        assert len(cells) == 3, cells
        data_rows.append(cells)
    assert data_rows, "the routing table must document the assistance intents"

    # Every documented intent has exactly one owning row.
    for intent, (_activation_term, owning_tool) in ASSIST_POSITIVE_INTENTS.items():
        owning_rows = [row for row in data_rows if f"`{owning_tool}`" in row[1]]
        assert len(owning_rows) == 1, intent

    # Each row routes to exactly one tool from the real assist catalog; no row
    # mixes ownership between two tools or invents an undocumented tool.
    for row in data_rows:
        routed_tools = re.findall(r"`(gemini_[a-z_]+)`", row[1])
        assert len(routed_tools) == 1 and routed_tools[0] in ASSIST_TOOLS, row
    assert len(data_rows) == len(ASSIST_TOOLS)


# ---------------------------------------------------------------------------
# Trigger boundary: near-miss negatives routed away
# ---------------------------------------------------------------------------


def test_description_routes_generation_account_and_development_away() -> None:
    frontmatter, _ = _frontmatter_and_body()
    description = re.search(r"^description: (.+)$", frontmatter, re.MULTILINE)
    assert description is not None
    description_text = description.group(1)

    assert "Do not use it for" in description_text
    for exclusion_term in ASSIST_NEGATIVE_INTENTS.values():
        assert exclusion_term in description_text
    # The routed-away lanes are named as capabilities, not as products that
    # would have to exist for the routing to work.
    assert "route those requests to the creation, account, or development capability instead" in description_text


def test_assist_catalog_rejects_generation_account_and_maintenance_tools() -> None:
    assert ASSIST_TOOLS == {
        "gemini_ask",
        "gemini_search",
        "gemini_understand",
        "gemini_understand_image",
        "gemini_research",
    }

    for foreign_tool in (
        "gemini_generate_media",
        "gemini_generate_music",
        "gemini_generate_image",
        "gemini_history",
        "gemini_delete_chat",
        "gemini_manage_gems",
        "gemini_manage_prompts",
        "gemini_cleanup_test_artifacts",
        "gemini_get_tool_manifest",
        "gemini_doctor",
        "gemini_get_cookie_status",
    ):
        assert foreign_tool not in ASSIST_TOOLS


def test_skill_boundaries_repeat_the_exclusions_without_claiming_other_products() -> None:
    _, body = _frontmatter_and_body()
    boundaries = body.split("## Boundaries", 1)[1].split("##", 1)[0]

    for exclusion_term in (
        "generation",
        "Gemini account administration",
        "development work",
    ):
        assert exclusion_term in boundaries

    # The assist Skill must not claim the create/account products exist.
    full_text = _skill_text()
    assert "gemini-create" not in full_text
    assert "gemini-account" not in full_text


# ---------------------------------------------------------------------------
# Packaging contracts (mirrors tests/test_skill_packaging.py)
# ---------------------------------------------------------------------------


def test_assist_skill_file_set_is_exact() -> None:
    assert _files(ASSIST_SKILL_DIR) == EXPECTED_FILES


def test_assist_skill_frontmatter_is_complete() -> None:
    frontmatter, _ = _frontmatter_and_body()
    text = _skill_text()
    lines = text.splitlines()

    assert re.search(r"^name: gemini-assist$", frontmatter, re.MULTILINE)
    assert f'version: "{load_release_metadata(PROJECT_ROOT).version}"' in frontmatter
    assert "license: MIT-0" in frontmatter
    assert "license: AGPL-3.0-only" not in frontmatter
    assert "openclaw:" in frontmatter
    assert "- uvx" in frontmatter
    assert "primaryEnv: GEMINI_PSID" in frontmatter
    for env_name in ("GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC", "GEMINI_PROXY"):
        assert f"name: {env_name}" in frontmatter
    assert len(lines) < 500
    assert "TODO" not in text


def test_assist_skill_documents_the_real_surface_catalog() -> None:
    _, body = _frontmatter_and_body()

    # Recovery is explicitly handed to the primary companion, not added to
    # the focused five-tool assist catalog.
    without_source_urls = re.sub(r"\]\(https?://[^)]+\)", "]", body)
    documented = set(re.findall(r"gemini_[a-z_]+", without_source_urls))
    assert documented == ASSIST_TOOLS | {ASSIST_SERVER_NAME}
    for unified_tool in ("ask-gemini", "run-task", "get-operation"):
        assert unified_tool in body
    assert "primary companion" in body
    assert ASSIST_TOOLS <= documented


def test_assist_skill_documents_entrypoint_and_core_contracts() -> None:
    text = _skill_text()

    # Entrypoint and installation.
    assert "src.surfaces.assist" in text
    assert ASSIST_ENTRYPOINT_COMMAND in text
    assert ASSIST_SERVER_NAME in text

    # Truthful grounding states.
    assert "grounded | answer_only | unavailable | failed" in text
    assert "never labeled grounded" in text

    # Artifact-less information-return semantics for search/understanding.
    assert "Information, Not Artifacts" in text
    assert "return information to the calling agent" in text

    # Asynchronous research start with operation handle preservation.
    assert "Starts Asynchronously" in text
    assert "operation_id" in text
    assert "upstream_operation_id" in text
    assert "upstream_chat_id" in text
    assert "never start a duplicate run" in text


def test_assist_skill_openai_metadata_is_assistance_only() -> None:
    metadata = (ASSIST_SKILL_DIR / "agents" / "openai.yaml").read_text(encoding="utf-8")

    assert 'display_name: "Gemini Assist"' in metadata
    assert "$gemini-assist" in metadata
    assert ASSIST_ENTRYPOINT_COMMAND in metadata
    for tool_name in sorted(ASSIST_TOOLS):
        assert tool_name in metadata
    assert "only for assistance intents" in metadata
    assert "Do not use it for pure generation, Gemini account administration, or repository development" in metadata
    assert "TODO" not in metadata
