"""Task browser frames, local receipts and cancellation; synthetic fixtures only."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
from types import SimpleNamespace
import zlib

import pytest
from PIL import Image

from gemini_web_core.infrastructure.account_identity import current_account_key
from src.domain import DomainErrorCode
from src.services import task_browser
from tests.test_task_browser_service import ACTION, CID, RID, RCID, Harness, TYPED


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-browser-evidence-account")
    return Harness(tmp_path, monkeypatch)


def _partial_pixels():
    def chunk(kind, content):
        return struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 24, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0")) + chunk(b"IEND", b""))


def _small_png():
    stream = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(stream, "PNG")
    return stream.getvalue()


@pytest.mark.parametrize("defect", ["signature_only", "truncated_pixels", "trailing_payload", "wrong_dimensions"])
@pytest.mark.parametrize("mode", ["known_hash", "exact_input", "fresh_observation"])
def test_frame_evidence_is_required_before_hash_shortcut_save_or_input(harness, defect, mode):
    raw = {
        "signature_only": b"\x89PNG\r\n\x1a\ninvalid",
        "truncated_pixels": _partial_pixels(),
        "trailing_payload": harness.rfb.before + b"synthetic-trailing-data",
        "wrong_dimensions": _small_png(),
    }[defect]
    harness.rfb.before = raw
    digest = hashlib.sha256(raw).hexdigest()
    arguments = ({"known_frame_sha256": digest} if mode == "known_hash" else
                 harness.input_arguments(expected_frame_sha256=digest) if mode == "exact_input" else {})
    result = asyncio.run(harness.service.observe(CID, **arguments))
    assert not result.ok and result.error_code == DomainErrorCode.VERIFICATION_FAILED
    assert result.data is not None and not result.data.artifacts
    assert not harness.rfb.inputs and harness.action_count() == 0


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_existing_identical_frame_alias_is_not_a_verified_local_artifact(harness, tmp_path, alias):
    first = asyncio.run(harness.service.observe(CID))
    assert first.ok
    path = Path(first.data.artifacts[0].local_path)
    foreign = tmp_path / "foreign-frame.png"
    foreign.write_bytes(path.read_bytes())
    before = foreign.stat()
    path.unlink()
    if alias == "symlink":
        path.symlink_to(foreign)
    else:
        os.link(foreign, path)
    harness.rfb.captures = 0
    result = asyncio.run(harness.service.observe(CID))
    assert not result.ok and result.data is not None and not result.data.artifacts
    assert foreign.read_bytes() == harness.rfb.before
    assert foreign.stat().st_ino == before.st_ino and not harness.rfb.inputs


def test_aliased_artifact_directory_cannot_publish_private_frame(harness, tmp_path):
    foreign = tmp_path / "foreign-directory"
    foreign.mkdir()
    marker = foreign / "marker"
    marker.write_text("fixture")
    root = harness.store.path.parent
    root.mkdir()
    (root / "artifacts").symlink_to(foreign, target_is_directory=True)
    result = asyncio.run(harness.service.observe(CID))
    assert not result.ok and result.data is not None and not result.data.artifacts
    assert list(foreign.iterdir()) == [marker] and marker.read_text() == "fixture"


def test_frame_fsync_failure_cannot_publish_a_verified_artifact_or_verified_action(harness, monkeypatch):
    real = os.fsync

    def fail_regular_file(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("synthetic-frame-persistence-failure")
        return real(fd)

    monkeypatch.setattr(os, "fsync", fail_regular_file)
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert not result.ok and result.data is not None and not result.data.artifacts
    assert result.data.input_sent is True and harness.rfb.inputs == [("click", 4, 5, "left")]
    assert harness.action()["state"] == "outcome_unverified"


def test_input_parameters_are_snapshotted_before_async_initialization(harness):
    request = {"kind": "click", "x": 4, "y": 5}
    original_init = harness.initialize

    async def initialize():
        request.update(kind="type", text=TYPED)
        await original_init()

    harness.service.dependencies = replace(harness.dependencies, client_initializer=initialize)
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments(browser_input=request)))
    assert result.ok and harness.rfb.inputs == [("click", 4, 5, "left")]
    assert harness.action()["action"] == "click"
    assert TYPED not in json.dumps(result.to_dict()) and TYPED.encode() not in harness.store.path.read_bytes()


def test_foreign_actual_client_cookie_jar_is_rejected_before_any_task_read(harness):
    harness.client = SimpleNamespace(cookies={"__Secure-1PSID": "synthetic-foreign-cookie"})
    result = asyncio.run(harness.service.observe(CID))
    assert not result.ok and result.error_code == DomainErrorCode.AUTH_REQUIRED
    assert result.data is None and not harness.task_reads and not harness.connections


def test_outer_timeout_fences_late_cancel_suppressing_connection_before_any_input(harness, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def late_connection(*_args):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        try:
            yield harness.rfb
        finally:
            closed.set()

    original = task_browser.await_before_deadline

    async def short(awaitable, *, timeout):
        return await original(awaitable, timeout=0.03 if timeout == 150 else timeout)

    monkeypatch.setattr(task_browser, "await_before_deadline", short)
    harness.service.dependencies = replace(harness.dependencies, connection=late_connection)

    async def run():
        result = await harness.service.observe(CID, **harness.input_arguments())
        assert started.is_set() and not result.ok
        await asyncio.wait_for(cancelled.wait(), 1)
        release.set()
        await asyncio.wait_for(closed.wait(), 1)
        await asyncio.sleep(0.05)
        assert not harness.rfb.inputs and harness.rfb.captures == 0 and harness.action_count() == 0

    asyncio.run(run())


def test_cancellation_after_dispatch_consumes_claim_without_replaying(harness):
    waiting = asyncio.Event()
    original = harness.rfb.screenshot_png

    async def capture():
        if harness.rfb.captures == 1:
            waiting.set()
            await asyncio.Event().wait()
        return await original()

    harness.rfb.screenshot_png = capture

    async def run():
        task = asyncio.create_task(harness.service.observe(CID, **harness.input_arguments()))
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert harness.action()["state"] == "outcome_unverified"
        before = list(harness.rfb.inputs)
        duplicate = await harness.service.observe(CID, **harness.input_arguments())
        assert duplicate.ok and duplicate.data.state == "duplicate"
        assert duplicate.data.action_state == "outcome_unverified" and harness.rfb.inputs == before

    asyncio.run(run())


def test_failure_to_save_unknown_checkpoint_retains_last_persisted_state_and_action_id(harness, monkeypatch):
    harness.rfb.fail_capture = 2
    original = harness.store.finish

    def fail_unknown(*args, **kwargs):
        if kwargs["state"] == "outcome_unverified":
            raise OSError("synthetic-private-checkpoint-failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(harness.store, "finish", fail_unknown)
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert not result.ok and result.data.action_id == ACTION and result.data.input_sent is True
    assert result.data.action_state == "dispatched"
    assert any(w.code == "browser_action_checkpoint_unverified" for w in result.warnings)
    assert "synthetic-private-checkpoint-failure" not in json.dumps(result.to_dict())
    assert harness.action()["state"] == "dispatched"
    duplicate = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert duplicate.ok and duplicate.data.state == "duplicate" and len(harness.rfb.inputs) == 1


def test_transport_exit_failure_does_not_erase_already_verified_frame_receipt(harness):
    @asynccontextmanager
    async def failed_exit(*_args):
        yield harness.rfb
        raise OSError("synthetic-private-close-failure")

    harness.service.dependencies = replace(harness.dependencies, connection=failed_exit)
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert result.ok and result.data.action_state == "verified" and result.data.artifacts
    assert any(w.code == "browser_connection_close_unverified" for w in result.warnings)
    assert "synthetic-private-close-failure" not in json.dumps(result.to_dict())
    assert harness.action()["state"] == "verified" and len(harness.rfb.inputs) == 1


def _claim(store):
    return store.claim(account_key=current_account_key(), chat_id=CID, response_id=RID,
                       candidate_id=RCID, action_id=ACTION, action="click", expected_frame_sha256="a" * 64)


def test_claim_cannot_be_promoted_to_verified_without_dispatch_and_artifact(harness):
    store = harness.store
    owner = current_account_key()
    _claim(store)
    assert not store.finish(owner, ACTION, state="verified", artifact_id="artifact_fixture")
    assert store.read(owner, ACTION)["state"] == "claimed"
    assert store.finish(owner, ACTION, state="dispatched")
    assert not store.finish(owner, ACTION, state="verified")
    assert store.read(owner, ACTION)["state"] == "dispatched"
    assert store.finish(owner, ACTION, state="verified", artifact_id="artifact_fixture")


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_action_store_never_opens_or_chmods_an_aliased_database(harness, tmp_path, alias):
    foreign = tmp_path / "foreign.sqlite"
    with sqlite3.connect(foreign) as db:
        db.execute("CREATE TABLE foreign_marker (value TEXT)")
    foreign.chmod(0o644)
    harness.store.path.parent.mkdir()
    if alias == "symlink":
        harness.store.path.symlink_to(foreign)
    else:
        os.link(foreign, harness.store.path)
    with pytest.raises((ValueError, OSError)):
        _claim(harness.store)
    assert stat.S_IMODE(foreign.stat().st_mode) == 0o644
    with sqlite3.connect(foreign) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='browser_actions'").fetchone() is None


def test_legacy_verified_row_with_no_artifact_is_consumed_but_not_verified(harness):
    _claim(harness.store)
    with sqlite3.connect(harness.store.path) as db:
        db.execute("UPDATE browser_actions SET state='verified', artifact_id=NULL")
        db.execute("UPDATE browser_actions SET expected_frame_sha256=?", (harness.input_arguments()["expected_frame_sha256"],))
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert result.ok and result.data.state == "duplicate" and result.data.action_state == "outcome_unverified"
    assert not result.data.external_effect_verified and not harness.connections and not harness.rfb.inputs


def test_replacement_during_directory_publication_cannot_return_a_verified_locator(harness, monkeypatch):
    real_fsync = os.fsync
    replaced = []

    def replace_after_read(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not replaced:
            filenames = [name for name in os.listdir(fd) if name.endswith(".png")]
            if filenames:
                path = next(harness.store.path.parent.rglob(filenames[0]))
                replacement = path.with_name("foreign-replacement")
                replacement.write_bytes(b"synthetic-corrupt-replacement")
                os.replace(replacement, path)
                replaced.append(path)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", replace_after_read)
    result = asyncio.run(harness.service.observe(CID))
    assert replaced and not result.ok and not result.data.artifacts
    assert replaced[0].read_bytes() == b"synthetic-corrupt-replacement"


def test_directory_sync_failure_consumes_input_but_frame_can_be_reobserved(harness, monkeypatch):
    real_fsync = os.fsync
    failures = []

    def fail_after_publication(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and any(name.endswith(".png") for name in os.listdir(fd)):
            failures.append(True)
            raise OSError("synthetic-directory-sync-failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_after_publication)
    result = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert failures and not result.ok and result.data.input_sent is True
    assert harness.action()["state"] == "outcome_unverified" and not result.data.artifacts

    monkeypatch.setattr(os, "fsync", real_fsync)
    observed = asyncio.run(harness.service.observe(CID))
    assert observed.ok and observed.data.artifacts
    duplicate = asyncio.run(harness.service.observe(CID, **harness.input_arguments()))
    assert duplicate.ok and duplicate.data.action_state == "outcome_unverified"
    assert len(harness.rfb.inputs) == 1


def test_replaced_ledger_after_dispatch_commit_cannot_authorize_input(harness, monkeypatch, tmp_path):
    store = harness.store
    owner = current_account_key()
    _claim(store)
    original_connect = sqlite3.connect
    moved = tmp_path / "detached.sqlite"
    swaps = []

    class ReplacingConnection(sqlite3.Connection):
        def commit(self):
            super().commit()
            row = self.execute("SELECT state FROM browser_actions WHERE action_id=?", (ACTION,)).fetchone()
            if row and row[0] == "dispatched" and not swaps:
                os.replace(store.path, moved)
                replacement = original_connect(store.path)
                replacement.close()
                swaps.append(True)

    def connect(*args, **kwargs):
        return original_connect(*args, **kwargs, factory=ReplacingConnection)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(ValueError, match="ledger identity changed"):
        store.finish(owner, ACTION, state="dispatched")
    assert swaps
    with original_connect(moved) as db:
        assert db.execute("SELECT state FROM browser_actions WHERE action_id=?", (ACTION,)).fetchone()[0] == "dispatched"


def test_aliased_ledger_locator_cannot_redirect_read_only_browser_artifact_root(harness, tmp_path):
    foreign = tmp_path / "foreign-ledger-directory"
    foreign.mkdir()
    target = foreign / "foreign.sqlite"
    with sqlite3.connect(target) as db:
        db.execute("CREATE TABLE marker (value TEXT)")
    harness.store.path.parent.mkdir()
    harness.store.path.symlink_to(target)
    result = asyncio.run(harness.service.observe(CID))
    assert not result.ok and result.data is not None and not result.data.artifacts
    assert list(foreign.iterdir()) == [target]
    assert not harness.rfb.inputs and not (harness.store.path.parent / "artifacts").exists()
