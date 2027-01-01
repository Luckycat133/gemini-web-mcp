"""Bounded verification of the project's public wheel, sdist and Skills.

Archives are inspected without extraction. Source bytes and the generated
metadata shape are independently derived from the selected project checkout.
No third-party package is needed by the publish-side verifier.
"""

from __future__ import annotations

import base64
import configparser
import csv
import gzip
import hashlib
import io
import os
import re
import stat
import struct
import tarfile
import tomllib
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path, PurePosixPath
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .release_metadata import ReleaseMetadata


class ArtifactError(ValueError):
    """A release source, archive or generated record cannot be verified."""


MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_MEMBERS = 20000
SKILL_NAMES = ("gemini-web-mcp", "gemini-assist")
SOURCE_SKILLS = (*SKILL_NAMES, "gemini-web-mcp-development")
TOP_FILES = (
    "LICENSE", "MANIFEST.in", "README.md", "README.zh-CN.md", "pyproject.toml",
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore", ".env.example",
    "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "uv.lock",
)
TREES = {
    "src": {".py", ".json", ".js"},
    "tests": {".py", ".json"},
    "docs": {".md", ".json", ".svg"},
    "scripts": {".py"},
    "compatibility": {".json"},
    "evaluations": {".xml"},
    "examples": {".json", ".toml"},
    ".github": {".yml", ".yaml", ".md"},
}
SKILL_SUFFIXES = {".md", ".yaml", ".yml", ".json", ".txt", ".py", ".sh", ".svg", ".png", ".jpg", ".jpeg", ".webp"}
PRIVATE_NAMES = {".env", "cookies.json", "prompts.json", "gemini-web-live-canary.json"}


def identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_nlink, info.st_mtime_ns, info.st_ctime_ns)


def read_stable(path: Path, *, limit: int = MAX_FILE) -> bytes:
    """Read one ordinary, unaliased file, checking path and descriptor identity."""
    try:
        first = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(first.st_mode) or first.st_nlink != 1 or first.st_size > limit
                or path.resolve(strict=True) != path.absolute()):
            raise ArtifactError(f"{path.name}: source or release file is aliased, special or oversized")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if identity(before) != identity(first):
                raise ArtifactError(f"{path.name}: file changed before reading")
            data = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
        if (len(data) != first.st_size or identity(before) != identity(after)
                or identity(after) != identity(path.stat(follow_symlinks=False))
                or path.resolve(strict=True) != path.absolute()):
            raise ArtifactError(f"{path.name}: file changed while reading")
        return data
    except ArtifactError:
        raise
    except (OSError, RuntimeError):
        raise ArtifactError(f"{path.name}: could not read ordinary file evidence") from None


def _member_name(raw: str, directory: bool = False) -> str:
    name = raw.removesuffix("/") if directory else raw
    if (not name or name.startswith("/") or "\\" in name or ":" in name or
            any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in name.split("/"))
            or PurePosixPath(name).as_posix() != name):
        raise ArtifactError("archive contains a noncanonical member path")
    return name


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _register_member(raw: str, directory: bool, seen: set[str], dirs: set[str]) -> str:
    name = _member_name(raw, directory)
    folded = _fold(name)
    if folded in seen:
        raise ArtifactError("archive contains duplicate or case-aliased members")
    if len(seen) >= MAX_MEMBERS:
        raise ArtifactError("archive contains too many members")
    seen.add(folded)
    if directory:
        dirs.add(name)
    return name


def _check_tree(files: dict[str, bytes], dirs: set[str]) -> None:
    parents = {parent.as_posix() for name in files for parent in PurePosixPath(name).parents if parent.as_posix() != "."}
    if files.keys() & parents or not dirs <= parents:
        raise ArtifactError("archive has conflicting paths or unexpected empty directories")
    aliases: dict[str, str] = {}
    for name in sorted(files.keys() | parents):
        folded = _fold(name)
        if folded in aliases and aliases[folded] != name:
            raise ArtifactError("archive contains case-aliased path components")
        aliases[folded] = name


