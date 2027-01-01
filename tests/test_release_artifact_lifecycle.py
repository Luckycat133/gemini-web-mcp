"""Offline release closure and publication regressions."""

from __future__ import annotations

import io
import shutil
import sys
import tarfile
import warnings
import zipfile

import pytest

from scripts import package_release, release_metadata
from tests._release_artifact_fixtures import ROOT, record_bytes, tar_files, write_release, zip_files


@pytest.fixture(scope="module")
def base_release(tmp_path_factory):
    metadata = release_metadata.load_release_metadata(ROOT)
    directory = tmp_path_factory.mktemp("synthetic-release-base")
    write_release(directory, metadata)
    return metadata, directory


@pytest.fixture
def release(tmp_path, base_release):
    metadata, directory = base_release
    outdir = tmp_path / "dist"
    shutil.copytree(directory, outdir)
    return metadata, outdir


def errors(release):
    metadata, outdir = release
    return release_metadata.release_artifact_errors(outdir, metadata)


def rewrite_wheel(release, change, *, rewrite_record=True):
    metadata, outdir = release
    path = outdir / metadata.wheel_filename
    with zipfile.ZipFile(path) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    change(contents)
    record = f"{metadata.distribution_basename}-{metadata.version}.dist-info/RECORD"
    if rewrite_record:
        contents[record] = record_bytes(contents, record)
    zip_files(path, contents)


def rewrite_sdist(release, change):
    metadata, outdir = release
    root = f"{metadata.distribution_basename}-{metadata.version}"
    path = outdir / metadata.sdist_filename
    with tarfile.open(path, "r:gz") as archive:
        contents = {member.name.split("/", 1)[1]: archive.extractfile(member).read()
                    for member in archive if member.isfile()}
    change(contents)
    tar_files(path, contents, root)


@pytest.mark.parametrize("extra", ["unexpected.txt", ".hidden-secret", "another-project.whl"])
def test_no_unverified_extra_release_assets(release, extra):
    _, outdir = release
    (outdir / extra).write_bytes(b"synthetic not a release asset")
    assert errors(release)


def test_symlink_asset_is_not_accepted(release, tmp_path):
    metadata, outdir = release
    path = outdir / metadata.skill_filename
    outside = tmp_path / "elsewhere.zip"
    path.rename(outside)
    path.symlink_to(outside)
    assert errors(release)


@pytest.mark.parametrize("relative", ["src/server.py", "src/data/native_media_browser.js"])
def test_wheel_missing_source_member_is_not_verified_even_with_fresh_record(release, relative):
    rewrite_wheel(release, lambda contents: contents.pop(relative))
    assert errors(release)


def test_same_version_wheel_with_changed_source_is_not_verified(release):
    rewrite_wheel(release, lambda files: files.__setitem__("src/server.py", b"# synthetic stale implementation\n"))
    assert errors(release)


def test_wheel_record_must_authenticate_every_member(release):
    metadata, _ = release
    record = f"{metadata.distribution_basename}-{metadata.version}.dist-info/RECORD"
    rewrite_wheel(release, lambda files: files.__setitem__(record, b"bad-record,,\n"), rewrite_record=False)
    assert errors(release)


@pytest.mark.parametrize("member", ["../escaped.py", "/absolute.py", "src/../different.py", "src\\alias.py"])
def test_wheel_rejects_unsafe_archive_names(release, member):
    rewrite_wheel(release, lambda files: files.__setitem__(member, b"synthetic"))
    assert errors(release)


def test_wheel_rejects_duplicate_member(release):
    metadata, outdir = release
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(outdir / metadata.wheel_filename, "a") as archive:
            archive.writestr("src/server.py", b"synthetic duplicate")
    assert errors(release)


@pytest.mark.parametrize("change", ["empty", "changed", "unexpected", "symlink"])
def test_skill_archive_must_equal_the_public_source(release, change):
    metadata, outdir = release
    path = outdir / metadata.skill_filename
    if change == "empty":
        zip_files(path, {})
    else:
        with zipfile.ZipFile(path, "a") as archive:
            if change == "changed":
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    archive.writestr("gemini-web-mcp/SKILL.md", b"synthetic changed")
            elif change == "unexpected":
                archive.writestr("gemini-web-mcp/unexpected.txt", b"synthetic local leakage")
            else:
                info = zipfile.ZipInfo("gemini-web-mcp/alias")
                info.create_system = 3
                info.external_attr = 0o120777 << 16
                archive.writestr(info, "elsewhere")
    assert errors(release)


