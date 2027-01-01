"""Canonical release metadata and consistency checks.

``pyproject.toml`` is the authoritative source for the active project version.
This module derives runtime-adjacent release names from it and verifies that
both public Skills, the current changelog section, tagged release references,
and the evergreen source-install path stay aligned.
"""

from __future__ import annotations

import os
import hashlib
import stat
import re
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

if __package__:
    from .release_artifacts import (
        ArtifactError, MAX_TOTAL, ReleaseSource, capture_release_source, read_stable,
        verify_sdist, verify_skill, verify_wheel,
    )
else:
    from release_artifacts import (  # type: ignore[import-not-found,no-redef]
        ArtifactError, MAX_TOTAL, ReleaseSource, capture_release_source, read_stable,
        verify_sdist, verify_skill, verify_wheel,
    )


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_ASSET_BASENAME = "gemini-web-mcp-skill"
ASSIST_SKILL_ASSET_BASENAME = "gemini-assist-skill"
CANONICAL_GIT_SOURCE = "git+https://github.com/Luckycat133/gemini-web-mcp@main"
PROJECT_LICENSE_EXPRESSION = "AGPL-3.0-only"
PROJECT_LICENSE_FILENAME = "LICENSE"

_STABLE_SEMVER = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
_PRODUCT_VERSION_PATTERNS = (
    re.compile(
        r"Gemini(?: Web)? MCP(?: Server)?[^\n`]*?\(?v(?P<version>[0-9]+\.[0-9]+(?:\.[0-9]+)?)\)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:主要功能|智能错误处理|工具组配置)\s*\(v(?P<version>[0-9]+\.[0-9]+(?:\.[0-9]+)?)"
    ),
    re.compile(r"\bv(?P<version>[0-9]+\.[0-9]+(?:\.[0-9]+)?)\s*(?:新增|支持)"),
)
_RUNTIME_RELEASE_LITERAL = re.compile(
    r"(?:\b版本\s*:\s*|\(v)(?P<version>[0-9]+\.[0-9]+(?:\.[0-9]+)?)"
)
_WHEEL_URL = re.compile(
    r"https://github\.com/Luckycat133/gemini-web-mcp/releases/download/"
    r"v(?P<tag_version>[^/\s]+)/gemini_mcp_server-(?P<wheel_version>[^/\s]+)-py3-none-any\.whl"
)
_PUBLIC_SOURCE_INSTALL_PATHS = (
    Path("README.md"),
    Path("README.zh-CN.md"),
    Path("docs/quickstart.md"),
    Path("docs/launch-kit.md"),
    Path("docs/client-examples.md"),
    Path("examples/clients/codex.config.toml"),
    Path("examples/clients/codex.account.config.toml"),
    Path("examples/clients/claude-desktop.json"),
    Path("examples/clients/claude-code.mcp.json"),
    Path("examples/clients/vscode.mcp.json"),
)
_RUNTIME_VERSION_FILES = (
    Path("src/__init__.py"),
    Path("src/server.py"),
    Path("src/skill_server.py"),
)
_SKILL_VERSION_FILES = (
    Path(".agents/skills/gemini-web-mcp/SKILL.md"),
    Path(".agents/skills/gemini-web-mcp-development/SKILL.md"),
    Path(".agents/skills/gemini-assist/SKILL.md"),
)
_SKILL_VERSION = re.compile(
    r'^  version:\s*["\']?(?P<version>[0-9]+\.[0-9]+\.[0-9]+)["\']?\s*$',
    re.MULTILINE,
)
_CHANGELOG_PATH = Path("docs/changelog.md")
_CHANGELOG_SECTION_HEADING = re.compile(r"[ ]{0,3}##[ \t]+(?P<title>\S.*?)(?:[ \t]+#+)?[ \t]*")
_CHANGELOG_RELEASE_HEADING = re.compile(
    rf"\[(?P<version>{_STABLE_SEMVER.pattern})\] - (?P<date>[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})"
)
_CHANGELOG_VERSION_PREFIX = re.compile(r"\[v?[0-9]")
_CHANGELOG_BULLET = re.compile(r"^[ ]{0,3}[-*+][ \t]+\S")
_CHANGELOG_FENCE = re.compile(r"^[ ]{0,3}(?P<marker>`{3,}|~{3,})(?P<suffix>.*)")


