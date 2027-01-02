"""Wheel and source-distribution artifact checks for release_metadata."""

from __future__ import annotations

import re
import tarfile
import zipfile
from collections.abc import Sequence
from email.parser import Parser
from pathlib import Path
from typing import Protocol


class _ReleaseMetaLike(Protocol):
    @property
    def project_name(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def distribution_basename(self) -> str: ...
    @property
    def wheel_filename(self) -> str: ...
    @property
    def sdist_filename(self) -> str: ...
    @property
    def skill_filename(self) -> str: ...
    @property
    def assist_skill_filename(self) -> str: ...


def wheel_metadata_errors(
    wheel_path: Path,
    metadata: _ReleaseMetaLike,
    *,
    project_root: Path,
    license_expression: str,
    license_filename: str,
) -> list[str]:
    errors: list[str] = []
    license_contents: bytes | None = None
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            metadata_files = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata_files) != 1:
                return [f"{wheel_path.name}: expected one .dist-info/METADATA, found {len(metadata_files)}"]
            message = Parser().parsestr(archive.read(metadata_files[0]).decode("utf-8"))
            license_files = [
                name for name in archive.namelist() if name.endswith(f".dist-info/licenses/{license_filename}")
            ]
            if len(license_files) == 1:
                license_contents = archive.read(license_files[0])
            else:
                errors.append(
                    f"{wheel_path.name}: expected one embedded {license_filename}, found {len(license_files)}"
                )
    except (OSError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        return [f"{wheel_path.name}: cannot read wheel metadata: {exc}"]

    if message.get("Name") != metadata.project_name:
        errors.append(f"{wheel_path.name}: wheel Name={message.get('Name')!r}, expected {metadata.project_name!r}")
    if message.get("Version") != metadata.version:
        errors.append(f"{wheel_path.name}: wheel Version={message.get('Version')!r}, expected {metadata.version!r}")
    if message.get("License-Expression") != license_expression:
        errors.append(
            f"{wheel_path.name}: wheel License-Expression={message.get('License-Expression')!r}, "
            f"expected {license_expression!r}"
        )
    license_metadata = message.get_all("License-File", [])
    if license_filename not in license_metadata:
        errors.append(f"{wheel_path.name}: wheel License-File={license_metadata!r}, expected {license_filename!r}")
    expected_license = project_root.joinpath(license_filename).read_bytes()
    if license_contents is not None and license_contents != expected_license:
        errors.append(f"{wheel_path.name}: embedded {license_filename} differs from repository source")
    return errors


def sdist_license_errors(
    sdist_path: Path,
    metadata: _ReleaseMetaLike,
    *,
    project_root: Path,
    license_filename: str,
) -> list[str]:
    expected_member = f"{metadata.distribution_basename}-{metadata.version}/{license_filename}"
    try:
        with tarfile.open(sdist_path, "r:gz") as archive:
            try:
                member = archive.getmember(expected_member)
            except KeyError:
                return [f"{sdist_path.name}: missing {expected_member}"]
            extracted = archive.extractfile(member)
            if extracted is None:
                return [f"{sdist_path.name}: {expected_member} is not a regular file"]
            license_contents = extracted.read()
    except (OSError, tarfile.TarError) as exc:
        return [f"{sdist_path.name}: cannot read source distribution: {exc}"]

    expected_license = project_root.joinpath(license_filename).read_bytes()
    if license_contents != expected_license:
        return [f"{sdist_path.name}: embedded {license_filename} differs from repository source"]
    return []


def collect_release_artifact_errors(
    outdir: Path,
    metadata: _ReleaseMetaLike,
    *,
    require_python: bool = True,
    project_root: Path,
    license_expression: str,
    license_filename: str,
) -> list[str]:
    expected_all = {
        metadata.wheel_filename,
        metadata.sdist_filename,
        metadata.skill_filename,
        metadata.assist_skill_filename,
    }
    required = {metadata.skill_filename, metadata.assist_skill_filename}
    if require_python:
        required.update({metadata.wheel_filename, metadata.sdist_filename})

    files = {path.name: path for path in outdir.iterdir() if path.is_file()} if outdir.is_dir() else {}
    errors = [f"{outdir}: missing release artifact {name}" for name in sorted(required - files.keys())]

    known_asset = re.compile(
        r"(?:gemini_mcp_server-.+\.(?:whl|tar\.gz)|gemini-web-mcp-skill-.+\.zip|gemini-assist-skill-.+\.zip)"
    )
    stale_assets = sorted(name for name in files if known_asset.fullmatch(name) and name not in expected_all)
    errors.extend(f"{outdir}: stale or mismatched release artifact {name}" for name in stale_assets)

    wheel_path = files.get(metadata.wheel_filename)
    if wheel_path is not None:
        errors.extend(
            wheel_metadata_errors(
                wheel_path,
                metadata,
                project_root=project_root,
                license_expression=license_expression,
                license_filename=license_filename,
            )
        )
    sdist_path = files.get(metadata.sdist_filename)
    if sdist_path is not None:
        errors.extend(
            sdist_license_errors(
                sdist_path,
                metadata,
                project_root=project_root,
                license_filename=license_filename,
            )
        )
    return errors


def expected_release_artifacts(metadata: _ReleaseMetaLike) -> Sequence[str]:
    """Return deterministic release asset names for display and tests."""

    return (
        metadata.wheel_filename,
        metadata.sdist_filename,
        metadata.skill_filename,
        metadata.assist_skill_filename,
    )
