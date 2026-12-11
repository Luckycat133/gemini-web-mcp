"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from typing import Any, AsyncGenerator

from gemini_webapi import GeminiClient
from gemini_webapi.client import ChatSession
from gemini_webapi.constants import Model
from gemini_webapi.exceptions import UsageLimitExceededError, TimeoutError as SDKTimeoutError
from gemini_webapi.types import AvailableModel, ModelOutput

from .services.cleanup_scope import observe_upstream_identity

from .constants import (
    gemini_4_model_family, is_generation_failure_reply,
)
from .domain.results import classify_exception
from .infrastructure.account_identity import current_account_key
from .infrastructure.model_policy_store import ModelPolicyStore
from .infrastructure.rpc_parsers import parse_candidate_attribution_sources
from .services.model_policy import (
    ModelPolicyError, ModelSelection, account_model_tier, current_model_policy,
    membership_restriction,
)
from ._thinking_models import _ThinkingModelsMixin
from ._thinking_options import (
    WebRequestOptions as WebRequestOptions,
    _FLASH_COMPAT_NAMES as _FLASH_COMPAT_NAMES,
    _MediaReadback as _MediaReadback,
    _ObservedChatSession as _ObservedChatSession,
    _apply_no_hang_slots as _apply_no_hang_slots,
    _candidate_evidence as _candidate_evidence,
    _encode_learning_goa as _encode_learning_goa,
    _encode_learning_x9b as _encode_learning_x9b,
    _initializing_client as _initializing_client,
    _media_readback as _media_readback,
    _media_readback_scope as _media_readback_scope,
    _mutation_dispatch_owner as _mutation_dispatch_owner,
    _no_hang_enabled as _no_hang_enabled,
    _notebook_context as _notebook_context,
    _policy_family as _policy_family,
    _scoped_generation_timeout as _scoped_generation_timeout,
    _strict_session_recovery as _strict_session_recovery,
    _task_action_choice as _task_action_choice,
    _task_conversation as _task_conversation,
    _task_generation as _task_generation,
    _task_model_supported as _task_model_supported,
    _uncapped_generation as _uncapped_generation,
    _video_aspect_ratio as _video_aspect_ratio,
    _video_duration_seconds as _video_duration_seconds,
    _video_generation as _video_generation,
    _web_request as _web_request,
    gem_mutation_scope as gem_mutation_scope,
    inject_thinking_level as inject_thinking_level,
    inject_web_request_options as inject_web_request_options,
    mutation_scope as mutation_scope,
    strict_session_recovery_scope as strict_session_recovery_scope,
)
from ._thinking_scopes import _ThinkingScopesMixin


