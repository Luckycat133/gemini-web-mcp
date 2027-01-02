"""Pure local report rendering and publication regressions (no Gemini access)."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.adapters.mcp_sdk import MCPServer
from src.services import research_reports
from src.surfaces import assist
from src.tools import research

KINDS = ("webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app")
CID = "c_local_fixture"


def output(report="# Local Report\n\n## Findings\nSynthetic local evidence", *, title="Local Report", sources=None):
    return SimpleNamespace(report=report, text=report, title=title, sources=sources or [],
                           immersive_id="", native_web_menu_observed=False)


def create(root, report=None, kind="webpage"):
    return research._create_research_report_artifact(
        report_output=report or output(), artifact_type=kind, chat_id=CID, output_dir=str(root))


@pytest.mark.parametrize("kind", ["webpage", "quiz"])
def test_repeat_derivative_creation_preserves_every_previous_output(tmp_path, kind):
    root = tmp_path / "exports"
    a = create(root, output("# Report\n\n## Evidence\nFIRSTMARKER"), kind)
    original = Path(a["path"]).read_bytes()
    b = create(root, output("# Report\n\n## Evidence\nSECONDMARKER"), kind)
    assert a["path"] != b["path"]
    assert Path(a["path"]).read_bytes() == original and b"FIRSTMARKER" in original
    assert b"SECONDMARKER" in Path(b["path"]).read_bytes()
    assert len(list(root.iterdir())) == 2


@pytest.mark.parametrize("collision", ["ordinary", "symlink", "hardlink", "dangling", "directory"])
def test_never_overwrites_preexisting_name_or_follows_its_alias(tmp_path, collision):
    root = tmp_path / "exports"
    root.mkdir()
    original = tmp_path / "unrelated"
    original.write_bytes(b"foreign owner")
    target = root / f"{CID}-Local-Report-webpage.html"
    if collision == "ordinary":
        target.write_bytes(b"original derivative")
    elif collision == "symlink":
        target.symlink_to(original)
    elif collision == "hardlink":
        os.link(original, target)
    elif collision == "dangling":
        target.symlink_to(tmp_path / "absent")
    else:
        target.mkdir()
    receipt = create(root)
    assert Path(receipt["path"]) != target
    assert original.read_bytes() == b"foreign owner"
    if collision == "ordinary":
        assert target.read_bytes() == b"original derivative"
    elif collision in {"symlink", "dangling"}:
        assert target.is_symlink()
        assert not (tmp_path / "absent").exists()
    elif collision == "hardlink":
        assert target.stat().st_ino == original.stat().st_ino
    else:
        assert target.is_dir()
    assert Path(receipt["path"]).is_file()


def test_concurrent_exports_each_receive_their_own_complete_bytes(tmp_path):
    root = tmp_path / "exports"
    markers = [f"unique-report-marker-{i}" for i in range(6)]

    def generate(marker):
        return create(root, output(f"# Report\n\n## Evidence\n{marker}"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(generate, markers))
    assert len({row["path"] for row in receipts}) == len(markers)
    for row, marker in zip(receipts, markers, strict=True):
        body = Path(row["path"]).read_bytes()
        assert marker.encode() in body
        assert all(other.encode() not in body for other in markers if other != marker)
    assert len(list(root.iterdir())) == len(markers)


@pytest.mark.parametrize("phase", ["file", "directory"])
def test_fsync_failure_cannot_report_a_successful_derivative(tmp_path, monkeypatch, phase):
    root = tmp_path / "exports"
    root.mkdir()
    foreign = root / "unrelated.md"
    foreign.write_text("unrelated")
    original = os.fsync

    def fail(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if directory == (phase == "directory"):
            raise OSError("synthetic I/O interruption")
        return original(fd)

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError):
        create(root)
    assert list(root.iterdir()) == [foreign]
    assert foreign.read_text() == "unrelated"


def test_local_receipt_proves_exact_utf8_bytes_and_private_file(tmp_path):
    receipt = create(tmp_path, output("# 报告\n\n## 发现\n本地合成数据", title="报告"))
    path = Path(receipt["path"])
    body = path.read_bytes()
    assert body.decode("utf-8")
    assert receipt["bytes"] == len(body)
    assert receipt["sha256"] == hashlib.sha256(body).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.stat().st_nlink == 1


def test_reserved_filename_during_publication_never_clobbers_new_owner(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    original = os.link
    target = root / f"{CID}-Local-Report-webpage.html"
    inserted = False

    def competing_link(source, destination, *args, **kwargs):
        nonlocal inserted
        if Path(destination).name == target.name and not inserted:
            inserted = True
            target.write_bytes(b"another writer")
        return original(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", competing_link)
    receipt = create(root)
    assert inserted and target.read_bytes() == b"another writer"
    assert Path(receipt["path"]) != target


def test_output_directory_retargeted_during_publication_is_not_a_verified_path(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    selected = tmp_path / "selected"
    selected.symlink_to(first, target_is_directory=True)
    original = os.link
    changed = False

    def redirect(source, destination, *args, **kwargs):
        nonlocal changed
        result = original(source, destination, *args, **kwargs)
        if not changed:
            changed = True
            selected.unlink()
            selected.symlink_to(second, target_is_directory=True)
        return result

    monkeypatch.setattr(os, "link", redirect)
    with pytest.raises(OSError):
        create(selected)
    assert changed
    assert not list(first.iterdir()) and not list(second.iterdir())


def test_stable_requested_directory_alias_is_preserved(tmp_path):
    root = tmp_path / "real"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    receipt = create(alias)
    assert alias.is_symlink()
    assert Path(receipt["path"]).resolve().parent == root
    assert len(list(root.iterdir())) == 1


def test_section_parser_retains_preamble_and_ignores_fenced_indented_headings():
    report = """Opening context.
