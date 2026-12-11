"""Gemini client lifecycle, cookie cache integration, and account management."""

import asyncio
import inspect
import math
import os
import socket  # noqa: F401
import tempfile  # noqa: F401
import threading
import logging
import time
from contextlib import suppress
from typing import Optional, Any

from .sdk_auth_logging import suppress_sdk_auth_logs

logger = logging.getLogger(__name__)

try:
    from .cookie_manager import gemini_cookie_jar, get_cookie_manager
    COOKIE_MANAGER_AVAILABLE = True
except ImportError:
    COOKIE_MANAGER_AVAILABLE = False
    logger.warning("cookie_manager 模块不可用")

from .domain.results import classify_exception  # noqa: E402
from .services.deadlines import await_before_deadline  # noqa: E402
from ._client_cache import (  # noqa: E402
    ClientAuthenticationRequired as ClientAuthenticationRequired,
    ClientInitializationResetError as ClientInitializationResetError,
    ClientRateLimited as ClientRateLimited,
    _ConfiguredBrowserProfile as _ConfiguredBrowserProfile,
    _VERIFIED_BROWSER_SESSION_FILENAME as _VERIFIED_BROWSER_SESSION_FILENAME,
    _VERIFIED_BROWSER_SESSION_TTL_SECONDS as _VERIFIED_BROWSER_SESSION_TTL_SECONDS,
    _configured_browser_profile as _configured_browser_profile,
    _default_verified_browser_session_dir as _default_verified_browser_session_dir,
    _explicitly_unauthenticated as _explicitly_unauthenticated,
    _load_verified_browser_session_cache as _load_verified_browser_session_cache,
    _save_verified_browser_session_cache as _save_verified_browser_session_cache,
    _verified_browser_session_cache_path as _verified_browser_session_cache_path,
    _verified_browser_session_cache_signature as _verified_browser_session_cache_signature,
    browser_cookie_auto_load_enabled as browser_cookie_auto_load_enabled,
    get_configured_proxy as get_configured_proxy,
    get_default_chat_retention_seconds as get_default_chat_retention_seconds,
    get_extra_cookies as get_extra_cookies,
    invalidate_verified_browser_session_cache as invalidate_verified_browser_session_cache,
    isolated_worker_cookie_cache as isolated_worker_cookie_cache,
    logger as logger,
    prepare_browser_cookie_cache as prepare_browser_cookie_cache,
    validate_config as validate_config,
)


