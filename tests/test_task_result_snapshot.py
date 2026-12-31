"""The preview and its verification must describe the same bytes."""

from __future__ import annotations

import os
from pathlib import Path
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
        build = storage.artifact_from_local_path

        def replace_answer(*args, **kwargs):
            artifact = build(*args, **kwargs)
            path.write_text("modified answer", encoding="utf-8")
            return artifact

        with patch.object(storage, "artifact_from_local_path", side_effect=replace_answer):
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
