"""Cookie candidate validation and probe helpers for _cookie_manager_cls()."""

import asyncio
import logging
import threading
from typing import Any, Dict
from urllib.parse import urlsplit


from .sdk_auth_logging import suppress_sdk_auth_logs

logger = logging.getLogger(__name__)
from ._cookie_types import (  # noqa: E402
    BrowserCookieDiscovery as BrowserCookieDiscovery,
    CookieData as CookieData,
    CookieStatus as CookieStatus,
    _BROWSER_COOKIE_ACCESS_LOCK as _BROWSER_COOKIE_ACCESS_LOCK,
    _BrowserCookieAccessTimeout as _BrowserCookieAccessTimeout,
    _GEMINI_HOST as _GEMINI_HOST,
    _GEMINI_HOST_COOKIES as _GEMINI_HOST_COOKIES,
    _GEMINI_SECURE_SESSION_COOKIE as _GEMINI_SECURE_SESSION_COOKIE,
    _GEMINI_SESSION_COOKIE as _GEMINI_SESSION_COOKIE,
    _GOOGLE_ACCOUNTS_COOKIE as _GOOGLE_ACCOUNTS_COOKIE,
    _GOOGLE_ACCOUNTS_HOST as _GOOGLE_ACCOUNTS_HOST,
    _GOOGLE_CHALLENGE_COOKIE as _GOOGLE_CHALLENGE_COOKIE,
    _SUPPORTED_BROWSERS as _SUPPORTED_BROWSERS,
    _bounded_macos_keychain_reader as _bounded_macos_keychain_reader,
    _browser_cookie_timeout_seconds as _browser_cookie_timeout_seconds,
    gemini_cookie_jar as gemini_cookie_jar,
)



def _cookie_manager_mod():
    from . import cookie_manager
    return cookie_manager


def _cookie_manager_cls():
    return _cookie_manager_mod().CookieManager

