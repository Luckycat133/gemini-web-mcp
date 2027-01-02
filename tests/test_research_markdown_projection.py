"""Offline structural/source projection for already supplied Research reports.

All report bytes, source DTOs, output directories and client facades are
synthetic. Derivative publication and typed readback use the real local path.
No URL, browser, credentials, native Research mutation or generation is used.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from src.services import research_derivatives as derivatives, research_reports
from src.services.research_markdown import (
    _markdown_sections, _plain_excerpt, _title_from_markdown, markdown_source_links,
    normalized_source_links,
)
from tests.test_research_derivative_pipeline import call_adapter, setup_adapter

BASE = "https://fixture.invalid"
REAL = BASE + "/real"
GHOST = BASE + "/ghost"
KINDS = ("webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app")


def urls(report):
    return [item["url"] for item in markdown_source_links(report)]


@pytest.mark.parametrize("opening,closing", [
    ("<!--", "-->"), ("<pre>", "</pre>"), ("<code>", "</code>"),
    ("<script>", "</script>"), ("<style>", "</style>"), ("<textarea>", "</textarea>"),
    ("<div>", "</div>"), ("<table>", "</table>"), ("<![CDATA[", "]]>"),
    ("<?fixture", "?>"),
])
def test_literal_html_context_cannot_invent_report_title_sections_or_sources(opening, closing):
    report = f"{opening}\n# Invented Title\n## Invented section\n[example]({GHOST})\n{closing}\n\n# Actual title\nActual prose.\n## Finding\n[valid]({REAL})"
    saved = research_reports._saved_output(report)
    assert saved.markdown == report == saved.report
    assert saved.title == "Actual title"
    assert urls(report) == [REAL]
    assert [section["heading"] for section in _markdown_sections(report)] == ["Actual title", "Finding"]
    assert "Invented Title" not in _plain_excerpt(report, 500)


@pytest.mark.parametrize("middle", [
    f"<!-- [hidden]({GHOST}) -->",
    f"<code>[literal]({GHOST})</code>",
    f"<pre>[literal]({GHOST})</pre>",
    f"`<!-- [literal]({GHOST}) -->`",
    f"`<pre>[literal]({GHOST})</pre>`",
])
def test_adjacent_visible_links_survive_an_inline_literal_fragment(middle):
    first, after = BASE + "/first", BASE + "/after"
    report = f"[before]({first}) {middle} [after]({after})"
    assert urls(report) == [first, after]


def test_comment_opening_inside_escaped_literal_or_code_cannot_hide_the_next_line():
    report = f"Literal `<!--` and escaped \\<!-- punctuation.\n[visible]({REAL})"
    assert urls(report) == [REAL]


def test_hidden_comment_only_section_is_not_a_summary_section():
    report = "# Actual title\n<!-- hidden introduction -->\n## Hidden\n<!-- hidden summary -->\n## Visible\nActual finding."
    assert [row["heading"] for row in _markdown_sections(report)] == ["Visible"]
    assert "hidden introduction" not in _plain_excerpt(report, 500)
    assert "hidden summary" not in _plain_excerpt(report, 500)


@pytest.mark.parametrize("ending", ["\r", "\r\n"])
def test_legacy_report_line_endings_share_structure_source_normalization_but_not_raw_bytes(ending):
    report = ending.join(["# Real title", "Intro", "## Findings", f"[real]({REAL})", "Tail", ""])
    saved = research_reports._saved_output(report)
    assert saved.report == report
    assert saved.title == "Real title"
    assert urls(report) == [REAL]
    assert [row["heading"] for row in _markdown_sections(report)] == ["Real title", "Findings"]
    assert _plain_excerpt(report, 100) == "Real title Intro Findings real Tail"


@pytest.mark.parametrize("underline,level", [("===", 1), ("---", 2)])
def test_multiline_setext_heading_covers_the_whole_paragraph(underline, level):
    report = f"First heading line\nSecond heading line\n{underline}\nActual body.\n\n## Other\nMore."
    sections = _markdown_sections(report)
    assert len(sections) == 2
    assert sections[0]["heading"] == "First heading line\nSecond heading line"
    assert sections[0]["body"] == "Actual body."
    assert _title_from_markdown(report) == ("First heading line\nSecond heading line" if level == 1 else "")


@pytest.mark.parametrize("not_heading", ["---", "***", "___", "# ##", "## ###"])
def test_empty_headings_and_thematic_breaks_do_not_fabricate_literal_title(not_heading):
    report = f"{not_heading}\n\n# Actual title\nActual body."
    assert _title_from_markdown(report) == "Actual title"
    assert not any(row["heading"] == not_heading for row in _markdown_sections(report))


@pytest.mark.parametrize("ticks", ["`", "``", "```", "````"])
def test_multiline_inline_code_span_cannot_become_a_source(ticks):
    report = f"An inline {ticks}example\n[not a source]({GHOST}) literal{ticks} then [real]({REAL})."
    assert urls(report) == [REAL]
    excerpt = _plain_excerpt(report, 500)
    assert ticks not in excerpt
    assert "not a source" in excerpt and "real" in excerpt


@pytest.mark.parametrize("opening", ["> Quoted example:", "> > Nested quote:", "  > Example:"])
def test_lazy_quote_continuation_does_not_claim_a_source(opening):
    report = f"{opening}\n[quoted example]({GHOST})\nContinuation.\n\n[actual source]({REAL})"
    assert urls(report) == [REAL]


@pytest.mark.parametrize("opening,closing", [
    ("- ```markdown", "  ```"), ("1. ```markdown", "   ```"),
    ("  - ~~~markdown", "    ~~~"), ("+ ````text", "  ````"),
])
def test_list_embedded_fences_hide_literal_links_without_swallowing_following_item(opening, closing):
    report = f"{opening}\n  [literal example]({GHOST})\n{closing}\n- [actual source]({REAL})"
    assert urls(report) == [REAL]


@pytest.mark.parametrize("definition", [
    f'[ref]: {BASE}/definition "see [not a source]({GHOST})"',
    f'[ref]: {BASE}/definition\n  "see [not a source]({GHOST})"',
    f'[ref]:\n  {BASE}/definition\n  "see [not a source]({GHOST})"',
])
def test_link_reference_definitions_are_not_independent_inline_source_observations(definition):
    report = definition + f"\n\n[reference use][ref]\n[real]({REAL})"
    assert urls(report) == [REAL]
    assert "not a source" not in _plain_excerpt(report, 500)


def test_multiline_link_label_preserves_exact_destination_and_visible_label():
    report = f"[Long source\nlabel]({REAL})"
    assert markdown_source_links(report) == [{"url": REAL, "title": "Long source label"}]
    assert _plain_excerpt(report, 100) == "Long source label"


@pytest.mark.parametrize("report,expected", [
    (f"[![Chart]({BASE}/thumbnail)]({REAL})", [REAL]),
    (f"![Image including [literal link]({GHOST})]({BASE}/image.png)", []),
    (f"![Image [linked text]({GHOST})]({BASE}/image.png) and [real]({REAL})", [REAL]),
    (f"[Outer [Inner]({REAL})]({GHOST})", [REAL]),
])
def test_image_and_link_nesting_cannot_turn_alt_text_into_source_or_drop_outer_image_link(report, expected):
    assert urls(report) == expected


def test_linked_image_uses_alt_label_not_thumbnail_locator():
    report = f"[![Chart]({BASE}/thumbnail)]({REAL})"
    assert markdown_source_links(report) == [{"url": REAL, "title": "Chart"}]
    assert _plain_excerpt(report, 100) == "Chart"


@pytest.mark.parametrize("query", ["?a=1&not=2", "?a=1&copy=2", "?a=1&amp=2", "?a=1&reg=2", "?a=1&notin=2"])
def test_bare_ampersand_named_prefix_does_not_rewrite_signed_or_query_locator(query):
    locator = BASE + "/exact" + query
    assert urls(f"[paper]({locator})") == [locator]


@pytest.mark.parametrize("encoded,decoded", [
    ("?x=1&amp;y=2", "?x=1&y=2"),
    ("?x=1&#38;y=2", "?x=1&y=2"),
    ("?x=1&#x26;y=2", "?x=1&y=2"),
])
def test_complete_markdown_entities_decode_exactly_once(encoded, decoded):
    assert urls(f"[paper]({BASE}/exact{encoded})") == [BASE + "/exact" + decoded]


@pytest.mark.parametrize("suffix", ["/%x", "/%", "/%0", "/a|b", "/a^b", "/a{b}", "/a`b", "/a\u202eb", "/a\x7fb"])
def test_structured_and_saved_source_locators_use_same_strict_exact_display_admission(suffix):
    locator = BASE + suffix
    assert normalized_source_links([{"url": locator, "title": "Not usable"}]) == []
    assert urls(f"[invalid](<{locator}>)") == []


def _sources_part(kind, text):
    if kind in {"webpage", "infographic"}:
        return text.split('<section class="sources">', 1)[1]
    return text.split("## Source Trail" if kind == "audio_overview" else "## 来源", 1)[1]


@pytest.mark.parametrize("kind", KINDS)
def test_actual_derivative_reprojects_markdown_sources_from_exact_document_not_stale_mutable_dto(tmp_path, kind):
    saved = research_reports._saved_output(f"# Old\n[old link]({GHOST})")
    raw = f"# New title\n## Finding\nActual finding [real]({REAL}).\n<!-- [hidden]({GHOST}) -->"
    # A caller may retain/reuse the mutable legacy DTO. It cannot establish
    # Markdown provenance for a stale source list after the report changes.
    saved.markdown = saved.report = saved.text = raw
    receipt = derivatives._create_research_report_artifact(saved, kind, "c_fixture", str(tmp_path))
    path = Path(receipt["path"])
    data = path.read_bytes()
    assert receipt["source_count"] == receipt["sources_shown"] == 1
    assert receipt["source_evidence"] == "markdown_link_observed"
    source_block = _sources_part(kind, data.decode("utf-8"))
    assert REAL in source_block and GHOST not in source_block
    assert "Markdown link observations" in source_block
    assert "support not independently verified" in source_block
    artifact = derivatives._verify_research_derivative(receipt)
    assert artifact.verification.details["sha256"] == hashlib.sha256(data).hexdigest()
    if kind == "webpage":
        assert html.escape(raw).encode("utf-8") in data  # exact original still present literally


@pytest.mark.parametrize("kind", KINDS)
def test_actual_derivative_preserves_structured_source_origin_and_strict_link_count(tmp_path, kind):
    source = NS(markdown=f"# Title\n## Finding\n[unattributed prose link]({GHOST})", title="Fixture",
                sources=[{"url": REAL, "title": "Observed"}, {"url": BASE+"/bad%", "title": "Invalid"}],
                source_evidence="structured_source_observed")
    receipt = derivatives._create_research_report_artifact(source, kind, "c_fixture", str(tmp_path))
    block = _sources_part(kind, Path(receipt["path"]).read_text())
    assert receipt["source_count"] == receipt["sources_shown"] == 1
    assert REAL in block and GHOST not in block and "bad%" not in block
    assert "Structured source observations" in block and "support not independently verified" in block


@pytest.mark.parametrize("kind", KINDS)
def test_provided_source_list_is_not_published_as_independent_markdown_attribution(tmp_path, kind):
    source = NS(markdown="# Title\n## Finding\nActual finding", title="Fixture",
                sources=[{"url": REAL, "title": "Provided"}])
    receipt = derivatives._create_research_report_artifact(source, kind, "c_fixture", str(tmp_path))
    block = _sources_part(kind, Path(receipt["path"]).read_text())
    assert receipt["source_evidence"] == "provided_source_link" and REAL in block
    assert "Provided source links" in block and "support not independently verified" in block


@pytest.mark.parametrize("surface", ["primary", "lean"])
def test_registered_derivative_result_uses_same_literal_section_and_source_receipt(monkeypatch, tmp_path, surface):
    report = f"<!--\n# Hidden Title\n[hidden]({GHOST})\n-->\n# Actual title\n## Finding\n[real]({REAL})"
    source = research_reports._saved_output(report)
    setup_adapter(monkeypatch, surface, source)
    result = asyncio.run(call_adapter(surface, tmp_path))
    # Both registered tools attach typed local artifact evidence; use actual
    # published bytes independently of the compatibility result prose.
    text = result.content[0].text
    domain = result.content[0].meta["domain_result"]
    assert domain["ok"]
    artifacts = domain["data"]["artifacts"]
    assert len(artifacts) == 1
    artifact = artifacts[0]
    details = artifact["verification"]["details"]
    assert details["source_count"] == 1 and details["source_evidence"] == "markdown_link_observed"
    assert details["section_count"] == 1
    data = Path(artifact["local_path"]).read_bytes()
    block = _sources_part("webpage", data.decode())
    assert REAL in block and GHOST not in block
    assert "Hidden Title" not in text and b"Actual title" in data
    assert hashlib.sha256(data).hexdigest() == details["sha256"]


@pytest.mark.parametrize("opening,closing", [("<!--", "-->"), ("<pre>", "</pre>"), ("<code>", "</code>")])
def test_html_marker_inside_verified_soft_line_code_span_does_not_change_block_context(opening, closing):
    report = f"Inline `example\nstill literal {opening} [hidden]({GHOST}) {closing}` after [real]({REAL})."
    assert urls(report) == [REAL]
    assert "after real." in _plain_excerpt(report, 500)


def test_unmatched_inline_tick_does_not_stop_a_real_multiline_html_block():
    report = f"Literal unmatched ` punctuation <!--\n# Hidden title\n[hidden]({GHOST})\n-->\n# Actual title\n[real]({REAL})"
    assert _title_from_markdown(report) == "Actual title"
    assert urls(report) == [REAL]


@pytest.mark.parametrize("raw,decoded", [
    (r"?x=1\&amp;y=2", "?x=1&amp;y=2"),
    ("?x=1&amp;amp;y=2", "?x=1&amp;y=2"),
    (r"?x=1\&not;y=2", "?x=1&not;y=2"),
])
def test_escape_and_entity_decoding_do_not_rewrite_literal_entity_like_query_data(raw, decoded):
    assert urls(f"[paper]({BASE}/exact{raw})") == [BASE + "/exact" + decoded]


def test_excerpt_unescapes_only_prose_not_already_projected_literal_code():
    report = r"Use \[literal\] and `\[code\]`."
    assert _plain_excerpt(report, 100) == r"Use [literal] and \[code\]."


@pytest.mark.parametrize("kind", KINDS)
def test_markdown_derived_title_is_refreshed_with_exact_report_and_receipt_metadata(tmp_path, kind):
    saved = research_reports._saved_output(f"# Old title\n[old]({GHOST})")
    saved.markdown = saved.report = saved.text = f"# New title\n\n## Evidence\n[actual]({REAL})"
    receipt = derivatives._create_research_report_artifact(saved, kind, "c_fixture", str(tmp_path))
    assert receipt["title"] == "New title"
    assert "Old-title" not in Path(receipt["path"]).name
    assert "Old title" not in Path(receipt["path"]).read_text()
    assert receipt["source_count"] == 1


@pytest.mark.parametrize("tag", [
    f'<span title="[hidden]({GHOST})">label</span>',
    f"<span title='[hidden]({GHOST})'>label</span>",
    f'<span title="a > [hidden]({GHOST})">label</span>',
    f'<span title="a\n[hidden]({GHOST})">label</span>',
    f'<a data-example="[hidden]({GHOST})">literal anchor</a>',
])
def test_raw_html_tag_attributes_cannot_become_markdown_source_observations(tag):
    report = f"Visible prose {tag}, then [real]({REAL})."
    assert urls(report) == [REAL]
    assert "hidden" not in _plain_excerpt(report, 500)


@pytest.mark.parametrize("block", [
    f"<!-- comment --> [hidden on raw block line]({GHOST})",
    f"<pre>literal</pre> [hidden on raw block line]({GHOST})",
    f"<![CDATA[literal]]> [hidden on raw block line]({GHOST})",
    f"<?fixture?> [hidden on raw block line]({GHOST})",
    f"<div>literal</div>\n[hidden before blank boundary]({GHOST})",
    f"</div>\n[hidden before blank boundary]({GHOST})",
])
def test_raw_html_block_suffix_and_closing_tag_do_not_invent_inline_sources(block):
    report = f"{block}\n\n# Actual title\n[real]({REAL})"
    assert urls(report) == [REAL] and _title_from_markdown(report) == "Actual title"


def test_raw_code_opening_tag_quoted_end_marker_does_not_close_context():
    report = f'<pre title="literal </pre>">\n# Hidden title\n[hidden]({GHOST})\n</pre>\n# Actual title\n[real]({REAL})'
    assert urls(report) == [REAL] and _title_from_markdown(report) == "Actual title"


def test_ordinary_inline_code_tag_at_margin_keeps_visible_text_after_closing():
    report = f"<code>[literal]({GHOST})</code> [real]({REAL})"
    assert urls(report) == [REAL]


def test_closing_generic_html_tag_requires_blank_boundary_for_new_heading():
    report = "<div>Literal</div>\n# Not a Markdown heading yet\n\n# Actual heading\nActual body."
    assert _title_from_markdown(report) == "Actual heading"
    assert [row["heading"] for row in _markdown_sections(report)] == ["Actual heading"]