def _walk_files(root: Path, suffixes: set[str], *, skill: bool = False) -> dict[str, bytes]:
    if not root.is_dir() or root.is_symlink() or root.resolve() != root.absolute():
        raise ArtifactError(f"{root.name}: required source tree is missing or aliased")
    result: dict[str, bytes] = {}
    total = 0

    def walk_error(_error: OSError) -> None:
        raise ArtifactError(f"{root.name}: could not enumerate source tree")

    for directory, children, files in os.walk(root, followlinks=False, onerror=walk_error):
        base = Path(directory)
        for child in list(children):
            path = base / child
            if child == "__pycache__":
                children.remove(child)
                continue
            if path.is_symlink() or child.startswith("."):
                raise ArtifactError(f"{root.name}: unexpected aliased or hidden source directory")
        for filename in files:
            path = base / filename
            if filename == ".DS_Store" or path.suffix in {".pyc", ".pyo"}:
                continue
            if filename in PRIVATE_NAMES or (skill and filename.startswith(".")):
                raise ArtifactError(f"{root.name}: local/private file is not a release input")
            if path.is_symlink():
                raise ArtifactError(f"{root.name}: aliased source file is not a release input")
            if path.suffix not in suffixes:
                if skill:
                    raise ArtifactError(f"{root.name}: unsupported public Skill file")
                continue
            relative = _member_name(path.relative_to(root).as_posix())
            data = read_stable(path)
            total += len(data)
            if total > MAX_TOTAL or len(result) >= MAX_MEMBERS:
                raise ArtifactError(f"{root.name}: source tree exceeds verification budget")
            result[relative] = data
    _check_tree(result, set())
    return result


@dataclass(frozen=True)
class ReleaseSource:
    files: dict[str, bytes]

    @property
    def project(self) -> dict[str, Any]:
        project = tomllib.loads(self.files["pyproject.toml"].decode("utf-8"))["project"]
        if not isinstance(project, dict):
            raise ArtifactError("invalid project metadata")
        return project

    @property
    def runtime_files(self) -> dict[str, bytes]:
        return {name: body for name, body in self.files.items() if name.startswith("src/")}

    def skill_files(self, skill_name: str) -> dict[str, bytes]:
        prefix = f".agents/skills/{skill_name}/"
        return {f"{skill_name}/{name.removeprefix(prefix)}": body
                for name, body in self.files.items() if name.startswith(prefix)}

    def write(self, destination: Path) -> None:
        for name, body in self.files.items():
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as handle:
                handle.write(body)


def capture_release_source(project_root: Path) -> ReleaseSource:
    root = project_root.resolve(strict=True)
    files = {name: read_stable(root / name) for name in TOP_FILES}
    for directory, suffixes in TREES.items():
        for name, body in _walk_files(root / directory, suffixes).items():
            # The package data rules are explicit; other JSON/JS in src is
            # not silently added to the release archive.
            if directory == "src" and not name.endswith(".py") and not name.startswith("data/"):
                raise ArtifactError("src: undeclared runtime data file")
            if directory == "docs" and name.endswith(".svg") and not name.startswith("assets/"):
                continue
            files[f"{directory}/{name}"] = body
    for skill in SOURCE_SKILLS:
        prefix = f".agents/skills/{skill}"
        tree = _walk_files(root / prefix, SKILL_SUFFIXES, skill=True)
        if not {"SKILL.md", "agents/openai.yaml"} <= tree.keys():
            raise ArtifactError(f"{skill}: required public Skill files are missing")
        files.update({f"{prefix}/{name}": body for name, body in tree.items()})
    if not {"src/__init__.py", "src/data/prompts_default.json", "src/data/native_media_browser.js"} <= files.keys():
        raise ArtifactError("required runtime source/data files are missing")
    if len(files) > MAX_MEMBERS or sum(map(len, files.values())) > MAX_TOTAL:
        raise ArtifactError("public release source exceeds verification budget")
    _check_tree(files, set())
    return ReleaseSource(files)