class ReleaseMetadataError(ValueError):
    """Release metadata or an artifact disagrees with the project version."""


@dataclass(frozen=True, slots=True)
class ReleaseMetadata:
    """Version-derived names used by packaging and release automation."""

    project_name: str
    version: str
    distribution_basename: str
    tag: str
    wheel_filename: str
    sdist_filename: str
    skill_filename: str
    assist_skill_filename: str


def load_release_metadata(project_root: Path = PROJECT_ROOT) -> ReleaseMetadata:
    """Read the authoritative project name and version from ``pyproject.toml``."""

    with (project_root / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]

    name = str(project["name"])
    version = str(project["version"])
    if _STABLE_SEMVER.fullmatch(version) is None:
        raise ReleaseMetadataError(f"Project version must be stable SemVer (X.Y.Z), got {version!r}")

    if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name) is None:
        raise ReleaseMetadataError("Project name is not a canonical safe distribution name")
    distribution_basename = re.sub(r"[-_.]+", "_", name).lower()
    return ReleaseMetadata(
        project_name=name,
        version=version,
        distribution_basename=distribution_basename,
        tag=f"v{version}",
        wheel_filename=f"{distribution_basename}-{version}-py3-none-any.whl",
        sdist_filename=f"{distribution_basename}-{version}.tar.gz",
        skill_filename=f"{SKILL_ASSET_BASENAME}-{version}.zip",
        assist_skill_filename=f"{ASSIST_SKILL_ASSET_BASENAME}-{version}.zip",
    )


def release_tag_from_environment(environment: Mapping[str, str] | None = None) -> str | None:
    """Return a tag only when the environment represents a tag build."""

    values = os.environ if environment is None else environment
    ref = values.get("GITHUB_REF", "")
    if ref.startswith("refs/tags/"):
        return ref.removeprefix("refs/tags/")
    if values.get("GITHUB_REF_TYPE") == "tag":
        return values.get("GITHUB_REF_NAME") or None
    return None


def validate_release_tag(tag: str, metadata: ReleaseMetadata) -> None:
    """Reject a release tag that is not derived from the project version."""

    if tag != metadata.tag:
        raise ReleaseMetadataError(
            f"Release tag {tag!r} does not match pyproject.toml version {metadata.version!r}; "
            f"expected {metadata.tag!r}"
        )


def find_product_version_errors(path: Path, text: str, expected_version: str) -> list[str]:
    """Find stale product-version language while ignoring dependency/schema versions."""

    errors: list[str] = []
    for pattern in _PRODUCT_VERSION_PATTERNS:
        for match in pattern.finditer(text):
            observed = match.group("version")
            if observed != expected_version:
                line = text.count("\n", 0, match.start()) + 1
                errors.append(f"{path.as_posix()}:{line}: product version v{observed} != v{expected_version}")
    return errors


