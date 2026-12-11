"""SQLite schema and additive migrations for the local operation ledger."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 6
_V1_COLUMNS = {
    "operation_id", "operation", "state", "phase", "created_at", "updated_at",
    "upstream_chat_id", "upstream_operation_id", "verification_status",
}
# Each migration applies only to its recognized predecessor shape. Some
# historical databases have a sparse schema or a version lower than their columns.
_COLUMN_MIGRATIONS = (
    (2, {
        "retain_chat": "INTEGER NOT NULL DEFAULT 1",
        "delete_after_seconds": "INTEGER",
        "cleanup_state": "TEXT NOT NULL DEFAULT 'not_scheduled'",
    }),
    (3, {"cleanup_protected": "INTEGER NOT NULL DEFAULT 1"}),
    (4, {"requested_model": "TEXT", "thinking_level": "TEXT"}),
    (5, {
        "artifact_state": "TEXT",
        "effective_backend": "TEXT",
        "error_code": "TEXT",
        "filename": "TEXT",
        "heartbeat_at": "REAL",
        "media_type": "TEXT",
        "output_dir": "TEXT",
        "request_model": "TEXT",
        "upstream_candidate_id": "TEXT",
        "upstream_response_id": "TEXT",
        "worker_pid": "INTEGER",
        "worker_token": "TEXT",
    }),
    (6, {"account_key": "TEXT", "account_binding_pending": "INTEGER NOT NULL DEFAULT 0"}),
)
_COLUMNS = _V1_COLUMNS.union(*(additions for _, additions in _COLUMN_MIGRATIONS))

_AUXILIARY_TABLES = {
    "task_schedule_guards": """
        account_key TEXT NOT NULL, schedule_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        observed_at REAL NOT NULL, PRIMARY KEY(account_key,schedule_id)""",
    "operation_artifacts": """
        operation_id TEXT NOT NULL, artifact_id TEXT NOT NULL,
        kind TEXT NOT NULL, mime_type TEXT NOT NULL, local_path TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
        PRIMARY KEY (operation_id, artifact_id)""",
    "task_file_manifests": """
        operation_id TEXT PRIMARY KEY, account_key TEXT NOT NULL,
        response_id TEXT NOT NULL, candidate_id TEXT NOT NULL, file_count INTEGER NOT NULL""",
    "task_inputs": """
        operation_id TEXT NOT NULL, input_id TEXT NOT NULL, account_key TEXT NOT NULL,
        previous_response_id TEXT NOT NULL, previous_candidate_id TEXT NOT NULL,
        created_at REAL NOT NULL, PRIMARY KEY (operation_id,input_id)""",
    "web_task_approval_claims": """
        account_key TEXT NOT NULL, chat_id TEXT NOT NULL, response_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY (account_key,chat_id,response_id,candidate_id)""",
    "web_task_delete_claims": """
        account_key TEXT NOT NULL, chat_id TEXT NOT NULL, title_digest TEXT NOT NULL,
        PRIMARY KEY (account_key,chat_id,title_digest)""",
    "operation_image_sources": """
        operation_id TEXT PRIMARY KEY, source_operation_id TEXT NOT NULL, source_artifact_id TEXT NOT NULL""",
}
_REQUIRED_TABLES = {"operations", *_AUXILIARY_TABLES}


def _operation_columns(connection: sqlite3.Connection) -> set[str]:
    return {row[1] for row in connection.execute("PRAGMA table_info(operations)")}


def _supported_version(connection: sqlite3.Connection) -> int:
    version: int = connection.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("operation database schema is newer than supported")
    return version


def read_schema_ready(connection: sqlite3.Connection) -> bool:
    if _supported_version(connection) < SCHEMA_VERSION:
        return False
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not _REQUIRED_TABLES.issubset(tables):
        return False
    if _operation_columns(connection) != _COLUMNS:
        raise RuntimeError("operation database schema is incompatible")
    return True


def _migrate_operation_columns(connection: sqlite3.Connection, version: int) -> None:
    columns = _operation_columns(connection)
    if columns != _COLUMNS:
        predecessor = _V1_COLUMNS.copy()
        for target_version, additions in _COLUMN_MIGRATIONS:
            if version < target_version and columns == predecessor:
                for column, declaration in additions.items():
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {column} {declaration}")
                columns.update(additions)
            predecessor.update(additions)
        if columns != _COLUMNS:
            raise RuntimeError("operation database schema is incompatible")
    if version < SCHEMA_VERSION:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def initialize_schema(connection: sqlite3.Connection, *, read_only: bool = False) -> None:
    """Leave schema setup in the caller's transaction along with its requested operation."""
    if not read_only:
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            # :memory: or read-only filesystems cannot switch journal mode.
            pass
    connection.execute("BEGIN IMMEDIATE")
    version = _supported_version(connection)
    connection.execute(
        """CREATE TABLE IF NOT EXISTS operations (
            operation_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
            state TEXT NOT NULL, phase TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            upstream_chat_id TEXT, upstream_operation_id TEXT,
            verification_status TEXT NOT NULL,
            retain_chat INTEGER NOT NULL DEFAULT 1, delete_after_seconds INTEGER,
            cleanup_state TEXT NOT NULL DEFAULT 'not_scheduled',
            cleanup_protected INTEGER NOT NULL DEFAULT 1,
            requested_model TEXT, thinking_level TEXT
        )"""
    )
    _migrate_operation_columns(connection, version)
    for table, definition in _AUXILIARY_TABLES.items():
        connection.execute(f"CREATE TABLE IF NOT EXISTS {table} ({definition})")
    # Older v6 writers can expire a child operation too.
    connection.execute(
        """CREATE TRIGGER IF NOT EXISTS operation_image_sources_delete AFTER DELETE ON operations
            BEGIN DELETE FROM operation_image_sources WHERE operation_id=OLD.operation_id; END"""
    )
