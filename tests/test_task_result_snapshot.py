"""The preview and its verification must describe the same bytes."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_web_core.infrastructure.operation_store import OperationStore
from src.services import task_result_storage as storage


class TaskResultSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, GEMINI_PSID="synthetic-answer-preview")
        env.start()
        self.addCleanup(env.stop)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = OperationStore(Path(temporary.name) / "ledger.sqlite")
        self.handle = "op_" + "j" * 32
        self.store.create(self.handle, "gemini_run_task")
        self.assertTrue(self.store.claim_worker(self.handle, "worker"))
        self.assertTrue(self.store.checkpoint_media(
            self.handle, worker_token="worker", chat_id="c_t", response_id="r_t", candidate_id="rc_t",
        ))
        self.record = self.store.get(self.handle)

    def test_late_replacement_cannot_supply_unverified_preview(self) -> None:
        original = "original answer"
        saved = storage.save_task_result(self.store, self.record, original)
        path = Path(str(saved.local_path))
        verified = storage._verified_preview

        def replace_answer(*args, **kwargs):
            snapshot = verified(*args, **kwargs)
            path.write_text("modified answer", encoding="utf-8")
            return snapshot

        with patch.object(storage, "_verified_preview", side_effect=replace_answer):
            result = storage.load_task_result(self.store, self.record, include_text=True)
        assert result is not None
        self.assertEqual(result[1], original)
        with self.assertRaises(storage.TaskResultUnavailable):
            storage.load_task_result(self.store, self.record, include_text=False)

    def test_character_limit_and_newline_conversion_survive_streaming(self) -> None:
        answer = "甲\r\n乙\r" + "🌧" * 20000
        storage.save_task_result(self.store, self.record, answer)
        result = storage.load_task_result(self.store, self.record, include_text=True)
        assert result is not None
        self.assertEqual(result[1], "甲\n乙\n" + "🌧" * 3997)
        status = storage.load_task_result(self.store, self.record, include_text=False)
        assert status is not None
        self.assertIsNone(status[1])

    def test_metadata_size_and_preview_are_from_the_same_verified_snapshot(self) -> None:
        original = "original answer"
        saved = storage.save_task_result(self.store, self.record, original)
        path = Path(str(saved.local_path))
        verified = storage._verified_preview

        def replace_after_read(*args, **kwargs):
            snapshot = verified(*args, **kwargs)
            path.write_text("a completely different sized replacement", encoding="utf-8")
            return snapshot

        with patch.object(storage, "_verified_preview", side_effect=replace_after_read):
            result = storage.load_task_result(self.store, self.record, include_text=True)
        assert result is not None
        self.assertEqual(result[1], original)
        self.assertEqual(result[0].size_bytes, len(original.encode("utf-8")))
        self.assertEqual(result[0].verification.details["sha256"], saved.verification.details["sha256"])

    def test_an_operation_cannot_alias_another_operations_report(self) -> None:
        source = storage.save_task_result(self.store, self.record, "shared text")
        handle = "op_" + "k" * 32
        self.store.create(handle, "gemini_run_task")
        self.assertTrue(self.store.claim_worker(handle, "worker"))
        self.assertTrue(self.store.checkpoint_media(
            handle, worker_token="worker", chat_id="c_other", response_id="r_other", candidate_id="rc_other",
        ))
        directory = self.store.path.parent / "artifacts" / handle
        directory.mkdir()
        alias = directory / "task-result.md"
        alias.symlink_to(source.local_path)
        with self.assertRaises(storage.TaskResultUnavailable):
            storage.save_task_result(self.store, self.store.get(handle), "shared text")
        self.assertEqual(self.store.get_media_artifacts(handle), ())
        self.assertEqual(Path(str(source.local_path)).read_text(), "shared text")

    def test_commit_cannot_bind_replaced_bytes_to_the_original_answer(self) -> None:
        commit = self.store.save_task_result_artifact

        def replace_before_commit(operation_id, artifact):
            Path(str(artifact.local_path)).write_text("modified answer", encoding="utf-8")
            commit(operation_id, artifact)

        with patch.object(self.store, "save_task_result_artifact", side_effect=replace_before_commit):
            with self.assertRaises(storage.TaskResultUnavailable):
                storage.save_task_result(self.store, self.record, "original answer")
        reopened = OperationStore(self.store.path)
        with self.assertRaises(storage.TaskResultUnavailable):
            storage.load_task_result(reopened, reopened.get(self.handle), include_text=True)
        self.assertTrue(reopened.get(self.handle).cleanup_protected)

    def test_legacy_path_only_report_identity_remains_readable(self) -> None:
        from src.services.artifacts import artifact_from_local_path

        path = self.store.path.parent / "artifacts" / self.handle / "task-result.md"
        path.parent.mkdir(parents=True)
        path.write_text("legacy answer", encoding="utf-8")
        legacy = artifact_from_local_path(storage.ArtifactKind.REPORT, str(path))
        self.store.save_task_result_artifact(self.handle, legacy)
        loaded = storage.load_task_result(self.store, self.record, include_text=True)
        assert loaded is not None
        self.assertEqual(loaded[0].id, legacy.id)
        self.assertEqual(loaded[1], "legacy answer")
        self.assertEqual(storage.save_task_result(self.store, self.record, "legacy answer").id, legacy.id)

    def test_report_bytes_and_directory_are_synced_before_the_ledger_commit(self) -> None:
        fsync = os.fsync
        commit = self.store.save_task_result_artifact
        synced = []

        def track_sync(fd):
            synced.append("file" if stat.S_ISREG(os.fstat(fd).st_mode) else "directory")
            fsync(fd)

        def check_commit(operation_id, artifact):
            self.assertEqual(synced[0], "file")
            self.assertIn("directory", synced)
            commit(operation_id, artifact)

        with patch.object(os, "fsync", side_effect=track_sync), \
                patch.object(self.store, "save_task_result_artifact", side_effect=check_commit):
            saved = storage.save_task_result(self.store, self.record, "durable answer")
        self.assertEqual(Path(str(saved.local_path)).read_text(), "durable answer")

    def test_cached_file_cannot_change_to_a_same_directory_alias(self) -> None:
        from src.domain import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
        import hashlib

        report = storage.save_task_result(self.store, self.record, "answer")
        directory = Path(str(report.local_path)).parent
        path = directory / "task-file-test.txt"
        path.write_bytes(b"test bytes")
        artifact = Artifact(id="artifact_test", kind=ArtifactKind.FILE, state=ArtifactState.LOCAL,
            local_path=str(path), mime_type="text/plain", size_bytes=10,
            verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
                details={"sha256": hashlib.sha256(b"test bytes").hexdigest()}))
        self.store.commit_task_files(self.handle, response_id="r_t", candidate_id="rc_t", artifacts=(artifact,))
        alias = directory / "task-file-other.txt"
        path.rename(alias)
        path.symlink_to(alias)
        with self.assertRaises(storage.TaskResultUnavailable):
            storage.load_task_files(self.store, self.record)
        self.assertEqual(alias.read_bytes(), b"test bytes")
