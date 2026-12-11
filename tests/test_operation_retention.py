"""Operation-owned metadata expires atomically with its retained parent."""
import sqlite3

import pytest

from src.infrastructure.operation_store import RETENTION_SECONDS, OperationStore

CHILD_TABLES = ('operation_artifacts', 'task_inputs', 'task_file_manifests', 'operation_image_sources')


def add_metadata(db, operation_id):
    db.execute('INSERT INTO operation_artifacts VALUES (?,?,?,?,?,?,?)',
               (operation_id, 'artifact', 'text', 'text/plain', '/fixture/not-a-real-artifact', 1, '0' * 64))
    db.execute('INSERT INTO task_inputs VALUES (?,?,?,?,?,?)',
               (operation_id, 'input', 'fixture-account', 'response', 'candidate', 0))
    db.execute('INSERT INTO task_file_manifests VALUES (?,?,?,?,?)',
               (operation_id, 'fixture-account', 'response', 'candidate', 0))
    db.execute('INSERT INTO operation_image_sources VALUES (?,?,?)',
               (operation_id, 'source-operation', 'source-artifact'))


def metadata_ids(store, table):
    with sqlite3.connect(store.path) as db:
        return {row[0] for row in db.execute(f'SELECT operation_id FROM {table}')}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv('GEMINI_PSID', 'synthetic-retention-account')
    now = [0.0]
    store = OperationStore(tmp_path / 'operations.sqlite', clock=lambda: now[0])
    for operation_id in ('expired', 'protected', 'unverified', 'existing'):
        store.create(operation_id, 'gemini_run_task')
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE operations SET cleanup_protected=0 WHERE operation_id IN ('expired','existing','unverified')")
        db.execute("UPDATE operations SET media_type='image', upstream_chat_id='c_unverified' WHERE operation_id='unverified'")
        for operation_id in ('expired', 'protected', 'unverified', 'existing', 'legacy-orphan'):
            add_metadata(db, operation_id)
        db.execute("INSERT INTO web_task_approval_claims VALUES ('account','chat','response','candidate','pending')")
        db.execute("INSERT INTO web_task_delete_claims VALUES ('account','chat','digest')")
        db.execute("INSERT INTO task_schedule_guards VALUES ('account','schedule','chat',0)")
    now[0] = RETENTION_SECONDS + 1.0
    return store


@pytest.mark.parametrize('entrypoint', ['create', 'create_or_get', 'delete_expired'])
def test_expiration_removes_all_owned_metadata_and_preserves_guarded_rows(ledger, entrypoint):
    if entrypoint == 'delete_expired':
        ledger.delete_expired('expired')
        kept = {'protected', 'unverified', 'existing', 'legacy-orphan'}
    else:
        getattr(ledger, entrypoint)('new', 'gemini_run_task')
        kept = {'protected', 'unverified'}
    assert ledger.get('expired') is None
    for table in CHILD_TABLES:
        assert metadata_ids(ledger, table) == kept, table
    assert ledger.get('protected').cleanup_protected
    assert ledger.get('unverified') is not None
    with sqlite3.connect(ledger.path) as db:
        for table in ('web_task_approval_claims', 'web_task_delete_claims', 'task_schedule_guards'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 1


def test_expired_existing_handle_and_its_metadata_survive_idempotent_claim(ledger):
    before = ledger.get('existing')
    record, created = ledger.create_or_get('existing', 'gemini_run_task')
    assert not created and record == before
    for table in CHILD_TABLES:
        assert metadata_ids(ledger, table) == {'protected', 'unverified', 'existing'}, table


def test_targeted_expiration_repairs_legacy_orphan_without_touching_other_records(ledger):
    ledger.delete_expired('legacy-orphan')
    for table in CHILD_TABLES:
        assert metadata_ids(ledger, table) == {'expired', 'protected', 'unverified', 'existing'}, table


@pytest.mark.parametrize('entrypoint', ['create', 'create_or_get'])
def test_failed_creation_rolls_back_expiration_and_metadata_cleanup(ledger, entrypoint):
    if entrypoint == 'create':
        with pytest.raises(sqlite3.IntegrityError):
            ledger.create('protected', 'gemini_run_task')
    else:
        with pytest.raises(PermissionError):
            ledger.create_or_get('new', 'gemini_generate_image', source_operation_id='missing', source_artifact_id='missing')
    assert ledger.get('expired') is not None
    for table in CHILD_TABLES:
        assert metadata_ids(ledger, table) == {'expired', 'protected', 'unverified', 'existing', 'legacy-orphan'}, table