def _changelog_content_lines(changelog: str) -> Iterator[str]:
    fence = ""
    comment = False
    for line in changelog.splitlines():
        if not fence and (comment or line.lstrip().startswith("<!--")):
            comment = "-->" not in line
            continue
        marker = _CHANGELOG_FENCE.match(line)
        if marker:
            observed = marker.group("marker")
            if not fence:
                fence = observed
            elif observed.startswith(fence) and not marker.group("suffix").strip():
                fence = ""
        elif not fence:
            yield line


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _changelog_version_errors(
    changelog: str, version: str, *, require_dated_release: bool
) -> list[str]:
    lines = list(_changelog_content_lines(changelog))
    headings = [
        (index, match.group("title"))
        for index, line in enumerate(lines)
        if (match := _CHANGELOG_SECTION_HEADING.fullmatch(line))
    ]
    errors: list[str] = []
    releases: list[str] = []
    previous_date = None
    for _, title in headings:
        if _CHANGELOG_VERSION_PREFIX.match(title) is None:
            continue
        release = _CHANGELOG_RELEASE_HEADING.fullmatch(title)
        if release is None:
            errors.append(f"{_CHANGELOG_PATH}: invalid release heading {title!r}, expected [X.Y.Z] - YYYY-MM-DD")
            continue
        observed = release.group("version")
        try:
            observed_date = date.fromisoformat(release.group("date"))
        except ValueError:
            errors.append(f"{_CHANGELOG_PATH}: invalid release date in {title!r}")
            continue
        if observed in releases:
            errors.append(f"{_CHANGELOG_PATH}: duplicate release section {observed!r}")
        if releases and _version_key(observed) > _version_key(releases[-1]):
            errors.append(f"{_CHANGELOG_PATH}: release versions must be newest first")
        if previous_date is not None and observed_date > previous_date:
            errors.append(f"{_CHANGELOG_PATH}: dated release sections must be newest first")
        releases.append(observed)
        previous_date = observed_date

    latest = releases[0] if releases else None
    if latest is None:
        if not errors:
            errors.append(f"{_CHANGELOG_PATH}: no dated [X.Y.Z] release section was found")
    elif latest != version:
        if require_dated_release or _version_key(latest) > _version_key(version):
            errors.append(f"{_CHANGELOG_PATH}: current release section {latest!r} != {version!r}")
        elif headings[0][1] != "[Unreleased]" or not any(
            _CHANGELOG_BULLET.match(line) for line in lines[headings[0][0] + 1 : headings[1][0]]
        ):
            errors.append(f"{_CHANGELOG_PATH}: development version {version!r} needs a leading [Unreleased] with entries")
    return errors


