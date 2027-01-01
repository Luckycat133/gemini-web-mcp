"""Scoped configuration defaults for the one-shot Gemini Web account CLI."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .adapters.cli_results import strict_json_loads
from .verification import VERIFICATION_ENV

_SERVER_KEYS = ("gemini-web-mcp", "gemini-function", "gemini-account")
_MAX_CONFIG_BYTES = 1024 * 1024
_COOKIE_COMPONENTS = frozenset({
    "GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC", "GEMINI_HOST_COOKIES",
    "GEMINI_SESSION_COOKIE", "GEMINI_SECURE_SESSION_COOKIE",
})
_ACCOUNT_SELECTORS = _COOKIE_COMPONENTS | {
    "GEMINI_COOKIE_PATH", "GEMINI_BROWSER_COOKIE_PROFILE",
    "GEMINI_SHARED_COOKIE_CACHE_DIR", "GEMINI_CONFIG_DIR",
}
_RESERVED = {"GEMINI_WEB_CLI_NO_CONFIG", VERIFICATION_ENV}


class CLIConfigurationError(ValueError):
    """A known local configuration cannot safely select one Gemini account."""


def _environment_defaults(entry: Any) -> dict[str, str]:
    if not isinstance(entry, dict) or "env" not in entry:
        return {}
    env_map = entry["env"]
    if not isinstance(env_map, dict):
        raise CLIConfigurationError("Gemini MCP environment defaults must be a JSON object.")
    defaults = {}
    for key, value in env_map.items():
        if key in _RESERVED or not re.fullmatch(r"GEMINI_[A-Z0-9_]+", key):
            # The configured MCP child may have unrelated process environment
            # variables. They are not defaults for the account CLI process.
            continue
        if not isinstance(value, (str, int, float, bool)):
            raise CLIConfigurationError("Gemini MCP environment defaults must be scalar values.")
        normalized = str(value).lower() if isinstance(value, bool) else str(value)
        if "\x00" in normalized:
            raise CLIConfigurationError("Gemini MCP environment default contains an invalid value.")
        try:
            normalized.encode("utf-8", errors="strict")
        except UnicodeError:
            raise CLIConfigurationError("Gemini MCP environment default contains invalid Unicode.") from None
        defaults[key] = normalized
    return defaults


def _respect_explicit_account(defaults: dict[str, str], environment: dict[str, str]) -> dict[str, str]:
    values = dict(defaults)
    explicit_components = _COOKIE_COMPONENTS & environment.keys()
    # Cookie components form one credential jar, not independent defaults.
    # Do not graft a component from a configured account onto an explicit jar.
    if explicit_components:
        for key in _COOKIE_COMPONENTS:
            values.pop(key, None)
    # An explicitly chosen account source can disagree with a configured
    # credential. In that case use only the explicit account selection.
    explicit_conflict = any(
        key in environment and key in defaults and environment[key] != defaults[key]
        for key in _ACCOUNT_SELECTORS
    )
    if explicit_conflict:
        for key in _COOKIE_COMPONENTS:
            values.pop(key, None)
        if any(key in environment and key in defaults and environment[key] != defaults[key]
               for key in _COOKIE_COMPONENTS):
            for key in _ACCOUNT_SELECTORS:
                values.pop(key, None)
    return {key: value for key, value in values.items() if key not in environment}


def _read_config(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise CLIConfigurationError("Gemini MCP configuration could not be read.") from None
    if len(raw) > _MAX_CONFIG_BYTES:
        raise CLIConfigurationError("Gemini MCP configuration exceeds the supported size.")
    try:
        parsed = strict_json_loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise CLIConfigurationError("Gemini MCP configuration is not an unambiguous JSON object.") from None
    if not isinstance(parsed, dict):
        raise CLIConfigurationError("Gemini MCP configuration is not a JSON object.")
    return parsed


def load_mcp_env_defaults(config_path: Path | None = None) -> None:
    """Load defaults from one known MCP stanza, never blend account sources."""
    if os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return
    candidates = (config_path,) if config_path is not None else (
        Path.home() / ".gemini/config/mcp_config.json",
        Path.home() / ".gemini/antigravity/mcp_config.json",
    )
    for path in candidates:
        raw = _read_config(path)
        if raw is None:
            continue
        servers = raw.get("mcpServers")
        if servers is None:
            continue
        if not isinstance(servers, dict):
            raise CLIConfigurationError("Gemini MCP server configuration must be a JSON object.")
        explicit = dict(os.environ)
        # A recognized empty env stanza is still a deliberate default
        # selection. Do not fall through to another file/account just because
        # there are no Gemini defaults to import from the first one.
        available = [_environment_defaults(servers[key]) for key in _SERVER_KEYS
                     if key in servers and isinstance(servers[key], dict) and "env" in servers[key]]
        if not available:
            continue
        resolved = [_respect_explicit_account(item, explicit) for item in available]
        selectors = [{key: value for key, value in item.items() if key in _ACCOUNT_SELECTORS} for item in resolved]
        if any(item != selectors[0] for item in selectors[1:]):
            raise CLIConfigurationError(
                "Gemini MCP entries select different account defaults. Set the intended environment explicitly or use GEMINI_WEB_CLI_NO_CONFIG=1.",
            )
        # Preserve the historical order when entries select the same account;
        # never merge two server configurations into a hybrid identity.
        for key, value in resolved[0].items():
            os.environ.setdefault(key, value)
        return
