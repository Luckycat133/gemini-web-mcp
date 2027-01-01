"""Validate every non-historical release version consumer."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

if __package__:
    from .release_metadata import (
        PROJECT_ROOT,
        ReleaseMetadataError,
        load_release_metadata,
        release_tag_from_environment,
        require_release_artifacts,
        require_repository_version_consistency,
        validate_release_tag,
    )
else:
    from release_metadata import (  # type: ignore[import-not-found,no-redef]
        PROJECT_ROOT,
        ReleaseMetadataError,
        load_release_metadata,
        release_tag_from_environment,
        require_release_artifacts,
        require_repository_version_consistency,
        validate_release_tag,
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseMetadataError("Release digest receipt has duplicate keys")
        result[key] = value
    return result


def check_expected_digests(raw: str, actual: dict[str, str]) -> None:
    try:
        expected = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, TypeError):
        raise ReleaseMetadataError("Release digest receipt is malformed") from None
    if (not isinstance(expected, dict) or any(
            not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in expected.values()) or expected != actual):
        raise ReleaseMetadataError("Release bytes or asset set differ from the verified build receipt")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Release tag to compare with pyproject.toml (vX.Y.Z)")
    parser.add_argument("--artifacts-dir", type=Path, help="Also validate built wheel/sdist/skill asset names")
    parser.add_argument(
        "--skip-python-assets",
        action="store_true",
        help="With --artifacts-dir, require only the standalone skill zips",
    )
    parser.add_argument("--expected-artifact-digests", help="Exact JSON SHA-256 receipt from the verified build")
    outputs = parser.add_mutually_exclusive_group()
    outputs.add_argument("--print-artifact-digests", action="store_true", help="Print only the verified JSON digest receipt")
    outputs.add_argument("--print-artifact-paths", action="store_true", help="Print only the verified asset paths")
    args = parser.parse_args()
    if (args.expected_artifact_digests is not None or args.print_artifact_digests or args.print_artifact_paths) and args.artifacts_dir is None:
        parser.error("Artifact evidence options require --artifacts-dir")

    try:
        metadata = load_release_metadata(PROJECT_ROOT)
        tag = args.tag or release_tag_from_environment()
        if tag is not None:
            validate_release_tag(tag, metadata)
        require_repository_version_consistency(PROJECT_ROOT, metadata, require_dated_release=tag is not None)
        if args.artifacts_dir is not None:
            outdir = args.artifacts_dir
            if not outdir.is_absolute():
                outdir = PROJECT_ROOT / outdir
            digests = require_release_artifacts(outdir, metadata, require_python=not args.skip_python_assets)
            if args.expected_artifact_digests is not None:
                check_expected_digests(args.expected_artifact_digests, digests)
            if args.print_artifact_digests:
                print(json.dumps(digests, sort_keys=True, separators=(",", ":")))
                return
            if args.print_artifact_paths:
                for name in sorted(digests):
                    print(outdir / name)
                return
    except ReleaseMetadataError as exc:
        raise SystemExit(str(exc)) from exc

    suffix = f", tag {tag}" if tag else ""
    print(f"Version consistency OK: {metadata.project_name} {metadata.version}{suffix}")


if __name__ == "__main__":
    main()
