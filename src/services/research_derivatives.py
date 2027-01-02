"""Local report-derived documents: deterministic rendering and verified publication.

All input is already supplied report text and observed links. This module
never initializes a client, reads account state, accesses a URL or starts a
generation. Every exported filename is a new, independently verified output.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import hashlib
import html
import os
from pathlib import Path
import re
import secrets
import stat
from types import MappingProxyType
from typing import Any

from ..domain import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from .artifacts import artifact_id
from .research_markdown import (
    _iter_source_links, _markdown_sections, _plain_excerpt, _title_from_markdown,
    markdown_inline, markdown_source_link, markdown_source_links, normalized_source_links,
)

MAX_DERIVATIVE_INPUT_BYTES = 50_000_000  # Same full-report input budget as saved Research reports.
MAX_DERIVATIVE_BYTES = 64_000_000
_MAX_OUTPUT_NAMES = 4096
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_ACTION_SPECS = (
    ("webpage", "网页", "Create a local HTML webpage from the ready research report."),
    ("infographic", "信息图", "Create a local HTML infographic from the ready research report."),
    ("quiz", "测验", "Create a local Markdown quiz from the ready research report."),
    ("flashcards", "抽认卡", "Create local Markdown flashcards from the ready research report."),
    ("audio_overview", "音频概览", "Create a local Markdown narration script for an audio overview."),
    ("custom_app", "描述你自己的应用", "Create a local Markdown application specification from the report."),
)


def _actions() -> list[dict[str, str]]:
    return [{"type": kind, "label": label, "description": description}
            for kind, label, description in _ACTION_SPECS]


# Kept for callers of the historical research helper; never expose this
# mutable compatibility list as the authoritative catalog.
RESEARCH_REPORT_ACTIONS = _actions()
_SOURCE_LIMITS = {"webpage": 12, "infographic": 12, "quiz": 8, "flashcards": 8,
                  "audio_overview": 8, "custom_app": 8}
_SECTION_LIMITS = {"webpage": 6, "infographic": 6, "quiz": 8, "flashcards": 12,
                   "audio_overview": 5, "custom_app": 1}
_NATIVE_NOTE = (
    "Created by the MCP-side report action matching the observed Gemini Web create menu. "
    "No stable native Gemini private mutation RPC was present in the captured READ_CHAT payload."
)


def _report_text(report_output: Any) -> str:
    # A structured Markdown projection keeps the original document's
    # headings, source links and formatting; legacy adapters expose report
    # or text only. Never replace a nonblank report with unrelated prose.
    for name in ("markdown", "report", "text"):
        value = getattr(report_output, name, None)
        if value is not None and not isinstance(value, str):
            raise ValueError("Report content must be text.")
        if isinstance(value, str) and value.strip():
            if len(value) > MAX_DERIVATIVE_INPUT_BYTES or len(value.encode("utf-8")) > MAX_DERIVATIVE_INPUT_BYTES:
                raise ValueError("The report exceeds the local derivative input limit.")
            if any((ord(ch) < 32 and ch not in "\n\r\t") or ord(ch) == 127 for ch in value):
                raise ValueError("Report text contains unsupported control characters.")
            return value
    raise ValueError("A nonempty research report is required.")


_SOURCE_EVIDENCE_LABELS = {
    "markdown_link_observed": "Markdown link observations",
    "structured_source_observed": "Structured source observations",
    "provided_source_link": "Provided source links",
}


def _source_evidence_kind(report_output: Any) -> str:
    observed = getattr(report_output, "source_evidence", None)
    return observed if isinstance(observed, str) and observed in _SOURCE_EVIDENCE_LABELS else "provided_source_link"


def _report_title(report_output: Any, report: str) -> str:
    if _source_evidence_kind(report_output) == "markdown_link_observed":
        # Saved-report title is derived metadata, not a separate upstream
        # title authority. Reproject the same exact supplied document.
        title = _title_from_markdown(report) or "Research report"
    else:
        raw = getattr(report_output, "title", "")
        title = raw.strip() if isinstance(raw, str) and raw.strip() else (
            _title_from_markdown(report) or "Deep Research Report")
    shortened = len(title) > 4096
    title = " ".join("".join(ch if ch.isprintable() else " " for ch in title[:4096]).split())
    return (title + ("…" if shortened else "")) if title else "Deep Research Report"


def _research_report_actions_payload(report_output: Any, chat_id: str = "") -> dict[str, Any]:
    report = _report_text(report_output)
    return {
        "chat_id": chat_id,
        "title": _report_title(report_output, report),
        "immersive_id": getattr(report_output, "immersive_id", ""),
        "native_web_menu_observed": getattr(report_output, "native_web_menu_observed", False) is True,
        "native_web_menu_note": (
            "Observed in Gemini Web on 2026-06-21: 创建 -> 网页, 信息图, 测验, 抽认卡, 音频概览, "
            "plus a custom app description field. READ_CHAT still does not expose a stable private "
            "mutation RPC for invoking those menu items directly."
        ),
        "actions": _actions(),
    }


def _format_research_report_actions(payload: dict[str, Any]) -> str:
    lines = [
        "## Deep Research 报告创建动作",
        f"- 标题: {markdown_inline(payload.get('title') or '(unknown)')}",
        f"- 沉浸式报告 ID: {payload.get('immersive_id') or '(unknown)'}",
        f"- 原生网页创建菜单项已观测: {'是' if payload.get('native_web_menu_observed') is True else '否'}",
        "",
        "### MCP 可用动作",
    ]
    for action in payload["actions"]:
        lines.append(f"- `{action['type']}`: {action['label']} - {action['description']}")
    lines.extend(["", payload["native_web_menu_note"]])
    return "\n".join(lines)


def _research_artifact_kind(path: str) -> ArtifactKind:
    return ArtifactKind.WEBPAGE if Path(path).suffix.lower() == ".html" else ArtifactKind.REPORT


def _safe_filename(value: str) -> str:
    return _SAFE_FILENAME_RE.sub("-", value.strip()).strip("-._")


def _display_heading(value: str) -> str:
    return value if len(value) <= 512 else value[:511].rstrip() + "…"


def _section_note(sections: list[dict[str, str]], limit: int) -> str:
    if not sections:
        return "Unsectioned report excerpt."
    return f"Showing {min(limit, len(sections))} of {len(sections)} report sections as excerpts."


def _source_note(sources: list[dict[str, str]], limit: int, source_evidence: str) -> str:
    total = len(normalized_source_links(sources))
    qualifier = "provided" if source_evidence == "provided_source_link" else "observed"
    label = _SOURCE_EVIDENCE_LABELS.get(source_evidence, _SOURCE_EVIDENCE_LABELS["provided_source_link"])
    return (f"Showing {min(limit, total)} of {total} {qualifier} source links. "
            f"{label}; support not independently verified.")


def _html_sources(sources: list[dict[str, str]], limit: int, *, source_evidence: str = "provided_source_link") -> str:
    links = _iter_source_links(sources, limit)
    items = "\n".join(
        f'<li><a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">'
        f'{html.escape(label)}</a></li>'
        for url, label in links
    )
    return (
        '<section class="sources"><h2>Sources</h2>'
        f'<p>{html.escape(_source_note(sources, limit, source_evidence))}</p><ol>{items}</ol></section>'
    )


def _markdown_sources(sources: list[dict[str, str]], limit: int, *, heading: str = "来源",
                      source_evidence: str = "provided_source_link") -> list[str]:
    lines = ["", f"## {heading}", _source_note(sources, limit, source_evidence)]
    for index, (url, label) in enumerate(_iter_source_links(sources, limit), 1):
        lines.append(f"{index}. {markdown_source_link(url, label)}")
    return lines


def _render_report_webpage(
    title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
    *, source_evidence: str = "provided_source_link",
) -> str:
    # Bound HTML escaping before constructing a potentially much larger
    # literal full-text node. The final rendered byte limit is checked too.
    escaped_size = len(report.encode("utf-8")) + sum(report.count(ch) * extra for ch, extra in
        (("&", 4), ("<", 3), (">", 3), ('"', 5), ("'", 5)))
    if escaped_size > MAX_DERIVATIVE_BYTES:
        raise ValueError("The escaped report exceeds the local derivative output limit.")
    summary = _plain_excerpt(report, 520)
    report_points = sections[:6] or [{"heading": "Research takeaways", "body": report}]
    points_html = "\n".join(
        "<section>"
        f"<h2>{html.escape(_display_heading(item['heading']))}</h2>"
        f"<p>{html.escape(_plain_excerpt(item['body'], 420))}</p>"
        "</section>" for item in report_points
    )
    # Excerpts are intentionally bounded. The complete original report is a
    # literal escaped HTML text node, not a browser-executable Markdown/HTML
    # fragment and not a silent truncation after the first six sections.
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: light; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
    body {{ margin: 0; background: #f7f4ed; color: #18201c; }}
    header {{ min-height: 62vh; display: grid; align-content: end; padding: 8vw; background: linear-gradient(135deg, #18201c, #2f5d62 48%, #b85c38); color: white; }}
    main {{ max-width: 960px; margin: 0 auto; padding: 48px 24px 72px; }}
    h1 {{ max-width: 900px; margin: 0; font-size: clamp(2.3rem, 7vw, 5.6rem); line-height: .96; }}
    h2 {{ margin: 0 0 12px; font-size: 1.35rem; }}
    p {{ line-height: 1.72; }}
    .dek {{ max-width: 760px; margin-top: 22px; font-size: 1.12rem; color: #f3efe6; }}
    .read {{ text-decoration: underline; color: white; margin-top: 24px; }}
    section {{ border-top: 1px solid #d6cfc0; padding: 28px 0; }}
    ol {{ padding-left: 22px; line-height: 1.7; }}
    a {{ color: #245a68; overflow-wrap: anywhere; }}
    pre {{ white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; line-height: 1.65; }}
  </style>
</head>
<body>
  <header>
    <h1>{html.escape(title)}</h1>
    <p class="dek">{html.escape(summary)}</p>
    <p>Local webpage derived from Gemini Deep Research.</p>
    <a class="read" href="#full-report">Read the full original report</a>
  </header>
  <main>
    <p>{html.escape(_section_note(sections, 6))}</p>
    {points_html}
    <section id="full-report">
      <h2>Full original report (literal Markdown/text)</h2>
      <pre>{html.escape(report)}</pre>
    </section>
    {_html_sources(sources, 12, source_evidence=source_evidence)}
  </main>
</body>
</html>
"""


