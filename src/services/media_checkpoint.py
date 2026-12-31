"""A short-lived durable handoff between verified media publication and the core ledger.

Never store prompts, URLs, or response bodies. The handoff is scoped to the
operation/account/turn and exists only until the independently read ledger
contains those exact bytes. An interrupted worker can commit it without
downloading or regenerating the upstream result.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, cast

from gemini_web_core.infrastructure.account_identity import operation_account_matches
from ..domain import Artifact, ArtifactKind, ArtifactState
from .media_storage import _media_file_snapshot, verify_saved_media_file
from .task_result_storage import sync_task_directory

_MAX_CHECKPOINT_BYTES = 1_000_000


def _checkpoint_path(store: Any, record: Any) -> Path:
    operation_id = record.operation_id
    if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id):
        raise ValueError("invalid media checkpoint identity")
    root = Path(store.path).resolve().parent / "media-checkpoints"
    if root.is_symlink():
        raise ValueError("aliased media checkpoint root")
    return root / (operation_id + ".json")


def _identity(record: Any) -> list[str]:
    identity = [record.operation_id, record.account_key, record.upstream_chat_id,
                record.upstream_response_id, record.upstream_candidate_id, record.output_dir]
    if not all(isinstance(value, str) and value for value in identity) or not operation_account_matches(record):
        raise ValueError("unverified media checkpoint identity")
    return identity


def _verify_rows(record: Any, rows: list[dict]) -> None:
    destination = Path(record.output_dir)
    if destination != destination.resolve() or not destination.is_dir():
        raise ValueError("media destination changed")
    ids, paths = set(), set()
    for row in rows:
        if set(row) != {"artifact_id", "kind", "mime_type", "local_path", "size_bytes", "sha256"}:
            raise ValueError("invalid media checkpoint row")
        if not isinstance(row["local_path"], str):
            raise ValueError("invalid media checkpoint path")
        path = Path(row["local_path"])
        artifact_id = row["artifact_id"]
        if (not isinstance(artifact_id, str) or not artifact_id or artifact_id in ids or path in paths
                or path.parent != destination or path != path.resolve()
                or row["kind"] not in ("image", "audio", "video")
                or not isinstance(row["size_bytes"], int) or isinstance(row["size_bytes"], bool)
                or row["size_bytes"] <= 0 or not isinstance(row["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError("invalid media checkpoint row")
        ids.add(artifact_id)
        paths.add(path)
        verify_saved_media_file(path, size_bytes=row["size_bytes"], sha256=row["sha256"])
    if not rows or not operation_account_matches(record):
        raise ValueError("media checkpoint is unavailable")


def _artifact_rows(record: Any, artifacts: tuple[Artifact, ...]) -> list[dict]:
    rows = []
    for item in artifacts:
        if item.state != ArtifactState.LOCAL:
            raise ValueError("media checkpoint requires local artifacts")
        rows.append({
            "artifact_id": item.id, "kind": item.kind.value, "mime_type": item.mime_type,
            "local_path": item.local_path, "size_bytes": item.size_bytes,
            "sha256": item.verification.details.get("sha256"),
        })
    _verify_rows(record, rows)
    return rows


def read_pending_media_checkpoint(store: Any, record: Any) -> list[dict] | None:
    path = _checkpoint_path(store, record)
    if not os.path.lexists(path):
        return None
    identity = _identity(record)
    snapshot = _media_file_snapshot(path, max_size=_MAX_CHECKPOINT_BYTES)
    if snapshot.size > _MAX_CHECKPOINT_BYTES:
        raise ValueError("media checkpoint is too large")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(_MAX_CHECKPOINT_BYTES + 1)
        if (len(raw) != snapshot.size or hashlib.sha256(raw).hexdigest() != snapshot.digest
                or _media_file_snapshot(path) != snapshot):
            raise ValueError("media checkpoint changed")
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("version") != 1
                or value.get("identity") != identity or not isinstance(value.get("artifacts"), list)):
            raise ValueError("media checkpoint identity changed")
        rows = value["artifacts"]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid media checkpoint row")
        _verify_rows(record, rows)
        return cast(list[dict], rows)
    except (TypeError, KeyError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid media checkpoint") from error


def write_pending_media_checkpoint(store: Any, record: Any, artifacts: tuple[Artifact, ...]) -> list[dict]:
    rows = _artifact_rows(record, artifacts)
    identity = _identity(record)
    path = _checkpoint_path(store, record)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink():
        raise ValueError("aliased media checkpoint root")
    raw = json.dumps({"version": 1, "identity": identity, "artifacts": rows},
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > _MAX_CHECKPOINT_BYTES:
        raise ValueError("media checkpoint is too large")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".media-checkpoint-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if not operation_account_matches(record):
            raise ValueError("media checkpoint account changed")
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass  # Only the identical existing handoff is reusable.
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    sync_task_directory(path.parent)
    sync_task_directory(path.parent.parent)
    if read_pending_media_checkpoint(store, record) != rows:
        raise ValueError("media checkpoint changed")
    return rows


def verify_media_checkpoint_ledger(store: Any, record: Any, rows: list[dict], *, remove: bool = False) -> None:
    """Compare the core's committed bytes with the prior verified handoff."""
    ledger = store.get_media_artifacts(record.operation_id)
    if sorted(ledger, key=lambda item: item["artifact_id"]) != sorted(rows, key=lambda item: item["artifact_id"]):
        raise ValueError("media checkpoint and saved ledger disagree")
    _verify_rows(record, rows)
    if remove:
        path = _checkpoint_path(store, record)
        # A missing file means another verified reader already retired it.
        # Keep any changed or unverified handoff rather than following aliases.
        pending = read_pending_media_checkpoint(store, record)
        if pending is not None:
            if pending != rows:
                raise ValueError("media checkpoint changed")
            path.unlink()
            sync_task_directory(path.parent)


def checkpoint_artifacts(rows: list[dict]) -> tuple[Artifact, ...]:
    """Core's checkpoint independently hashes each path; keep the expected digest too."""
    from ..domain import ArtifactVerification, ArtifactVerificationStatus
    return tuple(Artifact(
        id=row["artifact_id"], kind=ArtifactKind(row["kind"]), state=ArtifactState.LOCAL,
        local_path=row["local_path"], mime_type=row["mime_type"], size_bytes=row["size_bytes"],
        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
            methods=("sha256_checked",), details={"sha256": row["sha256"]}),
    ) for row in rows)
