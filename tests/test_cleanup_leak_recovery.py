"""Regression tests for cleanup-leak recovery and worker-dispatch races.

Covers:
- `CleanupStore.schedule` tightening `delete_at` without pushing it later or
  overwriting `retained`/`completed` or an active lease.
- `run_worker` preserving cleanup protection when media outcome is unknown.
- `repair_operation_cleanup` restoring eligible queue entries while leaving
  unverified media and retained operations protected.
- `_launch_detached_worker` not mutating process-global `os.environ`.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.domain import CleanupObservation, CleanupState
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.operation_store import OperationRecord
from src.operation_worker import run_worker
from src.services import background
from src.services import media_jobs

# monkeypatch asyncio.sleep 时用来让出控制权的原始实现。
# 不能写 await asyncio.sleep(0)：被 monkeypatch 替换掉的就是全局 asyncio.sleep，会递归调用自己。
_ORIGINAL_ASYNCIO_SLEEP = asyncio.sleep


# ---------------------------------------------------------------------------
# CleanupStore.schedule: delete_at tightening
# ---------------------------------------------------------------------------

def _fixed_clock(monkeypatch, value=1000.0):
    monkeypatch.setattr("gemini_web_core.infrastructure.cleanup_store.time.time", lambda: value)


def test_schedule_tightens_delete_at_on_non_leased_pending_row(monkeypatch, tmp_path):
    _fixed_clock(monkeypatch, 1000.0)
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    # A media job first registers a far-future pending row.
    store.schedule("acc", "c_1", 2800.0, "media_job:in_progress", retain=False)
    # A later, earlier deadline must tighten it (delete_after_seconds=0).
    store.schedule("acc", "c_1", 1000.0, "media_job:delete_after_zero", retain=False)
    row = store.get("acc", "c_1")
    assert row["state"] == "pending"
    assert row["delete_at"] == 1000.0
    assert row["source"] == "media_job:delete_after_zero"


def test_schedule_never_pushes_delete_at_later(monkeypatch, tmp_path):
    _fixed_clock(monkeypatch, 1000.0)
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    store.schedule("acc", "c_1", 1100.0, "early", retain=False)
    store.schedule("acc", "c_1", 3000.0, "late", retain=False)
    assert store.get("acc", "c_1")["delete_at"] == 1100.0


def test_schedule_does_not_override_retained_or_completed(monkeypatch, tmp_path):
    _fixed_clock(monkeypatch, 1000.0)
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    store.schedule("acc", "c_retained", 1000.0, "x", retain=True)
    store.schedule("acc", "c_retained", 1000.0, "y", retain=False)
    assert store.get("acc", "c_retained")["state"] == "retained"

    store.schedule("acc", "c_completed", 1000.0, "x", retain=False)
    token = store.claim("acc", "c_completed")
    store.finish("acc", "c_completed", token, verified=True, diagnostic_id=None)
    store.schedule("acc", "c_completed", 1000.0, "y", retain=False)
    assert store.get("acc", "c_completed")["state"] == "completed"


def test_schedule_respects_active_lease(monkeypatch, tmp_path):
    _fixed_clock(monkeypatch, 1000.0)
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    store.schedule("acc", "c_1", 1000.0, "x", retain=False)
    token = store.claim("acc", "c_1", lease_seconds=600)
    store.schedule("acc", "c_1", 1000.0, "y", retain=False)
    row = store.get("acc", "c_1")
    assert row["lease_token"] == token
    assert row["lease_until"] == 1600.0


# ---------------------------------------------------------------------------
# run_worker finalization for media / media_resume
# ---------------------------------------------------------------------------

def _media_record(*, state="running", phase="generation_observed", retain_chat=False,
                  cleanup_state="not_scheduled", error_code=None,
                  upstream_chat_id="c_0123456789abcdef", upstream_response_id="r_1",
                  upstream_candidate_id="rc_1"):
    return OperationRecord(
        operation_id="op_media", operation="gemini_create_media", state=state, phase=phase,
        created_at=1.0, updated_at=1.0, media_type="video", account_key="synthetic-owner",
        upstream_chat_id=upstream_chat_id, upstream_response_id=upstream_response_id,
        upstream_candidate_id=upstream_candidate_id, retain_chat=retain_chat,
        cleanup_state=cleanup_state, error_code=error_code,
    )


class _WorkerStore:
    def __init__(self, record):
        self.record = record
        self.token = "worker"
        self.released = False
        self.updated_state = None
        self.retired = []

    def is_worker_owner(self, _operation_id, token):
        return self.token == token

    def bind_worker(self, *_args):
        return True

    def heartbeat_worker(self, _operation_id, worker_token):
        # 真实 store 的 heartbeat_worker 是一次 UPDATE：行还在（worker_token 匹配）才返回 True，
        # retire_worker 把 worker_token 置 NULL 之后 UPDATE 影响 0 行 -> 返回 False，心跳退出。
        # 这里原来永远返回 True，_heartbeat 的 while 因此永不结束，asyncio.run 会等心跳任务退出，
        # 21 个用例每次各等满 10 秒 sleep，整文件要跑 3 分多钟，并拖垮 CI 的全量套件。
        return self.token == worker_token

    def get(self, _operation_id):
        return self.record

    def finish_worker(self, _operation_id, *, worker_token, **fields):
        assert self.token == worker_token
        self.record = replace(self.record, **fields)
        return True

    def retire_worker(self, operation_id, token):
        self.retired.append((operation_id, token))
        if self.token == token:
            self.token = None

    def release_cleanup(self, operation_id):
        self.released = True

    def update_cleanup(self, operation_id, state):
        self.updated_state = state


def _set_worker_env(monkeypatch, finalize):
    import gemini_web_core.client_wrapper as cw

    monkeypatch.setattr(cw, "init_startup_infrastructure", lambda: None)
    monkeypatch.setattr(cw, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(cw, "_client_manager", SimpleNamespace(reset_async=AsyncMock()))
    monkeypatch.setattr("src.operation_worker.current_account_key", lambda: "synthetic-owner")
    monkeypatch.setattr("src.operation_worker.operation_account_matches", lambda _record: True)
    monkeypatch.setattr("src.operation_worker.reconcile_owned_media_cleanup", lambda *_args: False)
    monkeypatch.setattr("src.operation_worker.has_verified_owned_cleanup", lambda *_args: False)
    monkeypatch.setattr("src.operation_worker._wait_for_media_cleanup", AsyncMock())
    monkeypatch.setattr(media_jobs, "execute_media_job", AsyncMock())
    monkeypatch.setattr(cw, "finalize_remote_chat_cleanup", finalize)


async def _run_media(store):
    return await run_worker(
        {"operation_id": "op_media", "worker_token": "worker", "kind": "media", "request": {}},
        store=store, observation_seconds=0, poll_seconds=30,
    )


async def _run_media_resume(store):
    return await run_worker(
        {"operation_id": "op_media", "worker_token": "worker", "kind": "media_resume", "request": {}},
        store=store, observation_seconds=0, poll_seconds=30,
    )


@pytest.mark.parametrize(("state", "phase", "code"), [
    ("failed", "worker_failed", "GENERATION_FAILED"),
    ("unavailable", "readback_unavailable", "UPSTREAM_DOWN"),
    ("cancelled", "worker_cancelled", None),
    ("partial", "media_identity_incomplete", "READBACK_UNVERIFIED"),
])
def test_run_worker_preserves_unverified_media(monkeypatch, state, phase, code):
    finalize = AsyncMock()
    _set_worker_env(monkeypatch, finalize)
    store = _WorkerStore(_media_record(state=state, phase=phase, error_code=code))
    asyncio.run(_run_media(store))
    assert store.retired == [("op_media", "worker")]
    assert store.record.cleanup_protected
    assert not store.released
    assert store.updated_state is None
    finalize.assert_not_awaited()


def test_run_worker_pauses_exhausted_media_readback_without_cleanup(monkeypatch):
    finalize = AsyncMock()
    _set_worker_env(monkeypatch, finalize)
    recover = AsyncMock()
    monkeypatch.setattr(media_jobs, "recover_media_job", recover)
    store = _WorkerStore(_media_record(state="partial", phase="media_readback_error", error_code="READBACK_UNVERIFIED"))
    asyncio.run(run_worker(
        {"operation_id": "op_media", "worker_token": "worker", "kind": "media_resume", "request": {}},
        store=store, observation_seconds=14400, poll_seconds=0,
    ))
    assert recover.await_count == 3
    assert store.record.phase == "media_readback_paused"
    assert store.record.error_code == "READBACK_UNVERIFIED"
    assert not store.released
    finalize.assert_not_awaited()


def test_run_worker_preserves_retain_chat(monkeypatch):
    finalize = AsyncMock()
    _set_worker_env(monkeypatch, finalize)
    store = _WorkerStore(_media_record(state="failed", retain_chat=True))
    asyncio.run(_run_media(store))
    assert store.released is False
    assert store.updated_state is None
    finalize.assert_not_awaited()


def test_run_worker_preserves_rate_limited(monkeypatch):
    finalize = AsyncMock()
    _set_worker_env(monkeypatch, finalize)
    store = _WorkerStore(_media_record(state="failed", error_code="RATE_LIMITED"))
    asyncio.run(_run_media(store))
    assert store.released is False
    assert store.updated_state is None
    finalize.assert_not_awaited()


def test_run_worker_preserves_fresh_recoverable_partial(monkeypatch):
    finalize = AsyncMock()
    _set_worker_env(monkeypatch, finalize)
    store = _WorkerStore(_media_record(state="partial", phase="media_readback_unverified",
                                       upstream_response_id="r_1", upstream_candidate_id="rc_1"))
    asyncio.run(_run_media(store))
    assert store.released is False
    assert store.updated_state is None
    finalize.assert_not_awaited()


# ---------------------------------------------------------------------------
# repair_operation_cleanup
# ---------------------------------------------------------------------------

def _repair_record(*, operation_id, state, phase, updated_at, media_type="video",
                   effective_backend="Gemini Web native browser", cleanup_protected=True,
                   retain_chat=False, worker_token=None, heartbeat_at=None,
                   error_code=None, upstream_chat_id="c_0123456789abcdef",
                   upstream_response_id=None, upstream_candidate_id=None):
    return OperationRecord(
        operation_id=operation_id, operation="gemini_create_media", state=state, phase=phase,
        created_at=1.0, updated_at=updated_at, media_type=media_type, account_key="acc",
        upstream_chat_id=upstream_chat_id, upstream_response_id=upstream_response_id,
        upstream_candidate_id=upstream_candidate_id, retain_chat=retain_chat,
        cleanup_protected=cleanup_protected, effective_backend=effective_backend,
        worker_token=worker_token, heartbeat_at=heartbeat_at, error_code=error_code,
    )


class _RepairStore:
    def __init__(self, records):
        self._records = {r.operation_id: r for r in records}
        self.released = []
        self.updated = []

    def cleanup_repair_candidates(self, account):
        return tuple(self._records.values())

    def is_cleanup_protected(self, _chat_id):
        return True

    def release_cleanup(self, operation_id):
        self.released.append(operation_id)
        rec = self._records[operation_id]
        self._records[operation_id] = replace(rec, cleanup_protected=False)

    def update_cleanup(self, operation_id, state):
        self.updated.append((operation_id, state))
        rec = self._records[operation_id]
        self._records[operation_id] = replace(rec, cleanup_state=state)


def _schedule_capture():
    calls = []

    def schedule(cid, *, retain_chat, delete_after_seconds, reschedule_pending, source):
        calls.append((cid, delete_after_seconds, reschedule_pending, source))
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid)

    return calls, schedule


@pytest.mark.parametrize(("state", "phase", "protected"), [
    ("partial", "media_readback_error", True),
    ("partial", "media_identity_incomplete", True),
    ("running", "generation_observed", True),
    ("failed", "dispatch_failed", False),
])
def test_repair_skips_unverified_web_media_even_with_pending_cleanup(monkeypatch, state, phase, protected):
    calls, schedule = _schedule_capture()
    store = _RepairStore([
        _repair_record(operation_id="op_media", state=state, phase=phase, updated_at=1.0,
                       cleanup_protected=protected),
    ])
    monkeypatch.setattr(background, "current_account_key", lambda: "acc")
    monkeypatch.setattr(background, "operation_account_matches", lambda record: True)
    assert background.repair_operation_cleanup(
        store, lambda _: CleanupObservation(state=CleanupState.PENDING), schedule,
    ) == 0
    assert not store.released and not calls


def test_repair_does_not_release_fresh_recoverable_partial(monkeypatch):
    calls, schedule = _schedule_capture()
    store = _RepairStore([
        _repair_record(operation_id="op_fresh", state="partial", phase="media_readback_unverified",
                       updated_at=1000.0, upstream_response_id="r_1", upstream_candidate_id="rc_1"),
    ])
    monkeypatch.setattr(background, "current_account_key", lambda: "acc")
    monkeypatch.setattr(background, "operation_account_matches", lambda record: True)
    repaired = background.repair_operation_cleanup(store, lambda cid: None, schedule)
    assert repaired == 0
    assert store.released == []
    assert calls == []


def test_repair_does_not_release_retained_op(monkeypatch):
    calls, schedule = _schedule_capture()
    old = 1.0
    store = _RepairStore([
        _repair_record(operation_id="op_retained", state="partial", phase="media_readback_unverified",
                       updated_at=old, retain_chat=True),
    ])
    monkeypatch.setattr(background, "current_account_key", lambda: "acc")
    monkeypatch.setattr(background, "operation_account_matches", lambda record: True)
    repaired = background.repair_operation_cleanup(store, lambda cid: None, schedule)
    assert repaired == 0
    assert store.released == []
    assert calls == []


def test_repair_releases_expired_unattached_pre_dispatch_failure(monkeypatch, tmp_path):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    now = 10_000.0
    store = OperationStore(tmp_path / "operations.sqlite3", clock=lambda: now)
    expired_id = "op_pre_dispatch_expired"
    fresh_id = "op_pre_dispatch_fresh"
    retained_id = "op_pre_dispatch_retained"
    for op_id, retain in ((expired_id, False), (fresh_id, False), (retained_id, True)):
        store.create(op_id, "gemini_notebook_chat", retain_chat=retain)
        store.update(
            op_id,
            state="partial",
            phase="task_initialize_failed",
        )
    # Age expired_id and retained_id beyond TASK_UNCOLLECTED_RELEASE_SECONDS; keep fresh_id recent.
    with store._connect() as db:
        db.execute(
            "UPDATE operations SET account_key = ?, error_code = 'AUTH_REQUIRED', updated_at = ?, created_at = ? WHERE operation_id IN (?, ?)",
            ("acc", now - 7200.0, now - 7200.0, expired_id, retained_id),
        )
        db.execute(
            "UPDATE operations SET account_key = ?, error_code = 'AUTH_REQUIRED', updated_at = ?, created_at = ? WHERE operation_id = ?",
            ("acc", now - 60.0, now - 60.0, fresh_id),
        )

    calls, schedule = _schedule_capture()
    monkeypatch.setattr(background, "current_account_key", lambda: "acc")
    monkeypatch.setattr(background, "operation_account_matches", lambda record: record.account_key == "acc")

    repaired = background.repair_operation_cleanup(store, lambda _cid: None, schedule)
    assert repaired == 1
    assert store.get(expired_id).cleanup_protected is False
    assert store.get(fresh_id).cleanup_protected is True
    assert store.get(retained_id).cleanup_protected is True
    assert calls == []


# ---------------------------------------------------------------------------
# _launch_detached_worker does not mutate process-global os.environ
# ---------------------------------------------------------------------------

def test_launch_detached_worker_does_not_mutate_process_environ(monkeypatch, tmp_path):
    import os

    from src.services import background

    monkeypatch.setenv("GEMINI_COOKIE_PATH", "/tmp/original-cookie-store")
    captured = {}

    class FakeStdin:
        def write(self, data):
            captured["stdin"] = data

        def close(self):
            pass

    class FakeProc:
        def __init__(self, cmd, *, stdin, stdout, stderr, env, **kwargs):
            captured["env"] = dict(env)
            self.pid = 1234
            self.stdin = FakeStdin()

        def wait(self):
            pass

    monkeypatch.setattr(background.subprocess, "Popen", FakeProc)
    monkeypatch.setattr("gemini_web_core.client_manager.get_extra_cookies", lambda: {})
    monkeypatch.setattr("gemini_web_core.cookie_manager.get_cookie_manager",
                        lambda: SimpleNamespace(get_cookie=lambda: SimpleNamespace(source="browser_chrome")))

    store = SimpleNamespace(path=tmp_path / "operations.sqlite")
    payload = {"kind": "media", "operation_id": "op_1", "worker_token": "t", "request": {}}

    # No explicit snapshot: must not mutate process-global os.environ.
    pid = background._launch_detached_worker(payload, store)
    assert pid is not None
    assert os.environ["GEMINI_COOKIE_PATH"] == "/tmp/original-cookie-store"
    assert Path(captured["env"]["GEMINI_COOKIE_PATH"]).resolve() == Path("/tmp/original-cookie-store").resolve()


# ---------------------------------------------------------------------------
# Image-tool-unavailable refusal + bounded static-partial polling
# ---------------------------------------------------------------------------

def test_image_tool_unavailable_reply_matches_live_refusals_only():
    from gemini_web_core.constants import is_image_tool_unavailable_reply

    assert is_image_tool_unavailable_reply(
        "I don't have an image generation tool available in this session, so I can't render the sprite sheet directly."
    )
    assert is_image_tool_unavailable_reply(
        "I cannot generate images directly in this interface—no image-generation tool is connected here."
    )
    assert is_image_tool_unavailable_reply(
        "I don't have an active image generation tool available in this interface to render the PNG sprite sheet directly."
    )
    assert not is_image_tool_unavailable_reply(
        "Note: the user quoted 'I don't have an image generation tool available in this session'."
    )
    assert not is_image_tool_unavailable_reply("Here is your generated image.")


def test_run_worker_breaks_immediately_on_media_identity_incomplete(monkeypatch):
    from src import operation_worker

    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_1"))
    _set_worker_env(monkeypatch, finalize)
    recover = AsyncMock()
    monkeypatch.setattr(media_jobs, "recover_media_job", recover)
    sleeps = []

    async def fake_sleep(seconds):
        # 只记录轮询用的 sleep（心跳保活的 10 秒不计入）；并且必须 await 让出控制权，
        # 否则 _heartbeat 的 while 变成忙等死循环，heartbeat.cancel() 无效，用例会挂死。
        # 注意不能用 asyncio.sleep(0)：被替换的就是全局 asyncio.sleep，会递归调用自己。
        if seconds != 10:
            sleeps.append(seconds)
        await _ORIGINAL_ASYNCIO_SLEEP(0)

    monkeypatch.setattr(operation_worker.asyncio, "sleep", fake_sleep)
    store = _WorkerStore(_media_record(state="partial", phase="media_identity_incomplete"))
    asyncio.run(run_worker(
        {"operation_id": "op_media", "worker_token": "worker", "kind": "media", "request": {}},
        store=store, observation_seconds=14400, poll_seconds=30,
    ))
    assert sleeps == []
    recover.assert_not_awaited()
    assert not store.released
    assert store.updated_state is None
    finalize.assert_not_awaited()


def test_run_worker_caps_static_partial_polls_and_keeps_cleanup_protection(monkeypatch):
    from src import operation_worker

    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_1"))
    _set_worker_env(monkeypatch, finalize)
    recover = AsyncMock()
    monkeypatch.setattr(media_jobs, "recover_media_job", recover)
    sleeps = []

    async def fake_sleep(seconds):
        # 只记录轮询用的 sleep：_heartbeat 也用 asyncio.sleep(10)，那是心跳保活，
        # 不是本用例要断言的轮询间隔。
        if seconds != 10:
            sleeps.append(seconds)
        # 必须真正让出控制权：monkeypatch 换掉的是整个 asyncio.sleep，不 await 的话
        # _heartbeat 的 while 变成忙等死循环，finally 里 heartbeat.cancel() 对它无效，
        # asyncio.run 退出会一直等这个 task —— 整个用例挂死。
        # 注意不能用 asyncio.sleep(0)：被替换的就是全局 asyncio.sleep，会递归调用自己。
        await _ORIGINAL_ASYNCIO_SLEEP(0)

    monkeypatch.setattr(operation_worker.asyncio, "sleep", fake_sleep)
    store = _WorkerStore(_media_record(state="partial", phase="media_artifact_not_observed"))
    asyncio.run(run_worker(
        {"operation_id": "op_media", "worker_token": "worker", "kind": "media", "request": {}},
        store=store, observation_seconds=14400, poll_seconds=30,
    ))
    assert len(sleeps) == operation_worker._MAX_MEDIA_ARTIFACT_POLLS["video"]
    assert recover.await_count == operation_worker._MAX_MEDIA_ARTIFACT_POLLS["video"]
    assert not store.released
    assert store.updated_state is None
    finalize.assert_not_awaited()


@pytest.mark.parametrize("operation_name", ["gemini_deep_research", "gemini_notebook_chat"])
def test_repair_operation_cleanup_releases_stale_uncollected_deep_research_and_notebook_chat(
    tmp_path, monkeypatch, operation_name
):
    from gemini_web_core.infrastructure.operation_store import OperationStore
    from src.services.background import (
        TASK_UNCOLLECTED_RELEASE_SECONDS,
        _resolve_positive_int_env,
        repair_operation_cleanup,
    )

    monkeypatch.setenv("GEMINI_PSID", "synthetic-uncollected-account")
    now = [1_700_000_000.0]
    store = OperationStore(tmp_path / "operations.sqlite3", clock=lambda: now[0])
    op_id = f"op_{operation_name}_stale"
    store.create(op_id, operation_name, retain_chat=False)
    store.update(op_id, state="completed", phase="completed", upstream_chat_id="c_stale1234567890")
    now[0] += TASK_UNCOLLECTED_RELEASE_SECONDS + 5

    scheduled: list[tuple[str, dict]] = []
    repaired = repair_operation_cleanup(
        store,
        lambda _cid: None,
        lambda cid, **kwargs: scheduled.append((cid, kwargs)),
    )
    assert repaired == 1
    assert not store.get(op_id).cleanup_protected
    assert scheduled == [(
        "c_stale1234567890",
        {
            "retain_chat": False,
            "delete_after_seconds": 0,
            "reschedule_pending": True,
            "source": f"{operation_name}:uncollected_expired",
        },
    )]

    monkeypatch.setenv("GEMINI_TEST_INT_ENV", "not-a-number")
    assert _resolve_positive_int_env("GEMINI_TEST_INT_ENV", 1800) == 1800
    monkeypatch.setenv("GEMINI_TEST_INT_ENV", "-5")
    assert _resolve_positive_int_env("GEMINI_TEST_INT_ENV", 1800) == 1800
    monkeypatch.setenv("GEMINI_TEST_INT_ENV", "900")
    assert _resolve_positive_int_env("GEMINI_TEST_INT_ENV", 1800) == 900