```markdown
# FAKE_TITLE
## FAKE_SECTION
```
# Actual title
Intro.
    ## INDENTED_CODE
#### Detail
Real detail.
~~~text
## TILDE_CODE
~~~
## Final
Tail."""
    sections = research._markdown_sections(report)
    assert [s["heading"] for s in sections] == ["Overview", "Actual title", "Detail", "Final"]
    assert sections[0]["body"].startswith("Opening context.")
    assert "FAKE_SECTION" in sections[0]["body"]
    assert "INDENTED_CODE" in sections[1]["body"]
    assert "TILDE_CODE" in sections[2]["body"]
    assert research._title_from_markdown(report) == "Actual title"


def test_atx_closing_markers_and_setext_heading_are_not_part_of_display_label():
    report = "# Title ###\nBody\n\nNext section\n------------\nEvidence\n\n## Last ##\nTail"
    assert research._title_from_markdown(report) == "Title"
    assert [s["heading"] for s in research._markdown_sections(report)] == ["Title", "Next section", "Last"]


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_unterminated_fence_cannot_invent_title_or_section(fence):
    report = f"{fence}markdown\n# Unclosed code\n## Fake\n"
    assert research._title_from_markdown(report) == ""
    assert research._markdown_sections(report) == []


def test_excerpt_removes_only_actual_link_syntax_including_balanced_parentheses():
    text = "## Heading\nA [paper](https://example.invalid/a_(b)) and [angle](<https://example.invalid/c(d)>) end."
    excerpt = research._plain_excerpt(text, 500)
    assert excerpt == "Heading A paper and angle end."


def test_saved_markdown_links_only_observe_visible_http_destinations():
    report = r"""Before.