def repository_version_errors(
    project_root: Path = PROJECT_ROOT,
    metadata: ReleaseMetadata | None = None,
    *,
    require_dated_release: bool = False,
) -> list[str]:
    """Return all known repository version drift without mutating the checkout."""

    release = metadata or load_release_metadata(project_root)
    errors: list[str] = []

    for relative_path in _SKILL_VERSION_FILES:
        absolute_path = project_root / relative_path
        if not absolute_path.is_file():
            errors.append(f"{relative_path.as_posix()}: required Skill version consumer is missing")
            continue
        text = absolute_path.read_text(encoding="utf-8")
        frontmatter_end = text.find("\n---\n", 4) if text.startswith("---\n") else -1
        if frontmatter_end < 0:
            errors.append(f"{relative_path.as_posix()}: valid YAML frontmatter is required")
            continue
        matches = list(_SKILL_VERSION.finditer(text[4:frontmatter_end]))
        if len(matches) != 1:
            errors.append(
                f"{relative_path.as_posix()}: expected one metadata.version, found {len(matches)}"
            )
            continue
        observed = matches[0].group("version")
        if observed != release.version:
            errors.append(
                f"{relative_path.as_posix()}: Skill version {observed!r} != {release.version!r}"
            )

    changelog_path = project_root / _CHANGELOG_PATH
    if not changelog_path.is_file():
        errors.append(f"{_CHANGELOG_PATH.as_posix()}: required changelog is missing")
    else:
        errors.extend(_changelog_version_errors(
            changelog_path.read_text(encoding="utf-8"), release.version, require_dated_release=require_dated_release,
        ))

    markdown_paths = [project_root / "README.md", project_root / "README.zh-CN.md"]
    markdown_paths.extend(sorted((project_root / "docs").rglob("*.md")))
    for absolute_path in markdown_paths:
        relative_path = absolute_path.relative_to(project_root)
        if relative_path == Path("docs/changelog.md") or not absolute_path.is_file():
            continue
        text = absolute_path.read_text(encoding="utf-8")
        errors.extend(find_product_version_errors(relative_path, text, release.version))

    for relative_path in _RUNTIME_VERSION_FILES:
        absolute_path = project_root / relative_path
        if not absolute_path.is_file():
            errors.append(f"{relative_path.as_posix()}: required runtime version consumer is missing")
            continue
        text = absolute_path.read_text(encoding="utf-8")
        for match in _RUNTIME_RELEASE_LITERAL.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            errors.append(
                f"{relative_path.as_posix()}:{line}: runtime release literal v{match.group('version')} is forbidden"
            )

    init_path = project_root / "src/__init__.py"
    if init_path.is_file():
        init_source = init_path.read_text(encoding="utf-8")
        if "from importlib.metadata import PackageNotFoundError, version" not in init_source:
            errors.append("src/__init__.py: runtime version must come from importlib.metadata")
        if re.search(r"__version__\s*=\s*['\"]v?[0-9]+\.[0-9]+", init_source):
            errors.append("src/__init__.py: __version__ must not be a persisted release literal")

    for relative_path in (Path("src/server.py"), Path("src/skill_server.py")):
        absolute_path = project_root / relative_path
        if not absolute_path.is_file():
            continue
        source = absolute_path.read_text(encoding="utf-8")
        if "{__version__}" not in source:
            errors.append(f"{relative_path.as_posix()}: banner must interpolate package __version__")

    version_reference_paths = [project_root / "README.md", project_root / "README.zh-CN.md"]
    version_reference_paths.extend(sorted((project_root / "docs").rglob("*.md")))
    version_reference_paths.extend(sorted((project_root / "examples" / "clients").glob("*")))
    for absolute_path in version_reference_paths:
        if not absolute_path.is_file():
            continue
        relative_path = absolute_path.relative_to(project_root)
        if relative_path == Path("docs/changelog.md"):
            continue
        text = absolute_path.read_text(encoding="utf-8")
        for match in _WHEEL_URL.finditer(text):
            tag_version = match.group("tag_version")
            wheel_version = match.group("wheel_version")
            if tag_version != release.version or wheel_version != release.version:
                line = text.count("\n", 0, match.start()) + 1
                errors.append(
                    f"{relative_path.as_posix()}:{line}: wheel URL versions "
                    f"tag={tag_version!r}, wheel={wheel_version!r}, expected={release.version!r}"
                )

    for relative_path in _PUBLIC_SOURCE_INSTALL_PATHS:
        absolute_path = project_root / relative_path
        if not absolute_path.is_file():
            errors.append(f"{relative_path.as_posix()}: required public onboarding surface is missing")
            continue
        text = absolute_path.read_text(encoding="utf-8")
        if CANONICAL_GIT_SOURCE not in text:
            errors.append(
                f"{relative_path.as_posix()}: canonical source install {CANONICAL_GIT_SOURCE!r} is missing"
            )

    return errors


def require_repository_version_consistency(
    project_root: Path = PROJECT_ROOT,
    metadata: ReleaseMetadata | None = None,
    *,
    require_dated_release: bool = False,
) -> None:
    """Raise one actionable error when repository version consumers drift."""

    errors = repository_version_errors(project_root, metadata, require_dated_release=require_dated_release)
    if errors:
        details = "\n".join(f"- {error}" for error in errors)
        raise ReleaseMetadataError(f"Version consistency check failed:\n{details}")


