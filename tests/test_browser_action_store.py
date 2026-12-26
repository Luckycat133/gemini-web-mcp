from concurrent.futures import ThreadPoolExecutor
import os
import sqlite3

import pytest

from src.infrastructure import browser_action_store as module
from src.infrastructure.browser_action_store import BrowserActionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-a')
    return BrowserActionStore(tmp_path / 'private' / 'operations.sqlite3')


def claim(store, **overrides):
    args = {'account_key': 'account-a', 'chat_id': 'c_fixture', 'response_id': 'r_fixture',
            'action_id': 'action_' + 'a' * 25, 'action': 'click', 'expected_frame_sha256': 'a' * 64}
    args.update(overrides)
    return store.claim(**args)


def test_concurrent_claim_and_restart_are_at_most_once(store):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim(store), range(12)))
    assert sum(item['new'] for item in results) == 1
    reopened = BrowserActionStore(store.path)
    assert not claim(reopened)['new']
    assert reopened.read('account-a', 'action_' + 'a' * 25)['state'] == 'claimed'
    assert os.stat(store.path).st_mode & 0o777 == 0o600
    assert os.stat(store.path.parent).st_mode & 0o777 == 0o700


def test_conflicting_identity_never_changes_record(store):
    original = claim(store)
    for field, value in [('chat_id', 'other'), ('response_id', 'other'), ('action', 'key'),
                         ('expected_frame_sha256', 'b' * 64)]:
        with pytest.raises(ValueError):
            claim(store, **{field: value})
    assert store.read('account-a', original['action_id'])['state'] == 'claimed'


def test_monotonic_transitions_and_evidence_upgrade(store):
    action_id = claim(store)['action_id']
    assert store.finish('account-a', action_id, state='dispatched')
    assert store.finish('account-a', action_id, state='outcome_unverified')
    assert not store.finish('account-a', action_id, state='dispatched')
    assert store.finish('account-a', action_id, state='verified', artifact_id='art_fixture')
    assert not store.finish('account-a', action_id, state='outcome_unverified')
    assert not store.finish('account-a', action_id, state='verified', artifact_id='other')
    assert store.read('account-a', action_id)['artifact_id'] == 'art_fixture'


def test_account_isolation_and_switch_during_write_rolls_back(store, monkeypatch):
    first = claim(store)
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-b')
    assert store.read('account-b', first['action_id']) is None
    other = claim(store, account_key='account-b')
    assert other['new']
    with pytest.raises(ValueError):
        store.finish('account-a', first['action_id'], state='verified')
    calls = iter(['account-b', 'account-b', 'account-b', 'account-a'])
    monkeypatch.setattr(module, 'current_account_key', lambda: next(calls, 'account-a'))
    with pytest.raises(ValueError):
        claim(store, account_key='account-b', action_id='action_' + 'b' * 25)
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-b')
    assert store.read('account-b', 'action_' + 'b' * 25) is None


@pytest.mark.parametrize('changes', [
    {'action_id': 'short'}, {'chat_id': ''}, {'response_id': ' '}, {'action': 'move'},
    {'action': []}, {'expected_frame_sha256': 'secret'}, {'account_key': 'other'},
])
def test_invalid_claim_fails_before_file_creation(store, changes):
    with pytest.raises(ValueError):
        claim(store, **changes)
    assert not store.path.exists() and not store.path.parent.exists()


def test_metadata_only_and_no_schema_version_change(store):
    original = claim(store)
    assert store.finish('account-a', original['action_id'], state='dispatched')
    with sqlite3.connect(store.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 0
        columns = {row[1] for row in db.execute('PRAGMA table_info(browser_actions)')}
    assert columns == {'account_key', 'action_id', 'chat_id', 'response_id', 'action',
                       'expected_frame_sha256', 'state', 'artifact_id', 'created_at', 'updated_at', 'candidate_id'}
    with pytest.raises(TypeError):
        claim(store, text='SECRET', x=100)
    assert b'SECRET' not in store.path.read_bytes()


def test_empty_account_scope_raises_value_error(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-a')
    monkeypatch.setattr(module, 'account_key_scope', lambda _: ())
    BrowserActionStore(tmp_path / 'private' / 'operations.sqlite3')
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute(
        'CREATE TABLE browser_actions ('
        'account_key TEXT, action_id TEXT, chat_id TEXT, response_id TEXT, '
        'action TEXT, expected_frame_sha256 TEXT, state TEXT, artifact_id TEXT, '
        'created_at REAL, updated_at REAL, candidate_id TEXT)'
    )
    with pytest.raises(ValueError, match='Account identity could not be verified'):
        module._find_action(conn, 'account-a', 'action_' + 'a' * 25)
    conn.close()


def test_connect_rejects_symlink_db_file(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-a')
    real_db = tmp_path / 'real.sqlite3'
    real_db.write_bytes(b'')
    link_db = tmp_path / 'private' / 'operations.sqlite3'
    link_db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    link_db.symlink_to(real_db)
    store = BrowserActionStore(link_db)
    with pytest.raises(OSError):
        claim(store)


def test_connect_rejects_symlink_ancestor_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-a')
    real_dir = tmp_path / 'real_private'
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / 'private'
    link_dir.symlink_to(real_dir)
    store = BrowserActionStore(link_dir / 'operations.sqlite3')
    with pytest.raises(ValueError, match='Refusing to open through symlink directory'):
        claim(store)


def test_claim_migrates_legacy_table_without_candidate_id(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-a')
    db_path = tmp_path / 'private' / 'operations.sqlite3'
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sqlite3.connect(db_path) as db:
        db.execute('''CREATE TABLE browser_actions (
            account_key TEXT NOT NULL, action_id TEXT NOT NULL,
            chat_id TEXT NOT NULL, response_id TEXT NOT NULL, action TEXT NOT NULL,
            expected_frame_sha256 TEXT NOT NULL, state TEXT NOT NULL,
            artifact_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (account_key, action_id))''')
        db.commit()
    store = BrowserActionStore(db_path)
    claimed = claim(store, candidate_id='rc_migrated')
    assert claimed['new'] is True
    assert claimed['candidate_id'] == 'rc_migrated'


def test_finish_invalid_transitions_and_artifact_conflict(store):
    action_id = claim(store)['action_id']
    with pytest.raises(ValueError, match='Invalid action state'):
        store.finish('account-a', action_id, state='claimed')
    with pytest.raises(ValueError, match='Artifact requires verified outcome'):
        store.finish('account-a', action_id, state='dispatched', artifact_id='art_1')
    assert store.finish('account-a', action_id, state='verified', artifact_id='art_1')
    assert not store.finish('account-a', action_id, state='dispatched')
    assert not store.finish('account-a', action_id, state='verified', artifact_id='art_2')


def test_read_account_scope_mismatch_rejected(store, monkeypatch):
    claimed = claim(store)
    monkeypatch.setattr(module, 'current_account_key', lambda: 'account-b')
    assert store.read('account-b', claimed['action_id']) is None
    with pytest.raises(ValueError, match='Account identity could not be verified'):
        store.read('account-a', claimed['action_id'])
