from __future__ import annotations

import asyncio
from types import SimpleNamespace

import gemini_web_core.client_wrapper as client_wrapper
import src.operation_worker as operation_worker
import src.services.task_jobs as task_jobs
import src.services.task_jobs.execution as task_jobs_execution


class FakeStore:
    def __init__(self, record, *, prev_turn=None, has_input=False):
        self.record = record
        self.prev_turn = prev_turn
        self._has_input = has_input
        self.checkpoint_calls = []
        self.finish_calls = []

    def get(self, operation_id):
        if self.record is None or self.record.operation_id != operation_id:
            return None
        return self.record

    def is_worker_owner(self, operation_id, worker_token):
        return self.record is not None and self.record.operation_id == operation_id and bool(worker_token)

    def bind_worker(self, operation_id, worker_token, pid):
        return True

    def heartbeat(self, operation_id, worker_token):
        return True

    def retire_worker(self, operation_id, token):
        return True

    def latest_task_input_previous_turn(self, operation_id):
        if callable(self.prev_turn):
            return self.prev_turn(operation_id)
        return self.prev_turn

    def has_task_input(self, operation_id):
        if callable(self._has_input):
            return self._has_input(operation_id)
        return self._has_input

    def checkpoint_media(self, operation_id, *, worker_token, chat_id, response_id, candidate_id):
        self.checkpoint_calls.append({
            'operation_id': operation_id,
            'worker_token': worker_token,
            'chat_id': chat_id,
            'response_id': response_id,
            'candidate_id': candidate_id,
        })
        self.record.upstream_chat_id = chat_id
        self.record.upstream_response_id = response_id
        self.record.upstream_candidate_id = candidate_id
        return True

    def finish_worker(self, operation_id, *, worker_token, state, phase, verification_status=None, error=None, cleanup_protected=None, **kwargs):
        call = {
            'operation_id': operation_id,
            'worker_token': worker_token,
            'state': state,
            'phase': phase,
            'verification_status': verification_status,
            'error': error,
            'cleanup_protected': cleanup_protected,
            **kwargs,
        }
        self.finish_calls.append(call)
        if self.record.state == 'completed' and kwargs.get('error_code') == 'WORKER_INTERRUPTED':
            return True
        self.record.state = state
        self.record.phase = phase
        if verification_status is not None:
            self.record.verification_status = verification_status
        if cleanup_protected is not None:
            self.record.cleanup_protected = cleanup_protected
        return True