class _CookieProbeMixin:
    @staticmethod
    def _validate_browser_candidates(
        candidates: list[tuple[str, dict[str, str]]],
    ) -> BrowserCookieDiscovery:
        result = BrowserCookieDiscovery(reason="BROWSER_COOKIE_AUTH_UNVERIFIED")

        def validate_worker() -> None:
            nonlocal result
            try:
                result = asyncio.run(asyncio.wait_for(_cookie_manager_cls()._verify_cookie_candidates(candidates), 40))
            except Exception as error:
                logger.debug("Browser Cookie verification unavailable error_type=%s", type(error).__name__)

        thread = threading.Thread(target=validate_worker, daemon=True)
        thread.start()
        thread.join(timeout=45)
        return result

    @staticmethod
    def _select_named_cookie_candidate(candidates: list[tuple[str, Dict[str, str]]], profile: str) -> Dict[str, str]:
        requested = profile.strip().lower()
        for profile_name, cookies in candidates:
            if profile_name.lower() == requested:
                logger.info("✅ 使用指定 Chrome profile: %s", profile_name)
                return cookies
        logger.warning("⚠️ 未找到指定 Chrome profile: %s", profile)
        return {}

    @staticmethod
    def _validate_cookie_candidate_profiles(candidates: list[tuple[str, Dict[str, str]]]) -> list[dict[str, object]]:
        result: dict[str, list[dict[str, object]]] = {}

        def validate_worker() -> None:
            result["profiles"] = asyncio.run(_cookie_manager_cls()._validate_cookie_candidate_profiles_async(candidates))

        thread = threading.Thread(target=validate_worker, daemon=True)
        thread.start()
        thread.join(timeout=45)
        return result.get("profiles", [])

    @staticmethod
    async def _validate_cookie_candidates_async(candidates: list[tuple[str, Dict[str, str]]]) -> Dict[str, str]:
        return (await _cookie_manager_cls()._verify_cookie_candidates(candidates)).cookies

    @staticmethod
    def _make_browser_cookie_probe_client(cookies: dict[str, str]) -> Any:
        from gemini_webapi import GeminiClient
        from gemini_webapi.constants import AccountStatus, Endpoint
        from gemini_webapi.utils.get_access_token import (
            AsyncSession, CurlFollow, CurlHttpVersion, _extract_payload, _send_request,
        )

        from .client_manager import get_configured_proxy

        class BrowserCookieProbeClient(GeminiClient):
            verified_browser_cookies: dict[str, str] | None = None

            async def init(self, *, timeout: float = 15, **_options: Any) -> None:
                # Reuse the SDK's exact-jar transport and frontend parser.
                # Its general bootstrap prefers a persistent cache and can
                # fall back to another jar. Neither verifies this candidate.
                candidate = self.cookies
                self.client = AsyncSession(impersonate=self.impersonate, proxy=self.proxy,
                                           allow_redirects=CurlFollow.SAFE, http_version=CurlHttpVersion.NONE,
                                           timeout=timeout)
                response = await _send_request(self.client, candidate, verbose=False)
                landing = urlsplit(response.url)
                if landing.scheme != "https" or landing.hostname != urlsplit(Endpoint.INIT).hostname:
                    if landing.scheme == "https" and landing.hostname == _GOOGLE_ACCOUNTS_HOST:
                        self.account_status = AccountStatus.UNAUTHENTICATED
                    return
                frontend = _extract_payload(response)
                if not frontend:
                    return
                self.access_token, self.build_label, self.session_id, language, _ = frontend
                if language:
                    self.language = language
                self._running = True
                await self._fetch_user_status()
                # The SDK treats a missing numeric status as AVAILABLE. A
                # positive probe also needs the model catalog from that RPC.
                if getattr(self, "account_status", None) == AccountStatus.AVAILABLE and not self.list_models():
                    setattr(self, "account_status", None)
                if self.account_status == AccountStatus.AVAILABLE:
                    verified = _cookie_manager_cls()._read_cookie_jar(self.cookies.jar, _cookie_manager_cls()._google_cookie_names())
                    if verified.get("__Secure-1PSID") != cookies.get("__Secure-1PSID"):
                        self.account_status = AccountStatus.UNAUTHENTICATED
                    else:
                        self.verified_browser_cookies = verified

            async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
                kwargs.update(current_retry=0, close_on_error=False)
                return await super()._batch_execute(*args, **kwargs)

            async def close(self, delay: float = 0) -> None:
                # Profile probes must not overwrite a persistent SDK cache.
                self._running = False
                await super().close(delay)

        client = BrowserCookieProbeClient(cookies.get("__Secure-1PSID"), cookies.get("__Secure-1PSIDTS", ""),
                                          proxy=get_configured_proxy())
        client.cookies = gemini_cookie_jar(cookies)
        client.account_status = None  # The SDK starts with a synthetic AVAILABLE default.
        return client

    @staticmethod
    def _browser_auth_reason(client: Any) -> str | None:
        from gemini_webapi.constants import AccountStatus

        status = getattr(client, "account_status", None)
        if status is None:
            return "BROWSER_COOKIE_AUTH_UNVERIFIED"
        if status != AccountStatus.AVAILABLE:
            return "BROWSER_COOKIE_AUTH_REJECTED"
        return None

    @staticmethod
    async def _verify_cookie_candidates(candidates: list[tuple[str, dict[str, str]]]) -> BrowserCookieDiscovery:
        from gemini_webapi.exceptions import AuthError

        from .domain.results import DomainErrorCode, classify_exception

        reasons: set[str] = set()
        for source, cookies in candidates:
            deadline = _cookie_manager_mod().time.monotonic() + 30
            for attempt in range(2):
                remaining = deadline - _cookie_manager_mod().time.monotonic()
                if remaining <= 0:
                    reasons.add("BROWSER_COOKIE_AUTH_UNVERIFIED")
                    break
                client = None
                retry_network_probe = False
                try:
                    client = _cookie_manager_cls()._make_browser_cookie_probe_client(cookies)
                    suppress_sdk_auth_logs()
                    await asyncio.wait_for(client.init(
                        timeout=remaining, auto_close=False, auto_refresh=False, verbose=False,
                    ), remaining)
                    reason = _cookie_manager_cls()._browser_auth_reason(client)
                    if not reason:
                        verified = getattr(client, "verified_browser_cookies", None) or cookies
                        return BrowserCookieDiscovery(cookies=verified, source=source)
                    reasons.add(reason)
                except Exception as e:
                    classified = classify_exception(e)
                    if classified.error_code == DomainErrorCode.RATE_LIMITED.value:
                        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_RATE_LIMITED")
                    reasons.add("BROWSER_COOKIE_AUTH_REJECTED" if isinstance(e, AuthError)
                                else "BROWSER_COOKIE_AUTH_UNVERIFIED")
                    retry_network_probe = (not isinstance(e, AuthError) and attempt == 0
                                           and classified.error_code == DomainErrorCode.NETWORK_ERROR.value)
                finally:
                    if client is not None:
                        try:
                            await client.close()
                        except Exception as close_err:
                            logger.debug("关闭验证用 client 失败 error_type=%s", type(close_err).__name__)
                # Only a failed read-only network probe is repeated, with a fresh
                # client and whatever remains of this candidate's original budget.
                if not retry_network_probe:
                    break
        reason = ("BROWSER_COOKIE_AUTH_REJECTED" if reasons == {"BROWSER_COOKIE_AUTH_REJECTED"}
                  else "BROWSER_COOKIE_AUTH_UNVERIFIED")
        return BrowserCookieDiscovery(reason=reason)

    @staticmethod
    async def _validate_cookie_candidate_profiles_async(candidates: list[tuple[str, Dict[str, str]]]) -> list[dict[str, object]]:
        from .domain.results import classify_exception
        try:
            import gemini_webapi  # noqa: F401 - keep this diagnostic usable without the SDK
        except Exception as e:
            return [{"profile": profile_name, "validation_error": "Cookie validation is unavailable.", "error_type": type(e).__name__} for profile_name, _ in candidates]

        profiles: list[dict[str, object]] = []
        for profile_name, cookies in candidates:
            info: dict[str, object] = {
                "profile": profile_name,
                "account_available": False,
                "scheduled_registry_count": 0,
            }
            client = None
            try:
                client = _cookie_manager_cls()._make_browser_cookie_probe_client(cookies)
                suppress_sdk_auth_logs()
                await asyncio.wait_for(client.init(timeout=30, auto_close=False, auto_refresh=False, verbose=False), 30)
                status = getattr(client, "account_status", None)
                info["account_status"] = str(status)
                reason = _cookie_manager_cls()._browser_auth_reason(client)
                info["account_available"] = reason is None
                if reason:
                    info["error_code"] = reason
                if info["account_available"]:
                    info["scheduled_registry_count"] = await _cookie_manager_cls()._probe_scheduled_registry_count(client)
                    info["language"] = getattr(client, "language", "")
                    info["build_label"] = getattr(client, "build_label", "")
            except Exception as e:
                info["validation_error"] = "Cookie validation failed."
                info["error_type"] = type(e).__name__
                if classify_exception(e).error_code == "RATE_LIMITED":
                    info["error_code"] = "BROWSER_COOKIE_RATE_LIMITED"
            finally:
                if client is not None:
                    try:
                        await client.close()
                    except Exception as close_err:
                        logger.debug("关闭 profile 验证 client 失败 error_type=%s", type(close_err).__name__)
            profiles.append(info)
            if info.get("error_code") == "BROWSER_COOKIE_RATE_LIMITED":
                break
        return profiles

    @staticmethod
    async def _probe_scheduled_registry_count(client) -> int:
        try:
            from gemini_webapi.types import RPCData
            from .infrastructure.rpc_contracts import get_contract
            from .infrastructure.rpc_parsers import extract_rpc_bodies, parse_contract_body
        except ImportError as e:
            logger.warning("gemini_webapi 不可用，无法探测定时操作 registry error_type=%s", type(e).__name__)
            return 0

        previous_language = getattr(client, "language", None)
        try:
            contract = get_contract("scheduled.registry")
            client.language = "zh-CN"
            response = await client._batch_execute(
                [RPCData(contract.rpc_id, contract.build_payload())],
                source_path=contract.source_path,
                close_on_error=False,
            )
            bodies = extract_rpc_bodies(response.text, contract.rpc_id)
            parsed = parse_contract_body(contract, bodies[0] if bodies else [])
            return len(parsed.value) if isinstance(parsed.value, list) else 0
        except Exception as e:
            from .domain.results import classify_exception
            if classify_exception(e).error_code == "RATE_LIMITED":
                raise
            logger.debug("Chrome profile 定时操作 registry 探测失败 error_type=%s", type(e).__name__)
        finally:
            if previous_language:
                client.language = previous_language
        return 0

__all__ = ['_CookieProbeMixin']
