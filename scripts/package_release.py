"""Build, verify and publish the exact local versioned release asset set."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path

if __package__:
    from .release_artifacts import ArtifactError, ReleaseSource, capture_release_source, identity, read_stable, MAX_TOTAL
    from .release_metadata import (
        PROJECT_ROOT, ReleaseMetadata, ReleaseMetadataError, expected_release_artifacts,
        load_release_metadata, release_tag_from_environment, require_release_artifacts,
        require_repository_version_consistency, validate_release_tag,
    )
else:
    from release_artifacts import (  # type: ignore[import-not-found,no-redef]
        ArtifactError, ReleaseSource, capture_release_source, identity, read_stable, MAX_TOTAL,
    )
    from release_metadata import (  # type: ignore[import-not-found,no-redef]
        PROJECT_ROOT, ReleaseMetadata, ReleaseMetadataError, expected_release_artifacts,
        load_release_metadata, release_tag_from_environment, require_release_artifacts,
        require_repository_version_consistency, validate_release_tag,
    )


ROOT = PROJECT_ROOT
SKILL_SOURCES = {
    "gemini-web-mcp": ROOT / ".agents" / "skills" / "gemini-web-mcp",
    "gemini-assist": ROOT / ".agents" / "skills" / "gemini-assist",
}


def require_skill_files() -> None:
    capture_release_source(ROOT)


def build_python_distributions(
    outdir: Path, *, source_root: Path | None = None, offline: bool = False,
) -> None:
    """Build from a private source snapshot, never from deletion-prone build caches."""
    if source_root is None:
        with tempfile.TemporaryDirectory(prefix="gemini-release-source-") as directory:
            root = Path(directory)
            capture_release_source(ROOT).write(root)
            build_python_distributions(outdir.resolve(), source_root=root, offline=offline)
        return
    environment = {key: value for key, value in os.environ.items()
                   if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.startswith("GEMINI_")}
    options = ["--no-isolation"] if offline else []
    if offline:
        environment["PIP_NO_INDEX"] = "1"
        environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    subprocess.run([sys.executable, "-m", "build", *options, "--outdir", str(outdir)],
                   cwd=source_root, env=environment, check=True)


def build_skill_zips(outdir: Path, version: str, *, source: ReleaseSource | None = None) -> list[Path]:
    inputs = source if source is not None else capture_release_source(ROOT)
    paths: list[Path] = []
    for name in SKILL_SOURCES:
        path = outdir / f"{name}-skill-{version}.zip"
        with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            for member, body in sorted(inputs.skill_files(name).items()):
                info = zipfile.ZipInfo(member)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, body)
        paths.append(path)
    return paths


def _sync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _directory_id(path: Path) -> tuple[int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path.absolute():
        raise ReleaseMetadataError("Release directory is aliased or unverified")
    return info.st_dev, info.st_ino


@contextmanager
def _output_lock(outdir: Path) -> Iterator[tuple[int, int]]:
    """Serialize cooperating packaging writers; never clear a foreign/stale lock."""
    parent = _directory_id(outdir.parent)
    path = outdir.parent / f".{outdir.name}.gemini-release.lock"
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        raise ReleaseMetadataError("Release output is locked; inspect the prior local build before retrying") from None
    owned = _directory_id(path)
    try:
        yield parent
    finally:
        try:
            if _directory_id(path) == owned:
                path.rmdir()
        except (OSError, ReleaseMetadataError):
            # A stale or replaced lock is evidence, not permission to remove
            # another directory. Do not sweep it or any surrounding paths.
            pass


def _output_snapshot(outdir: Path, metadata: ReleaseMetadata) -> tuple[tuple[int, int] | None, dict[str, tuple[int, ...]]]:
    if not os.path.lexists(outdir):
        return None, {}
    directory = _directory_id(outdir)
    files: dict[str, tuple[int, ...]] = {}
    allowed = set(expected_release_artifacts(metadata))
    for path in outdir.iterdir():
        info = path.stat(follow_symlinks=False)
        if path.name not in allowed or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ReleaseMetadataError("Release output contains foreign, stale or aliased entries; choose a clean output directory")
        files[path.name] = identity(info)
    return directory, files


def _publish(
    stage: Path, outdir: Path, metadata: ReleaseMetadata, source: ReleaseSource,
    expected: tuple[tuple[int, int] | None, dict[str, tuple[int, ...]]],
    parent: tuple[int, int], candidate: dict[str, str], *, require_python: bool,
) -> None:
    if _directory_id(outdir.parent) != parent or _output_snapshot(outdir, metadata) != expected:
        raise ReleaseMetadataError("Release output changed before publication")
    if capture_release_source(ROOT).files != source.files:
        raise ReleaseMetadataError("Release source changed during construction; no output was replaced")
    directory, prior = expected
    if directory is None:
        outdir.mkdir(mode=0o755)
        directory = _directory_id(outdir)
    committed = False
    try:
        for name in sorted(candidate):
            src = stage / name
            target = outdir / name
            with src.open("rb") as handle:
                os.fsync(handle.fileno())
            if _directory_id(outdir) != directory or _directory_id(outdir.parent) != parent:
                raise ReleaseMetadataError("Release output identity changed before publication")
            if name in prior:
                if identity(target.stat(follow_symlinks=False)) != prior[name]:
                    raise ReleaseMetadataError("An existing release asset changed before publication")
                os.replace(src, target)
            else:
                # A competing creation wins; never replace an unobserved file.
                os.link(src, target, follow_symlinks=False)
                committed = True
                src.unlink()
            committed = True
        _sync_directory(outdir)
        _sync_directory(outdir.parent)
        final = require_release_artifacts(outdir, metadata, require_python=require_python, project_root=ROOT)
        if final != candidate or _directory_id(outdir) != directory:
            raise ReleaseMetadataError("Published release differs from the verified candidate")
    except (OSError, ArtifactError, ReleaseMetadataError) as exc:
        if committed:
            raise ReleaseMetadataError(
                "Release publication is unverified; some managed assets may have changed. "
                "Independently reverify the directory before retrying; do not upload it."
            ) from exc
        raise


def package(
    outdir: Path, metadata: ReleaseMetadata, *, skip_python: bool, offline: bool,
    require_dated_release: bool = False,
) -> dict[str, str]:
    """Verify a complete candidate before replacing any existing release asset."""
    requested = Path(os.path.abspath(outdir))
    requested.parent.mkdir(parents=True, exist_ok=True)
    outdir = requested.parent.resolve(strict=True) / requested.name
    with _output_lock(outdir) as parent:
        previous = _output_snapshot(outdir, metadata)
        source = capture_release_source(ROOT)
        with tempfile.TemporaryDirectory(prefix=".gemini-release-stage-", dir=outdir.parent) as directory:
            scratch = Path(directory)
            assets = scratch / "assets"
            assets.mkdir()
            build_root = scratch / "source"
            build_root.mkdir()
            source.write(build_root)
            # Check the actual captured source, not just the checkout read
            # before acquiring the output lock and snapshotting its files.
            require_repository_version_consistency(build_root, metadata, require_dated_release=require_dated_release)
            if skip_python:
                # Preserve the optional Python pair only if independently
                # verified against this very source snapshot.
                python_names = {metadata.wheel_filename, metadata.sdist_filename}
                present = python_names & previous[1].keys()
                if present and present != python_names:
                    raise ReleaseMetadataError("Existing release has an incomplete Python artifact pair")
                for name in present:
                    (assets / name).write_bytes(read_stable(outdir / name, limit=MAX_TOTAL))
            else:
                build_python_distributions(assets, source_root=build_root, offline=offline)
            build_skill_zips(assets, metadata.version, source=source)
            candidate = require_release_artifacts(assets, metadata, require_python=not skip_python,
                                                  project_root=ROOT, source=source)
            _publish(assets, outdir, metadata, source, previous, parent, candidate, require_python=not skip_python)
            return candidate


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", default="dist", help="Directory for wheel, sdist, and skill zips")
    parser.add_argument("--skip-python", action="store_true", help="Only build the standalone skill zips")
    parser.add_argument("--offline", action="store_true", help="Build with the locally installed declared backend; no index")
    parser.add_argument("--tag", help="Release tag to validate (defaults to the tag-build environment, if any)")
    args = parser.parse_args()

    outdir = ROOT / args.outdir
    try:
        metadata = load_release_metadata(ROOT)
        tag = args.tag or release_tag_from_environment(os.environ)
        if tag is not None:
            validate_release_tag(tag, metadata)
        require_repository_version_consistency(ROOT, metadata, require_dated_release=tag is not None)
        digests = package(outdir, metadata, skip_python=args.skip_python, offline=args.offline,
                          require_dated_release=tag is not None)
    except (ReleaseMetadataError, ArtifactError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from exc

    print(f"Built release artifacts in {outdir}:")
    for name in sorted(digests):
        print(f"- {name}")
    print("Standalone skill zips:")
    for filename in (metadata.skill_filename, metadata.assist_skill_filename):
        print(f"- {filename}")


if __name__ == "__main__":
    main()