def _inspect_release_artifacts(
    outdir: Path, metadata: ReleaseMetadata, *, require_python: bool,
    project_root: Path, source: ReleaseSource | None,
) -> tuple[list[str], dict[str, str]]:
    """Inspect the exact output membership and derive SHA-256 from verified bytes."""
    requested = Path(os.path.abspath(outdir))
    # Canonicalize an explicitly chosen parent (e.g. macOS /tmp) without
    # resolving a final symlink into an unrequested output directory.
    outdir = requested.parent.resolve() / requested.name
    expected_all = set(expected_release_artifacts(metadata))
    required = {metadata.skill_filename, metadata.assist_skill_filename}
    python_assets = {metadata.wheel_filename, metadata.sdist_filename}
    if require_python:
        required.update(python_assets)
    if any(Path(name).name != name or name in {"", ".", ".."} or "\\" in name for name in expected_all):
        return ["Release asset names are not canonical"], {}
    try:
        if not os.path.lexists(outdir):
            return [f"{outdir}: missing release artifact {name}" for name in sorted(required)], {}
        info = outdir.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or outdir.resolve() != outdir.absolute():
            return [f"{outdir}: release output directory is aliased or not an ordinary directory"], {}
        entries = {path.name: path for path in outdir.iterdir()}
    except (OSError, RuntimeError):
        return [f"{outdir}: release output directory could not be enumerated"], {}
    if not require_python and entries.keys() & python_assets:
        required.update(python_assets)
    errors = [f"{outdir}: missing release artifact {name}" for name in sorted(required - entries.keys())]
    known_asset = re.compile(
        r"(?:gemini_mcp_server-.+\.(?:whl|tar\.gz)|gemini-web-mcp-skill-.+\.zip|gemini-assist-skill-.+\.zip)"
    )
    for name in sorted(entries.keys() - expected_all):
        label = "stale or mismatched release artifact" if known_asset.fullmatch(name) else "unexpected release directory entry"
        errors.append(f"{outdir}: {label} {name}")
    try:
        inputs = source if source is not None else capture_release_source(project_root)
        if inputs.project["name"] != metadata.project_name or inputs.project["version"] != metadata.version:
            return [*errors, "Captured project metadata does not identify the requested release"], {}
    except (ArtifactError, OSError, ValueError, KeyError) as exc:
        return [*errors, f"Release source could not be verified: {exc}"], {}
    digests: dict[str, str] = {}
    for name in sorted(required & entries.keys()):
        try:
            data = read_stable(entries[name], limit=MAX_TOTAL)
            if name == metadata.wheel_filename:
                verify_wheel(data, inputs, metadata)
            elif name == metadata.sdist_filename:
                verify_sdist(data, inputs, metadata)
            else:
                skill = "gemini-web-mcp" if name == metadata.skill_filename else "gemini-assist"
                verify_skill(data, inputs, skill)
            digests[name] = hashlib.sha256(data).hexdigest()
        except (ArtifactError, OSError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
    # All names are re-observed after inspection. Never promote a partial or
    # concurrently modified output directory to verified release evidence.
    try:
        after = outdir.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns,
        ) or {path.name for path in outdir.iterdir()} != set(entries):
            errors.append(f"{outdir}: release output changed during verification")
        for name, digest in digests.items():
            if hashlib.sha256(read_stable(entries[name], limit=MAX_TOTAL)).hexdigest() != digest:
                errors.append(f"{name}: release bytes changed during verification")
        if source is None and capture_release_source(project_root).files != inputs.files:
            errors.append("Release source changed during verification")
    except (ArtifactError, OSError, ValueError):
        errors.append(f"{outdir}: release output could not be read back")
    return errors, digests


def release_artifact_errors(
    outdir: Path, metadata: ReleaseMetadata, *, require_python: bool = True,
    project_root: Path = PROJECT_ROOT, source: ReleaseSource | None = None,
) -> list[str]:
    """Validate the exact release assets, source closure and generated metadata."""
    return _inspect_release_artifacts(
        outdir, metadata, require_python=require_python, project_root=project_root, source=source,
    )[0]


def require_release_artifacts(
    outdir: Path, metadata: ReleaseMetadata, *, require_python: bool = True,
    project_root: Path = PROJECT_ROOT, source: ReleaseSource | None = None,
) -> dict[str, str]:
    """Return the exact verified asset digests, or raise without a success receipt."""
    errors, digests = _inspect_release_artifacts(
        outdir, metadata, require_python=require_python, project_root=project_root, source=source,
    )
    if errors:
        details = "\n".join(f"- {error}" for error in errors)
        raise ReleaseMetadataError(f"Release artifact check failed:\n{details}")
    return digests


def expected_release_artifacts(metadata: ReleaseMetadata) -> Sequence[str]:
    """Return deterministic release asset names for display and tests."""

    return (
        metadata.wheel_filename,
        metadata.sdist_filename,
        metadata.skill_filename,
        metadata.assist_skill_filename,
    )
