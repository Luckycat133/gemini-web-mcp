"""
客户端管理器 - 负责 Gemini 客户端的初始化、生命周期管理和配置验证
"""

import asyncio
import inspect
import json
import math
import os
import socket
import tempfile
import threading
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional, Any, Dict, TypedDict
from urllib.parse import urlparse

from .sdk_auth_logging import suppress_sdk_auth_logs

logger = logging.getLogger("src.client_manager")

try:
    from .cookie_manager import gemini_cookie_jar, get_cookie_manager
    COOKIE_MANAGER_AVAILABLE = True
except ImportError:
    COOKIE_MANAGER_AVAILABLE = False
    logger.warning("cookie_manager 模块不可用")

from .constants import DEFAULT_CHAT_RETENTION_SECONDS  # noqa: E402  (follows optional try/except import)
from .domain.results import classify_exception  # noqa: E402


def _client_mgr_mod():
    from . import client_manager as _mod
    return _mod


def validate_config() -> None:
    """验证必需的环境变量"""
    required = ["GEMINI_PSID"]
    missing = [var for var in required if not os.environ.get(var)]
    if missing:
        raise ClientAuthenticationRequired(f"缺少必需的环境变量: {', '.join(missing)}")


def get_configured_proxy() -> Optional[str]:
    """Return a usable proxy, ignoring stale local proxy endpoints."""
    proxy = os.environ.get("GEMINI_PROXY", "").strip()
    if not proxy:
        return None

    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    host = parsed.hostname
    port = parsed.port
    if host in {"127.0.0.1", "localhost", "::1"} and port:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                pass
        except OSError:
            logger.warning("Configured local Gemini proxy is not reachable; continuing without proxy")
            return None
    return proxy


def get_default_chat_retention_seconds() -> int:
    """远端 Gemini 对话默认保留时间。"""
    raw_value = os.environ.get(
        "GEMINI_CHAT_RETENTION_SECONDS",
        str(DEFAULT_CHAT_RETENTION_SECONDS),
    )
    try:
        return max(0, int(raw_value))
    except ValueError:
        logger.warning(
            "无效的 GEMINI_CHAT_RETENTION_SECONDS，"
            f"使用 {DEFAULT_CHAT_RETENTION_SECONDS} 秒"
        )
        return DEFAULT_CHAT_RETENTION_SECONDS


def get_extra_cookies() -> Dict[str, str]:
    """获取当前 Cookie Manager 中的完整认证 Cookie。"""
    if not _client_mgr_mod().COOKIE_MANAGER_AVAILABLE:
        return {}
    cookie_data = _client_mgr_mod().get_cookie_manager().get_cookie()
    if not cookie_data:
        return {}
    return cookie_data.extra_cookies


_VERIFIED_BROWSER_SESSION_TTL_SECONDS = 900.0
_STALE_BROWSER_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60.0
_VERIFIED_BROWSER_SESSION_FILENAME = ".cli_browser_session.json"


def _default_verified_browser_session_dir() -> Path:
    return Path.home() / ".local" / "state" / "gemini-web-mcp" / "cookies"