def _zip_members(data: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    seen: set[str] = set()
    total = 0
    try:
        # These project-produced archives are ordinary single-disk,
        # seekable ZIPs. Bound the central count before ZipFile allocates
        # entries, and reject prepended/appended or comment payloads.
        if len(data) < 22:
            raise ArtifactError("ZIP has no complete end record")
        signature, disk, first_disk, disk_count, count, size, central, comment = struct.unpack_from(
            "<4s4H2LH", data, len(data) - 22,
        )
        if (signature != b"PK\x05\x06" or disk or first_disk or disk_count != count
                or comment or count > MAX_MEMBERS or central + size != len(data) - 22):
            raise ArtifactError("ZIP has unverified prefixes, suffixes, comments or directory bounds")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = sorted(archive.infolist(), key=lambda entry: entry.header_offset)
            if len(entries) != count:
                raise ArtifactError("ZIP directory member count differs from its end record")
            offset = 0
            for entry in entries:
                directory = entry.is_dir()
                name = _register_member(entry.orig_filename, directory, seen, dirs)
                file_type = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
                if (directory and file_type not in {0, stat.S_IFDIR}) or (
                    not directory and file_type not in {0, stat.S_IFREG}
                ):
                    raise ArtifactError("ZIP contains an aliased or special member")
                total += entry.file_size
                if entry.file_size > MAX_FILE or total > MAX_TOTAL or (directory and entry.file_size):
                    raise ArtifactError("ZIP exceeds verification budget or has malformed directory data")
                if (entry.header_offset != offset or entry.extra or entry.comment or entry.flag_bits & ~0x800
                        or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                    raise ArtifactError("ZIP contains unverified local offsets, metadata or compression")
                local = struct.unpack_from("<4s5H3L2H", data, offset)
                magic, _, flags, compression, _, _, crc, packed, expanded, name_len, extra_len = local
                start = offset + 30
                content_start = start + name_len + extra_len
                offset = content_start + packed
                if (magic != b"PK\x03\x04" or flags != entry.flag_bits or compression != entry.compress_type
                        or crc != entry.CRC or packed != entry.compress_size or expanded != entry.file_size
                        or extra_len or offset > central
                        or data[start:start + name_len].decode("utf-8" if flags & 0x800 else "cp437") != entry.orig_filename):
                    raise ArtifactError("ZIP local and central member headers disagree")
                # Validate compressed stream termination as well as the ZIP
                # reader's CRC; ignored trailing compressed bytes are not part
                # of a verified member.
                packed_data = data[content_start:offset]
                if compression == zipfile.ZIP_DEFLATED:
                    decoder = zlib.decompressobj(-15)
                    body = decoder.decompress(packed_data, entry.file_size + 1)
                    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                        raise ArtifactError("ZIP member compression contains unverified trailing data")
                else:
                    body = packed_data
                with archive.open(entry) as handle:
                    checked = handle.read(entry.file_size + 1)
                if len(body) != entry.file_size or body != checked:
                    raise ArtifactError("ZIP member body length or CRC evidence differs")
                if not directory:
                    files[name] = body
            if offset != central:
                raise ArtifactError("ZIP contains unreferenced local content")
    except ArtifactError:
        raise
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, NotImplementedError, struct.error, zlib.error):
        raise ArtifactError("ZIP could not be read and verified") from None
    _check_tree(files, dirs)
    return files


def _tar_members(data: bytes, expected_root: str) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    seen: set[str] = set()
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as compressed:
            raw = compressed.read(MAX_TOTAL + MAX_MEMBERS * 2048 + 1)
        if len(raw) > MAX_TOTAL + MAX_MEMBERS * 2048:
            raise ArtifactError("source archive exceeds expanded verification budget")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for entry in archive:
                name = _register_member(entry.name, entry.isdir(), seen, dirs)
                if name == expected_root and entry.isdir():
                    continue
                if not name.startswith(expected_root + "/"):
                    raise ArtifactError("source archive contains another distribution root")
                if entry.isdir():
                    if entry.size:
                        raise ArtifactError("source archive contains malformed directory data")
                    continue
                if not entry.isfile() or entry.issparse():
                    raise ArtifactError("source archive contains an aliased or special member")
                total += entry.size
                if entry.size > MAX_FILE or total > MAX_TOTAL:
                    raise ArtifactError("source archive member exceeds verification budget")
                handle = archive.extractfile(entry)
                if handle is None:
                    raise ArtifactError("source archive member is unreadable")
                with handle:
                    body = handle.read(entry.size + 1)
                if len(body) != entry.size:
                    raise ArtifactError("source archive member length differs from its header")
                files[name] = body
            # Normal tar padding is zero. Reject unexpected content after the
            # last parsed member rather than authenticating ignored bytes.
            if any(raw[archive.offset:]):
                raise ArtifactError("source archive contains unparsed trailing content")
    except ArtifactError:
        raise
    except (OSError, EOFError, ValueError, tarfile.TarError):
        raise ArtifactError("source archive could not be read and verified") from None
    _check_tree(files, dirs)
    return {name.removeprefix(expected_root + "/"): body for name, body in files.items()}


def _member_set(observed: dict[str, bytes], expected: set[str], label: str) -> None:
    missing = sorted(expected - observed.keys())
    unexpected = sorted(observed.keys() - expected)
    if missing or unexpected:
        # Do not print unexpected archive paths (arbitrary untrusted strings).
        detail = f"missing {', '.join(missing[:4])}" if missing else ""
        if unexpected:
            detail += f"; {len(unexpected)} unexpected member(s)"
        raise ArtifactError(f"{label}: member set differs ({detail})")


def _compare_source(observed: dict[str, bytes], expected: dict[str, bytes], label: str) -> None:
    for name, body in expected.items():
        if observed.get(name) != body:
            raise ArtifactError(f"{label}: {name} differs from repository source")


_REQUIREMENT = re.compile(r"(?P<name>[a-zA-Z0-9][a-zA-Z0-9._-]*)(?P<specs>(?:(?:[<>=!~]{1,2})[0-9A-Za-z.*+!_-]+,?)*)")
_EXTRA = re.compile(r"""extra\s*==\s*["'](?P<name>[a-zA-Z0-9_-]+)["']""")


def _requirement(value: str, extra: str | None = None) -> tuple[str, tuple[str, ...], str | None]:
    raw, separator, marker = value.partition(";")
    match = _REQUIREMENT.fullmatch("".join(raw.split()))
    if not match:
        raise ArtifactError("unsupported project requirement syntax in release evidence")
    if separator:
        extra_match = _EXTRA.fullmatch(marker.strip())
        if extra_match is None or extra is not None:
            raise ArtifactError("unrecognized dependency marker in release evidence")
        extra = extra_match.group("name")
    return (re.sub(r"[-_.]+", "-", match.group("name")).lower(),
            tuple(sorted(filter(None, match.group("specs").split(",")))), extra)


def _requirements(project: dict[str, Any]) -> list[tuple[str, tuple[str, ...], str | None]]:
    result = [_requirement(requirement) for requirement in project["dependencies"]]
    for extra, requirements in project.get("optional-dependencies", {}).items():
        result.extend(_requirement(requirement, extra) for requirement in requirements)
    return result


def _metadata(body: bytes, source: ReleaseSource, metadata: ReleaseMetadata, label: str) -> None:
    try:
        message = Parser().parsestr(body.decode("utf-8"))
        project = source.project
        expected = {
            "Metadata-Version": "2.4", "Name": metadata.project_name, "Version": metadata.version,
            "License-Expression": "AGPL-3.0-only", "License-File": "LICENSE",
            "Summary": project["description"], "Requires-Python": project["requires-python"],
            "Description-Content-Type": "text/markdown",
        }
        for field, value in expected.items():
            if message.get_all(field, []) != [value]:
                raise ArtifactError(f"{label}: {field} does not match repository metadata")
        extras = message.get_all("Provides-Extra", [])
        if sorted(extras) != sorted(project.get("optional-dependencies", {})):
            raise ArtifactError(f"{label}: optional dependency groups differ")
        declared = sorted(_requirements(project), key=repr)
        actual = sorted((_requirement(item) for item in message.get_all("Requires-Dist", [])), key=repr)
        if actual != declared:
            raise ArtifactError(f"{label}: dependency requirements differ from pyproject.toml")
        if message.get_payload() != source.files["README.md"].decode("utf-8"):
            raise ArtifactError(f"{label}: package description differs from README.md")
    except ArtifactError:
        raise
    except (UnicodeError, TypeError, ValueError, KeyError):
        raise ArtifactError(f"{label}: metadata could not be verified") from None


class _CaseSensitiveConfig(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _config(body: bytes) -> configparser.ConfigParser:
    parser = _CaseSensitiveConfig(interpolation=None, strict=True)
    try:
        parser.read_string(body.decode("utf-8"))
    except (configparser.Error, UnicodeError):
        raise ArtifactError("generated configuration is malformed") from None
    if parser.defaults():
        raise ArtifactError("generated configuration contains unexpected defaults")
    return parser


def _entry_points(body: bytes, source: ReleaseSource) -> None:
    parser = _config(body)
    if parser.sections() != ["console_scripts"] or dict(parser["console_scripts"]) != source.project["scripts"]:
        raise ArtifactError("console entrypoints differ from pyproject.toml")


def _record(body: bytes, files: dict[str, bytes], record_name: str) -> None:
    seen: set[str] = set()
    try:
        for row in csv.reader(io.StringIO(body.decode("utf-8"), newline=""), strict=True):
            if len(row) != 3:
                raise ArtifactError("wheel RECORD has a malformed row")
            name, digest, size = row
            if name in seen or name not in files:
                raise ArtifactError("wheel RECORD has duplicate or unrecognized members")
            seen.add(name)
            if name == record_name:
                if digest or size:
                    raise ArtifactError("wheel RECORD self-entry must have empty hash and size")
                continue
            content = files[name]
            expected = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode("ascii").rstrip("=")
            if digest != f"sha256={expected}" or size != str(len(content)):
                raise ArtifactError("wheel RECORD contains an unverified hash or size")
    except (csv.Error, UnicodeError):
        raise ArtifactError("wheel RECORD is malformed") from None
    if seen != files.keys():
        raise ArtifactError("wheel RECORD does not cover every member")


def verify_wheel(data: bytes, source: ReleaseSource, metadata: ReleaseMetadata) -> None:
    files = _zip_members(data)
    prefix = f"{metadata.distribution_basename}-{metadata.version}.dist-info/"
    generated = {prefix + name for name in ("METADATA", "WHEEL", "entry_points.txt", "top_level.txt", "RECORD", "licenses/LICENSE")}
    _member_set(files, set(source.runtime_files) | generated, "wheel")
    _compare_source(files, source.runtime_files | {prefix + "licenses/LICENSE": source.files["LICENSE"]}, "wheel")
    _metadata(files[prefix + "METADATA"], source, metadata, "wheel")
    try:
        wheel = Parser().parsestr(files[prefix + "WHEEL"].decode("utf-8"))
    except UnicodeError:
        raise ArtifactError("wheel header is malformed") from None
    for name, value in {"Wheel-Version": "1.0", "Root-Is-Purelib": "true", "Tag": "py3-none-any"}.items():
        if wheel.get_all(name, []) != [value]:
            raise ArtifactError(f"wheel {name} does not match the pure Python release contract")
    _entry_points(files[prefix + "entry_points.txt"], source)
    if files[prefix + "top_level.txt"] != b"src\n":
        raise ArtifactError("wheel top-level package declaration differs")
    _record(files[prefix + "RECORD"], files, prefix + "RECORD")


def _sdist_requirements(body: bytes, source: ReleaseSource) -> None:
    try:
        current = None
        extras: set[str] = set()
        requirements = []
        for line in body.decode("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1]
                if current in extras:
                    raise ArtifactError("source distribution has duplicate optional dependency groups")
                extras.add(current)
            else:
                requirements.append(_requirement(line, current))
        if (extras != set(source.project.get("optional-dependencies", {}))
                or sorted(requirements, key=repr) != sorted(_requirements(source.project), key=repr)):
            raise ArtifactError("source distribution generated dependencies differ from pyproject.toml")
    except UnicodeError:
        raise ArtifactError("source distribution dependency metadata is malformed") from None


def verify_sdist(data: bytes, source: ReleaseSource, metadata: ReleaseMetadata) -> None:
    root = f"{metadata.distribution_basename}-{metadata.version}"
    files = _tar_members(data, root)
    egg = f"{metadata.distribution_basename}.egg-info/"
    generated = {egg + name for name in ("PKG-INFO", "SOURCES.txt", "dependency_links.txt",
                                         "entry_points.txt", "requires.txt", "top_level.txt")}
    _member_set(files, set(source.files) | generated | {"PKG-INFO", "setup.cfg"}, "sdist")
    _compare_source(files, source.files, "sdist")
    _metadata(files["PKG-INFO"], source, metadata, "sdist")
    if files[egg + "PKG-INFO"] != files["PKG-INFO"]:
        raise ArtifactError("sdist root and egg-info metadata disagree")
    _entry_points(files[egg + "entry_points.txt"], source)
    _sdist_requirements(files[egg + "requires.txt"], source)
    if files[egg + "top_level.txt"] != b"src\n" or files[egg + "dependency_links.txt"].strip():
        raise ArtifactError("sdist contains unexpected package/dependency-link metadata")
    setup = _config(files["setup.cfg"])
    if setup.sections() != ["egg_info"] or dict(setup["egg_info"]) != {"tag_build": "", "tag_date": "0"}:
        raise ArtifactError("sdist contains unexpected generated build configuration")
    try:
        sources = files[egg + "SOURCES.txt"].decode("utf-8").splitlines()
    except UnicodeError:
        raise ArtifactError("sdist source manifest is malformed") from None
    if len(sources) != len(set(sources)) or set(sources) != set(source.files) | generated:
        raise ArtifactError("sdist generated source manifest disagrees with its members")


def verify_skill(data: bytes, source: ReleaseSource, skill_name: str) -> None:
    files = _zip_members(data)
    expected = source.skill_files(skill_name)
    _member_set(files, set(expected), f"{skill_name} Skill")
    _compare_source(files, expected, f"{skill_name} Skill")
