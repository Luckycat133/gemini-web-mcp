"""Machine-readable CLI contract: closed error kinds, schema version, and TTY guards."""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any, Literal

CLI_SCHEMA_VERSION = 1

ErrorKind = Literal[
    "misuse",
    "config_invalid",
    "auth_expired",
    "permission_denied",
    "rate_limited",
    "network",
    "upstream_changed",
    "secret_in_output",
    "interrupted",
    "unknown",
]

ERROR_KINDS: tuple[ErrorKind, ...] = (
    "misuse",
    "config_invalid",
    "auth_expired",
    "permission_denied",
    "rate_limited",
    "network",
    "upstream_changed",
    "secret_in_output",
    "interrupted",
    "unknown",
)

_ERROR_KIND_SET: frozenset[str] = frozenset(ERROR_KINDS)

_CODE_TO_ERROR_KIND: dict[str, ErrorKind] = {
    "MISUSE": "misuse",
    "INVALID_ARGUMENT": "misuse",
    "ARGUMENT_ERROR": "misuse",
    "CONFIG_INVALID": "config_invalid",
    "INVALID_CONFIG": "config_invalid",
    "AUTH_REQUIRED": "auth_expired",
    "AUTH_EXPIRED": "auth_expired",
    "NO_COOKIE": "auth_expired",
    "INVALID_COOKIE": "auth_expired",
    "COOKIE_EXPIRED": "auth_expired",
    "BROWSER_COOKIE_AUTH_REJECTED": "auth_expired",
    "BROWSER_COOKIE_AUTH_UNVERIFIED": "auth_expired",
    "BROWSER_COOKIE_ACCOUNT_MISMATCH": "auth_expired",
    "PERMISSION_DENIED": "permission_denied",
    "CAPABILITY_UNAVAILABLE": "permission_denied",
    "BROWSER_COOKIE_ACCESS_DENIED": "permission_denied",
    "RATE_LIMITED": "rate_limited",
    "UPSTREAM_LIMIT_EXCEEDED": "rate_limited",
    "QUOTA_EXHAUSTED": "rate_limited",
    "BROWSER_COOKIE_RATE_LIMITED": "rate_limited",
    "TIMED_OUT": "network",
    "NETWORK_ERROR": "network",
    "UPSTREAM_UNAVAILABLE": "network",
    "UPSTREAM_CHANGED": "upstream_changed",
    "PROTOCOL_DRIFT": "upstream_changed",
    "SECRET_IN_OUTPUT": "secret_in_output",
    "INTERRUPTED": "interrupted",
}


class CliUsageError(Exception):
    """Structured CLI usage or safety-guard error mapped to a closed ErrorKind."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: ErrorKind = "misuse",
        exit_code: int = 2,
        code: str = "MISUSE",
    ) -> None:
        super().__init__(message)
        self.error_kind: ErrorKind = error_kind
        self.exit_code: int = exit_code
        self.code: str = code


class SchemaVersionAction(argparse.Action):
    """Print CLI JSON schema version and exit 0 without requiring a subcommand."""

    def __init__(
        self,
        option_strings: list[str],
        dest: str = argparse.SUPPRESS,
        default: Any = argparse.SUPPRESS,
        help: str | None = None,
    ) -> None:
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        sys.stdout.write(f"{CLI_SCHEMA_VERSION}\n")
        sys.stdout.flush()
        parser.exit(0)


def classify_error_kind(error: Any = None, *, exc: BaseException | None = None) -> ErrorKind:
    """Map a CLI error payload or exception onto the closed ERROR_KINDS enum."""
    if isinstance(error, dict):
        explicit = error.get("error_kind")
        if isinstance(explicit, str) and explicit in _ERROR_KIND_SET:
            return explicit  # type: ignore[return-value]
        code = str(error.get("code") or "").strip().upper()
        if code in _CODE_TO_ERROR_KIND:
            return _CODE_TO_ERROR_KIND[code]
        auth_reason = str(error.get("auth_reason") or "").strip().upper()
        if auth_reason in _CODE_TO_ERROR_KIND:
            return _CODE_TO_ERROR_KIND[auth_reason]

    if exc is not None:
        if isinstance(exc, CliUsageError):
            return exc.error_kind
        if isinstance(exc, KeyboardInterrupt) or (
            "asyncio" in sys.modules and isinstance(exc, sys.modules["asyncio"].CancelledError)
        ):
            return "interrupted"
        explicit_exc_kind = getattr(exc, "error_kind", None)
        if isinstance(explicit_exc_kind, str) and explicit_exc_kind in _ERROR_KIND_SET:
            return explicit_exc_kind  # type: ignore[return-value]
        exc_name = type(exc).__name__
        if exc_name == "ClientAuthenticationRequired":
            return "auth_expired"
        if exc_name == "ClientRateLimited":
            return "rate_limited"
        if isinstance(exc, PermissionError):
            return "permission_denied"
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return "network"
        if isinstance(exc, (ValueError, argparse.ArgumentError)):
            return "misuse"
        try:
            from gemini_web_core.infrastructure.bard_error_codes import (
                classify_bard_error_code,
                extract_bard_error_code,
            )

            bard_code = extract_bard_error_code(exc)
            if bard_code is not None:
                info = classify_bard_error_code(bard_code)
                if info.bucket == "auth_expired":
                    return "auth_expired"
                if info.bucket in {"throttle_overload", "quota_exhausted"}:
                    return "rate_limited"
                if info.bucket in {"activity_required", "account_gate"}:
                    return "permission_denied"
                if info.bucket in {"transient_service", "session_evict"}:
                    return "network"
        except Exception:
            pass

    return "unknown"


def finalize_cli_envelope(
    envelope: dict[str, Any],
    *,
    exc: BaseException | None = None,
) -> dict[str, Any]:
    """Attach canonical schema_version and error_kind fields to a CLI envelope."""
    envelope.setdefault("schema_version", CLI_SCHEMA_VERSION)
    if envelope.get("ok"):
        envelope.setdefault("error_kind", None)
    else:
        kind = classify_error_kind(envelope.get("error"), exc=exc)
        envelope["error_kind"] = kind
        if isinstance(envelope.get("error"), dict):
            envelope["error"].setdefault("error_kind", kind)
    return envelope


def require_interactive_tty(stream: Any, *, action: str, hint: str) -> None:
    """Fail fast with exit code 2 (misuse) when an interactive flow lacks a TTY."""
    is_tty = callable(getattr(stream, "isatty", None)) and bool(stream.isatty())
    if not is_tty:
        raise CliUsageError(
            f"{action} requires an interactive terminal. {hint}",
            error_kind="misuse",
            exit_code=2,
            code="NON_TTY",
        )


def configure_stderr_logging() -> None:
    """Ensure all Python logging StreamHandlers write to stderr so stdout stays pure JSON."""
    for logger_obj in (logging.getLogger(), logging.getLogger("src"), logging.getLogger("gemini_web_core")):
        for handler in logger_obj.handlers:
            if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
                handler.setStream(sys.stderr)
