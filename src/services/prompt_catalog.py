"""Transactional local prompt catalogs shared by the two MCP presentation modes.

Catalog paths remain caller-owned and are not migrated or combined. Cooperative
writers serialize read/modify/publish on one persistent, empty sidecar lock per
canonical target; readers always observe fresh, complete disk snapshots.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time
from typing import Any, TextIO, TypeVar
import uuid


CATALOG_VERSION = "1.0"
MAX_CATALOG_BYTES = 32 * 1024 * 1024
LOCK_WAIT_SECONDS = 3.0
T = TypeVar("T")


class PromptCatalogError(ValueError):
    """A catalog cannot be interpreted safely; repairing it is a user decision."""


class PromptStorageError(OSError):
    """The mutation was not verified; all public messages are fixed, not raw I/O."""


class PromptConflict(PromptStorageError):
    """The location or current document changed before a verified publication."""


class PromptAlreadyExists(PromptConflict):
    """An absent catalog acquired a different owner before initial publication."""


class PromptCommitUncertain(PromptStorageError):
    """Publication may have committed; re-read the exact catalog, do not replay."""


def prompt_error_message(error: Exception) -> str:
    if isinstance(error, (PromptCatalogError, PromptStorageError)):
        return str(error)
    return "Prompt catalog operation failed; inspect the current library before retrying."


def _invalid_catalog() -> PromptCatalogError:
    return PromptCatalogError("Cannot read the prompt catalog; original data was preserved. Repair it and retry.")


def _unique_mapping(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid_catalog()
        result[key] = value
    return result


def _invalid_constant(_value: str) -> Any:
    raise _invalid_catalog()


def _validate_document(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict) or not isinstance(document.get("prompts"), dict):
        raise _invalid_catalog()
    if "version" in document and document["version"] != CATALOG_VERSION:
        raise PromptCatalogError("The prompt catalog version is unsupported; original data was preserved.")
    for key, record in document["prompts"].items():
        if not isinstance(key, str) or not key or not isinstance(record, dict):
            raise _invalid_catalog()
        if not isinstance(record.get("name"), str) or not isinstance(record.get("content"), str):
            raise _invalid_catalog()
        for field in ("id", "category", "description", "created_at", "updated_at"):
            if field in record and not isinstance(record[field], str):
                raise _invalid_catalog()
        # Imported catalogs may have absent or conflicting embedded IDs. The
        # mapping key is the exact identity, never the embedded ID; unrelated
        # records and extension fields are kept byte-semantically intact.
    return document


def _decode(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_CATALOG_BYTES:
        raise PromptCatalogError("The prompt catalog exceeds the local size limit; original data was preserved.")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_mapping, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise _invalid_catalog() from None
    return _validate_document(document)


@dataclass(frozen=True)
class _FileIdentity:
    device: int
    inode: int
    size: int
    mode: int
    links: int
    uid: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def of(cls, info: os.stat_result) -> "_FileIdentity":
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_nlink,
                   info.st_uid, info.st_mtime_ns, info.st_ctime_ns)

    @property
    def key(self) -> tuple[int, int]:
        return self.device, self.inode


@dataclass(frozen=True)
class _Snapshot:
    document: dict[str, Any]
    identity: _FileIdentity | None
    digest: str | None


def _empty_snapshot() -> _Snapshot:
    return _Snapshot({"version": CATALOG_VERSION, "prompts": {}}, None, None)


def _path_identity(directory: int, name: str) -> _FileIdentity | None:
    try:
        return _FileIdentity.of(os.stat(name, dir_fd=directory, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _read_regular(directory: int, name: str) -> tuple[bytes, _FileIdentity] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(name, flags, dir_fd=directory)
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            before = _FileIdentity.of(os.fstat(stream.fileno()))
            if not stat.S_ISREG(before.mode):
                raise _invalid_catalog()
            if before.size > MAX_CATALOG_BYTES:
                raise PromptCatalogError("The prompt catalog exceeds the local size limit; original data was preserved.")
            raw = stream.read(MAX_CATALOG_BYTES + 1)
            after = _FileIdentity.of(os.fstat(stream.fileno()))
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    if before != after or after != _path_identity(directory, name) or len(raw) != after.size:
        raise PromptConflict("The prompt catalog changed while it was being read; read it again before retrying.")
    return raw, after


class _BoundedWriter:
    def __init__(self, stream: TextIO):
        self.stream = stream
        self.count = 0

    def write(self, value: str) -> int:
        self.count += len(value.encode("utf-8"))
        if self.count > MAX_CATALOG_BYTES:
            raise PromptCatalogError("The updated prompt catalog exceeds the local size limit.")
        return self.stream.write(value)


class PromptCatalog:
    """One fixed canonical path, fresh reads, and serialized durable mutations."""

    def __init__(self, file_path: str | Path, *, create_parent: bool = False):
        try:
            self.requested_path = Path(file_path).expanduser().absolute()
            self.path = self.requested_path.resolve()
            if not self.path.name:
                raise ValueError("A catalog filename is required")
        except (OSError, RuntimeError, ValueError):
            raise PromptStorageError("The prompt catalog location could not be verified.") from None
        self.create_parent = create_parent

    def _check_binding(self) -> None:
        try:
            same = self.requested_path.resolve() == self.path
        except (OSError, RuntimeError, ValueError):
            same = False
        if not same:
            raise PromptConflict("The prompt catalog path changed; reopen the intended library before retrying.")

    def _check_directory(self, directory: int) -> None:
        self._check_binding()
        path = self.path.parent.stat(follow_symlinks=False)
        opened = os.fstat(directory)
        if not stat.S_ISDIR(path.st_mode) or (path.st_dev, path.st_ino) != (opened.st_dev, opened.st_ino):
            raise PromptConflict("The prompt catalog directory changed; no retry was attempted.")

    @contextmanager
    def _directory(self, *, write: bool, create_missing: bool = True) -> Iterator[int | None]:
        self._check_binding()
        if write and create_missing and self.create_parent:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            directory = os.open(self.path.parent, flags)
        except FileNotFoundError:
            if write and create_missing:
                raise PromptStorageError("The prompt catalog directory does not exist.") from None
            yield None
            return
        try:
            self._check_directory(directory)
            yield directory
        finally:
            os.close(directory)

    def _check_lock(self, directory: int, lock_name: str, fd: int) -> None:
        opened = _FileIdentity.of(os.fstat(fd))
        current = _path_identity(directory, lock_name)
        if (current is None or current.key != opened.key or opened.links != 1 or opened.size != 0
                or not stat.S_ISREG(opened.mode) or opened.uid != os.getuid()):
            raise PromptConflict("The prompt catalog lock location could not be verified.")

    @contextmanager
    def _locked(self, directory: int) -> Iterator[tuple[str, int]]:
        name = f".{self.path.name}.lock"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        locked = False
        try:
            self._check_lock(directory, name, fd)
            os.fchmod(fd, 0o600)
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise PromptStorageError("The prompt catalog is busy; read its current state before retrying.") from None
                    time.sleep(0.025)
            self._check_lock(directory, name, fd)
            self._check_directory(directory)
            yield name, fd
        finally:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            # Never unlink a shared lock inode: another process may already
            # have it open. It is empty and contains no prompt content.

    def _snapshot(self, directory: int) -> _Snapshot:
        observed = _read_regular(directory, self.path.name)
        if observed is None:
            return _empty_snapshot()
        raw, identity = observed
        return _Snapshot(_decode(raw), identity, hashlib.sha256(raw).hexdigest())

    def read(self) -> dict[str, Any]:
        try:
            for attempt in range(3):
                try:
                    with self._directory(write=False) as directory:
                        if directory is None:
                            return _empty_snapshot().document
                        result = self._snapshot(directory)
                        self._check_directory(directory)
                        return result.document
                except PromptConflict:
                    if attempt == 2:
                        raise
        except (PromptCatalogError, PromptStorageError):
            raise
        except (OSError, RuntimeError):
            raise PromptStorageError("The prompt catalog could not be read safely; original data was preserved.") from None
        raise AssertionError("unreachable catalog read")

    @staticmethod
    def _writable(snapshot: _Snapshot) -> None:
        identity = snapshot.identity
        if identity is not None and (identity.links != 1 or identity.uid != os.getuid()):
            raise PromptStorageError("Refusing to replace a hardlinked or foreign-owned prompt catalog.")

    @staticmethod
    def _unlink_owned(directory: int, stage: str, key: tuple[int, int]) -> None:
        with suppress(OSError):
            current = _path_identity(directory, stage)
            if current is not None and current.key == key:
                os.unlink(stage, dir_fd=directory)

    def _publish(
        self, directory: int, lock: tuple[str, int], original: _Snapshot,
        document: dict[str, Any], *, seed_bytes: bytes | None = None,
    ) -> None:
        self._writable(original)
        stage = f".{self.path.name}.{secrets.token_hex(12)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(stage, flags, 0o600, dir_fd=directory)
        key: tuple[int, int] | None = None
        published = False
        try:
            key = _FileIdentity.of(os.fstat(fd)).key
            if seed_bytes is None:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                    fd = -1
                    json.dump(document, _BoundedWriter(stream), ensure_ascii=False, indent=2, allow_nan=False)
                    stream.flush()
                    os.fchmod(stream.fileno(), original.identity.mode & 0o777 if original.identity else 0o600)
                    os.fsync(stream.fileno())
            else:
                with os.fdopen(fd, "wb") as stream:
                    fd = -1
                    stream.write(seed_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())

            observed = _read_regular(directory, stage)
            if observed is None or observed[1].key != key or _decode(observed[0]) != document:
                raise PromptStorageError("The staged prompt catalog was not verified; original data was preserved.")
            stage_digest = hashlib.sha256(observed[0]).hexdigest()
            self._check_directory(directory)
            self._check_lock(directory, *lock)
            if original.identity is None and _path_identity(directory, self.path.name) is not None:
                raise PromptAlreadyExists("A prompt catalog appeared before publication; read it before retrying.")
            current = self._snapshot(directory)
            if current.identity != original.identity or current.digest != original.digest:
                if original.identity is None and current.identity is not None:
                    raise PromptAlreadyExists("A prompt catalog appeared before publication; read it before retrying.")
                raise PromptConflict("The prompt catalog changed before publication; read the current library before retrying.")
            self._check_directory(directory)
            self._check_lock(directory, *lock)
            if _path_identity(directory, stage) != observed[1]:
                raise PromptConflict("The staged prompt catalog changed before publication.")

            if original.identity is None:
                # Atomic no-replace publication preserves a catalog created
                # by another writer even after our last absence observation.
                try:
                    os.link(stage, self.path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError:
                    raise PromptAlreadyExists("A prompt catalog appeared before publication; read it before retrying.") from None
                published = True
                linked_stage = _path_identity(directory, stage)
                if linked_stage is None or linked_stage.key != key:
                    raise PromptCommitUncertain("The published catalog staging identity is unverified; read it before retrying.")
                os.unlink(stage, dir_fd=directory)
            else:
                os.replace(stage, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
                published = True

            self._check_directory(directory)
            self._check_lock(directory, *lock)
            os.fsync(directory)
            saved = self._snapshot(directory)
            expected_mode = original.identity.mode & 0o777 if original.identity else 0o600
            if (saved.identity is None or saved.identity.key != key or saved.identity.links != 1
                    or saved.identity.uid != os.getuid() or saved.identity.mode & 0o777 != expected_mode
                    or saved.digest != stage_digest or saved.document != document):
                raise PromptCommitUncertain("Prompt catalog publication is unverified; read the current catalog before retrying.")
        except (ValueError, OSError, TypeError, RuntimeError) as error:
            # A late error may follow a visible replacement. Never roll back
            # or automatically replay it, including a failed directory fsync.
            if key is not None:
                with suppress(OSError):
                    current_target = _path_identity(directory, self.path.name)
                    published |= current_target is not None and current_target.key == key
            if published:
                raise PromptCommitUncertain(
                    "Prompt catalog publication is unverified; read the current catalog before retrying."
                ) from None
            if isinstance(error, (PromptCatalogError, PromptStorageError)):
                raise
            raise PromptStorageError("The prompt catalog could not be saved; the prior library was preserved.") from None
        finally:
            if fd >= 0:
                with suppress(OSError):
                    os.close(fd)
            if key is not None:
                self._unlink_owned(directory, stage, key)

    def mutate(self, change: Callable[[dict[str, dict[str, Any]]], tuple[T, bool]], *, create_missing: bool = True) -> T:
        try:
            with self._directory(write=True, create_missing=create_missing) as directory:
                if directory is None:
                    # A non-creating mutation on an absent parent observes an
                    # empty catalog without creating an unrelated directory.
                    value, changed = change({})
                    if changed:
                        raise PromptStorageError("The prompt catalog directory does not exist.")
                    return value
                with self._locked(directory) as lock:
                    current = self._snapshot(directory)
                    # Unknown top-level and per-record fields are not discarded.
                    document = deepcopy(current.document)
                    value, changed = change(document["prompts"])
                    if changed:
                        document["version"] = CATALOG_VERSION
                        document["updated_at"] = datetime.now().isoformat()
                        _validate_document(document)
                        self._publish(directory, lock, current, document)
                    return value
        except (PromptCatalogError, PromptStorageError):
            raise
        except (OSError, ValueError, TypeError, RuntimeError):
            raise PromptStorageError("The prompt catalog mutation was not verified; inspect the current library.") from None

    def seed(self, raw: bytes) -> bool:
        """Publish validated immutable defaults only if the target is absent."""
        try:
            with self._directory(write=True) as directory:
                assert directory is not None
                with self._locked(directory) as lock:
                    if _path_identity(directory, self.path.name) is not None:
                        return False
                    if self.requested_path.is_symlink():
                        raise PromptStorageError("Refusing to initialize defaults through a dangling catalog link.")
                    document = _decode(raw)
                    try:
                        self._publish(directory, lock, _empty_snapshot(), document, seed_bytes=raw)
                    except PromptAlreadyExists:
                        return False
                    return True
        except (PromptCatalogError, PromptStorageError):
            raise
        except (OSError, ValueError, TypeError, RuntimeError):
            raise PromptStorageError("The default prompt catalog could not be initialized safely.") from None


def _view(prompt_id: str, record: dict[str, Any]) -> dict[str, Any]:
    # The actual mapping key is the public identity, not a possibly mismatched
    # imported "id". Detached copies cannot modify a subsequent observation.
    return {**deepcopy(record), "id": prompt_id}


class PrimaryPromptManager:
    """UUID/ID-oriented compatibility interface over the shared catalog."""

    def __init__(self, file_path: str):
        self.file_path = file_path
        self._catalog = PromptCatalog(file_path)
        self._catalog.read()

    @property
    def prompts(self) -> dict[str, dict[str, Any]]:
        return {key: _view(key, value) for key, value in self._catalog.read()["prompts"].items()}

    def create_prompt(self, name: str, content: str, category: str = "通用", description: str = "") -> str:
        def change(data: dict[str, dict[str, Any]]) -> tuple[str, bool]:
            for _ in range(16):
                prompt_id = str(uuid.uuid4())
                if prompt_id not in data:
                    break
            else:
                raise PromptStorageError("Could not allocate a distinct prompt ID.")
            timestamp = datetime.now().isoformat()
            data[prompt_id] = {
                "id": prompt_id, "name": name, "content": content, "category": category,
                "description": description, "created_at": timestamp, "updated_at": timestamp,
            }
            return prompt_id, True
        return self._catalog.mutate(change)

    def get_prompt(self, prompt_id: str) -> dict[str, Any] | None:
        return self.prompts.get(prompt_id)

    def list_prompts(self, category: str | None = None) -> list[dict[str, Any]]:
        items = list(self.prompts.values())
        if category:
            items = [record for record in items if record.get("category", "") == category]
        return sorted(items, key=lambda record: record.get("created_at", ""), reverse=True)

    def category_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self.prompts.values():
            category = record.get("category", "")
            counts[category] = counts.get(category, 0) + 1
        return dict(sorted(counts.items()))

    def list_categories(self) -> list[str]:
        return list(self.category_counts())

    def update_prompt(
        self, prompt_id: str, name: str | None = None, content: str | None = None,
        category: str | None = None, description: str | None = None,
    ) -> bool:
        def change(data: dict[str, dict[str, Any]]) -> tuple[bool, bool]:
            record = data.get(prompt_id)
            if record is None:
                return False, False
            for field, value in (("name", name), ("content", content), ("category", category),
                                 ("description", description)):
                if value is not None:
                    record[field] = value
            record["id"] = prompt_id
            record["updated_at"] = datetime.now().isoformat()
            return True, True
        return self._catalog.mutate(change, create_missing=False)

    def delete_prompt(self, prompt_id: str) -> bool:
        def change(data: dict[str, dict[str, Any]]) -> tuple[bool, bool]:
            found = prompt_id in data
            if found:
                del data[prompt_id]
            return found, found
        return self._catalog.mutate(change, create_missing=False)


class CompactPromptManager:
    """Case-insensitive name/upsert compatibility interface, with stable slugs."""

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._catalog = PromptCatalog(file_path, create_parent=True)
        self._catalog.read()

    @staticmethod
    def _key(data: dict[str, dict[str, Any]], name: str) -> str | None:
        matches = [key for key, entry in data.items() if entry["name"].lower() == name.lower()]
        if len(matches) > 1:
            raise PromptCatalogError("Ambiguous prompt name; use an exact catalog ID or repair duplicate names.")
        return matches[0] if matches else None

    def list_all(self) -> list[dict[str, Any]]:
        data = self._catalog.read()["prompts"]
        return sorted((_view(key, record) for key, record in data.items()), key=lambda item: item["name"].lower())

    def get_by_name(self, name: str) -> dict[str, Any] | None:
        data = self._catalog.read()["prompts"]
        key = self._key(data, name)
        return _view(key, data[key]) if key is not None else None

    def create(self, name: str, content: str, category: str = "general") -> str:
        def change(data: dict[str, dict[str, Any]]) -> tuple[str, bool]:
            key = self._key(data, name)
            if key is None:
                base = name.lower().replace(" ", "_")
                if not base:
                    raise PromptCatalogError("A prompt name is required.")
                key = base
                suffix = 2
                while key in data:
                    key = f"{base}_{suffix}"
                    suffix += 1
            existing = data.get(key, {})
            record = {**existing, "id": key, "name": name, "content": content, "category": category}
            if "updated_at" in existing:
                record["updated_at"] = datetime.now().isoformat()
            data[key] = record
            return key, True
        return self._catalog.mutate(change)

    def delete(self, name: str) -> bool:
        def change(data: dict[str, dict[str, Any]]) -> tuple[bool, bool]:
            key = self._key(data, name)
            if key is None:
                return False, False
            del data[key]
            return True, True
        return self._catalog.mutate(change, create_missing=False)