def _make_record(**overrides):
    defaults = {
        'operation_id': 'op_1',
        'operation': 'gemini_run_task',
        'upstream_chat_id': 'c_123',
        'upstream_response_id': None,
        'upstream_candidate_id': None,
        'account_key': 'acct-1',
        'state': 'running',
        'phase': 'task_running',
        'cleanup_protected': True,
        'verification_status': None,
        'account_binding_pending': False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _patch_client_and_account(monkeypatch, *, fetch_recent=None, fetch_meta=None):
    async def _init_client():
        return None

    fake_client = object()
    monkeypatch.setattr(client_wrapper, 'initialize_client', _init_client)
    monkeypatch.setattr(client_wrapper, 'get_gemini_client', lambda: fake_client)
    monkeypatch.setattr(task_jobs, 'initialize_client', _init_client, raising=False)
    monkeypatch.setattr(task_jobs, 'get_gemini_client', lambda: fake_client, raising=False)
    monkeypatch.setattr(task_jobs_execution, 'operation_account_matches', lambda rec: True)
    monkeypatch.setattr(operation_worker, 'operation_account_matches', lambda rec: True)
    if fetch_recent is not None:
        monkeypatch.setattr(task_jobs, 'fetch_recent_task_turns', fetch_recent, raising=False)
    if fetch_meta is not None:
        monkeypatch.setattr(task_jobs, 'fetch_task_metadata', fetch_meta, raising=False)


def test_recover_task_job_binds_continuation_turn_and_completes(monkeypatch):
    record = _make_record()
    store = FakeStore(record, prev_turn=('r_prev', 'rc_prev'))

    async def _fetch_recent(client, cid, limit=20):
        return [
            {'chat_id': 'c_123', 'rid': 'r_new', 'rcid': 'rc_new'},
            {'chat_id': 'c_123', 'rid': 'r_prev', 'rcid': 'rc_prev'},
        ]

    async def _fetch_meta(client, cid):
        return {'chat_id': 'c_123', 'upstream_status': 3}

    _patch_client_and_account(monkeypatch, fetch_recent=_fetch_recent, fetch_meta=_fetch_meta)

    asyncio.run(task_jobs_execution.recover_task_job(record, store=store, worker_token='tok_1'))

    assert len(store.checkpoint_calls) == 1
    assert store.checkpoint_calls[0]['chat_id'] == 'c_123'
    assert store.checkpoint_calls[0]['response_id'] == 'r_new'
    assert store.checkpoint_calls[0]['candidate_id'] == 'rc_new'
    assert record.upstream_response_id == 'r_new'
    assert record.upstream_candidate_id == 'rc_new'
    assert store.finish_calls
    last_finish = store.finish_calls[-1]
    assert last_finish['state'] == 'completed'
    assert last_finish['phase'] == 'task_completed'
    assert last_finish['verification_status'] == 'task_completed_verified'


def test_recover_task_job_does_not_bind_older_turn(monkeypatch):
    record = _make_record()
    store = FakeStore(record, prev_turn=('r_prev', 'rc_prev'))

    async def _fetch_recent(client, cid, limit=20):
        return [
            {'chat_id': 'c_123', 'rid': 'r_prev', 'rcid': 'rc_prev'},
            {'chat_id': 'c_123', 'rid': 'r_older', 'rcid': 'rc_older'},
        ]

    _patch_client_and_account(monkeypatch, fetch_recent=_fetch_recent)

    asyncio.run(task_jobs_execution.recover_task_job(record, store=store, worker_token='tok_1'))

    assert store.checkpoint_calls == []
    assert store.finish_calls
    last_finish = store.finish_calls[-1]
    assert last_finish['state'] == 'partial'
    assert last_finish['phase'] == 'task_identity_incomplete'


def test_recover_task_job_fails_closed_when_previous_turn_missing(monkeypatch):
    record = _make_record()
    store = FakeStore(record, prev_turn=('r_prev', 'rc_prev'))

    async def _fetch_recent(client, cid, limit=20):
        return [{'chat_id': 'c_123', 'rid': 'r_other', 'rcid': 'rc_other'}]

    _patch_client_and_account(monkeypatch, fetch_recent=_fetch_recent)

    asyncio.run(task_jobs_execution.recover_task_job(record, store=store, worker_token='tok_1'))

    assert store.checkpoint_calls == []
    assert store.finish_calls
    last_finish = store.finish_calls[-1]
    assert last_finish['state'] == 'partial'
    assert last_finish['phase'] == 'task_identity_incomplete'

def test_recover_task_job_skips_fetch_when_no_previous_turn(monkeypatch):
    record = _make_record()
    store = FakeStore(record, prev_turn=None)
    fetch_calls = []

    async def _fetch_recent(client, cid, limit=20):
        fetch_calls.append((client, cid, limit))
        return []

    _patch_client_and_account(monkeypatch, fetch_recent=_fetch_recent)

    asyncio.run(task_jobs_execution.recover_task_job(record, store=store, worker_token='tok_1'))

    assert fetch_calls == []
    assert store.finish_calls
    last_finish = store.finish_calls[-1]
    assert last_finish['state'] == 'partial'
    assert last_finish['phase'] == 'task_identity_incomplete'

def test_run_worker_bounds_task_identity_incomplete_without_task_input(monkeypatch):
    record = _make_record(state='partial', phase='task_identity_incomplete', cleanup_protected=True)
    store = FakeStore(record, has_input=False)
    recover_calls = 0

    async def _fake_recover(rec, *, store, worker_token):
        nonlocal recover_calls
        recover_calls += 1
        rec.state = 'partial'
        rec.phase = 'task_identity_incomplete'
        rec.cleanup_protected = True
        rec.upstream_chat_id = 'c_123'

    monkeypatch.setattr(operation_worker, 'operation_account_matches', lambda rec: True)
    monkeypatch.setattr(operation_worker, 'current_account_key', lambda: 'acct-1', raising=False)
    monkeypatch.setattr(task_jobs, 'recover_task_job', _fake_recover)
    monkeypatch.setattr(task_jobs_execution, 'recover_task_job', _fake_recover)

    asyncio.run(
        operation_worker.run_worker(
            {'kind': 'task_resume', 'operation_id': 'op_1', 'worker_token': 'tok_1'},
            store=store,
            observation_seconds=60,
            poll_seconds=0.001,
        )
    )

    assert recover_calls == operation_worker._MAX_STATIC_FAILURE_POLLS
    assert recover_calls == 3

def test_run_worker_continues_polling_when_has_task_input_is_true(monkeypatch):
    record = _make_record(state='partial', phase='task_identity_incomplete', cleanup_protected=True)
    store = FakeStore(record, has_input=True)
    recover_calls = 0

    async def _fake_recover(rec, *, store, worker_token):
        nonlocal recover_calls
        recover_calls += 1
        if recover_calls >= 5:
            rec.state = 'completed'
            rec.phase = 'task_completed'
            rec.cleanup_protected = False
            store.record.state = 'completed'
            store.record.phase = 'task_completed'
            store.record.cleanup_protected = False
        else:
            rec.state = 'partial'
            rec.phase = 'task_identity_incomplete'
            rec.cleanup_protected = True
            rec.upstream_chat_id = 'c_123'

    import src.services.operations as operations_mod

    class _FakeOperationService:
        def __init__(self, *args, **kwargs):
            pass

        async def get_result(self, operation_id):
            record.cleanup_protected = False
            return None

    monkeypatch.setattr(operation_worker, 'operation_account_matches', lambda rec: True)
    monkeypatch.setattr(operation_worker, 'current_account_key', lambda: 'acct-1', raising=False)
    monkeypatch.setattr(operations_mod, 'OperationService', _FakeOperationService)
    monkeypatch.setattr(task_jobs, 'recover_task_job', _fake_recover)
    monkeypatch.setattr(task_jobs_execution, 'recover_task_job', _fake_recover)

    asyncio.run(
        operation_worker.run_worker(
            {'kind': 'task_resume', 'operation_id': 'op_1', 'worker_token': 'tok_1'},
            store=store,
            observation_seconds=60,
            poll_seconds=0.001,
        )
    )

    assert recover_calls == 5
    assert recover_calls > operation_worker._MAX_STATIC_FAILURE_POLLS
    assert store.record.state == 'completed'