@pytest.mark.parametrize("member", ["src/server.py", "tests/conftest.py", "tests/fixtures/mcp_v2_tool_contract.json"])
def test_sdist_contains_required_source_and_test_closure(release, member):
    rewrite_sdist(release, lambda files: files.pop(member))
    assert errors(release)


def test_sdist_rejects_changed_source_and_generated_build_configuration(release):
    rewrite_sdist(release, lambda files: files.__setitem__("setup.cfg", b"[options]\ninstall_requires=synthetic\n"))
    assert errors(release)


def test_sdist_rejects_symlink_and_duplicate_members(release):
    metadata, outdir = release
    path = outdir / metadata.sdist_filename
    root = f"{metadata.distribution_basename}-{metadata.version}"
    content = (ROOT / "LICENSE").read_bytes()
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(f"{root}/LICENSE")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
        link = tarfile.TarInfo(f"{root}/synthetic")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        archive.addfile(link)
    assert errors(release)


def test_failed_build_does_not_overwrite_existing_release(release, monkeypatch):
    metadata, outdir = release
    before = {path.name: path.read_bytes() for path in outdir.iterdir()}

    def fail_build(destination, **_kwargs):
        (destination / metadata.wheel_filename).write_bytes(b"synthetic partial build")
        raise RuntimeError("synthetic build failure")

    monkeypatch.setattr(package_release, "build_python_distributions", fail_build)
    monkeypatch.setattr(sys, "argv", ["package_release", "--outdir", str(outdir)])
    with pytest.raises((RuntimeError, SystemExit)):
        package_release.main()
    assert {path.name: path.read_bytes() for path in outdir.iterdir()} == before


def test_invalid_tag_does_not_create_output_directory(tmp_path, monkeypatch):
    outdir = tmp_path / "must-not-exist"
    monkeypatch.setattr(sys, "argv", ["package_release", "--skip-python", "--outdir", str(outdir), "--tag", "v9.8.7"])
    with pytest.raises(SystemExit):
        package_release.main()
    assert not outdir.exists()


def test_complete_synthetic_artifacts_are_valid(release):
    assert errors(release) == []


def test_verified_digest_receipt_rejects_repacked_but_source_equivalent_asset(release):
    import json
    from scripts.check_version_consistency import check_expected_digests

    metadata, outdir = release
    first = release_metadata.require_release_artifacts(outdir, metadata)
    path = outdir / metadata.skill_filename
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    # Different ZIP header timestamps/order, identical public source bytes.
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in reversed(list(members.items())):
            info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            archive.writestr(info, body)
    second = release_metadata.require_release_artifacts(outdir, metadata)
    assert first.keys() == second.keys() and first[metadata.skill_filename] != second[metadata.skill_filename]
    check_expected_digests(json.dumps(second), second)
    with pytest.raises(release_metadata.ReleaseMetadataError, match="differ"):
        check_expected_digests(json.dumps(first), second)


def test_digest_receipt_rejects_duplicate_or_extra_keys():
    from scripts.check_version_consistency import check_expected_digests

    digest = "1" * 64
    actual = {"artifact.zip": digest}
    with pytest.raises(release_metadata.ReleaseMetadataError):
        check_expected_digests(f'{{"artifact.zip":"{digest}","artifact.zip":"{digest}"}}', actual)
    with pytest.raises(release_metadata.ReleaseMetadataError):
        check_expected_digests(f'{{"artifact.zip":"{digest}","other.zip":"{digest}"}}', actual)


@pytest.mark.parametrize(("member", "content"), [
    ("METADATA", None), ("entry_points.txt", b"[console_scripts]\ngemini-web-mcp = synthetic:main\n"),
    ("WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: cp312-none-any\n"),
])
def test_wheel_generated_metadata_cannot_be_rewritten_even_with_matching_record(release, member, content):
    metadata, _ = release
    path = f"{metadata.distribution_basename}-{metadata.version}.dist-info/{member}"

    def change(files):
        files[path] = content if content is not None else files[path].replace(
            b"Requires-Dist:", b"Requires-Dist: synthetic-extra>=1\nRequires-Dist:", 1,
        )

    rewrite_wheel(release, change)
    assert errors(release)