class ClientManager:
    """Gemini 客户端管理器 - 线程和异步任务安全的客户端生命周期管理"""

    def __init__(self):
        self._client: Optional[Any] = None
        self._initialized: bool = False
        self._lock = threading.Lock()
        self._generation = 0
        self._init_task: Optional[asyncio.Task[Any]] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._retirement_tasks: set[asyncio.Task[None]] = set()
        self._browser_auth_lock = threading.Lock()
        self._browser_retry_at = 0.0
        self._rate_limit_reset_timestamp = 0.0
        self.browser_auth_reason: str | None = None
        self._loaded_cache_sig: str | None = None
        self._rejected_stale_cache_sig: str | None = None

    def auth_status_snapshot(self) -> dict[str, Any]:
        """Return side-effect-free auth readiness state for /health diagnostics."""
        with self._lock:
            client = self._client
            initialized = self._initialized
        running = bool(client is not None and getattr(client, "_running", False))
        if initialized and running and not _explicitly_unauthenticated(client):
            return {"auth_status": "ready", "auth_reason": None}
        if self.browser_auth_reason:
            return {"auth_status": "expired", "auth_reason": self.browser_auth_reason}
        return {"auth_status": "uninitialized", "auth_reason": None}

    def _remember_rate_limit(self) -> None:
        self.browser_auth_reason = "BROWSER_COOKIE_RATE_LIMITED"
        # Reuse the existing local browser-probe debounce, not a fabricated Retry-After.
        self._browser_retry_at = time.monotonic() + 30
        self._rate_limit_reset_timestamp = time.time() + 30

    def _rate_limit_error(self) -> ClientRateLimited:
        remaining = max(1, math.ceil(self._browser_retry_at - time.monotonic()))
        reset_ts = self._rate_limit_reset_timestamp or (time.time() + remaining)
        from datetime import datetime, timezone
        reset_at = datetime.fromtimestamp(reset_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
        return ClientRateLimited(
            retry_after_seconds=remaining,
            reset_at=reset_at,
            reset_timestamp=reset_ts,
            quota_window="browser_probe_cooldown",
        )

    def is_rate_limited(self) -> bool:
        """Return True while the local browser-probe rate-limit cooldown is active."""
        return self.browser_auth_reason == "BROWSER_COOKIE_RATE_LIMITED" and time.monotonic() < self._browser_retry_at

    def _check_rate_limit(self) -> None:
        if self.is_rate_limited():
            raise self._rate_limit_error()

    def ensure_browser_cookie(self) -> None:
        """Bind a verified browser session when no credential is configured."""
        self._check_rate_limit()
        if os.environ.get("GEMINI_PSID"):
            return
        if not browser_cookie_auto_load_enabled():
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTO_LOAD_DISABLED")
        if not COOKIE_MANAGER_AVAILABLE:
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_DEPENDENCY_MISSING")

        with self._browser_auth_lock:
            self._check_rate_limit()
            if os.environ.get("GEMINI_PSID"):
                return
            if self.browser_auth_reason and time.monotonic() < self._browser_retry_at:
                current_sig = _verified_browser_session_cache_signature()
                if (
                    self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
                    and current_sig is not None
                    and current_sig != self._rejected_stale_cache_sig
                ):
                    self.browser_auth_reason = None
                    self._browser_retry_at = 0.0
                    self._rejected_stale_cache_sig = None
                else:
                    raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
            manager = get_cookie_manager()
            cached_sig = _verified_browser_session_cache_signature()
            cached = _load_verified_browser_session_cache()
            if cached is not None and (cached_sig is None or cached_sig != self._rejected_stale_cache_sig):
                cached_cookies, cached_source = cached
                cached_psid = cached_cookies["__Secure-1PSID"]
                cached_psidts = cached_cookies.get("__Secure-1PSIDTS", "")
                if manager.update_cookie(
                    cached_psid, cached_psidts, source=cached_source, extra_cookies=cached_cookies,
                    notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
                ):
                    os.environ["GEMINI_PSID"] = cached_psid
                    if cached_psidts:
                        os.environ["GEMINI_PSIDTS"] = cached_psidts
                    else:
                        os.environ.pop("GEMINI_PSIDTS", None)
                    self.browser_auth_reason = None
                    self._loaded_cache_sig = cached_sig
                    logger.info("Browser cookie loaded from verified session cache source=%s", cached_source)
                    return
            try:
                discovery = manager.discover_browser_cookies(**_configured_browser_profile())
            except Exception as error:
                if classify_exception(error).error_code == "RATE_LIMITED":
                    self._remember_rate_limit()
                    raise self._rate_limit_error() from None
                raise
            if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
                self._remember_rate_limit()
                raise self._rate_limit_error()
            psid = discovery.cookies.get("__Secure-1PSID")
            if not psid:
                if discovery.reason == "BROWSER_COOKIE_ACCESS_DENIED":
                    stale_sig = _verified_browser_session_cache_signature()
                    if stale_sig is not None and stale_sig == self._rejected_stale_cache_sig:
                        self.browser_auth_reason = "BROWSER_COOKIE_ACCESS_DENIED"
                        self._browser_retry_at = time.monotonic() + 10
                        raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
                    fallback = _load_verified_browser_session_cache(allow_stale=True)
                    if fallback is not None:
                        fallback_cookies, fallback_source = fallback
                        fallback_psid = fallback_cookies["__Secure-1PSID"]
                        fallback_psidts = fallback_cookies.get("__Secure-1PSIDTS", "")
                        if manager.update_cookie(
                            fallback_psid, fallback_psidts, source=fallback_source, extra_cookies=fallback_cookies,
                            notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
                        ):
                            os.environ["GEMINI_PSID"] = fallback_psid
                            if fallback_psidts:
                                os.environ["GEMINI_PSIDTS"] = fallback_psidts
                            else:
                                os.environ.pop("GEMINI_PSIDTS", None)
                            self.browser_auth_reason = None
                            self._loaded_cache_sig = stale_sig
                            logger.info(
                                "Browser cookie loaded from verified session cache fallback after Chrome access denial source=%s",
                                fallback_source,
                            )
                            return
                self.browser_auth_reason = discovery.reason or "BROWSER_COOKIE_NOT_FOUND"
                self._browser_retry_at = time.monotonic() + 30
                raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
            self._loaded_cache_sig = None
            self._rejected_stale_cache_sig = None
            psidts = discovery.cookies.get("__Secure-1PSIDTS", "")
            resolved_source = discovery.source or "browser_chrome"
            if manager.update_cookie(
                psid, psidts, source=resolved_source, extra_cookies=discovery.cookies,
                notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
            ):
                os.environ["GEMINI_PSID"] = psid
                if psidts:
                    os.environ["GEMINI_PSIDTS"] = psidts
                else:
                    os.environ.pop("GEMINI_PSIDTS", None)
                self.browser_auth_reason = None
                _save_verified_browser_session_cache(dict(discovery.cookies), resolved_source)
                logger.info("Browser cookie loaded from a verified Gemini session source=%s", discovery.source)
            elif not os.environ.get("GEMINI_PSID"):
                raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTH_UNVERIFIED")

    def get_client(self) -> Any:
        """获取或初始化 GeminiClient 实例"""
        self._check_rate_limit()
        if self._client is None and not os.environ.get("GEMINI_PSID"):
            self.ensure_browser_cookie()
        with self._lock:
            if self._client is None:
                self._create_client()
        return self._client

    async def initialize(self) -> Any:
        """Initialize one current client and share the attempt across callers."""
        loop = asyncio.get_running_loop()
        retried_browser_reload = False
        retried_closed_reset = False

        while True:
            client = self.get_client()
            need_closed_reset = False
            with self._lock:
                if self._client is not client:
                    continue
                if self._initialized:
                    if _explicitly_unauthenticated(client):
                        cookie_source = ""
                        if COOKIE_MANAGER_AVAILABLE:
                            try:
                                cookie_info = get_cookie_manager().get_cookie()
                                cookie_source = str(getattr(cookie_info, "source", "") or "")
                            except Exception:
                                cookie_source = ""
                        if (
                            not retried_browser_reload
                            and COOKIE_MANAGER_AVAILABLE
                            and browser_cookie_auto_load_enabled()
                            and cookie_source.startswith(("browser_", "browser_worker"))
                        ):
                            retried_browser_reload = True
                        else:
                            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
                    elif not retried_closed_reset and getattr(client, "_running", True) is False:
                        retried_closed_reset = True
                        need_closed_reset = True
                    else:
                        return client
                if need_closed_reset:
                    retried = False
                elif self._initialized and retried_browser_reload:
                    retried = True
                else:
                    retried = False
                    generation = self._generation
                    init_task = self._init_task
                    if init_task is not None and not init_task.done():
                        if init_task.get_loop() is not loop:
                            raise RuntimeError("client initialization is already running on another event loop")
                    else:
                        init_task = loop.create_task(
                            self._initialize_generation(client, generation),
                            name=f"gemini-client-init-{generation}",
                        )
                        self._init_task = init_task
            if need_closed_reset:
                logger.warning("检测到 Gemini 客户端已关闭 (_running=False)，正在重置并重新初始化")
                await self.reset_async()
                continue
            if retried:
                if self._loaded_cache_sig is not None:
                    self._rejected_stale_cache_sig = self._loaded_cache_sig
                await self.reset_async()
                os.environ.pop("GEMINI_PSID", None)
                os.environ.pop("GEMINI_PSIDTS", None)
                invalidate_verified_browser_session_cache()
                prepare_browser_cookie_cache(force=True)
                self.browser_auth_reason = None
                self._browser_retry_at = 0.0
                continue

            # A cancelled caller must not cancel the shared initialization used by
            # other requests. Reset explicitly cancels the underlying task.
            assert init_task is not None
            return await asyncio.shield(init_task)

    async def _initialize_generation(self, client: Any, generation: int) -> Any:
        """Initialize one client generation without publishing stale state."""
        current_task = asyncio.current_task()
        try:
            suppress_sdk_auth_logs()
            logger.info("正在调用 client.init()...")
            from gemini_webapi.exceptions import AuthError

            cookie_source = ""
            if COOKIE_MANAGER_AVAILABLE:
                try:
                    cookie_info = get_cookie_manager().get_cookie()
                    cookie_source = str(getattr(cookie_info, "source", "") or "")
                except Exception:
                    cookie_source = ""
            using_browser_session = cookie_source.startswith(("browser_", "browser_worker"))
            raw_auto_refresh = os.environ.get("GEMINI_AUTO_REFRESH")
            if using_browser_session:
                # Never call RotateCookies outside the browser on a browser-borrowed session.
                auto_refresh_enabled = False
            elif raw_auto_refresh is None:
                auto_refresh_enabled = True
            else:
                auto_refresh_enabled = raw_auto_refresh.lower() == "true"

            init_options = dict(timeout=30, verbose=False, auto_close=False,
                                auto_refresh=auto_refresh_enabled)
            auth_reason = None
            if (
                using_browser_session
                and self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
                and self._rejected_stale_cache_sig is not None
            ):
                current_sig = _verified_browser_session_cache_signature()
                if current_sig == self._rejected_stale_cache_sig:
                    raise ClientAuthenticationRequired(
                        auth_reason="GEMINI_SESSION_REJECTED",
                        browser_auth_reason="BROWSER_COOKIE_ACCESS_DENIED",
                    )
                auth_reason = "GEMINI_SESSION_REJECTED"
            init_timeout = float(os.environ.get("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "45") or "45")
            init_timeout = max(5.0, init_timeout)
            if auth_reason is None:
                try:
                    await await_before_deadline(client.init(**init_options), timeout=init_timeout)
                    if _explicitly_unauthenticated(client):
                        auth_reason = "GEMINI_SESSION_REJECTED"
                except (asyncio.TimeoutError, TimeoutError):
                    logger.warning("GeminiClient.init() timed out after %.1fs; closing stalled client", init_timeout)
                    with suppress(Exception):
                        await asyncio.wait_for(client.close(), timeout=5.0)
                    raise TimeoutError(f"GeminiClient.init() timed out after {init_timeout:.1f}s") from None
                except AuthError as error:
                    if classify_exception(error).error_code == "RATE_LIMITED":
                        raise
                    auth_reason = "GEMINI_SESSION_UNVERIFIED"
            if auth_reason:
                await self._restore_browser_authentication(client, generation, init_options, auth_reason=auth_reason)
            with self._lock:
                if self._generation != generation or self._client is not client:
                    raise ClientInitializationResetError("client reset during initialization")
                self._initialized = True
                self._client_loop = asyncio.get_running_loop()
            self.browser_auth_reason = None
            self._browser_retry_at = 0.0
            self._rejected_stale_cache_sig = None
            logger.info("✅ GeminiClient 初始化完成！")
            return client
        except ClientAuthenticationRequired:
            with self._lock:
                current = self._generation == generation and self._client is client
            if current:
                with suppress(Exception):
                    await client.close()
            raise
        except Exception as error:
            if classify_exception(error).error_code == "RATE_LIMITED":
                self._remember_rate_limit()
                with suppress(Exception):
                    await client.close()
                raise self._rate_limit_error() from None
            raise
        except asyncio.CancelledError:
            with self._lock:
                reset_superseded = self._generation != generation or self._client is not client
            if reset_superseded:
                raise ClientInitializationResetError("client reset during initialization") from None
            raise
        finally:
            with self._lock:
                if self._init_task is current_task:
                    self._init_task = None

    async def _restore_browser_authentication(
        self, client: Any, generation: int, options: dict[str, Any], *, auth_reason: str,
    ) -> None:
        """Reinitialize the same undispatched client once using the bound account."""
        from gemini_webapi.exceptions import AuthError

        if not COOKIE_MANAGER_AVAILABLE or not browser_cookie_auto_load_enabled():
            reason = "BROWSER_COOKIE_AUTO_LOAD_DISABLED" if COOKIE_MANAGER_AVAILABLE else "BROWSER_COOKIE_DEPENDENCY_MISSING"
            raise ClientAuthenticationRequired(auth_reason=auth_reason, browser_auth_reason=reason)
        manager = get_cookie_manager()
        old_psid = os.environ.get("GEMINI_PSID", "")
        if not old_psid:
            raise ClientAuthenticationRequired(auth_reason=auth_reason)
        cookies: dict[str, str] = {}
        resolved_source = "browser_chrome"
        from_disk_cache = False
        disk_sig = _verified_browser_session_cache_signature()
        disk_cached = _load_verified_browser_session_cache()
        if disk_cached is not None:
            disk_cookies, disk_source = disk_cached
            disk_psid = disk_cookies.get("__Secure-1PSID", "")
            disk_psidts = disk_cookies.get("__Secure-1PSIDTS", "")
            old_psidts = os.environ.get("GEMINI_PSIDTS", "")
            if (
                disk_psid == old_psid
                and (disk_sig is None or disk_sig != self._rejected_stale_cache_sig)
                and (
                    (disk_psidts and disk_psidts != old_psidts)
                    or (disk_sig is not None and disk_sig != self._loaded_cache_sig)
                )
            ):
                cookies = disk_cookies
                resolved_source = disk_source
                from_disk_cache = True
                logger.info("Reloading fresher verified browser session cache from disk source=%s", resolved_source)
        if not from_disk_cache:
            try:
                discovery = await asyncio.wait_for(
                    asyncio.to_thread(
                        manager.discover_browser_cookies, expected_psid=old_psid, **_configured_browser_profile(),
                    ),
                    timeout=60,
                )
            except Exception as error:
                if classify_exception(error).error_code == "RATE_LIMITED":
                    raise ClientRateLimited() from None
                self.browser_auth_reason = "BROWSER_COOKIE_AUTH_UNVERIFIED"
                raise ClientAuthenticationRequired(
                    auth_reason=auth_reason, browser_auth_reason=self.browser_auth_reason,
                ) from None
            if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
                raise ClientRateLimited()
            cookies = discovery.cookies
            resolved_source = discovery.source or "browser_chrome"
        psid = cookies.get("__Secure-1PSID")
        if psid != old_psid or os.environ.get("GEMINI_PSID", "") != old_psid:
            self.browser_auth_reason = (
                "BROWSER_COOKIE_ACCOUNT_MISMATCH" if from_disk_cache else (discovery.reason or "BROWSER_COOKIE_ACCOUNT_MISMATCH")
            )
            if self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED":
                stale_sig = self._loaded_cache_sig or disk_sig
                if stale_sig is not None:
                    self._rejected_stale_cache_sig = stale_sig
                self._browser_retry_at = time.monotonic() + 10
            raise ClientAuthenticationRequired(
                auth_reason=auth_reason, browser_auth_reason=self.browser_auth_reason,
            )
        with self._lock:
            if (self._generation != generation or self._client is not client
                    or os.environ.get("GEMINI_PSID", "") != old_psid):
                raise ClientInitializationResetError("client reset during initialization")
        assert client is not None
        await client.close()
        with self._lock:
            if (self._generation != generation or self._client is not client
                    or os.environ.get("GEMINI_PSID", "") != old_psid):
                raise ClientInitializationResetError("client reset during initialization")
        client._cookies.clear()
        client.cookies = gemini_cookie_jar(cookies)
        prepare_browser_cookie_cache(force=True, preserve_verified_session_cache=from_disk_cache)
        init_timeout = max(5.0, float(os.environ.get("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "45") or "45"))
        try:
            await await_before_deadline(client.init(**options), timeout=init_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("GeminiClient.init() during auth restore timed out after %.1fs", init_timeout)
            with suppress(Exception):
                await asyncio.wait_for(client.close(), timeout=5.0)
            raise TimeoutError(f"GeminiClient.init() timed out after {init_timeout:.1f}s") from None
        except AuthError as error:
            if classify_exception(error).error_code == "RATE_LIMITED":
                raise
            if from_disk_cache and disk_sig is not None:
                self._rejected_stale_cache_sig = disk_sig
            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_UNVERIFIED") from None
        if _explicitly_unauthenticated(client):
            await client.close()
            if from_disk_cache and disk_sig is not None:
                self._rejected_stale_cache_sig = disk_sig
            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
        def generation_current() -> bool:
            with self._lock:
                return (self._generation == generation and self._client is client
                        and os.environ.get("GEMINI_PSID", "") == old_psid)

        if not manager.update_cookie(psid, cookies.get("__Secure-1PSIDTS", ""), source=resolved_source,
                                     extra_cookies=cookies, notify=False, guard=generation_current):
            raise ClientInitializationResetError("client reset during initialization")
        if not from_disk_cache:
            _save_verified_browser_session_cache(cookies, resolved_source)
        self._loaded_cache_sig = _verified_browser_session_cache_signature()
        self._rejected_stale_cache_sig = None
        self.browser_auth_reason = None

    def _create_client(self) -> None:
        """创建新的客户端实例"""
        validate_config()
        try:
            from .thinking_client import ThinkingLevelGeminiClient
        except ImportError:
            raise ImportError("请先安装 gemini-webapi")

        psid = os.environ.get("GEMINI_PSID")
        psidts = os.environ.get("GEMINI_PSIDTS", "")
        proxy = get_configured_proxy()

        logger.info("正在初始化 GeminiClient...")
        self._client = ThinkingLevelGeminiClient(psid, psidts, proxy=proxy)

        extra_cookies = get_extra_cookies()
        if extra_cookies:
            prepare_browser_cookie_cache()
            self._client.cookies = gemini_cookie_jar(extra_cookies)
            logger.info(f"已加载 {len(extra_cookies)} 个完整认证 Cookie")

    def reset(self) -> None:
        """Invalidate the current client and retire it without blocking the caller."""
        client, init_task, owner_loop = self._detach_current_client()
        self._schedule_retirement(client, init_task, owner_loop)
        logger.info("✅ 客户端已重置")

    async def reset_async(self) -> None:
        """Invalidate the current client and wait until it is retired."""
        client, init_task, owner_loop = self._detach_current_client()
        if client is not None:
            current_loop = asyncio.get_running_loop()
            if owner_loop is not None and owner_loop is not current_loop and owner_loop.is_running():
                retirement = asyncio.run_coroutine_threadsafe(
                    self._retire_client(client, init_task),
                    owner_loop,
                )
                await asyncio.wrap_future(retirement)
            else:
                await self._retire_client(client, init_task)
        logger.info("✅ 客户端已重置")

    def _detach_current_client(
        self,
    ) -> tuple[Optional[Any], Optional[asyncio.Task[Any]], Optional[asyncio.AbstractEventLoop]]:
        """Atomically detach one generation so stale initialization cannot publish."""
        with self._lock:
            client = self._client
            init_task = self._init_task
            owner_loop = init_task.get_loop() if init_task is not None else self._client_loop
            self._generation += 1
            self._client = None
            self._initialized = False
            self._init_task = None
            self._client_loop = None
        return client, init_task, owner_loop

    def _schedule_retirement(
        self,
        client: Optional[Any],
        init_task: Optional[asyncio.Task[Any]],
        owner_loop: Optional[asyncio.AbstractEventLoop],
    ) -> None:
        if client is None:
            return

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        target_loop = owner_loop if owner_loop is not None and owner_loop.is_running() else current_loop
        if target_loop is None:
            asyncio.run(self._retire_client(client, init_task))
            return

        if target_loop is current_loop:
            self._start_retirement_task(client, init_task)
        else:
            target_loop.call_soon_threadsafe(self._start_retirement_task, client, init_task)

    def _start_retirement_task(self, client: Any, init_task: Optional[asyncio.Task[Any]]) -> None:
        task = asyncio.create_task(self._retire_client(client, init_task), name="gemini-client-retire")
        with self._lock:
            self._retirement_tasks.add(task)
        task.add_done_callback(self._retirement_done)

    def _retirement_done(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            self._retirement_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("关闭旧 GeminiClient 失败 error_type=%s", type(error).__name__)

    async def _retire_client(self, client: Any, init_task: Optional[asyncio.Task[Any]]) -> None:
        if init_task is not None and init_task is not asyncio.current_task():
            if not init_task.done():
                init_task.cancel()
                try:
                    await init_task
                except (asyncio.CancelledError, ClientInitializationResetError):
                    pass
                except Exception as error:
                    logger.debug("被重置的 GeminiClient 初始化已失败 error_type=%s", type(error).__name__)
            else:
                try:
                    init_task.result()
                except (asyncio.CancelledError, ClientInitializationResetError):
                    pass
                except Exception as error:
                    logger.debug("被重置的 GeminiClient 初始化已失败 error_type=%s", type(error).__name__)

        close = getattr(client, "close", None)
        if not callable(close):
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.warning("关闭旧 GeminiClient 失败 error_type=%s", type(error).__name__)