def _verified_browser_session_cache_path() -> Optional[Path]:
    """Return shared verified-browser-session cache path so CLI/MCP and gateway stay synced."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return None
    configured = os.environ.get("GEMINI_COOKIE_PATH", "").strip()
    cache_dir = Path(configured).expanduser() if configured else _default_verified_browser_session_dir()
    if cache_dir.name.startswith("gemini-web-worker-cookies-"):
        return None
    return cache_dir / _VERIFIED_BROWSER_SESSION_FILENAME


def _verified_browser_session_cache_signature() -> Optional[str]:
    cache_path = _verified_browser_session_cache_path()
    if cache_path is None:
        return None
    try:
        raw = cache_path.read_bytes()
    except OSError:
        return None
    import hashlib

    return hashlib.sha256(raw).hexdigest()


def _load_verified_browser_session_cache(*, allow_stale: bool = False) -> Optional[tuple[Dict[str, str], str]]:
    cache_path = _verified_browser_session_cache_path()
    if cache_path is None or not cache_path.is_file():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    verified_at = payload.get("verified_at")
    cookies = payload.get("cookies")
    source = payload.get("source")
    max_age = _STALE_BROWSER_SESSION_TTL_SECONDS if allow_stale else _VERIFIED_BROWSER_SESSION_TTL_SECONDS
    if (
        isinstance(verified_at, bool)
        or not isinstance(verified_at, (int, float))
        or time.time() - float(verified_at) >= max_age
        or not isinstance(cookies, dict)
        or not isinstance(source, str)
        or not source.strip()
    ):
        return None
    normalized_cookies = {
        k: v for k, v in cookies.items()
        if isinstance(k, str) and isinstance(v, str) and v
    }
    if not normalized_cookies.get("__Secure-1PSID"):
        return None
    expected_profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    if expected_profile:
        cached_profile = payload.get("profile")
        profile_matches = isinstance(cached_profile, str) and cached_profile.strip().casefold() == expected_profile.casefold()
        source_matches = source.casefold().endswith(f":{expected_profile.casefold()}")
        if not profile_matches and not source_matches:
            return None
    return normalized_cookies, source


def _save_verified_browser_session_cache(cookies: Dict[str, str], source: str) -> None:
    cache_path = _verified_browser_session_cache_path()
    if cache_path is None or not source.startswith("browser_") or not cookies.get("__Secure-1PSID"):
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "verified_at": time.time(),
                "profile": os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip(),
                "source": source,
                "cookies": cookies,
            },
            ensure_ascii=False,
        )
        fd = os.open(cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except OSError:
        pass


def invalidate_verified_browser_session_cache() -> None:
    """Remove any cached verified browser session when cookies become unauthenticated."""
    cache_path = _verified_browser_session_cache_path()
    if cache_path is not None:
        with suppress(OSError):
            cache_path.unlink()


def prepare_browser_cookie_cache(force: bool = False, *, preserve_verified_session_cache: bool = False) -> None:
    """Avoid stale gemini_webapi cache when cookies were refreshed from a browser."""
    if force and not preserve_verified_session_cache:
        invalidate_verified_browser_session_cache()
    if not _client_mgr_mod().COOKIE_MANAGER_AVAILABLE:
        return
    if not force:
        cookie_data = _client_mgr_mod().get_cookie_manager().get_cookie()
        if not cookie_data or not str(getattr(cookie_data, "source", "")).startswith("browser_"):
            return
    cache_dir = Path(tempfile.gettempdir()) / "gemini_web_mcp_webapi_cookie_cache"
    configured_cache = os.environ.get("GEMINI_COOKIE_PATH")
    if configured_cache and Path(configured_cache) != cache_dir:
        configured_dir = Path(configured_cache)
        # Never touch a detached worker's ephemeral cache directory.
        if configured_dir.name.startswith("gemini-web-worker-cookies-"):
            return
        if configured_dir.is_dir():
            for cache_file in configured_dir.glob(".cached_cookies_*.json"):
                try:
                    cache_file.unlink()
                except OSError as e:
                    logger.debug("无法删除 Gemini WebAPI cookie cache error_type=%s", type(e).__name__)
        return

    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        cache_dir.chmod(0o700)
    except OSError:
        pass

    for cache_file in cache_dir.glob(".cached_cookies_*.json"):
        try:
            cache_file.unlink()
        except OSError as e:
            logger.debug("无法删除 Gemini WebAPI cookie cache error_type=%s", type(e).__name__)

    os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)


@contextmanager
def isolated_worker_cookie_cache() -> Iterator[Path]:
    """Own a Web worker's SDK cache until its clients have been closed.

    Use only at the detached process entrypoint: GEMINI_COOKIE_PATH is
    process-wide. Never clear or reuse the submitting process's cache.
    """
    previous = os.environ.get("GEMINI_COOKIE_PATH")
    with tempfile.TemporaryDirectory(prefix="gemini-web-worker-cookies-") as directory:
        cache_dir = Path(directory)
        cache_dir.chmod(0o700)
        try:
            os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)
            yield cache_dir
        finally:
            if previous is None:
                os.environ.pop("GEMINI_COOKIE_PATH", None)
            else:
                os.environ["GEMINI_COOKIE_PATH"] = previous


class ClientInitializationResetError(RuntimeError):
    """Raised when a reset supersedes an in-flight client initialization."""


class ClientAuthenticationRequired(PermissionError):
    """Authentication could not be restored before request dispatch."""

    def __init__(
        self, message: str = "Gemini authentication is required.", *,
        auth_reason: str | None = None, browser_auth_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.auth_reason = auth_reason
        self.browser_auth_reason = browser_auth_reason


class ClientRateLimited(RuntimeError):
    """A temporary upstream limit is not a failed account credential."""

    code = "RATE_LIMITED"

    def __init__(
        self,
        *,
        retry_after_seconds: int | None = None,
        reset_at: str | None = None,
        reset_timestamp: float | None = None,
        quota_window: str | None = None,
    ) -> None:
        self.retry_after_seconds = retry_after_seconds
        self.reset_at = reset_at
        self.reset_timestamp = reset_timestamp
        self.quota_window = quota_window
        message = "Gemini temporarily limited requests"
        if reset_at:
            message += f"; cooldown resets at {reset_at}"
        elif retry_after_seconds:
            message += f"; wait ~{retry_after_seconds}s"
        else:
            message += "; wait before retrying"
        super().__init__(message + ".")


def browser_cookie_auto_load_enabled() -> bool:
    return os.environ.get("GEMINI_BROWSER_AUTO_LOAD", "true").lower() == "true"


class _ConfiguredBrowserProfile(TypedDict, total=False):
    profile: str


def _configured_browser_profile() -> _ConfiguredBrowserProfile:
    profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    return {"profile": profile} if profile else {}


def _explicitly_unauthenticated(client: Any) -> bool:
    from gemini_webapi.constants import AccountStatus
    return bool(getattr(client, "account_status", None) == AccountStatus.UNAUTHENTICATED)



__all__ = ['ClientAuthenticationRequired', 'ClientInitializationResetError', 'ClientRateLimited', '_ConfiguredBrowserProfile', '_VERIFIED_BROWSER_SESSION_FILENAME', '_VERIFIED_BROWSER_SESSION_TTL_SECONDS', '_configured_browser_profile', '_default_verified_browser_session_dir', '_explicitly_unauthenticated', '_load_verified_browser_session_cache', '_save_verified_browser_session_cache', '_verified_browser_session_cache_path', '_verified_browser_session_cache_signature', 'browser_cookie_auto_load_enabled', 'get_configured_proxy', 'get_default_chat_retention_seconds', 'get_extra_cookies', 'invalidate_verified_browser_session_cache', 'isolated_worker_cookie_cache', 'logger', 'prepare_browser_cookie_cache', 'validate_config']