```markdown
# Fake title
[code](https://fixture.invalid/code)
```
# Real title
`[inline code](https://fixture.invalid/inline)`
![image](https://fixture.invalid/image.png)
[paper \[detail\]](https://fixture.invalid/a_(b))
[angle](<https://fixture.invalid/c(d)>)
[repeat](https://fixture.invalid/a_(b))
[bad replace](https://user:pass@fixture.invalid/private)
[unsafe](javascript:ignored)
    [indented](https://fixture.invalid/indented)
"""
    saved = research_reports._saved_output(report)
    assert saved.title == "Real title"
    assert saved.sources == [
        {"url": "https://fixture.invalid/a_(b)", "title": "paper [detail]"},
        {"url": "https://fixture.invalid/c(d)", "title": "angle"},
    ]
    assert saved.report == report


def test_source_links_validate_credentials_ports_controls_and_preserve_exact_location():
    raw = [
        {"url": "https://user:pass@fixture.invalid/private", "title": "private"},
        {"url": "https://fixture.invalid:nope/a", "title": "bad"},
        {"url": "https://fixture.invalid/a\nb", "title": "bad"},
        {"url": "https://fixture.invalid/a\\b", "title": "bad"},
        {"url": "HTTPS://fixture.invalid/A_(b)", "title": "First"},
        {"url": "HTTPS://fixture.invalid/A_(b)", "title": "Duplicate"},
        {"url": "https://fixture.invalid/a#one", "title": ""},
        {"url": "https://fixture.invalid/a#two", "title": "Anchor two"},
    ]
    assert research._iter_source_links(raw, limit=20) == [
        ("HTTPS://fixture.invalid/A_(b)", "First"),
        ("https://fixture.invalid/a#one", "https://fixture.invalid/a#one"),
        ("https://fixture.invalid/a#two", "Anchor two"),
    ]
    assert research._iter_source_links(raw, limit=0) == []


@pytest.mark.parametrize("kind", KINDS)
def test_derivative_counts_only_valid_unique_sources_and_exposes_actual_links(tmp_path, kind):
    sources = [
        {"url": "https://fixture.invalid/source", "title": "Observed"},
        {"url": "https://fixture.invalid/source", "title": "Repeat"},
        {"url": "https://user:secret@fixture.invalid/private", "title": "Wrong"},
        {"url": "https://fixture.invalid:bad/ignored", "title": "Bad port"},
        {"url": "https://fixture.invalid/a_(b)", "title": "Balanced"},
    ]
    receipt = create(tmp_path, output(sources=sources), kind)
    text = Path(receipt["path"]).read_text()
    assert receipt["source_count"] == 2
    assert receipt["sources_shown"] == 2
    assert "https://fixture.invalid/source" in text
    assert "https://fixture.invalid/a_(b)" in text
    assert "user:secret" not in text and ":bad/" not in text


@pytest.mark.parametrize("kind", ["quiz", "flashcards", "audio_overview", "custom_app"])
def test_markdown_derivatives_escape_report_title_heading_and_link_labels(kind):
    title = "Name\n# injected-heading <script>"
    report = "## [Heading] <script>\nSome **literal** evidence."
    sources = [{"url": "https://fixture.invalid/a_(b)", "title": "Source]\n# injected-source <img>"}]
    text, extension = research._render_research_artifact(kind, title, report, sources)
    assert extension == "md"
    assert "\n# injected-heading" not in text and "\n# injected-source" not in text
    assert "<script>" not in text and "<img>" not in text
    assert "https://fixture.invalid/a_(b)" in text
    assert "\\]" in text


def test_webpage_keeps_complete_literal_report_beyond_summary_limits():
    body = "opening marker\n" + "\n".join(
        f"## Section {i}\n" + ("x" * 550) + f" END_SECTION_{i}" for i in range(12)
    ) + "\nTAIL_OF_REPORT <script>literal</script>"
    text, extension = research._render_research_artifact("webpage", "Title", body, [])
    assert extension == "html"
    assert "opening marker" in text and "END_SECTION_11" in text and "TAIL_OF_REPORT" in text
    assert "&lt;script&gt;literal&lt;/script&gt;" in text
    assert "<script>" not in text
    assert 'href="#full-report"' in text
    assert 'id="full-report"' in text
    assert "<button" not in text


@pytest.mark.parametrize("kind", KINDS)
def test_blank_report_cannot_create_a_successful_derivative(tmp_path, kind):
    root = tmp_path / "exports"
    with pytest.raises((ValueError, OSError)):
        create(root, output("  \n"), kind)
    assert not root.exists()


def test_action_catalog_returned_to_caller_is_detached_and_exact_boolean():
    report = output()
    report.native_web_menu_observed = "false"
    initial = research._research_report_actions_payload(report, CID)
    original = initial["actions"][0]["type"]
    try:
        initial["actions"][0]["type"] = "changed"
        assert research._research_report_actions_payload(report, CID)["actions"][0]["type"] == original
        assert initial["native_web_menu_observed"] is False
    finally:
        # Prevent preexisting global aliasing from contaminating other baseline cases.
        initial["actions"][0]["type"] = original


def setup_adapter(monkeypatch, surface, report):
    source = SimpleNamespace(output=report, chat_id=CID, account_matches=lambda: True,
                             operation_id="op_local_fixture" if surface == "lean" else None)
    resolve = AsyncMock(return_value=(source, None))
    monkeypatch.setattr(research_reports, "resolve_research_report", resolve)
    monkeypatch.setattr(research, "resolve_research_report", resolve)
    # This is an in-process registered tool with its input source fully
    # substituted; no production lifecycle, credentials or network.
    return resolve


async def call_adapter(surface, root):
    if surface == "lean":
        server = MCPServer("local-report-lean", strict_arguments=True)
        assist.register_lean_assist_tools(server)
        return await server.call_tool("run-research", {
            "operation_id": "op_local_fixture", "report_action": "webpage", "output_dir": str(root)})
    server = MCPServer("local-report-primary")
    research.register_research_tools(server)
    return await server.call_tool("gemini_create_from_research_report", {
        "chat_id": CID, "output_dir": str(root), "response_format": "json"})


@pytest.mark.parametrize("surface", ["primary", "lean"])
@pytest.mark.parametrize("replacement", ["changed_bytes", "same_bytes_new_inode", "symlink", "missing"])
def test_adapter_refuses_replaced_publication_and_does_not_echo_stale_locator(tmp_path, monkeypatch, surface, replacement):
    resolve = setup_adapter(monkeypatch, surface, output())
    real_create = research._create_research_report_artifact
    captured = []

    def replaced(**kwargs):
        receipt = real_create(**kwargs)
        path = Path(receipt["path"])
        captured.append(path)
        body = path.read_bytes()
        if replacement == "missing":
            path.unlink()
        elif replacement == "symlink":
            other = tmp_path / "foreign"
            other.write_bytes(body)
            path.unlink()
            path.symlink_to(other)
        else:
            other = path.with_suffix(".swap")
            other.write_bytes((b"Z" * len(body)) if replacement == "changed_bytes" else body)
            os.replace(other, path)
        return receipt

    monkeypatch.setattr(research, "_create_research_report_artifact", replaced)
    # The refactor shares a private service; keep this fixture on the
    # creation boundary whether the adapter imports the old alias or service.
    service = sys.modules.get("src.services.research_derivatives")
    if service is not None:
        monkeypatch.setattr(service, "_create_research_report_artifact", replaced)
    result = asyncio.run(call_adapter(surface, tmp_path / "exports"))
    payload = result.content[0].meta["domain_result"]
    assert not payload["ok"] and payload["error"]["code"] == "ARTIFACT_SAVE_FAILED"
    assert captured and str(captured[0]) not in str(payload) and str(captured[0]) not in result.content[0].text
    assert not payload["data"]["artifacts"]
    resolve.assert_awaited_once()


@pytest.mark.parametrize("surface", ["primary", "lean"])
def test_adapter_projects_same_verified_digest_as_published_bytes(tmp_path, monkeypatch, surface):
    setup_adapter(monkeypatch, surface, output())
    result = asyncio.run(call_adapter(surface, tmp_path / "exports"))
    data = result.content[0].meta["domain_result"]
    assert data["ok"]
    artifact, = data["data"]["artifacts"]
    path = Path(artifact["local_path"])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert artifact["verification"]["details"]["sha256"] == digest
    assert {"sha256_checked", "file_fsynced", "directory_fsynced"} <= set(artifact["verification"]["methods"])
    if surface == "primary":
        legacy = json.loads(result.content[0].text)
        assert legacy["path"] == str(path) and legacy["sha256"] == digest and legacy["bytes"] == artifact["size_bytes"]


def test_saved_links_ignore_quoted_and_html_code_examples_but_keep_inline_labels():
    report = """# Report
> [quoted example](https://fixture.invalid/quote)
<pre>
[raw code](https://fixture.invalid/raw)
</pre>
<code>[inline raw code](https://fixture.invalid/inline)</code>
<!-- [comment](https://fixture.invalid/comment) -->
[Visible `label`](https://fixture.invalid/visible "Title")
[Malformed](<https://fixture.invalid/bad>"No separating whitespace")
"""
    observed = research_reports._saved_output(report).sources
    assert [item["url"] for item in observed] == ["https://fixture.invalid/visible"]


def test_source_image_escape_is_not_mistaken_for_an_image():
    report = r"\![Visible link](https://fixture.invalid/valid) ![Image](https://fixture.invalid/img)"
    assert research_reports._saved_output(report).sources == [
        {"url": "https://fixture.invalid/valid", "title": "Visible link"},
    ]


def test_ready_markdown_projection_retains_heading_and_tail_over_plain_body(tmp_path):
    report = output("Plain representation without selected headings")
    report.markdown = "# Formatted\n\n## Exact section\nFORMATTEDTAIL"
    receipt = create(tmp_path, report, "webpage")
    body = Path(receipt["path"]).read_text()
    assert "Exact section" in body and "FORMATTEDTAIL" in body
    assert "Plain representation" not in body


@pytest.mark.parametrize("surface", ["primary", "lean"])
def test_typed_result_exposes_link_observation_counts_not_citation_verification(tmp_path, monkeypatch, surface):
    report = research_reports._saved_output("# Title\n\n## Evidence\n[Observed](https://fixture.invalid/a)")
    setup_adapter(monkeypatch, surface, report)
    result = asyncio.run(call_adapter(surface, tmp_path / "exports"))
    payload = result.content[0].meta["domain_result"]
    assert payload["ok"]
    item, = payload["data"]["artifacts"]
    details = item["verification"]["details"]
    assert details["source_count"] == 1 and details["sources_shown"] == 1
    assert details["source_evidence"] == "markdown_link_observed"
    assert details["source_support_verified"] is False


def test_blank_output_directory_is_not_implicit_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError):
        research._create_research_report_artifact(output(), "webpage", CID, "")
    assert not list(tmp_path.iterdir())


def test_unsupported_control_text_is_rejected_before_any_output(tmp_path):
    root = tmp_path / "exports"
    with pytest.raises(ValueError):
        create(root, output("# Title\n\nMalformed\x00embedded"))
    assert not root.exists()


def test_oversized_rendering_refuses_before_publish_not_silent_truncation(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    service = sys.modules.get("src.services.research_derivatives")
    if service is not None:
        monkeypatch.setattr(service, "MAX_DERIVATIVE_BYTES", 128)
    with pytest.raises(ValueError):
        create(root, output("# Title\n\n## Evidence\n" + "<&" * 100), "webpage")
    assert not root.exists()


def test_rehash_refuses_file_changed_after_stage_fsync(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    original = os.fsync
    changed = False

    def damage(fd):
        nonlocal changed
        original(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            stages = list(root.glob(".research-derivative-*"))
            if stages and not changed:
                changed = True
                stages[0].write_bytes(b"synthetic altered staged data")

    monkeypatch.setattr(os, "fsync", damage)
    with pytest.raises(OSError):
        create(root)
    assert changed and not list(root.iterdir())


def test_foreign_replacement_at_directory_sync_is_preserved_not_credited(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    original = os.fsync
    target = root / f"{CID}-Local-Report-webpage.html"
    changed = False

    def replace_after_sync(fd):
        nonlocal changed
        original(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode) and target.exists() and not changed:
            changed = True
            other = root / "another-writer"
            other.write_bytes(b"FOREIGNREPLACEMENT")
            os.replace(other, target)

    monkeypatch.setattr(os, "fsync", replace_after_sync)
    with pytest.raises(OSError):
        create(root)
    assert changed and target.read_bytes() == b"FOREIGNREPLACEMENT"
    assert list(root.iterdir()) == [target]


@pytest.mark.parametrize("surface", ["primary", "lean"])
def test_invalid_catalog_report_is_not_presented_as_ready_actions(monkeypatch, surface):
    setup_adapter(monkeypatch, surface, output("  "))

    async def run():
        if surface == "lean":
            server = MCPServer("local-report-action-lean", strict_arguments=True)
            assist.register_lean_assist_tools(server)
            return await server.call_tool("run-research", {
                "operation_id": "op_local_fixture", "report_action": "list_actions"})
        server = MCPServer("local-report-action-primary")
        research.register_research_tools(server)
        return await server.call_tool("gemini_list_research_report_actions", {"chat_id": CID})

    result = asyncio.run(run())
    payload = result.content[0].meta["domain_result"]
    assert not payload["ok"] and payload["error"]["code"] == "VERIFICATION_FAILED"
