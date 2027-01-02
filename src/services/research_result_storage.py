"""Account-bound full Research reports, stored outside the metadata database."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any
from urllib.parse import urlsplit

from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from gemini_web_core.infrastructure.account_identity import operation_account_matches

from ..domain.operation_text import OPERATION_TEXT_PREVIEW_CHARS

RESEARCH_REPORT_PREVIEW_CHARS = OPERATION_TEXT_PREVIEW_CHARS
MAX_RESEARCH_REPORT_BYTES = 50_000_000
RESEARCH_OPERATIONS = frozenset({"gemini_research", "gemini_deep_research"})


class ResearchResultUnavailable(RuntimeError):
    """A saved report cannot currently be independently verified."""


def _report_identity(record: Any, path: Path) -> str:
    identity = "\0".join((str(path), record.account_key or "", record.upstream_chat_id or "",
                            record.upstream_response_id or "", record.upstream_candidate_id or ""))
    return "artifact_" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def research_destination(store: Any, record: Any) -> Path:
    handle = record.operation_id
    if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", handle):
        raise ResearchResultUnavailable("The report handle is invalid.")
    root = Path(store.path).resolve().parent
    directory = root / "artifacts" / handle
    for parent in (root / "artifacts", directory):
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ResearchResultUnavailable("The report directory changed.")
    return directory / "research-report.md"


def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_report_bytes(path: Path, *, expected_size: int | None = None) -> bytes:
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size <= 0
            or before.st_size > MAX_RESEARCH_REPORT_BYTES
            or (expected_size is not None and before.st_size != expected_size)):
        raise ResearchResultUnavailable("The saved report is not an unaliased nonempty regular file.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or _stat_identity(before) != _stat_identity(opened):
            raise ResearchResultUnavailable("The saved report changed while opening.")
        raw = stream.read(before.st_size + 1)
        after_read = os.fstat(stream.fileno())
    after = path.lstat()
    if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1 or after_read.st_nlink != 1
            or _stat_identity(before) != _stat_identity(after_read)
            or _stat_identity(before) != _stat_identity(after) or len(raw) != before.st_size):
        raise ResearchResultUnavailable("The saved report changed while reading.")
    if not raw.decode("utf-8").strip():
        raise ResearchResultUnavailable("The saved report body is empty.")
    return raw


def _record_identity(record: Any) -> tuple:
    return tuple(getattr(record, key, None) for key in
        ("operation", "account_key", "upstream_chat_id", "upstream_response_id",
         "upstream_candidate_id", "upstream_operation_id"))


def _check_record(store: Any, record: Any) -> None:
    current = store.get(record.operation_id)
    if (record.operation not in RESEARCH_OPERATIONS or current is None
            or _record_identity(current) != _record_identity(record)
            or not operation_account_matches(record)):
        raise ResearchResultUnavailable("The report operation identity changed.")


def _checkpoint_path(store: Any, record: Any) -> Path:
    return research_destination(store, record).with_name(".research-report-checkpoint.json")


def _checkpoint_value(record: Any, path: Path, size: int, digest: str, stage: str) -> dict:
    return {"version": 1, "identity": [record.operation_id, *_record_identity(record)],
            "artifact_id": _report_identity(record, path), "size_bytes": size, "sha256": digest,
            "staged_name": stage}


def _pending_report(store: Any, record: Any) -> dict | None:
    path = _checkpoint_path(store, record)
    if not os.path.lexists(path):
        return None
    _check_record(store, record)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= 16_384:
            raise ResearchResultUnavailable("Invalid saved report checkpoint.")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if _stat_identity(os.fstat(stream.fileno())) != _stat_identity(before):
                raise ResearchResultUnavailable("The report checkpoint changed.")
            raw = stream.read(16_385)
            after = os.fstat(stream.fileno())
        final = path.lstat()
        if (len(raw) != before.st_size or _stat_identity(before) != _stat_identity(after)
                or _stat_identity(before) != _stat_identity(final) or final.st_nlink != 1):
            raise ResearchResultUnavailable("The report checkpoint changed.")
        value = json.loads(raw)
        if (not isinstance(value, dict) or not isinstance(value.get("size_bytes"), int)
                or isinstance(value["size_bytes"], bool) or not 0 < value["size_bytes"] <= MAX_RESEARCH_REPORT_BYTES
                or not isinstance(value.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
                or not isinstance(value.get("staged_name"), str)
                or not re.fullmatch(r"\.research-report-[A-Za-z0-9_-]{1,128}", value["staged_name"])
                or value != _checkpoint_value(record, research_destination(store, record),
                                             value["size_bytes"], value["sha256"], value["staged_name"])):
            raise ResearchResultUnavailable("The report checkpoint identity changed.")
        _check_record(store, record)
        return value
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
        raise ResearchResultUnavailable("The report checkpoint could not be verified.") from error


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_report_checkpoint(store: Any, record: Any, path: Path, size: int, digest: str, stage: str) -> None:
    value = _checkpoint_value(record, path, size, digest, stage)
    checkpoint = _checkpoint_path(store, record)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".research-checkpoint-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(value, separators=(",", ":")).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _check_record(store, record)
        try:
            os.link(temporary, checkpoint)
        except FileExistsError:
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    _sync_directory(path.parent)
    if _pending_report(store, record) != value:
        raise ResearchResultUnavailable("The original report checkpoint differs.")


def _retire_report_checkpoint(store: Any, record: Any, artifact: Artifact) -> None:
    pending = _pending_report(store, record)
    if pending is not None:
        if (pending["artifact_id"] != artifact.id or pending["size_bytes"] != artifact.size_bytes
                or pending["sha256"] != artifact.verification.details.get("sha256")):
            raise ResearchResultUnavailable("The saved report and checkpoint disagree.")
        path = _checkpoint_path(store, record)
        try:
            path.unlink(missing_ok=True)
            _sync_directory(path.parent)
        except OSError:
            # A matching checkpoint is harmless; a later read can verify it.
            pass


def _report_artifact(record: Any, path: Path, size: int, digest: str) -> Artifact:
    return Artifact(id=_report_identity(record, path), kind=ArtifactKind.REPORT, state=ArtifactState.LOCAL,
        title="Research report", mime_type="text/markdown", local_path=str(path), size_bytes=size,
        source_chat_id=record.upstream_chat_id, requested_backend=record.requested_model,
        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
            methods=("research_document_readback", "file_exists", "size_checked", "sha256_checked"),
            details={"sha256": digest}))


def load_research_result(store: Any, record: Any, *, include_text: bool) -> tuple[Artifact, str | None] | None:
    """Rehash the original report without authentication or remote access."""
    _check_record(store, record)
    rows = store.get_media_artifacts(record.operation_id)
    _check_record(store, record)
    if not rows:
        return None
    if len(rows) != 1 or rows[0]["kind"] != "report":
        raise ResearchResultUnavailable("The report manifest changed.")
    row = rows[0]
    path = research_destination(store, record)
    if row["local_path"] != str(path) or row["mime_type"] != "text/markdown":
        raise ResearchResultUnavailable("The report locator changed.")
    raw = _read_report_bytes(path, expected_size=row["size_bytes"])
    digest = hashlib.sha256(raw).hexdigest()
    identity = _report_identity(record, path)
    if digest != row["sha256"] or identity != row["artifact_id"]:
        raise ResearchResultUnavailable("The saved report bytes or identity changed.")
    pending = _pending_report(store, record)
    if pending is not None and pending != _checkpoint_value(record, path, len(raw), digest, pending["staged_name"]):
        raise ResearchResultUnavailable("The saved report and checkpoint disagree.")
    if research_destination(store, record) != path or store.get_media_artifacts(record.operation_id) != rows:
        raise ResearchResultUnavailable("The report manifest or directory changed.")
    _check_record(store, record)
    return _report_artifact(record, path, len(raw), digest), raw.decode("utf-8") if include_text else None


def _publish_checkpointed_report(store: Any, record: Any, pending: dict) -> bytes:
    """Publish only the exact receipt-bound stage; recover the link/unlink gap."""
    _check_record(store, record)
    destination = research_destination(store, record)
    staged = destination.with_name(pending["staged_name"])
    digest, size = pending["sha256"], pending["size_bytes"]
    if os.path.lexists(staged):
        info = staged.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ResearchResultUnavailable("The staged report changed.")
        if os.path.lexists(destination):
            final = destination.lstat()
            if (not stat.S_ISREG(final.st_mode) or (final.st_dev, final.st_ino) != (info.st_dev, info.st_ino)
                    or final.st_nlink != 2 or info.st_nlink != 2):
                raise ResearchResultUnavailable("An unrelated report already exists at the destination.")
        else:
            raw = _read_report_bytes(staged, expected_size=size)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ResearchResultUnavailable("The staged report digest changed.")
            _check_record(store, record)
            os.link(staged, destination)
            final = destination.lstat()
            if ((final.st_dev, final.st_ino) != (info.st_dev, info.st_ino) or final.st_nlink != 2):
                raise ResearchResultUnavailable("The published report identity changed.")
        # Both names point to our original stage (and no other hardlink).
        # Remove only the receipt-owned temporary name, then rehash.
        staged.unlink()
        _sync_directory(destination.parent)
    if research_destination(store, record) != destination:
        raise ResearchResultUnavailable("The report destination changed.")
    raw = _read_report_bytes(destination, expected_size=size)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ResearchResultUnavailable("The original report bytes changed.")
    _check_record(store, record)
    return raw


def recover_research_result(store: Any, record: Any, *, include_text: bool = True,
                            worker_token: str | None = None) -> tuple[Artifact, str | None] | None:
    """Commit a durable, account-bound publication left by an interrupted writer."""
    pending = _pending_report(store, record)
    if pending is None:
        return None
    if worker_token is not None and not store.is_worker_owner(record.operation_id, worker_token):
        raise ResearchResultUnavailable("The report worker changed.")
    path = research_destination(store, record)
    raw = _publish_checkpointed_report(store, record, pending)
    digest = hashlib.sha256(raw).hexdigest()
    _check_record(store, record)
    if worker_token is not None and not store.is_worker_owner(record.operation_id, worker_token):
        raise ResearchResultUnavailable("The report worker changed.")
    store.save_research_result_artifact(record, _report_artifact(record, path, len(raw), digest))
    saved = load_research_result(store, record, include_text=include_text)
    if saved is None or saved[0].verification.details.get("sha256") != digest:
        raise ResearchResultUnavailable("The recovered report could not be read back.")
    _retire_report_checkpoint(store, record, saved[0])
    return saved


def report_markdown(document: Any) -> str:
    """Require an actual ready report body; a completed plan is insufficient."""
    body = getattr(document, "content", None)
    if getattr(document, "ready", False) is not True or not isinstance(body, str) or not body.strip():
        raise ResearchResultUnavailable("A completed nonempty research document is required.")
    markdown = getattr(document, "markdown", None)
    text = markdown if isinstance(markdown, str) and markdown.strip() else body
    links = []
    for source in getattr(document, "sources", ()) or ():
        url = getattr(source, "url", None)
        title = getattr(source, "title", None)
        if not isinstance(url, str) or url in text:
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"https", "http"} or not parsed.hostname:
                continue
        except ValueError:
            continue
        label = title if isinstance(title, str) and title.strip() else url
        links.append(f"- [{label}]({url})")
    return text + ("\n\n## Sources\n" + "\n".join(links) if links else "")


def save_research_result(store: Any, record: Any, document: Any, *, worker_token: str | None = None) -> Artifact:
    """Atomically save the complete report and publish only its verified metadata."""
    _check_record(store, record)
    if worker_token is not None and not store.is_worker_owner(record.operation_id, worker_token):
        raise ResearchResultUnavailable("The report worker changed.")
    text = report_markdown(document)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_RESEARCH_REPORT_BYTES:
        raise ResearchResultUnavailable("The report exceeds the local storage limit.")
    previous = load_research_result(store, record, include_text=False)
    digest = hashlib.sha256(encoded).hexdigest()
    if previous is not None:
        if previous[0].verification.details["sha256"] != digest:
            raise ResearchResultUnavailable("The report differs from its original saved result.")
        _retire_report_checkpoint(store, record, previous[0])
        return previous[0]
    pending = _pending_report(store, record)
    if pending is not None:
        if pending["sha256"] != digest or pending["size_bytes"] != len(encoded):
            raise ResearchResultUnavailable("An interrupted report differs from the new response.")
        restored = recover_research_result(store, record, include_text=False, worker_token=worker_token)
        if restored is None:
            raise ResearchResultUnavailable("The original report receipt disappeared.")
        return restored[0]
    path = research_destination(store, record)
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(exist_ok=True, mode=0o700)
        research_destination(store, record)
        directory.chmod(0o700)
    research_destination(store, record)
    temporary: Path | None = None
    checkpoint_owned = False
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".research-report-", delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        # A crash before this checkpoint leaves only an unclaimed temporary
        # file. A crash after it can recover from the receipt without Gemini.
        for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
            _sync_directory(directory)
        _check_record(store, record)
        if worker_token is not None and not store.is_worker_owner(record.operation_id, worker_token):
            raise ResearchResultUnavailable("The report worker changed.")
        if os.path.lexists(path):
            raise ResearchResultUnavailable("An unclaimed report already exists.")
        _write_report_checkpoint(store, record, path, len(encoded), digest, temporary.name)
        checkpoint_owned = True
        pending = _pending_report(store, record)
        if pending is None:
            raise ResearchResultUnavailable("The original report receipt disappeared.")
        _publish_checkpointed_report(store, record, pending)
        _check_record(store, record)
        if worker_token is not None and not store.is_worker_owner(record.operation_id, worker_token):
            raise ResearchResultUnavailable("The report worker changed.")
        artifact = _report_artifact(record, path, len(encoded), digest)
        store.save_research_result_artifact(record, artifact)
    finally:
        if temporary is not None and not checkpoint_owned:
            # If the receipt write succeeded but its final readback failed,
            # never erase a potentially recoverable original stage.
            try:
                pending_now = _pending_report(store, record)
                if pending_now is None or pending_now["staged_name"] != temporary.name:
                    temporary.unlink(missing_ok=True)
            except (ResearchResultUnavailable, OSError, UnicodeError, TypeError, KeyError):
                pass
    loaded = load_research_result(store, record, include_text=False)
    if loaded is None or loaded[0].verification.details.get("sha256") != digest:
        raise ResearchResultUnavailable("The report metadata could not be read back.")
    _retire_report_checkpoint(store, record, loaded[0])
    return loaded[0]
