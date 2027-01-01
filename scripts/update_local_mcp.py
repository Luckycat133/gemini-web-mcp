"""Install a verified wheel behind stable user-local MCP commands."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from email.parser import BytesParser
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, NamedTuple, Sequence
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[1]
SIBLING_PACKAGES = ("gemini-auto-approver", "gemini-web-core", "gemini-web-gateway")
COMMANDS = ("gemini-web-mcp", "gemini-web-cli", "gemini-web-gateway", "gemini-auto-approve")
LEGACY_COMMANDS = (
    "gemini-mcp-function",
    "gemini-mcp-account",
    "gemini-mcp-server",
    "gemini-mcp-assist",
    "gemini-mcp-skill-server",
    "gemini-mcp-onboarding",
)


REQUIRED_COMMANDS = ("gemini-web-mcp", "gemini-web-cli")
_RECEIPT = "runtime-receipt.json"
_MARKER = "wheel.sha256"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RELEASE_NAME = re.compile(r"[0-9a-f]{16}")
_MAX_WHEEL_BYTES = 512 * 1024 * 1024
_MAX_EXPANDED_BYTES = 1024 * 1024 * 1024
_MAX_METADATA_BYTES = 1024 * 1024
_LOCK_TIMEOUT = 30.0
_INSTALLER_METADATA = {"RECORD", "INSTALLER", "REQUESTED", "direct_url.json", "uv_cache.json"}


class UpdateError(RuntimeError):
    """Bounded, actionable updater failure without subprocess or credential text."""


class ActivationUnverified(UpdateError):
    """The pointer may have changed; never restart or prune until reverified."""


class WheelInput(NamedTuple):
    path: Path
    distribution: str
    digest: str
    size: int
    files: dict[str, tuple[int, str]]


def run(*args: str, env: dict[str, str] | None = None, cwd: Path = ROOT, timeout: float = 600) -> str:
    return subprocess.check_output(args, text=True, cwd=cwd, env=env, timeout=timeout)


def _object_identity(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def _snapshot_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _owned_directory(path: Path) -> os.stat_result:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        raise UpdateError("Required local update directory is unavailable.") from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or path.resolve() != path.absolute()):
        raise UpdateError("Local update directory is aliased, foreign-owned or writable by others.")
    return info


def _ensure_directory(path: Path, *, mode: int = 0o755) -> os.stat_result:
    # Create one ordinary component at a time. Do not follow a replacement
    # symlink or create through an unverified user-local parent directory.
    if not os.path.lexists(path):
        _owned_directory(path.parent)
        try:
            path.mkdir(mode=mode)
        except FileExistsError:
            pass
    return _owned_directory(path)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_regular(path: Path, *, maximum: int = _MAX_METADATA_BYTES, owned: bool = True,
                  unaliased: bool = True) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if (not stat.S_ISREG(before.st_mode) or (owned and before.st_uid != os.geteuid())
                    or (unaliased and before.st_nlink != 1) or before.st_size > maximum):
                raise UpdateError("Local update evidence is not an ordinary bounded file.")
            payload = handle.read(maximum + 1)
            after = os.fstat(handle.fileno())
            if (_snapshot_identity(before) != _snapshot_identity(after)
                    or _snapshot_identity(after) != _snapshot_identity(path.stat(follow_symlinks=False))
                    or len(payload) != before.st_size):
                raise UpdateError("Local update evidence changed while being read.")
            return payload
    except UpdateError:
        raise
    except OSError:
        raise UpdateError("Local update evidence is unavailable.") from None


def _write_receipt(path: Path, payload: bytes) -> None:
    """Commit an owned, new receipt without overwriting a competing file."""
    fd, name = tempfile.mkstemp(prefix=".update-receipt-", dir=path.parent)
    stage = Path(name)
    identity = _object_identity(os.fstat(fd))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if _object_identity(stage.stat(follow_symlinks=False)) != identity:
            raise UpdateError("Receipt staging identity changed.")
        os.link(stage, path, follow_symlinks=False)
        stage.unlink()
        _sync_directory(path.parent)
        if _read_regular(path) != payload:
            raise UpdateError("Receipt read-back differs from the published record.")
    finally:
        try:
            if _object_identity(stage.stat(follow_symlinks=False)) == identity:
                stage.unlink()
        except FileNotFoundError:
            pass


@contextmanager
def install_lock(shared: Path, *, timeout: float = _LOCK_TIMEOUT) -> Iterator[Callable[[], None]]:
    """A persistent owned sidecar; never truncate or remove another lock."""
    parent = _owned_directory(shared)
    path = shared / "install.lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0), 0o600)
    except OSError:
        raise UpdateError("Local updater lock is unavailable.") from None
    try:
        observed = os.fstat(fd)
        if (not stat.S_ISREG(observed.st_mode) or observed.st_uid != os.geteuid()
                or observed.st_nlink != 1 or observed.st_size != 0 or observed.st_mode & 0o022):
            raise UpdateError("Local updater lock is unverified.")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise UpdateError("Another local update still owns the lock.") from None
                time.sleep(0.05)
        def check() -> None:
            try:
                current = os.fstat(fd)
                if (_object_identity(current) != _object_identity(path.stat(follow_symlinks=False))
                        or _object_identity(parent) != _object_identity(_owned_directory(shared))
                        or current.st_uid != os.geteuid() or current.st_nlink != 1 or current.st_size != 0
                        or current.st_mode & 0o022):
                    raise UpdateError("Local updater lock identity changed.")
            except OSError:
                raise UpdateError("Local updater lock identity changed.") from None
        check()
        # Older releases created empty 0644 lock files. Tighten the mode on
        # the verified descriptor only, without deleting or replacing it.
        os.fchmod(fd, 0o600)
        check()
        yield check
    finally:
        os.close(fd)


def _normalized_distribution(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _hash_stream(handle: Any, *, max_bytes: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while block := handle.read(1024 * 1024):
        size += len(block)
        if size > max_bytes:
            raise UpdateError("Local wheel or installed artifact exceeds its verification budget.")
        digest.update(block)
    return size, digest.hexdigest()


def _snapshot_wheel(source: Path, destination: Path) -> tuple[Path, int, str]:
    """Copy exactly the observed wheel bytes into the private installer inputs."""
    try:
        canonical = source.resolve(strict=True)
        if not canonical.name.endswith(".whl"):
            raise UpdateError("An ordinary wheel file is required.")
        target = destination / canonical.name
        fd = os.open(canonical, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as original:
            before = os.fstat(original.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MAX_WHEEL_BYTES:
                raise UpdateError("An ordinary bounded wheel file is required.")
            hasher = hashlib.sha256()
            count = 0
            with target.open("xb") as copy:
                while block := original.read(1024 * 1024):
                    count += len(block)
                    if count > _MAX_WHEEL_BYTES:
                        raise UpdateError("Wheel exceeds the snapshot size limit.")
                    copy.write(block)
                    hasher.update(block)
                copy.flush()
                os.fsync(copy.fileno())
            after = os.fstat(original.fileno())
            if (_snapshot_identity(before) != _snapshot_identity(after)
                    or _snapshot_identity(after) != _snapshot_identity(canonical.stat(follow_symlinks=False))
                    or source.resolve(strict=True) != canonical or count != before.st_size):
                raise UpdateError("Wheel path or bytes changed during snapshot.")
        target.chmod(0o600)
        return target, count, hasher.hexdigest()
    except UpdateError:
        raise
    except OSError:
        raise UpdateError("Could not snapshot the selected local wheel.") from None


def _inspect_wheel(path: Path, size: int, digest: str) -> WheelInput:
    """Inspect supported project wheel members, not another wheel installer."""
    files: dict[str, tuple[int, str]] = {}
    metadata_name: str | None = None
    seen: set[str] = set()
    expanded = 0
    try:
        with ZipFile(path) as archive:
            if len(archive.infolist()) > 10000:
                raise UpdateError("Wheel contains too many members.")
            for member in archive.infolist():
                name = member.filename
                relative = PurePosixPath(name)
                # Check the raw slash components too; PurePosixPath normalizes
                # dot and empty components and would otherwise hide aliases.
                raw = name.rstrip("/").split("/")
                if (not name or "\\" in name or relative.is_absolute()
                        or any(part in {"", ".", ".."} or "\x00" in part or ":" in part for part in raw)
                        or name.rstrip("/") in seen or stat.S_ISLNK(member.external_attr >> 16)
                        or member.flag_bits & 1):
                    raise UpdateError("Wheel contains ambiguous or unsafe member paths.")
                seen.add(name.rstrip("/"))
                if member.is_dir():
                    continue
                if len(raw) < 2 or raw[0].endswith(".data"):
                    raise UpdateError("Unsupported relocated wheel member; installed bytes cannot be verified.")
                expanded += member.file_size
                if member.file_size > _MAX_WHEEL_BYTES or expanded > _MAX_EXPANDED_BYTES:
                    raise UpdateError("Expanded wheel exceeds the verification budget.")
                with archive.open(member) as handle:
                    observed_size, observed_digest = _hash_stream(handle, max_bytes=member.file_size)
                if observed_size != member.file_size:
                    raise UpdateError("Wheel member size differs from archive metadata.")
                if raw[0].endswith(".dist-info") and len(raw) == 2:
                    if raw[1] == "METADATA":
                        if metadata_name is not None or member.file_size > _MAX_METADATA_BYTES:
                            raise UpdateError("Wheel distribution metadata is ambiguous.")
                        message = BytesParser().parsebytes(archive.read(member))
                        names = message.get_all("Name", [])
                        if len(names) != 1 or not isinstance(names[0], str):
                            raise UpdateError("Wheel distribution identity is unavailable.")
                        metadata_name = _normalized_distribution(names[0])
                    if raw[1] in _INSTALLER_METADATA:
                        continue
                files[name] = (observed_size, observed_digest)
    except UpdateError:
        raise
    except (BadZipFile, OSError, ValueError, RuntimeError):
        raise UpdateError("Wheel archive could not be verified.") from None
    if not metadata_name or not files:
        raise UpdateError("Wheel distribution evidence is incomplete.")
    return WheelInput(path, metadata_name, digest, size, files)


def _capture_inputs(wheel: Path, extra_wheels: Sequence[Path], destination: Path) -> tuple[list[WheelInput], str]:
    inputs: list[WheelInput] = []
    seen: set[str] = set()
    combined = hashlib.sha256()
    for index, source in enumerate((wheel, *extra_wheels)):
        path, size, digest = _snapshot_wheel(source, destination)
        item = _inspect_wheel(path, size, digest)
        if (item.distribution != "gemini-mcp-server" if index == 0 else item.distribution not in SIBLING_PACKAGES):
            raise UpdateError("Selected wheel has an unexpected project distribution.")
        if item.distribution in seen:
            raise UpdateError("Duplicate companion wheel distribution.")
        seen.add(item.distribution)
        inputs.append(item)
        # Preserve the existing combined digest/name format for legacy installs.
        combined.update(bytes.fromhex(digest))
    return inputs, combined.hexdigest()


def _build_sibling_wheels(uv: str, out_dir: Path, *, offline: bool) -> list[Path]:
    options = ("--offline",) if offline else ()
    built = []
    for name in SIBLING_PACKAGES:
        repo_dir = ROOT.parent / name
        if not (repo_dir / "pyproject.toml").is_file():
            continue
        before = set(out_dir.glob("*.whl"))
        run(uv, "build", *options, "--wheel", "--out-dir", str(out_dir), cwd=repo_dir)
        after = sorted(set(out_dir.glob("*.whl")) - before)
        if len(after) != 1:
            raise UpdateError("Expected exactly one wheel for each local companion repository.")
        built.extend(after)
    return built


def _runtime_site_packages(runtime: Path) -> Path:
    _owned_directory(runtime)
    _owned_directory(runtime / "lib")
    found = [path for path in (runtime / "lib").glob("python*/site-packages") if os.path.lexists(path)]
    if len(found) != 1:
        raise UpdateError("Runtime has no unique installed site-packages directory.")
    _owned_directory(found[0].parent)
    _owned_directory(found[0])
    cfg = _read_regular(runtime / "pyvenv.cfg")
    if not any(line.strip().lower() == b"include-system-site-packages = false" for line in cfg.splitlines()):
        raise UpdateError("Runtime is not an isolated virtual environment.")
    return found[0]


def _hash_installed_file(path: Path, *, size: int) -> tuple[int, str]:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_size != size:
            raise UpdateError("Installed wheel file identity or size differs.")
        observed = _hash_stream(handle, max_bytes=size)
        after = os.fstat(handle.fileno())
        if (_snapshot_identity(before) != _snapshot_identity(after)
                or _snapshot_identity(after) != _snapshot_identity(path.stat(follow_symlinks=False))):
            raise UpdateError("Installed wheel file changed during verification.")
        return observed


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _verify_installed_files(runtime: Path, inputs: Sequence[WheelInput]) -> int:
    site = _runtime_site_packages(runtime)
    expected: dict[str, tuple[int, str]] = {}
    roots: set[str] = set()
    for entry in inputs:
        for name, identity in entry.files.items():
            if name in expected:
                raise UpdateError("Input wheels share an ambiguous installed member.")
            expected[name] = identity
            roots.add(name.split("/", 1)[0])
    observed: set[str] = set()
    try:
        for root in sorted(roots):
            package = site / root
            _owned_directory(package)
            for directory, children, filenames in os.walk(package, followlinks=False, onerror=_raise_walk_error):
                base = Path(directory)
                _owned_directory(base)
                for child in list(children):
                    child_path = base / child
                    _owned_directory(child_path)
                    if child == "__pycache__":
                        children.remove(child)
                for filename in filenames:
                    path = base / filename
                    rel = path.relative_to(site).as_posix()
                    if (root.endswith(".dist-info") and base == package and filename in _INSTALLER_METADATA
                            or filename.endswith(".pyc")):
                        continue
                    if rel not in expected:
                        raise UpdateError("Installed project contains an unexpected wheel file.")
                    if _hash_installed_file(path, size=expected[rel][0]) != expected[rel]:
                        raise UpdateError("Installed bytes do not match the supplied wheel.")
                    observed.add(rel)
    except UpdateError:
        raise
    except OSError:
        raise UpdateError("Could not read installed wheel evidence.") from None
    if observed != set(expected):
        raise UpdateError("Installed project is missing expected wheel files.")
    return len(observed)


def _runtime_commands(runtime: Path) -> dict[str, str]:
    bins = runtime / "bin"
    _owned_directory(bins)
    python = bins / "python"
    try:
        target = python.resolve(strict=True)
        info = target.stat()
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
            raise UpdateError("Installed runtime interpreter is unavailable.")
    except OSError:
        raise UpdateError("Installed runtime interpreter is unavailable.") from None
    commands: dict[str, str] = {}
    for name in COMMANDS:
        path = bins / name
        if not os.path.lexists(path):
            if name in REQUIRED_COMMANDS:
                raise UpdateError("Runtime is missing a required MCP entrypoint.")
            continue
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
            raise UpdateError("Runtime entrypoint is not an ordinary executable.")
        payload = _read_regular(path)
        if not payload:
            raise UpdateError("Runtime entrypoint is empty.")
        commands[name] = hashlib.sha256(payload).hexdigest()
    return commands


def _runtime_content_receipt(runtime: Path) -> tuple[str, int]:
    """Fingerprint installed runtime files, including resolved dependencies.

    This is a consistency receipt, not independent provenance for transitive
    archives. Python-generated bytecode caches are intentionally excluded.
    """
    site = _runtime_site_packages(runtime)
    paths = [runtime / "pyvenv.cfg"]
    for tree in (site, runtime / "bin"):
        _owned_directory(tree)
        for directory, children, filenames in os.walk(tree, followlinks=False, onerror=_raise_walk_error):
            base = Path(directory)
            _owned_directory(base)
            for name in list(children):
                _owned_directory(base / name)
                if name == "__pycache__":
                    children.remove(name)
            for name in filenames:
                if name.endswith(".pyc"):
                    continue
                paths.append(base / name)
                if len(paths) > 100000:
                    raise UpdateError("Installed runtime contains too many files to verify.")
    digest = hashlib.sha256()
    total_size = 0
    try:
        for path in sorted(paths):
            info = path.stat(follow_symlinks=False)
            relative = path.relative_to(runtime).as_posix()
            if stat.S_ISLNK(info.st_mode):
                # uv creates interpreter aliases in bin. Other symlinks are
                # not ordinary installed wheel/dependency content.
                if path.parent != runtime / "bin" or not re.fullmatch(r"python(?:3(?:\.[0-9]+)?)?", path.name):
                    raise UpdateError("Installed runtime contains an unexpected file alias.")
                target = path.resolve(strict=True)
                target_info = target.stat()
                if not stat.S_ISREG(target_info.st_mode) or not target_info.st_mode & 0o111:
                    raise UpdateError("Runtime interpreter alias is unverified.")
                record: tuple[Any, ...] = (relative, "python_alias", str(path.readlink()), str(target),
                                           *_snapshot_identity(target_info))
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    raise UpdateError("Installed runtime contains a foreign or special file.")
                total_size += info.st_size
                if total_size > 4 * 1024 * 1024 * 1024:
                    raise UpdateError("Installed runtime exceeds the consistency verification budget.")
                size, sha = _hash_installed_file(path, size=info.st_size)
                record = (relative, "file", size, stat.S_IMODE(info.st_mode), sha)
            digest.update(json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
    except UpdateError:
        raise
    except OSError:
        raise UpdateError("Runtime consistency could not be verified.") from None
    return digest.hexdigest(), len(paths)


def _preflight_environment(runtime: Path, scratch: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL", "TZ", "TERM"}}
    home = scratch / "home"
    home.mkdir(mode=0o700)
    env.update({
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"), "XDG_STATE_HOME": str(home / "state"),
        "XDG_CACHE_HOME": str(home / "cache"), "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "GEMINI_WEB_CLI_NO_CONFIG": "1", "GEMINI_BROWSER_AUTO_LOAD": "false", "GEMINI_AUTO_REFRESH": "false",
        "GEMINI_TASK_AUTO_APPROVE": "false", "GEMINI_TASK_WEB_APPROVALS": "false",
        "GEMINI_MCP_WEB_APPROVAL_WATCHER": "false", "GEMINI_DISABLE_BOOTSTRAP_CACHE": "true",
        "GEMINI_CONFIG_DIR": str(home / "gemini"), "GEMINI_COOKIE_PATH": str(home / "cookies"),
        "GEMINI_SHARED_COOKIE_CACHE_DIR": str(home / "cookies"),
        "GEMINI_OPERATION_DB_PATH": str(home / "operations.sqlite3"),
        "GEMINI_CLEANUP_DB_PATH": str(home / "cleanup.sqlite3"),
        "PATH": str(runtime / "bin") + os.pathsep + env.get("PATH", os.defpath),
    })
    return env


def _verify_preflight(uv: str, runtime: Path, *, offline: bool) -> None:
    bins = runtime / "bin"
    try:
        with tempfile.TemporaryDirectory(prefix="gemini-update-preflight-") as directory:
            scratch = Path(directory)
            env = _preflight_environment(runtime, scratch)
            options = ("--offline",) if offline else ()
            run(uv, "pip", "check", *options, "--python", str(bins / "python"), cwd=scratch, env=env)
            result = json.loads(run(str(bins / "python"), "-m", "src.onboarding", "--server-command", str(bins / "gemini-web-mcp"),
                                    "preflight", env=env, cwd=scratch))
            expected = {"status": "ok", "profile": "function", "mode": "offline", "enabled_tools": 8,
                        "text_tool": "ask-gemini", "credentials_accessed": False, "verification_only": True,
                        "server_name": "gemini-web-mcp-offline-verification"}
            if (not isinstance(result, dict) or any(result.get(key) != value for key, value in expected.items())
                    or result.get("credentials_accessed") is not False or result.get("verification_only") is not True
                    or type(result.get("enabled_tools")) is not int):
                raise UpdateError("Installed server did not prove its offline MCP preflight.")
            run(str(bins / "python"), str(ROOT / "scripts/smoke_mcp_protocol.py"), env=env, cwd=scratch)
    except UpdateError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise UpdateError("Installed runtime did not pass the isolated verification commands.") from None


def _marker_digest(runtime: Path) -> str:
    try:
        raw = _read_regular(runtime / _MARKER, maximum=128).decode("ascii").strip()
    except (UpdateError, UnicodeError):
        raise UpdateError("Runtime has no valid verification marker.") from None
    if not _DIGEST.fullmatch(raw) or runtime.name != raw[:16]:
        raise UpdateError("Runtime marker does not identify its release directory.")
    return raw


def _receipt_payload(inputs: Sequence[WheelInput], digest: str, commands: dict[str, str], file_count: int,
                     content: tuple[str, int]) -> dict[str, Any]:
    return {"schema_version": 1, "digest": digest, "wheel_inputs": [
        {"filename": item.path.name, "distribution": item.distribution, "size": item.size, "sha256": item.digest}
        for item in inputs
    ], "commands": commands, "installed_file_count": file_count,
        "runtime_content_sha256": content[0], "runtime_file_count": content[1]}


def _read_receipt(runtime: Path) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("Duplicate receipt key")
            result[name] = value
        return result
    try:
        record = json.loads(_read_regular(runtime / _RECEIPT).decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise UpdateError("Runtime verification receipt is malformed.") from None
    if not isinstance(record, dict):
        raise UpdateError("Runtime verification receipt is malformed.")
    return record


def _remove_owned_runtime(runtime: Path, identity: tuple[int, int]) -> None:
    """Remove only the directory this attempt exclusively created."""
    try:
        if _object_identity(_owned_directory(runtime)) == identity and shutil.rmtree.avoids_symlink_attacks:
            shutil.rmtree(runtime)
    except (OSError, UpdateError):
        # Leave uncertain partial directories unregistered, not broadly deleted.
        pass


def install_runtime(
    uv: str, wheel: Path, releases: Path, *, offline: bool, extra_wheels: list[Path] | None = None,
) -> tuple[Path, str]:
    """Build or independently reverify one content-addressed runtime."""

    parent = _owned_directory(releases)
    with tempfile.TemporaryDirectory(prefix="gemini-update-inputs-") as directory:
        inputs, digest = _capture_inputs(wheel, extra_wheels or (), Path(directory))
        runtime = releases / digest[:16]
        if os.path.lexists(runtime):
            identity = _object_identity(_owned_directory(runtime))
            if _marker_digest(runtime) != digest:
                raise UpdateError("Existing runtime does not match the selected wheels.")
            count = _verify_installed_files(runtime, inputs)
            commands = _runtime_commands(runtime)
            content = _runtime_content_receipt(runtime)
            receipt = _receipt_payload(inputs, digest, commands, count, content)
            has_receipt = os.path.lexists(runtime / _RECEIPT)
            if has_receipt and _read_receipt(runtime) != receipt:
                raise UpdateError("Existing runtime verification receipt no longer matches its contents.")
            _verify_preflight(uv, runtime, offline=offline)
            if (_object_identity(_owned_directory(runtime)) != identity or _verify_installed_files(runtime, inputs) != count
                    or _runtime_commands(runtime) != commands or _marker_digest(runtime) != digest
                    or _runtime_content_receipt(runtime) != content):
                raise UpdateError("Existing runtime changed during reverification.")
            for item in inputs:
                if _hash_installed_file(item.path, size=item.size) != (item.size, item.digest):
                    raise UpdateError("Private wheel snapshot changed during reverification.")
            if not has_receipt:
                _write_receipt(runtime / _RECEIPT, (json.dumps(receipt, sort_keys=True) + "\n").encode())
            if _read_receipt(runtime) != receipt or _object_identity(_owned_directory(releases)) != _object_identity(parent):
                raise UpdateError("Existing runtime verification record or release directory changed.")
            return runtime, digest
        # venv entrypoint shebangs use the final path. Reserve it exclusively,
        # and publish no marker/current pointer until all checks are complete.
        try:
            runtime.mkdir(mode=0o700)
        except OSError:
            raise UpdateError("Could not reserve a new runtime directory.") from None
        identity = _object_identity(_owned_directory(runtime))
        try:
            options = ("--offline",) if offline else ()
            targets = [f"{inputs[0].path}[all]", *(str(item.path) for item in inputs[1:])]
            links = ("--find-links", directory) if extra_wheels else ()
            run(uv, "venv", *options, "--python", sys.executable, str(runtime))
            run(uv, "pip", "install", *options, *links, "--link-mode", "copy",
                "--python", str(runtime / "bin/python"), *targets)
            count = _verify_installed_files(runtime, inputs)
            commands = _runtime_commands(runtime)
            content = _runtime_content_receipt(runtime)
            _verify_preflight(uv, runtime, offline=offline)
            if (_object_identity(_owned_directory(runtime)) != identity
                    or _object_identity(_owned_directory(releases)) != _object_identity(parent)
                    or _verify_installed_files(runtime, inputs) != count or _runtime_commands(runtime) != commands
                    or _runtime_content_receipt(runtime) != content):
                raise UpdateError("New runtime changed during verification.")
            for item in inputs:
                if _hash_installed_file(item.path, size=item.size) != (item.size, item.digest):
                    raise UpdateError("Private wheel snapshot changed during installation.")
            receipt = _receipt_payload(inputs, digest, commands, count, content)
            _write_receipt(runtime / _RECEIPT, (json.dumps(receipt, sort_keys=True) + "\n").encode())
            _write_receipt(runtime / _MARKER, (digest + "\n").encode("ascii"))
            if _marker_digest(runtime) != digest or _read_receipt(runtime) != receipt:
                raise UpdateError("Runtime verification records could not be read back.")
            _sync_directory(releases)
        except BaseException:
            _remove_owned_runtime(runtime, identity)
            raise
        return runtime, digest


def _managed_release(path: Path) -> bool:
    try:
        if not _RELEASE_NAME.fullmatch(path.name):
            return False
        _owned_directory(path)
        _runtime_site_packages(path)
        digest = _marker_digest(path)
        commands = _runtime_commands(path)
        if os.path.lexists(path / _RECEIPT):
            receipt = _read_receipt(path)
            inputs = receipt.get("wheel_inputs")
            content_sha = receipt.get("runtime_content_sha256")
            if (type(receipt.get("schema_version")) is not int or receipt.get("schema_version") != 1
                    or receipt.get("digest") != digest or receipt.get("commands") != commands
                    or type(receipt.get("installed_file_count")) is not int or receipt["installed_file_count"] <= 0
                    or type(receipt.get("runtime_file_count")) is not int
                    or receipt["runtime_file_count"] < receipt["installed_file_count"]
                    or not isinstance(content_sha, str) or not _DIGEST.fullmatch(content_sha)
                    or not isinstance(inputs, list) or not 1 <= len(inputs) <= 1 + len(SIBLING_PACKAGES)):
                return False
            hash_input = hashlib.sha256()
            seen: set[str] = set()
            for index, item in enumerate(inputs):
                if not isinstance(item, dict):
                    return False
                distribution, sha = item.get("distribution"), item.get("sha256")
                if (not isinstance(distribution, str) or distribution in seen
                        or (distribution != "gemini-mcp-server" if index == 0 else distribution not in SIBLING_PACKAGES)
                        or not isinstance(sha, str) or not _DIGEST.fullmatch(sha)
                        or type(item.get("size")) is not int or not 0 < item["size"] <= _MAX_WHEEL_BYTES):
                    return False
                seen.add(distribution)
                hash_input.update(bytes.fromhex(sha))
            if hash_input.hexdigest() != digest:
                return False
        return True
    except (UpdateError, OSError):
        return False


def _active_release_names(releases: Path) -> set[str] | None:
    """Conservatively observe all exact release references; failure is unknown."""
    inventory = _process_inventory()
    if inventory is None:
        return None
    pattern = re.compile(re.escape(str(releases)) + r"/([0-9a-f]{16})(?:/|\s|$)")
    return {name for observed in inventory.values() for name in pattern.findall(observed.command)}


def prune_old_releases(releases: Path, *, current: Path, keep: int = 3,
                       protected_releases: Sequence[Path] = (),
                       diagnostics: dict[str, Any] | None = None) -> list[str]:
    """Only prune recognizable, inactive release venvs after fresh observation."""
    _owned_directory(releases)
    active = _active_release_names(releases)
    if active is None or not shutil.rmtree.avoids_symlink_attacks:
        if diagnostics is not None:
            diagnostics["pruning_verified"] = False
        return []
    if diagnostics is not None:
        diagnostics["pruning_verified"] = True
    protected = {current.name, *(entry.name for entry in protected_releases)} | active
    candidates = [entry for entry in releases.iterdir() if _managed_release(entry)]
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    protected.update(recent.name for recent in candidates[:max(1, keep)])
    removed: list[str] = []
    for entry in candidates:
        if entry.name in protected:
            continue
        try:
            identity = _object_identity(_owned_directory(entry))
            active = _active_release_names(releases)
            if active is None:
                if diagnostics is not None:
                    diagnostics["pruning_verified"] = False
                break
            if entry.name in active or not _managed_release(entry):
                continue
            # The current pointer may be moved by a non-cooperating process.
            pointer = releases.parent / "current"
            if pointer.is_symlink() and pointer.resolve() == entry:
                continue
            if _object_identity(_owned_directory(entry)) != identity:
                continue
            shutil.rmtree(entry)
            if not os.path.lexists(entry):
                removed.append(entry.name)
        except (OSError, UpdateError):
            continue
    return removed


_LAUNCHCTL_PROGRAM_RE = re.compile(r"^\s*program\s*=\s*(.+?)\s*$", re.MULTILINE)
_LAUNCHCTL_ARGUMENTS_RE = re.compile(r"^\s*arguments\s*=\s*\{\n(.*?)^\s*\}", re.MULTILINE | re.DOTALL)


def _parse_launchctl_program(output: str) -> str | None:
    """Extract the loaded `program = ...` path from `launchctl print` output."""
    match = _LAUNCHCTL_PROGRAM_RE.search(output)
    if not match:
        return None
    program = match.group(1).strip()
    return program or None


def _parse_launchctl_arguments(output: str) -> list[str] | None:
    """Extract the loaded `arguments = { ... }` array from `launchctl print` output."""
    match = _LAUNCHCTL_ARGUMENTS_RE.search(output)
    if not match:
        return None
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


def _plist_expected_spec(plist_path: Path) -> tuple[str | None, list[str] | None]:
    """Read expected (program, program_arguments) from a LaunchAgent plist on disk."""
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None, None
    if not isinstance(data, dict):
        return None, None
    raw_args = data.get("ProgramArguments")
    program_args = (
        [item for item in raw_args if isinstance(item, str)]
        if isinstance(raw_args, list) and raw_args and all(isinstance(item, str) for item in raw_args)
        else None
    )
    raw_program = data.get("Program")
    if isinstance(raw_program, str) and raw_program.strip():
        program = raw_program.strip()
    elif program_args and program_args[0].strip():
        program = program_args[0].strip()
    else:
        program = None
    return program, program_args


def _reload_launch_agent(
    uid: int,
    label: str,
    *,
    launch_agents_dir: Path | None = None,
    kickstart_if_in_sync: bool = True,
) -> bool:
    """Reload a loaded LaunchAgent, using bootout+bootstrap when disk plist drifted from launchd."""
    domain = f"gui/{uid}"
    target = f"{domain}/{label}"
    check = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
    if check.returncode != 0:
        return False

    plist_path = (launch_agents_dir or (Path.home() / "Library/LaunchAgents")) / f"{label}.plist"
    loaded_program = _parse_launchctl_program(check.stdout or "")
    loaded_args = _parse_launchctl_arguments(check.stdout or "")
    expected_program, expected_args = _plist_expected_spec(plist_path) if plist_path.is_file() else (None, None)

    program_drifted = bool(expected_program and loaded_program != expected_program)
    args_drifted = bool(expected_args is not None and loaded_args is not None and loaded_args != expected_args)
    if plist_path.is_file() and (program_drifted or args_drifted):
        subprocess.run(["launchctl", "bootout", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if boot.returncode != 0:
            time.sleep(0.3)
            boot = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return boot.returncode == 0

    if not kickstart_if_in_sync:
        return True
    kick = subprocess.run(
        ["launchctl", "kickstart", "-k", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    return kick.returncode == 0


def _restart_gateway_if_loaded() -> bool:
    """Restart loaded macOS user LaunchAgents, re-bootstrapping any whose plist drifted on disk."""
    if sys.platform != "darwin":
        return False
    uid = os.getuid()
    gateway_restarted = False
    for label in ("com.gemini-web-mcp.gateway", "com.gemini-auto-approver.watch"):
        ok = _reload_launch_agent(uid, label, kickstart_if_in_sync=True)
        if label == "com.gemini-web-mcp.gateway":
            gateway_restarted = ok
    # Re-bootstrap one-shot cookie-refresh helper ONLY if its plist drifted (never spuriously kickstart it).
    _reload_launch_agent(uid, "com.gemini-web-mcp.cookie-refresh", kickstart_if_in_sync=False)
    return gateway_restarted


def _touch_mcp_configs() -> list[str]:
    """Notify known host watchers without following or rewriting configuration files."""
    touched: list[str] = []
    for candidate in (
        Path.home() / ".gemini/config/mcp_config.json",
        Path.home() / ".gemini/antigravity/mcp_config.json",
    ):
        try:
            # Never read the config or touch a linked, foreign or replaced file.
            _owned_directory(candidate.parent)
            fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            try:
                observed = os.fstat(fd)
                if (not stat.S_ISREG(observed.st_mode) or observed.st_uid != os.geteuid()
                        or observed.st_nlink != 1
                        or _object_identity(candidate.stat(follow_symlinks=False)) != _object_identity(observed)):
                    continue
                os.utime(fd, None)
                touched.append(str(candidate))
            finally:
                os.close(fd)
        except (OSError, UpdateError):
            continue
    return touched


class ProcessObservation(NamedTuple):
    pid: int
    ppid: int
    uid: int
    started: str
    command: str


def _process_inventory() -> dict[int, ProcessObservation] | None:
    """Observe full user/process identity without accessing credentials or sessions."""
    try:
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        output = subprocess.check_output(
            ["ps", "-ww", "-Ao", "pid,ppid,uid,lstart,command"],
            text=True, stderr=subprocess.DEVNULL, timeout=5, env=environment,
        )
        lines = output.splitlines()
        if len(lines) < 2 or not all(header in lines[0].upper() for header in ("PID", "PPID", "UID", "COMMAND")):
            return None
    except (OSError, subprocess.SubprocessError, AttributeError):
        return None
    procs: dict[int, ProcessObservation] = {}
    for line in lines[1:]:
        parts = line.split(None, 8)
        if (len(parts) != 9 or not all(value.isascii() and value.isdigit() for value in parts[:3])
                or not re.fullmatch(r"[A-Za-z]{3}", parts[3])
                or not re.fullmatch(r"[A-Za-z]{3}", parts[4])
                or not re.fullmatch(r"[0-9]{1,2}", parts[5])
                or not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", parts[6])
                or not re.fullmatch(r"[0-9]{4}", parts[7])):
            return None
        pid, ppid, uid = map(int, parts[:3])
        if pid in procs:
            return None
        procs[pid] = ProcessObservation(pid, ppid, uid, " ".join(parts[3:8]), parts[8])
    return procs


def _exact_stdio_release(command: str, releases: Path) -> Path | None:
    # ps joins argv with spaces, including paths which themselves contain
    # spaces. Match the whole known executable/venv interpreter form, not an
    # arbitrary command substring or a shell that merely mentions the path.
    prefix = re.escape(str(releases))
    direct = re.fullmatch(prefix + r"/([0-9a-f]{16})/bin/gemini-web-mcp", command)
    interpreted = re.fullmatch(
        prefix + r"/([0-9a-f]{16})/bin/python(?:3(?:\.[0-9]+)?)? "
        + prefix + r"/\1/bin/gemini-web-mcp", command,
    )
    match = direct or interpreted
    return releases / match.group(1) if match else None


def _refresh_stale_mcp_processes(releases: Path, *, current: Path) -> dict[str, Any]:
    """Retire only verified old orphaned stdio processes; attached idle is unknown."""
    refreshed: list[int] = []
    skipped_busy: list[int] = []
    skipped_unverified_idle: list[int] = []
    skipped_identity: list[int] = []
    procs = _process_inventory()
    if procs is None:
        return {"refreshed": refreshed, "skipped_busy": skipped_busy, "skipped_unverified_idle": skipped_unverified_idle,
                "skipped_identity": skipped_identity, "touched_configs": [], "process_inventory_verified": False}
    for pid, observed in procs.items():
        release = _exact_stdio_release(observed.command, releases)
        if (pid <= 1 or pid == os.getpid() or observed.uid != os.geteuid() or release is None
                or release == current or not _managed_release(release)):
            continue
        if any(item.ppid == pid for item in procs.values()):
            skipped_busy.append(pid)
            continue
        # A live MCP host can have a request in progress without a child
        # worker. ps cannot establish that it is idle. Leave it connected.
        if observed.ppid != 1:
            skipped_unverified_idle.append(pid)
            continue
        fresh = _process_inventory()
        if (fresh is None or fresh.get(pid) != observed or any(item.ppid == pid for item in fresh.values())
                or not _managed_release(release)):
            skipped_identity.append(pid)
            continue
        pointer = releases.parent / "current"
        if pointer.is_symlink() and pointer.resolve() == release:
            skipped_identity.append(pid)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            refreshed.append(pid)
        except (ProcessLookupError, PermissionError):
            skipped_identity.append(pid)
    # Touching a shared host config can restart unrelated current or still-busy
    # connections. Retiring an orphan does not authorize that broad reload.
    return {"refreshed": refreshed, "skipped_busy": skipped_busy, "skipped_unverified_idle": skipped_unverified_idle,
            "skipped_identity": skipped_identity, "touched_configs": [], "process_inventory_verified": True}


class LinkObservation(NamedTuple):
    path: Path
    target: Path | None
    identity: tuple[int, ...] | None


def _link_observation(path: Path) -> LinkObservation:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return LinkObservation(path, None, None)
    if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise UpdateError("Conflicting or unowned local command/pointer exists.")
    target = path.readlink()
    if _snapshot_identity(info) != _snapshot_identity(path.stat(follow_symlinks=False)):
        raise UpdateError("Local link changed while being inspected.")
    return LinkObservation(path, target, _snapshot_identity(info))


def _absolute_link_target(observation: LinkObservation) -> Path | None:
    if observation.target is None:
        return None
    return Path(os.path.abspath(observation.path.parent / observation.target))


def _same_link(observation: LinkObservation) -> bool:
    try:
        return _link_observation(observation.path) == observation
    except (UpdateError, OSError):
        return False


def _current_release(pointer: LinkObservation, releases: Path) -> Path | None:
    previous = _absolute_link_target(pointer)
    if previous is None:
        return None
    if previous.parent != releases or not _RELEASE_NAME.fullmatch(previous.name):
        raise UpdateError("Current pointer does not identify an owned release.")
    if os.path.lexists(previous) and not _managed_release(previous):
        raise UpdateError("Current pointer identifies an unverified release.")
    return previous


def _command_observations(commands: Path, current: Path) -> dict[str, LinkObservation]:
    observed = {}
    for name in COMMANDS:
        link = _link_observation(commands / name)
        if link.target is not None and _absolute_link_target(link) != current / "bin" / name:
            raise UpdateError("Conflicting local command is not owned by the shared updater.")
        observed[name] = link
    return observed


def _remove_created_links(created: Sequence[LinkObservation]) -> None:
    for entry in reversed(created):
        try:
            if _same_link(entry):
                entry.path.unlink()
        except OSError:
            pass


def activate_runtime(shared: Path, releases: Path, commands: Path, runtime: Path, digest: str,
                     *, pointer: LinkObservation, links: dict[str, LinkObservation],
                     directories: dict[Path, tuple[int, int]] | None = None) -> list[str]:
    """Publish stable links and the atomic current pointer only for a verified runtime."""
    observed_directories = {path: _object_identity(_owned_directory(path)) for path in (shared, releases, commands)}
    if directories is not None and directories != observed_directories:
        raise UpdateError("Installation directories changed before activation.")
    directories = observed_directories
    if runtime.parent != releases or not _managed_release(runtime) or _marker_digest(runtime) != digest:
        raise UpdateError("Activation requires the exact verified runtime.")
    expected = _runtime_commands(runtime)
    # Legacy markers are allowed only for install_runtime's re-verification.
    # Publication must never proceed if that new receipt was lost.
    receipt = _read_receipt(runtime)

    def verify_content() -> None:
        if (_read_receipt(runtime) != receipt or _runtime_content_receipt(runtime) != (
                receipt["runtime_content_sha256"], receipt["runtime_file_count"])):
            raise UpdateError("Runtime contents no longer match their verification receipt.")
    verify_content()
    if any(name not in expected and link.target is not None for name, link in links.items()):
        raise UpdateError("New runtime would break an existing managed companion command; provide its wheel.")
    if not _same_link(pointer) or not all(_same_link(link) for link in links.values()):
        raise UpdateError("Current runtime or local command links changed before activation.")
    created: list[LinkObservation] = []
    committed = False
    try:
        # Publish missing command links first. On first install they may briefly
        # be dangling until the current pointer is created; never replace an
        # existing command. Preserve and roll back only our own new links.
        for name in expected:
            link = links[name]
            if link.target is None:
                link.path.symlink_to(pointer.path / "bin" / name)
                owned = _link_observation(link.path)
                if _absolute_link_target(owned) != pointer.path / "bin" / name:
                    raise UpdateError("A new command link could not be verified.")
                created.append(owned)
        _sync_directory(commands)
        if (not _same_link(pointer)
                or any(_object_identity(_owned_directory(path)) != identity for path, identity in directories.items())
                or any(not _same_link(link) for link in links.values() if link.target is not None)
                or any(not _same_link(link) for link in created)
                or _runtime_commands(runtime) != expected or _marker_digest(runtime) != digest):
            raise UpdateError("Local update identity changed before pointer publication.")
        verify_content()
        if pointer.target is None:
            pointer.path.symlink_to(runtime, target_is_directory=True)
        else:
            with tempfile.TemporaryDirectory(prefix="activate-", dir=shared) as stage:
                new_pointer = Path(stage) / "current"
                new_pointer.symlink_to(runtime, target_is_directory=True)
                _sync_directory(Path(stage))
                if not _same_link(pointer):
                    raise UpdateError("Current pointer changed before atomic replacement.")
                new_pointer.replace(pointer.path)
        committed = True
        _sync_directory(shared)
        active = _link_observation(pointer.path)
        if (_absolute_link_target(active) != runtime or pointer.path.resolve(strict=True) != runtime
                or _runtime_commands(runtime) != expected or _marker_digest(runtime) != digest):
            raise ActivationUnverified("Current runtime publication could not be verified.")
        for name in expected:
            entry = _link_observation(commands / name)
            if (_absolute_link_target(entry) != pointer.path / "bin" / name
                    or entry.path.resolve(strict=True) != runtime / "bin" / name):
                raise ActivationUnverified("Stable command read-back could not be verified.")
        verify_content()
        _sync_directory(commands)
        return sorted(expected)
    except BaseException as error:
        if committed or not _same_link(pointer):
            # A late failure may leave a valid new pointer, but never claim
            # activation or blindly roll the pointer back over another writer.
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            raise ActivationUnverified("Runtime activation is unverified; inspect current before retry or maintenance.") from None
        _remove_created_links(created)
        try:
            _sync_directory(commands)
        except OSError:
            pass
        raise


def _remove_owned_legacy_links(commands: Path, shared: Path, releases: Path) -> list[str]:
    removed = []
    for name in LEGACY_COMMANDS:
        try:
            observation = _link_observation(commands / name)
            target = _absolute_link_target(observation)
            if target is None:
                continue
            exact_current = target == shared / "current/bin" / name
            direct_release = (target.name == name and target.parent.name == "bin"
                              and target.parent.parent.parent == releases and _managed_release(target.parent.parent))
            if (exact_current or direct_release) and _same_link(observation):
                observation.path.unlink()
                removed.append(name)
        except (OSError, UpdateError):
            # Foreign commands are not migration targets.
            continue
    if removed:
        _sync_directory(commands)
    return removed


def _clear_generated_build_cache() -> None:
    cache = ROOT / "build"
    if not os.path.lexists(cache):
        return
    _owned_directory(cache)
    if (not shutil.rmtree.avoids_symlink_attacks
            or any(not (child.name == "lib" or child.name.startswith(("bdist.", "temp.", "lib.")))
                   for child in cache.iterdir())):
        raise UpdateError("Build cache contains unexpected files; preserve it rather than deleting them.")
    shutil.rmtree(cache)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, help="Install an already built wheel")
    parser.add_argument("--extra-wheel", type=Path, action="append", default=[],
                        help="Explicit companion wheel when installing an existing main wheel")
    parser.add_argument("--offline", action="store_true", help="Use uv's local cache")
    parser.add_argument("--refresh-mcp", action="store_true",
                        help="Retire verified orphaned old MCP processes; attached host idle state remains unknown")
    args = parser.parse_args()
    if args.extra_wheel and args.wheel is None:
        parser.error("--extra-wheel requires --wheel")
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required")

    home = Path.home().resolve()
    _owned_directory(home)
    local = home / ".local"
    _ensure_directory(local)
    share = local / "share"
    _ensure_directory(share)
    shared = share / "gemini-web-mcp"
    _ensure_directory(shared, mode=0o700)
    releases = shared / "releases"
    _ensure_directory(releases, mode=0o700)
    commands = local / "bin"
    _ensure_directory(commands)

    with install_lock(shared) as check_lock, tempfile.TemporaryDirectory(prefix="gemini-local-wheel-") as temp:
        current = shared / "current"
        pointer = _link_observation(current)
        previous = _current_release(pointer, releases)
        links = _command_observations(commands, current)
        directories = {path: _object_identity(_owned_directory(path)) for path in (shared, releases, commands)}
        extra_wheels = list(args.extra_wheel)
        if args.wheel is None:
            options = ("--offline",) if args.offline else ()
            _clear_generated_build_cache()
            extra_wheels = _build_sibling_wheels(uv, Path(temp), offline=args.offline)
            run(uv, "build", *options, "--wheel", "--out-dir", temp)
            wheels = list(Path(temp).glob("gemini_mcp_server-*.whl"))
            if len(wheels) != 1:
                raise UpdateError("Expected exactly one Gemini MCP wheel.")
            wheel = wheels[0]
        else:
            wheel = args.wheel
        check_lock()
        runtime, digest = install_runtime(uv, wheel, releases, offline=args.offline, extra_wheels=extra_wheels)
        check_lock()
        installed_commands = activate_runtime(shared, releases, commands, runtime, digest, pointer=pointer, links=links,
                                              directories=directories)

        # All optional host maintenance is gated by the verified activation.
        # No restart result is evidence that an existing long-lived client
        # actually loaded the new runtime.
        try:
            check_lock()
        except UpdateError:
            raise ActivationUnverified("Runtime was published but updater ownership is unverified; no maintenance was run.") from None
        warnings: list[str] = []
        try:
            legacy_removed = _remove_owned_legacy_links(commands, shared, releases)
        except (OSError, UpdateError):
            legacy_removed = []
            warnings.append("legacy_link_cleanup_unverified")
        try:
            gateway_restarted = _restart_gateway_if_loaded()
        except (OSError, subprocess.SubprocessError):
            gateway_restarted = False
            warnings.append("gateway_restart_unverified")
        refresh_info: dict[str, Any] = {"refreshed": [], "skipped_busy": [], "skipped_unverified_idle": [],
                                        "skipped_identity": [], "touched_configs": [], "process_inventory_verified": True}
        if args.refresh_mcp:
            try:
                refresh_info = _refresh_stale_mcp_processes(releases, current=runtime)
                if not refresh_info["process_inventory_verified"]:
                    warnings.append("process_inventory_unverified")
                if refresh_info["skipped_unverified_idle"]:
                    warnings.append("mcp_idle_state_unverified")
                if refresh_info["skipped_identity"]:
                    warnings.append("mcp_process_identity_unverified")
            except (OSError, UpdateError, subprocess.SubprocessError):
                warnings.append("mcp_refresh_unverified")
        try:
            check_lock()
            if current.resolve(strict=True) != runtime:
                raise UpdateError("Current runtime changed after activation.")
            pruning_diagnostics: dict[str, Any] = {}
            pruned = prune_old_releases(releases, current=runtime, keep=3,
                                        protected_releases=(previous,) if previous is not None else (),
                                        diagnostics=pruning_diagnostics)
            if pruning_diagnostics.get("pruning_verified") is False:
                warnings.append("release_pruning_unverified")
        except (OSError, UpdateError):
            pruned = []
            warnings.append("release_pruning_unverified")
        print(json.dumps({
            "status": "ok", "activation_verified": True, "wheel_sha256": digest,
            "commands": str(commands), "runtime": str(runtime), "installed_commands": installed_commands,
            "gateway_restarted": gateway_restarted, "refreshed_mcp_pids": refresh_info["refreshed"],
            "skipped_busy_mcp_pids": refresh_info["skipped_busy"],
            "skipped_unverified_idle_mcp_pids": refresh_info["skipped_unverified_idle"],
            "skipped_identity_mcp_pids": refresh_info["skipped_identity"],
            "pruned_releases": len(pruned), "legacy_links_removed": legacy_removed,
            "maintenance_status": "partial" if warnings else "completed", "maintenance_warnings": warnings,
        }))


if __name__ == "__main__":
    main()
