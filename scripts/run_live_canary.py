"""Run the explicitly enabled, privacy-bounded Gemini Web compatibility canary."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from importlib.util import find_spec
import json
import os
import stat
import tempfile
from pathlib import Path
import sys
from typing import Any, Iterator, Mapping, Sequence

from src.services.compatibility import (
    DEPENDENCY_DISTRIBUTIONS,
    build_canary_report,
    complete_probe_set,
    probe_live_capabilities,
    render_report_summary,
    validate_dependency_matrix,
    validate_probe_timeout,
    validate_official_report,
    verify_probe_account,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MATRIX = PROJECT_ROOT / "compatibility" / "upstream-matrix.json"
DEFAULT_SCHEMA = PROJECT_ROOT / "compatibility" / "live-canary-report.schema.json"


_MAX_JSON_BYTES = 1024 * 1024
_INITIALIZE_TIMEOUT = 60
_RETIRE_TIMEOUT = 15


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key in diagnostic input")
        result[key] = value
    return result


def _decode_json(raw: bytes) -> Any:
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("Diagnostic JSON exceeds its size limit")

    def reject_constant(_: str) -> Any:
        raise ValueError("Non-finite diagnostic JSON value")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=reject_constant)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _private_report_bytes(path: Path) -> tuple[bytes, os.stat_result]:
    """Read a stable, ordinary, owned report; never follow a symlink."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                or before.st_size > _MAX_JSON_BYTES):
            raise ValueError("Unverified report file")
        payload = handle.read(_MAX_JSON_BYTES + 1)
        after = os.fstat(handle.fileno())
        observed = path.stat(follow_symlinks=False)
        if (_file_identity(before) != _file_identity(after) or _file_identity(after) != _file_identity(observed)
                or len(payload) != before.st_size):
            raise ValueError("Report file changed during read-back")
        return payload, after


def _read_json(path: Path, *, private_report: bool = False) -> Any:
    if private_report:
        raw, _ = _private_report_bytes(path)
    else:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_JSON_BYTES + 1)
    return _decode_json(raw)


def load_dependency_matrix(path: Path) -> dict[str, Any]:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        raise ValueError("Compatibility matrix must be an object")
    validate_dependency_matrix(payload)
    return payload


def _local_schema(node: Any) -> None:
    # A user-supplied schema may add constraints, never cause another URL fetch.
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                not isinstance(value, str) or not value.startswith("#")
            ):
                raise ValueError("External diagnostic schema references are not supported")
            _local_schema(value)
    elif isinstance(node, list):
        for value in node:
            _local_schema(value)


def load_report_validator(path: Path) -> Any:
    from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

    schema = _read_json(path)
    _local_schema(schema)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def fallback_dependency_matrix() -> dict[str, Any]:
    """Keep failure reporting schema-valid when the reviewed matrix cannot load."""

    return {
        "schema_version": 0,
        "python": {"supported": "unknown"},
        "dependencies": {
            distribution: {"requirement": "unknown"}
            for distribution in DEPENDENCY_DISTRIBUTIONS
        },
    }


def live_access_is_explicitly_enabled(arguments: argparse.Namespace, environment: Mapping[str, str]) -> bool:
    return bool(
        arguments.allow_live_account is True
        and all(isinstance(environment.get(name), str) and environment.get(name, "").lower() == "true"
                for name in ("GEMINI_LIVE_CANARY_ENABLED", "GEMINI_LIVE_CANARY_DEDICATED_ACCOUNT"))
    )


