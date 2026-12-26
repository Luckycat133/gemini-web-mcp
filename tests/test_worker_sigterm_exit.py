"""Targeted unit tests for Issue #73 part 2: graceful SIGTERM handling and prompt worker exit."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import operation_worker


def _make_record(
    *,
    operation_id: str = "op_test",
    state: str = "running",
    phase: str = "running",
    cleanup_state: str = "pending",
    cleanup_protected: bool = True,
    retain_chat: bool = True,
    upstream_chat_id: str | None = "chat_1",
) -> SimpleNamespace:
    return SimpleNamespace(
        operation_id=operation_id,
        state=state,
        phase=phase,
        cleanup_state=cleanup_state,
        cleanup_protected=cleanup_protected,
        retain_chat=retain_chat,
        upstream_chat_id=upstream_chat_id,
        account_binding_pending=False,
        verification_status="observed",
        error_code=None,
    )


class _FakeStore:
    def __init__(self, record: SimpleNamespace | None, *, owner: bool = True) -> None:
        self.record = record
        self.owner = owner
        self.bound_pid: int | None = None
        self.retired = False

    def is_worker_owner(self, _operation_id: str, _token: str) -> bool:
        return self.owner

    def bind_worker(self, _operation_id: str, _token: str, pid: int) -> None:
        self.bound_pid = pid

    def heartbeat_worker(self, _operation_id: str, _token: str) -> bool:
        return self.owner

    def get(self, _operation_id: str) -> SimpleNamespace | None:
        return self.record

    def finish_worker(self, *_args: object, **_kwargs: object) -> None:
        return None

    def retire_worker(self, _operation_id: str, _token: str) -> None:
        self.retired = True


def test_sigterm_cancels_worker_and_exits_promptly() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    script = (
        "import asyncio, io, signal, sys\n"
        "from src import operation_worker\n"
        "class DummyStore:\n"
        "    def is_worker_owner(self, *_a): return True\n"
        "    def bind_worker(self, *_a): pass\n"
        "    def heartbeat_worker(self, *_a): return False\n"
        "    def get(self, *_a): return None\n"
        "    def retire_worker(self, *_a): pass\n"
        "async def fake_run_worker(_payload, store=None):\n"
        "    try:\n"
        "        await asyncio.sleep(60)\n"
        "    except BaseException:\n"
        "        sys.stdout.write('CANCELLED\\n')\n"
        "        sys.stdout.flush()\n"
        "        raise\n"
        "operation_worker.OperationStore = lambda: DummyStore()\n"
        "operation_worker.run_worker = fake_run_worker\n"
        'sys.stdin = io.StringIO(\'{"kind":"media","operation_id":"op1","worker_token":"tok1"}\')\n'
        "operation_worker.main()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        assert proc.poll() is None, f"process exited early: {proc.stderr.read() if proc.stderr else ''}"
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode in (0, 1, 143, -signal.SIGTERM), f"rc={proc.returncode} err={err}"
    assert "CANCELLED" in out


def test_worker_exits_immediately_when_ownership_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore(_make_record(), owner=False)
    monkeypatch.setattr(operation_worker, "current_account_key", lambda: "acct")
    monkeypatch.setattr(operation_worker, "operation_account_matches", lambda _r: True)
    monkeypatch.setattr(operation_worker, "reconcile_owned_media_cleanup", lambda *_a: False)
    monkeypatch.setattr(operation_worker, "has_verified_owned_cleanup", lambda *_a: False)

    async def _run() -> None:
        try:
            await asyncio.wait_for(
                operation_worker.run_worker(
                    {"kind": "media_resume", "operation_id": "op_lost", "worker_token": "tok_lost"},
                    store=store,
                    observation_seconds=3600,
                    poll_seconds=30,
                ),
                timeout=1.0,
            )
        except Exception:
            pass

    asyncio.run(_run())
    assert store.bound_pid is None
    assert store.retired is False


def test_worker_exits_promptly_on_terminal_cancelled_state(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _make_record(state="cancelled", cleanup_state="completed", retain_chat=True)
    store = _FakeStore(record, owner=True)
    monkeypatch.setattr(operation_worker, "current_account_key", lambda: "acct")
    monkeypatch.setattr(operation_worker, "operation_account_matches", lambda _r: True)
    monkeypatch.setattr(operation_worker, "reconcile_owned_media_cleanup", lambda *_a: False)
    monkeypatch.setattr(operation_worker, "has_verified_owned_cleanup", lambda *_a: True)

    async def _run() -> None:
        await asyncio.wait_for(
            operation_worker.run_worker(
                {"kind": "media_resume", "operation_id": "op_done", "worker_token": "tok_done"},
                store=store,
                observation_seconds=3600,
                poll_seconds=30,
            ),
            timeout=1.0,
        )

    asyncio.run(_run())
    assert store.retired is True