def test_source_archive_rejects_nonzero_trailing_gzip_content(release):
    import gzip

    metadata, outdir = release
    with (outdir / metadata.sdist_filename).open("ab") as handle:
        handle.write(gzip.compress(b"synthetic trailing archive payload"))
    assert any("trailing content" in error for error in errors(release))


def test_skill_only_build_preserves_complete_python_pair_and_never_touches_checkout_cache(release):
    metadata, outdir = release
    python_names = (metadata.wheel_filename, metadata.sdist_filename)
    original = {name: (outdir / name).read_bytes() for name in python_names}
    digests = package_release.package(outdir, metadata, skip_python=True, offline=True)
    assert len(digests) == 4
    assert {name: (outdir / name).read_bytes() for name in python_names} == original
    assert not (outdir.parent / ".dist.gemini-release.lock").exists()


def test_new_skill_only_build_and_foreign_output_conflict(tmp_path):
    metadata = release_metadata.load_release_metadata(ROOT)
    outdir = tmp_path / "skills"
    result = package_release.package(outdir, metadata, skip_python=True, offline=True)
    assert set(result) == {metadata.skill_filename, metadata.assist_skill_filename}
    assert release_metadata.require_release_artifacts(outdir, metadata, require_python=False) == result
    foreign = outdir / "unrelated.txt"
    foreign.write_bytes(b"synthetic unrelated")
    with pytest.raises(release_metadata.ReleaseMetadataError, match="foreign"):
        package_release.package(outdir, metadata, skip_python=True, offline=True)
    assert foreign.read_bytes() == b"synthetic unrelated"


def test_public_skill_source_alias_is_never_copied(tmp_path):
    from scripts.release_artifacts import ArtifactError, capture_release_source
    from tests._release_artifact_fixtures import source_files

    root = tmp_path / "source"
    for relative, data in source_files().items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    outside = tmp_path / "unrelated.txt"
    outside.write_bytes(b"synthetic unrelated")
    alias = root / ".agents/skills/gemini-web-mcp/references/alias.md"
    alias.symlink_to(outside)
    with pytest.raises(ArtifactError, match="aliased source"):
        capture_release_source(root)


def test_existing_writer_lock_is_not_removed_or_reused(release):
    metadata, outdir = release
    lock = outdir.parent / ".dist.gemini-release.lock"
    lock.mkdir()
    (lock / "synthetic-owner").write_text("existing owner")
    with pytest.raises(release_metadata.ReleaseMetadataError, match="locked"):
        package_release.package(outdir, metadata, skip_python=True, offline=True)
    assert (lock / "synthetic-owner").read_text() == "existing owner"


def test_late_publication_failure_is_explicitly_unverified(release, monkeypatch):
    metadata, outdir = release
    original = package_release.os.replace
    calls = 0

    def fail_second(source, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic publication interruption")
        return original(source, target)

    monkeypatch.setattr(package_release.os, "replace", fail_second)
    with pytest.raises(release_metadata.ReleaseMetadataError, match="publication is unverified"):
        package_release.package(outdir, metadata, skip_python=True, offline=True)
    assert calls == 2


def test_explicit_parent_alias_is_canonicalized_but_output_alias_is_refused(release, tmp_path):
    metadata, outdir = release
    parent_alias = tmp_path / "parent-alias"
    parent_alias.symlink_to(outdir.parent, target_is_directory=True)
    assert release_metadata.release_artifact_errors(parent_alias / outdir.name, metadata) == []
    output_alias = tmp_path / "output-alias"
    output_alias.symlink_to(outdir, target_is_directory=True)
    assert release_metadata.release_artifact_errors(output_alias, metadata)


@pytest.mark.parametrize("where", ["prefix", "suffix", "comment"])
def test_zip_rejects_non_member_payload(release, where):
    metadata, outdir = release
    path = outdir / metadata.assist_skill_filename
    original = path.read_bytes()
    if where == "prefix":
        path.write_bytes(b"synthetic hidden prefix" + original)
    elif where == "suffix":
        path.write_bytes(original + b"synthetic hidden suffix")
    else:
        with zipfile.ZipFile(path, "a") as archive:
            archive.comment = b"synthetic hidden comment"
    assert errors(release)