def _write_report(path: Path, report: Mapping[str, Any]) -> None:
    """Publish complete 0600 report bytes atomically, then independently read back."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        observed = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(observed.st_mode) or observed.st_uid != os.geteuid() or observed.st_nlink != 1:
            raise ValueError("Report destination is not an ordinary owned file")
    payload = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if len(payload) > _MAX_JSON_BYTES:
        raise ValueError("Report exceeds its size limit")
    fd, stage = tempfile.mkstemp(prefix=".live-canary-", suffix=".tmp", dir=path.parent)
    staged = Path(stage)
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            observed = os.fstat(handle.fileno())
        if (_file_identity(observed) != _file_identity(staged.stat(follow_symlinks=False))
                or (observed.st_dev, observed.st_ino) != (identity.st_dev, identity.st_ino)
                or observed.st_size != len(payload)):
            raise ValueError("Unverified report staging file")
        os.replace(staged, path)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        readback_bytes, readback = _private_report_bytes(path)
        if ((readback.st_dev, readback.st_ino) != (identity.st_dev, identity.st_ino) or readback_bytes != payload):
            raise ValueError("Report publication could not be verified")
    finally:
        try:
            remaining = staged.stat(follow_symlinks=False)
            if (remaining.st_dev, remaining.st_ino) == (identity.st_dev, identity.st_ino):
                staged.unlink()
        except FileNotFoundError:
            pass


def _write_summary(path: Path | None, report: Mapping[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(render_report_summary(report))


def _dedicated_credential_matches(values: Mapping[str, str]) -> bool:
    # The explicit opt-in cannot authenticate a cached browser account. The
    # injected environment for tests must also describe the effective runtime.
    if not values.get("GEMINI_PSID"):
        return False
    for name in ("GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC"):
        value = values.get(name, "")
        if (not isinstance(value, str) or len(value) > 8192 or any(not 33 <= ord(char) < 127 for char in value)
                or value != os.environ.get(name, "")):
            return False
    return True


def _browser_dependency_present() -> bool:
    try:
        return find_spec("browser_cookie3") is not None
    except Exception:
        return True


@contextmanager
def _dedicated_transport_environment() -> Iterator[None]:
    """Standalone canary cache, with no browser discovery/refresh or shared cache."""
    names = ("GEMINI_BROWSER_AUTO_LOAD", "GEMINI_AUTO_REFRESH", "GEMINI_COOKIE_PATH",
             "GEMINI_SHARED_COOKIE_CACHE_DIR", "GEMINI_DISABLE_BOOTSTRAP_CACHE")
    previous = {name: os.environ.get(name) for name in names}
    with tempfile.TemporaryDirectory(prefix="gemini-live-canary-") as directory:
        os.environ.update({
            "GEMINI_BROWSER_AUTO_LOAD": "false", "GEMINI_AUTO_REFRESH": "false",
            "GEMINI_COOKIE_PATH": directory, "GEMINI_SHARED_COOKIE_CACHE_DIR": directory,
            "GEMINI_DISABLE_BOOTSTRAP_CACHE": "true",
        })
        try:
            yield
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


async def execute_canary(
    arguments: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    source = os.environ if environment is None else environment
    values = {name: source.get(name, "") for name in (
        "GEMINI_LIVE_CANARY_ENABLED", "GEMINI_LIVE_CANARY_DEDICATED_ACCOUNT",
        "GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC", "GITHUB_EVENT_NAME", "GITHUB_SHA",
    )}
    trigger = values.get("GITHUB_EVENT_NAME") or "manual"
    commit = arguments.repository_commit or values.get("GITHUB_SHA")

    def failed(matrix: Mapping[str, Any], stage: str, *, error: BaseException | None = None,
               code: str | None = None, not_run: bool = False) -> dict[str, Any]:
        return build_canary_report(matrix=matrix, repository_commit=commit, trigger=trigger,
                                   status="not_run" if not_run else "failed",
                                   failure_stage=stage, failure_error=error, failure_code=code)

    try:
        matrix = load_dependency_matrix(arguments.matrix)
        validate_probe_timeout(arguments.probe_timeout_seconds)
    except Exception as error:
        return failed(fallback_dependency_matrix(), "matrix", error=error)

    if not live_access_is_explicitly_enabled(arguments, values):
        return failed(matrix, "opt_in", code="LIVE_OPT_IN_REQUIRED", not_run=True)
    if not _dedicated_credential_matches(values):
        return failed(matrix, "opt_in", code="DEDICATED_CREDENTIAL_REQUIRED", not_run=True)
    # gemini-webapi 2.1 may discover local browser cookies even when the core
    # disables its browser fallback. Require a standalone non-browser install.
    if _browser_dependency_present():
        return failed(matrix, "opt_in", code="BROWSER_FALLBACK_PRESENT", not_run=True)

    # These imports/acquisition stay behind the controls; importing src itself
    # may register core lifespan hooks, which do not initialize a client.
    from gemini_web_core.client_manager import ClientManager, get_extra_cookies
    from gemini_web_core.infrastructure.account_identity import current_account_key
    from gemini_web_core.services.browser_cookie_refresh import without_browser_cookie_refresh
    from gemini_web_core.services.deadlines import await_before_deadline

    owner = current_account_key()
    if not owner:
        return failed(matrix, "account", code="ACCOUNT_SCOPE_CHANGED")

    def require_account() -> None:
        if current_account_key() != owner or not _dedicated_credential_matches(values):
            raise PermissionError("Canary account scope changed")

    manager: Any = None
    report: dict[str, Any]
    stage = "initialization"
    try:
        with _dedicated_transport_environment(), without_browser_cookie_refresh():
            try:
                require_account()
                # The core manager uses its process cookie manager. Do not
                # start with cached credentials from another invocation/account.
                extras = get_extra_cookies()
                allowed_extras = {"__Secure-1PSID": values.get("GEMINI_PSID", ""),
                                  "__Secure-1PSIDTS": values.get("GEMINI_PSIDTS", ""),
                                  "__Secure-1PSIDCC": values.get("GEMINI_PSIDCC", "")}
                if not isinstance(extras, Mapping) or any(
                    key not in allowed_extras or not value or value != allowed_extras[key]
                    for key, value in extras.items()
                ):
                    raise PermissionError("Canary credential scope could not be verified")
                require_account()
                manager = ClientManager()
                client = await await_before_deadline(manager.initialize(), timeout=_INITIALIZE_TIMEOUT)
                require_account()
                if client is None:
                    raise ValueError("Canary did not initialize a transport")
                verify_probe_account(client, owner)
                stage = "capability_probe"
                results = await probe_live_capabilities(client, timeout_seconds=arguments.probe_timeout_seconds,
                                                        expected_owner=owner)
                require_account()
                verify_probe_account(client, owner)
                if not complete_probe_set(results):
                    report = build_canary_report(matrix=matrix, repository_commit=commit, trigger=trigger,
                                                 results=results, status="failed", failure_stage="capability_probe",
                                                 failure_code="INCOMPLETE_PROBE_SET")
                else:
                    report = build_canary_report(matrix=matrix, repository_commit=commit, trigger=trigger,
                                                 client=client, results=results)
                verify_probe_account(client, owner)
                require_account()
            except PermissionError:
                report = failed(matrix, "account", code="ACCOUNT_SCOPE_CHANGED")
            except Exception as error:
                report = failed(matrix, stage, error=error)
            finally:
                if manager is not None:
                    try:
                        # Own only this manager's transport. The global wrapper
                        # reset_all also removes sessions and may delete chats.
                        await await_before_deadline(manager.reset_async(), timeout=_RETIRE_TIMEOUT)
                    except Exception as error:
                        report = failed(matrix, "retirement", error=error, code="RETIREMENT_FAILED")
            require_account()
    except PermissionError:
        return failed(matrix, "account", code="ACCOUNT_SCOPE_CHANGED")
    except Exception as error:
        return failed(matrix, stage, error=error)
    return report


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-live-account",
        action="store_true",
        help="First opt-in gate; repository enable and dedicated-account flags are also required",
    )
    parser.add_argument("--output", type=Path, required=True, help="Path for the sanitized JSON report")
    parser.add_argument("--summary", type=Path, help="Optional Markdown summary path (appended)")
    parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX, help="Reviewed upstream compatibility matrix")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA, help="Sanitized report JSON Schema")
    parser.add_argument("--repository-commit", help="Commit SHA; defaults to GITHUB_SHA")
    parser.add_argument("--probe-timeout-seconds", type=float, default=20.0)
    arguments = parser.parse_args(argv)
    try:
        validate_probe_timeout(arguments.probe_timeout_seconds)
    except ValueError:
        parser.error("--probe-timeout-seconds must be within (0, 120]")
    return arguments


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_args(argv)
    commit = arguments.repository_commit or os.environ.get("GITHUB_SHA")
    trigger = os.environ.get("GITHUB_EVENT_NAME") or "manual"

    def schema_failure(error: BaseException) -> dict[str, Any]:
        return build_canary_report(matrix=fallback_dependency_matrix(), repository_commit=commit, trigger=trigger,
                                   status="failed", failure_stage="report_schema", failure_error=error,
                                   failure_code="REPORT_SCHEMA_INVALID")

    try:
        canonical = load_report_validator(DEFAULT_SCHEMA)
    except Exception:
        print("Live canary status: failed; canonical report schema is unavailable", file=sys.stderr)
        return 1
    try:
        # The canonical schema is always mandatory. An explicit custom schema
        # is an additional restriction rather than a replacement allowlist.
        additional = None if arguments.schema.resolve() == DEFAULT_SCHEMA.resolve() else load_report_validator(arguments.schema)
    except Exception as error:
        report = schema_failure(error)
    else:
        try:
            report = asyncio.run(execute_canary(arguments))
        except Exception as error:
            report = build_canary_report(matrix=fallback_dependency_matrix(), repository_commit=commit, trigger=trigger,
                                         status="failed", failure_stage="capability_probe", failure_error=error)
        try:
            canonical.validate(report)
            validate_official_report(report)
            if additional is not None:
                additional.validate(report)
        except Exception as error:
            report = schema_failure(error)
    try:
        canonical.validate(report)
        validate_official_report(report)
        # Never append to an output alias or overwrite an input configuration.
        destination = arguments.output.resolve()
        inputs = [arguments.matrix, arguments.schema, DEFAULT_SCHEMA]
        if arguments.summary is not None:
            summary = arguments.summary.resolve()
            if any(summary == path.resolve() for path in inputs):
                raise ValueError("Summary destination aliases a diagnostic input")
            inputs.append(arguments.summary)
        if any(destination == path.resolve() for path in inputs):
            raise ValueError("Report destination aliases another diagnostic path")
        _write_report(arguments.output, report)
        _write_summary(arguments.summary, report)
    except Exception:
        print("Live canary status: failed; sanitized report publication could not be verified", file=sys.stderr)
        return 1
    print(f"Live canary status: {report['status']}; sanitized report written")
    return 0 if report["status"] in {"healthy", "degraded"} else 1


if __name__ == "__main__":
    sys.exit(main())