def _render_infographic(
    title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
    *, source_evidence: str = "provided_source_link",
) -> str:
    cards = sections[:6] or [{"heading": title, "body": report}]
    card_html = "\n".join(
        "<article>"
        f"<strong>{idx:02d}</strong>"
        f"<h2>{html.escape(_display_heading(item['heading']))}</h2>"
        f"<p>{html.escape(_plain_excerpt(item['body'], 230))}</p>"
        "</article>" for idx, item in enumerate(cards, 1)
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} - Infographic</title>
  <style>
    body {{ margin: 0; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #fbfaf7; color: #17211c; }}
    main {{ max-width: 1120px; margin: 0 auto; padding: 56px 24px; }}
    h1 {{ font-size: clamp(2rem, 5vw, 4.4rem); line-height: 1; margin: 0 0 18px; }}
    .meta {{ color: #5d675f; margin-bottom: 34px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }}
    article {{ border: 1px solid #d9d2c7; border-radius: 8px; padding: 22px; background: white; min-height: 220px; }}
    strong {{ color: #b44e32; font-size: .9rem; }}
    h2 {{ font-size: 1.15rem; margin: 12px 0; }}
    p {{ line-height: 1.6; }}
    .sources {{ margin-top: 28px; overflow-wrap: anywhere; }}
  </style>
</head>
<body>
  <main>
    <h1>{html.escape(title)}</h1>
    <p class="meta">Local infographic derived from Gemini Deep Research. {html.escape(_section_note(sections, 6))}</p>
    <section class="grid">{card_html}</section>
    {_html_sources(sources, 12, source_evidence=source_evidence)}
  </main>
</body>
</html>
"""


def _render_quiz(title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
                  *, source_evidence: str = "provided_source_link") -> str:
    questions = sections[:8] or [{"heading": title, "body": report}]
    lines = [f"# 测验：{markdown_inline(title)}", "",
             "根据 Deep Research 报告生成的本地测验草稿。", _section_note(sections, 8)]
    for idx, item in enumerate(questions, 1):
        lines.extend([
            "", f"## Q{idx}. {markdown_inline(_display_heading(item['heading']))}",
            "问题：以下哪一项最能概括这一节的重点？",
            f"- A. {markdown_inline(_plain_excerpt(item['body'], 120))}",
            "- B. 该主题与报告主线无关", "- C. 报告没有给出任何证据", "", "答案：A",
        ])
    lines.extend(_markdown_sources(sources, 8, source_evidence=source_evidence))
    return "\n".join(lines) + "\n"


def _render_flashcards(title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
                  *, source_evidence: str = "provided_source_link") -> str:
    cards = sections[:12] or [{"heading": title, "body": report}]
    lines = [f"# 抽认卡：{markdown_inline(title)}", "", _section_note(sections, 12), ""]
    for idx, item in enumerate(cards, 1):
        lines.extend([f"## Card {idx}", f"Front: {markdown_inline(_display_heading(item['heading']))}",
                      f"Back: {markdown_inline(_plain_excerpt(item['body'], 260))}", ""])
    lines.extend(_markdown_sources(sources, 8, source_evidence=source_evidence))
    return "\n".join(lines) + "\n"


def _render_audio_overview(
    title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
    *, source_evidence: str = "provided_source_link",
) -> str:
    beats = sections[:5] or [{"heading": title, "body": report}]
    lines = [
        f"# 音频概览脚本：{markdown_inline(title)}", "",
        "这是 Gemini Web 原生“音频概览”菜单项的本地脚本等价物，不会生成远端音频文件。",
        _section_note(sections, 5), "", "## Opening",
        f"Host A: 今天我们用几分钟拆解这份研究：{markdown_inline(title)}。",
        f"Host B: 核心背景是：{markdown_inline(_plain_excerpt(report, 180))}",
    ]
    for idx, item in enumerate(beats, 1):
        lines.extend([
            "", f"## Segment {idx}: {markdown_inline(_display_heading(item['heading']))}",
            f"Host A: {markdown_inline(_plain_excerpt(item['body'], 260))}",
            f"Host B: 听众需要记住的是：{markdown_inline(_plain_excerpt(item['body'], 180))}",
        ])
    lines.extend(_markdown_sources(sources, 8, heading="Source Trail", source_evidence=source_evidence))
    return "\n".join(lines) + "\n"


def _render_custom_app_spec(
    title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
    *, source_evidence: str = "provided_source_link",
) -> str:
    first_takeaway = sections[0]["heading"] if sections else title
    lines = [
        f"# 自定义应用规格：{markdown_inline(title)}", "",
        "对应 Gemini Web 创建菜单里的“描述你自己的应用”输入框。本地规格草稿，不会生成或部署应用。", "",
        "## Suggested App", f"Build an interactive research companion for {markdown_inline(title)}.", "",
        "## Core Data", f"- Summary: {markdown_inline(_plain_excerpt(report, 360))}",
        f"- First module: {markdown_inline(_display_heading(first_takeaway))}",
        f"- Source count: {len(normalized_source_links(sources))}",
        _section_note(sections, 1), "", "## Expected UI",
        "- Report summary", "- Section navigator", "- Source-backed cards", "- Quiz or reflection prompts",
    ]
    lines.extend(_markdown_sources(sources, 8, source_evidence=source_evidence))
    return "\n".join(lines) + "\n"


_RENDERERS = {
    "webpage": (_render_report_webpage, "html"),
    "infographic": (_render_infographic, "html"),
    "quiz": (_render_quiz, "md"),
    "flashcards": (_render_flashcards, "md"),
    "audio_overview": (_render_audio_overview, "md"),
    "custom_app": (_render_custom_app_spec, "md"),
}


def _render_with_sections(
    artifact_type: str, title: str, report: str, sources: list[dict[str, str]], sections: list[dict[str, str]],
    *, source_evidence: str = "provided_source_link",
) -> tuple[str, str]:
    if artifact_type not in _RENDERERS:
        raise ValueError("Unsupported artifact_type.")
    renderer, extension = _RENDERERS[artifact_type]
    return renderer(title, report, sources, sections, source_evidence=source_evidence), extension


def _render_research_artifact(artifact_type: str, title: str, report: str,
                              sources: list[dict[str, str]]) -> tuple[str, str]:
    return _render_with_sections(artifact_type, title, report, sources, _markdown_sections(report))


@dataclass(frozen=True)
class _FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    mode: int
    links: int

    @classmethod
    def observe(cls, info: os.stat_result) -> _FileIdentity:
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                   info.st_mode, info.st_nlink)

    @property
    def key(self) -> tuple[int, int]:
        return self.device, self.inode


@dataclass(frozen=True)
class _Receipt:
    requested: Path
    root: Path
    directory_key: tuple[int, int]
    name: str
    file: _FileIdentity
    digest: str


class _PublishedDerivative(dict[str, Any]):
    """Legacy public metadata dictionary plus a nonserialized local receipt."""

    def __init__(self, metadata: dict[str, Any], receipt: _Receipt):
        super().__init__(metadata)
        self._expected = MappingProxyType(dict(metadata))
        self._receipt = receipt


def _directory_key(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Derivative destination is not a directory.")
    return info.st_dev, info.st_ino


def _check_directory(requested: Path, root: Path, fd: int, key: tuple[int, int]) -> None:
    try:
        same = requested.resolve() == root
    except (OSError, ValueError, RuntimeError):
        same = False
    if not same:
        raise OSError("Derivative destination changed.")
    info = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != key or _directory_key(fd) != key:
        raise OSError("Derivative destination changed.")


def _open_directory(path: Path) -> int:
    return os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))


def _sync_parent(path: Path) -> None:
    fd = _open_directory(path)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _file_identity(fd: int, name: str) -> _FileIdentity:
    return _FileIdentity.observe(os.stat(name, dir_fd=fd, follow_symlinks=False))


def _verify_file(fd: int, name: str, size: int, digest: str,
                 *, key: tuple[int, int] | None = None) -> _FileIdentity:
    before = _file_identity(fd, name)
    if (not stat.S_ISREG(before.mode) or before.links != 1 or before.size != size
            or not 0 < size <= MAX_DERIVATIVE_BYTES or key is not None and before.key != key):
        raise OSError("Derivative file identity changed.")
    file_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
    with os.fdopen(file_fd, "rb") as stream:
        if _FileIdentity.observe(os.fstat(stream.fileno())) != before:
            raise OSError("Derivative file changed while opening.")
        checksum = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = stream.read(min(remaining, 128 * 1024))
            if not chunk:
                raise OSError("Derivative file was truncated.")
            checksum.update(chunk)
            remaining -= len(chunk)
        if stream.read(1) or checksum.hexdigest() != digest:
            raise OSError("Derivative bytes changed.")
        if _FileIdentity.observe(os.fstat(stream.fileno())) != before:
            raise OSError("Derivative file changed while reading.")
    if _file_identity(fd, name) != before:
        raise OSError("Derivative file changed while reading.")
    return before


def _remove_owned(fd: int, name: str, key: tuple[int, int]) -> None:
    # Never erase or follow a replacement path, even when publication fails.
    with suppress(OSError):
        if _file_identity(fd, name).key == key:
            os.unlink(name, dir_fd=fd)


def _publish(content: bytes, *, output_dir: str, stem: str, extension: str) -> _Receipt:
    if not content or len(content) > MAX_DERIVATIVE_BYTES:
        raise ValueError("The rendered report exceeds the local derivative output limit.")
    if (not isinstance(output_dir, str) or not output_dir.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in output_dir)):
        raise OSError("A nonblank derivative output directory is required.")
    try:
        requested = Path(output_dir).expanduser().absolute()
        root = requested.resolve()
    except (OSError, ValueError, RuntimeError):
        raise OSError("The derivative output directory could not be verified.") from None
    missing = []
    ancestor = root
    while not ancestor.exists():
        missing.append(ancestor.parent)
        ancestor = ancestor.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for parent in reversed(missing):
        _sync_parent(parent)
    fd = _open_directory(root)
    stage: str | None = None
    stage_key: tuple[int, int] | None = None
    file_fd: int | None = None
    published: str | None = None
    digest = hashlib.sha256(content).hexdigest()
    size = len(content)
    try:
        dkey = _directory_key(fd)
        _check_directory(requested, root, fd, dkey)
        for _ in range(128):
            candidate = ".research-derivative-" + secrets.token_hex(12)
            try:
                file_fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                                  0o600, dir_fd=fd)
            except FileExistsError:
                continue
            stage = candidate
            stage_key = _FileIdentity.observe(os.fstat(file_fd)).key
            os.fchmod(file_fd, 0o600)
            break
        if stage is None or stage_key is None or file_fd is None:
            raise OSError("No private derivative stage is available.")
        with os.fdopen(file_fd, "wb") as stream:
            file_fd = None
            if stream.write(content) != size:
                raise OSError("Incomplete derivative write.")
            stream.flush()
            os.fsync(stream.fileno())
        _verify_file(fd, stage, size, digest, key=stage_key)
        for index in range(1, _MAX_OUTPUT_NAMES + 1):
            suffix = "" if index == 1 else f"_{index}"
            name = f"{stem}{suffix}.{extension}"
            _check_directory(requested, root, fd, dkey)
            try:
                os.link(stage, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                continue
            published = name
            break
        if published is None:
            raise OSError("No unused derivative filename is available.")
        # Remove the staging link before a verified locator is returned.
        if _file_identity(fd, stage).key != stage_key:
            raise OSError("Derivative stage identity changed.")
        os.unlink(stage, dir_fd=fd)
        _check_directory(requested, root, fd, dkey)
        identity = _verify_file(fd, published, size, digest, key=stage_key)
        os.fsync(fd)
        _check_directory(requested, root, fd, dkey)
        if _verify_file(fd, published, size, digest, key=stage_key) != identity:
            raise OSError("Derivative changed before publication completed.")
        return _Receipt(requested, root, dkey, published, identity, digest)
    except BaseException:
        if published is not None and stage_key is not None:
            _remove_owned(fd, published, stage_key)
            with suppress(OSError):
                os.fsync(fd)
        raise
    finally:
        if file_fd is not None:
            with suppress(OSError):
                os.close(file_fd)
        if stage is not None and stage_key is not None:
            _remove_owned(fd, stage, stage_key)
        os.close(fd)


def _create_research_report_artifact(
    report_output: Any, artifact_type: str, chat_id: str, output_dir: str,
) -> dict[str, Any]:
    report = _report_text(report_output)
    title = _report_title(report_output, report)
    source_evidence = _source_evidence_kind(report_output)
    raw_sources = (markdown_source_links(report) if source_evidence == "markdown_link_observed"
                   else getattr(report_output, "sources", ()))
    links = normalized_source_links(raw_sources)
    sources = [{"url": url, "title": label} for url, label in links]
    sections = _markdown_sections(report)
    content, extension = _render_with_sections(artifact_type, title, report, sources, sections,
                                               source_evidence=source_evidence)
    safe_title = _safe_filename(title)[:80] or "deep-research"
    safe_chat_id = _safe_filename(chat_id)[:80] or "chat"
    stem = f"{safe_chat_id}-{safe_title}-{artifact_type}"
    native_observed = getattr(report_output, "native_web_menu_observed", False) is True
    receipt = _publish(content.encode("utf-8"), output_dir=output_dir, stem=stem, extension=extension)
    metadata = {
        "chat_id": chat_id, "artifact_type": artifact_type, "title": title,
        "path": str(receipt.root / receipt.name), "bytes": receipt.file.size, "sha256": receipt.digest,
        "source_count": len(links), "sources_shown": min(len(links), _SOURCE_LIMITS[artifact_type]),
        "source_evidence": source_evidence,
        "section_count": len(sections), "sections_shown": min(len(sections), _SECTION_LIMITS[artifact_type]),
        "native_web_menu_observed": native_observed,
        "native_web_menu_note": _NATIVE_NOTE,
    }
    return _PublishedDerivative(metadata, receipt)


def _verify_research_derivative(metadata: dict[str, Any]) -> Artifact:
    """Verify the exact just-published object before projecting a result."""
    if not isinstance(metadata, _PublishedDerivative) or any(
        type(metadata.get(key)) is not type(value) or metadata.get(key) != value
        for key, value in metadata._expected.items()
    ):
        raise OSError("The derivative publication receipt could not be verified.")
    receipt = metadata._receipt
    fd = _open_directory(receipt.root)
    try:
        _check_directory(receipt.requested, receipt.root, fd, receipt.directory_key)
        if _verify_file(fd, receipt.name, receipt.file.size, receipt.digest,
                        key=receipt.file.key) != receipt.file:
            raise OSError("The derivative publication changed.")
        _check_directory(receipt.requested, receipt.root, fd, receipt.directory_key)
    finally:
        os.close(fd)
    path = str(receipt.root / receipt.name)
    kind = _research_artifact_kind(path)
    return Artifact(
        id=artifact_id(kind, local_path=path), kind=kind, state=ArtifactState.LOCAL,
        title=metadata["title"], local_path=path,
        mime_type="text/html" if kind == ArtifactKind.WEBPAGE else "text/markdown",
        size_bytes=receipt.file.size, source_chat_id=metadata["chat_id"], request_model=metadata["artifact_type"],
        effective_backend="MCP local renderer", observed_backend="filesystem",
        verification=ArtifactVerification(
            ArtifactVerificationStatus.VERIFIED,
            methods=("rendered_utf8", "file_exists", "size_checked", "size_nonzero", "sha256_checked",
                     "file_fsynced", "directory_fsynced"),
            details={
                "sha256": receipt.digest,
                "source_count": metadata["source_count"], "sources_shown": metadata["sources_shown"],
                "source_evidence": metadata["source_evidence"], "source_support_verified": False,
                "section_count": metadata["section_count"], "sections_shown": metadata["sections_shown"],
            },
        ),
    )


def _format_research_report_artifact(artifact: dict[str, Any]) -> str:
    source_note = (f"（显示 {artifact['sources_shown']}）" if "sources_shown" in artifact else "")
    evidence = _SOURCE_EVIDENCE_LABELS.get(artifact.get("source_evidence", ""))
    evidence_note = f"- 来源证据: {evidence}; support not independently verified.\n" if evidence else ""
    return (
        "## Research Report Artifact Created\n"
        f"- 类型: `{artifact['artifact_type']}`\n"
        f"- 标题: {markdown_inline(artifact['title'])}\n"
        f"- 文件: {artifact['path']}\n"
        f"- 来源数: {artifact['source_count']}{source_note}\n"
        f"{evidence_note}"
        f"- 原生网页创建菜单项已观测: {'是' if artifact['native_web_menu_observed'] else '否'}\n\n"
        f"{artifact['native_web_menu_note']}"
    )