class ThinkingLevelGeminiClient(_ThinkingModelsMixin, _ThinkingScopesMixin, GeminiClient):
    """Gemini client that carries the current Web UI thinking-level selector."""

    media_readback_scope = staticmethod(_media_readback_scope)

    def __getattribute__(self, name: str) -> Any:
        if name in {"timeout", "watchdog_timeout"}:
            owner = _uncapped_generation.get()
            if owner is not None and owner[0] is self and super().__getattribute__("_running"):
                try:
                    if owner[1] is asyncio.current_task():
                        return float("inf")
                except RuntimeError:  # A copied context may be used in a synchronous thread.
                    pass
            scoped = _scoped_generation_timeout.get()
            if scoped is not None and scoped[0] is self and super().__getattribute__("_running"):
                try:
                    if scoped[1] is asyncio.current_task():
                        return scoped[2]
                except RuntimeError:  # A copied context may be used in a synchronous thread.
                    pass
        return super().__getattribute__(name)

    def _parse_candidate(self, candidate_data: list[Any], cid: str, rid: str, rcid: str) -> Any:
        result = super()._parse_candidate(candidate_data, cid, rid, rcid)
        evidence = _candidate_evidence.get()
        if evidence is not None:
            evidence[rcid] = parse_candidate_attribution_sources(candidate_data)
        options = _web_request.get()
        if (options and options.learning_mode_id == 8 and isinstance(candidate_data, list)
                and len(candidate_data) > 30 and isinstance(candidate_data[30], list)
                and candidate_data[30] and isinstance(candidate_data[30][0], list)
                and isinstance(result, tuple) and len(result) >= 1 and isinstance(result[0], str)):
            doc = candidate_data[30][0]
            if len(doc) <= 3 or not doc[3]:
                doc_title = doc[2] if len(doc) > 2 and isinstance(doc[2], str) else ""
                doc_body = ""
                if len(doc) > 4 and isinstance(doc[4], str) and doc[4].strip():
                    doc_body = doc[4]
                elif len(doc) > 17 and isinstance(doc[17], list) and doc[17] and isinstance(doc[17][0], str):
                    doc_body = doc[17][0]
                if doc_body.strip() and doc_body.strip() not in result[0]:
                    header = f"## {doc_title.strip()}\n\n" if doc_title.strip() else ""
                    merged = f"{result[0].rstrip()}\n\n{header}{doc_body}".strip()
                    result = (merged, *result[1:])
        return result

    async def _init_rpc(self) -> None:
        token = _initializing_client.set(self)
        try:
            await super()._init_rpc()
        finally:
            _initializing_client.reset(token)

    async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
        scoped = _mutation_dispatch_owner.get()
        owner, provider = scoped if scoped else (None, current_account_key)
        readback = _media_readback.get()
        if readback is not None and not readback.active:
            readback = None
        if owner and provider() != owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        if owner or readback is not None or _initializing_client.get() is self:
            # Scoped mutations and media observers own retries. During init,
            # the SDK could close and reenter init while holding the same lock.
            kwargs["current_retry"] = 0
        if readback is not None:
            kwargs["close_on_error"] = False
        try:
            result = await super()._batch_execute(*args, **kwargs)
        except Exception as error:
            if owner and provider() != owner:
                raise PermissionError("Gemini account changed or is unavailable.") from None
            if readback is not None and readback.active and classify_exception(error).error_code == "RATE_LIMITED":
                readback.rate_limit = error
            raise
        if owner and provider() != owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        return result

    def start_chat(self, **kwargs: Any) -> ChatSession:
        return _ObservedChatSession(geminiclient=self, **kwargs)

    def create_cleanup_chat(self) -> ChatSession:
        return self.start_chat()

    async def read_chat(self, cid: str, limit: int = 10) -> Any:
        if _strict_session_recovery.get():
            # The SDK fallback accepts any latest candidate other than the
            # previous one and then rewrites its RID. Do not let it manufacture
            # a completed session reply from another turn. The caller retains
            # observed identities and performs exact read-only recovery.
            raise SDKTimeoutError("The session stream is incomplete; exact-turn recovery is required.")
        return await super().read_chat(cid, limit=limit)

    async def read_chat_for_media(self, cid: str, limit: int = 10) -> Any:
        with self.media_readback_scope():
            return await self.read_chat(cid, limit=limit)

    async def _generate(self, *args: Any, **kwargs: Any) -> AsyncGenerator[ModelOutput, None]:
        # A failed stream can already have created a remote turn. Replaying it
        # inside the SDK retry decorator could start the generation twice.
        kwargs["current_retry"] = 0
        if not self._running:
            await self.init(timeout=self.timeout, auto_close=self.auto_close, close_delay=self.close_delay,
                            auto_refresh=self.auto_refresh, refresh_interval=self.refresh_interval,
                            verbose=self.verbose, watchdog_timeout=self.watchdog_timeout)
        if not self._running:
            raise ModelPolicyError("The model registry is unavailable before generation.")
        requested = kwargs.get("model")
        if requested is None or requested == Model.UNSPECIFIED:
            requested_name = "flash"
            selected = self._resolve_policy_model("flash")
        elif isinstance(requested, str):
            requested_name = requested
            selected = self._resolve_policy_model(requested)
        elif isinstance(requested, Model):
            requested_name = requested.model_name
            resolved = self._resolve_enum_model(requested)
            selected = self._resolve_policy_model(resolved)
        elif isinstance(requested, dict):
            try:
                descriptor = AvailableModel.from_dict(requested)
            except (ValueError, TypeError) as error:
                raise ModelPolicyError("The requested model is unavailable in the discovered registry.") from error
            requested_name = descriptor.model_name
            selected = self._resolve_policy_model(descriptor)
        else:
            requested_name = str(getattr(requested, "model_name", ""))
            selected = self._resolve_policy_model(requested)
        account = current_account_key()
        policy = current_model_policy()
        store = ModelPolicyStore()
        request_started = store.clock()
        family = _policy_family(selected)
        tier = account_model_tier(self)
        if restriction := membership_restriction(tier, family, policy.purpose):
            raise ModelPolicyError(restriction)
        if family == "lite" and policy.purpose in {"task", "notebook_chat"}:
            raise ModelPolicyError("Flash-Lite is unavailable for Task workflows.")
        if policy.purpose == "task" and not _task_model_supported(selected):
            raise ModelPolicyError("The requested model is unavailable for Task workflows.")
        exhausted = store.flash_exhausted(account) if family in {"flash", "lite"} else False
        reason = None
        if family == "lite" and not exhausted:
            raise ModelPolicyError("Flash-Lite model unavailable without verified Flash quota exhaustion.")
        options = _web_request.get()
        plain_chat = (policy.purpose in {"query", "unspecified"} and not kwargs.get("deep_research")
                      and not kwargs.get("req_file_data") and not _notebook_context.get()
                      and not (options and (options.learning_mode_id or options.image_generation
                                           or options.music_generation or options.video_generation)))
        explicit_hydrogen = (requested_name.strip().lower() not in _FLASH_COMPAT_NAMES
                             and any(gemini_4_model_family(label) == "hydrogen"
                                     for label in (selected.model_name, selected.display_name)))
        if (family == "flash" and exhausted and policy.purpose == "query" and policy.allow_fallback
                and plain_chat and not explicit_hydrogen):
            selected = self._resolve_policy_model("gemini-flash-lite")
            if _policy_family(selected) != "lite":
                raise ModelPolicyError("The requested fallback model is unavailable.")
            family, reason = "lite", "flash_quota_exhausted"
        kwargs["model"] = selected
        options = _web_request.get()
        if options and (options.image_generation or options.music_generation or options.video_generation):
            media_choices = self._media_companion_options(options)
            options = replace(options, media_option_ids=media_choices,
                              video_format_code=2 if options.video_generation and 67 in media_choices else None)
        selectable = family not in {"lite", "auto"}
        if not selectable:
            kwargs["extended_thinking"] = False
            if options is not None:
                options = replace(options, thinking_mode_id=None, thinking_level_id=None, thinking_level_name=None)
        no_hang_enabled = os.getenv("GEMINI_WEB_NO_HANG_SLOTS", "1").strip().lower() not in {"0", "false", "no", "off"}
        if _no_hang_enabled.get() and no_hang_enabled and tier in {"plus", "pro", "ultra"} and not kwargs.get("deep_research"):
            options = replace(options, apply_no_hang=True) if options is not None else WebRequestOptions(apply_no_hang=True)
        token = _web_request.set(options)
        selection = ModelSelection(requested_model=requested_name, effective_model=selected.model_name,
                                   fallback_reason=reason, thinking_selectable=selectable,
                                   effective_thinking_level=((options.thinking_level_name if options else None)
                                   or ("extended" if kwargs.get("extended_thinking") else "standard"))
                                   if selectable else None)
        completed = False
        observed_success = False
        basic_thinking = (options is None or options.thinking_level_id in (None, 1)) and not kwargs.get(
            "extended_thinking"
        )
        # curl's per-request timeout=0 disables its streaming cutoff. The SDK
        # also reads client timeout attributes for its independent watchdog.
        # Scope that override to this generator task so other calls keep their limits.
        if policy.purpose == "research" or kwargs.get("deep_research"):
            kwargs["timeout"] = 0
        wait_token = (_uncapped_generation.set((self, asyncio.current_task()))
                      if kwargs.get("timeout") == 0 else None)
        raw_scoped_timeout = kwargs.get("timeout")
        scoped_token = (
            _scoped_generation_timeout.set((self, asyncio.current_task(), float(raw_scoped_timeout)))
            if wait_token is None and isinstance(raw_scoped_timeout, (int, float)) and float(raw_scoped_timeout) > 0
            else None
        )
        try:
            async for response in super()._generate(*args, **kwargs):
                reply_text = getattr(response, "text", "")
                if reply_text:
                    observed_success = not is_generation_failure_reply(reply_text)
                object.__setattr__(response, "_mcp_model_selection", selection)
                observe_upstream_identity(response)
                yield response
            completed = True
        except UsageLimitExceededError as error:
            setattr(error, "code", "UPSTREAM_LIMIT_EXCEEDED")
            if (family == "flash" and policy.purpose == "query" and account
                    and current_account_key() == account and not kwargs.get("deep_research")
                    and basic_thinking
                    and not kwargs.get("req_file_data")
                    and not (options and options.learning_mode_id)
                    and not _video_generation.get()):
                store.record_flash_exhausted(account)
            raise
        finally:
            if scoped_token is not None:
                _scoped_generation_timeout.reset(scoped_token)
            if wait_token is not None:
                _uncapped_generation.reset(wait_token)
            _web_request.reset(token)
            if (completed and observed_success and family == "flash" and policy.purpose == "query"
                    and not kwargs.get("deep_research") and basic_thinking
                    and not kwargs.get("req_file_data") and not (options and options.learning_mode_id)
                    and not _video_generation.get() and account and current_account_key() == account):
                store.clear_flash_exhausted(account, observed_before=request_started)
