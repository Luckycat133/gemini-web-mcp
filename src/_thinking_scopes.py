"""Web request option scopes and context managers for ThinkingLevelGeminiClient."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import os
import re
from typing import Any, AsyncGenerator, Callable, Iterator

import orjson
from gemini_webapi import GeminiClient
from gemini_webapi.client import ChatSession
from gemini_webapi.constants import Endpoint, GRPC, Model, MODEL_HEADER_KEY
from gemini_webapi.exceptions import UsageLimitExceededError, TimeoutError as SDKTimeoutError
from gemini_webapi.types import AvailableModel, ModelOutput

from .services.cleanup_scope import observe_upstream_identity

from .constants import (
    gemini_4_model_family, is_auto_model_name, is_generation_failure_reply,
    resolve_learning_mode_config,
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
    supported_learning_modes,
)
from .domain.results import classify_exception
from .infrastructure.rpc_contracts import (
    VideoTransportChanged, WebWorkflowTransportChanged, apply_image_companion_options,
    apply_image_generation_transport, apply_music_companion_options, apply_music_generation_transport,
    apply_notebook_attachments, apply_task_generation_transport, apply_video_generation_transport,
)
from .infrastructure.rpc_parsers import CandidateSourceEvidence, parse_candidate_attribution_sources
from .infrastructure.media_companions import MediaCompanionCatalog, parse_media_companions
from .infrastructure.account_identity import current_account_key
from .infrastructure.model_policy_store import ModelPolicyStore
from .services.model_policy import (
    ModelPolicyError, ModelSelection, account_model_tier, current_model_policy,
    membership_restriction, model_policy_family,
)
from ._thinking_options import *


class _ThinkingScopesMixin:
    def _set_web_request(
        self,
        model: Any,
        thinking_level: str | None,
        learning_mode: str | None,
    ):
        previous = _web_request.get()
        if thinking_level is None and learning_mode is None and previous:
            if _video_generation.get() and previous.learning_mode_id:
                raise ValueError("Video generation cannot use a learning mode")
            if _video_generation.get():
                return _web_request.set(replace(previous, video_generation=True,
                    video_duration_seconds=_video_duration_seconds.get(), video_aspect_ratio=_video_aspect_ratio.get()))
            return _web_request.set(previous)

        level_id = resolve_thinking_level_id(thinking_level)
        if thinking_level is not None and level_id is None:
            raise ValueError("thinking_level 仅支持 low/medium/high 或 standard/extended。")

        learning_config = resolve_learning_mode_config(learning_mode)
        if learning_mode is not None and learning_config is None:
            raise ValueError(f"learning_mode 仅支持 {supported_learning_modes()}。")
        if _video_generation.get() and learning_config is not None:
            raise ValueError("Video generation cannot use a learning mode")

        mode_id = resolve_thinking_mode_id(model)
        options = WebRequestOptions(
            thinking_mode_id=mode_id,
            thinking_level_id=level_id,
            thinking_level_name=({"低": "low", "中": "medium", "高": "high", "标准": "standard",
                                  "扩展": "extended"}.get(thinking_level.strip().lower(),
                                                        thinking_level.strip().lower())
                                 if thinking_level is not None else None),
            learning_mode_id=(
                int(learning_config["id"]) if learning_config is not None else None  # type: ignore[call-overload]
            ),
            learning_x9b_field=(
                str(learning_config["x9b_field"]) if learning_config is not None else None
            ),
            learning_x9b_value=(
                int(learning_config["x9b_value"]) if learning_config is not None else None  # type: ignore[call-overload]
            ),
            image_generation=bool(previous and previous.image_generation),
            image_aspect_ratio=(previous.image_aspect_ratio if previous else None),
            music_generation=bool(previous and previous.music_generation),
            video_generation=_video_generation.get(),
            video_duration_seconds=_video_duration_seconds.get(),
            video_aspect_ratio=_video_aspect_ratio.get(),
            task_generation=_task_generation.get(),
            task_conversation_id=_task_conversation.get(),
            task_action_choice_id=_task_action_choice.get(),
            notebooks=_notebook_context.get(),
        )
        if not any(
            (
                options.thinking_level_id,
                options.learning_mode_id,
                options.image_generation,
                options.music_generation,
                options.video_generation,
                options.task_generation,
                options.notebooks,
            )
        ):
            return _web_request.set(None)
        return _web_request.set(options)

    @contextmanager
    def thinking_scope(self, model: Any, thinking_level: str) -> Iterator[None]:
        """Keep a thinking level active through upstream helper workflows."""
        token = self._set_web_request(model, thinking_level, None)
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def no_hang_scope(self, enabled: bool = True) -> Iterator[None]:
        """Enable paid-tier no-hang payload slots within this context."""
        token = _no_hang_enabled.set(enabled)
        try:
            yield
        finally:
            _no_hang_enabled.reset(token)

    @contextmanager
    def image_generation_scope(self, *, aspect_ratio: str | None = None) -> Iterator[None]:
        """Select the Web image tool for this request."""
        token = _web_request.set(replace(
            _web_request.get() or WebRequestOptions(),
            image_generation=True,
            image_aspect_ratio=aspect_ratio,
        ))
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def music_generation_scope(
        self,
        *,
        music_duration: str | None = None,
        music_vocals: str | None = None,
        music_genre: str | None = None,
    ) -> Iterator[None]:
        """Select the Web Create music tool independently of chat thinking."""
        token = _web_request.set(replace(
            _web_request.get() or WebRequestOptions(),
            music_generation=True,
            music_duration=music_duration,
            music_vocals=music_vocals,
            music_genre=music_genre,
        ))
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def video_generation_scope(self, *, duration_seconds: int | None = None,
                               aspect_ratio: str | None = None) -> Iterator[None]:
        """Select the observed Web video mode and optional composer choices."""
        token = _video_generation.set(True)
        duration_token = _video_duration_seconds.set(duration_seconds)
        aspect_token = _video_aspect_ratio.set(aspect_ratio)
        try:
            yield
        finally:
            _video_aspect_ratio.reset(aspect_token)
            _video_duration_seconds.reset(duration_token)
            _video_generation.reset(token)

    @contextmanager
    def task_generation_scope(self, conversation_id: str | None = None, *,
                              action_choice_id: str | None = None) -> Iterator[None]:
        """Select the observed Task workflow without changing model or preferences."""
        token = _task_generation.set(True)
        context_token = _task_conversation.set(conversation_id)
        choice_token = _task_action_choice.set(action_choice_id)
        try:
            yield
        finally:
            _task_generation.reset(token)
            _task_conversation.reset(context_token)
            _task_action_choice.reset(choice_token)

    @contextmanager
    def notebook_scope(self, notebooks: tuple[tuple[str, str], ...]) -> Iterator[None]:
        """Carry freshly resolved notebook references for this request only."""
        token = _notebook_context.set(notebooks)
        try:
            yield
        finally:
            _notebook_context.reset(token)

    def _with_learning_prompt(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        learning_mode: str | None,
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        config = resolve_learning_mode_config(learning_mode)
        if not config:
            return args, kwargs

        prefix = str(config["prompt_prefix"])
        if "prompt" in kwargs:
            patched = dict(kwargs)
            patched["prompt"] = self._prefix_learning_prompt(prefix, patched.get("prompt"))
            return args, patched

        if args:
            patched_args = list(args)
            patched_args[0] = self._prefix_learning_prompt(prefix, patched_args[0])
            return tuple(patched_args), kwargs

        return args, kwargs

    @staticmethod
    def _prefix_learning_prompt(prefix: str, prompt: Any) -> Any:
        if not isinstance(prompt, str) or prompt.startswith(prefix):
            return prompt
        return f"{prefix}{prompt}"

    def _install_thinking_transport(self) -> None:
        session = self.client
        if not session or getattr(session, "_mcp_thinking_stream", False):
            return

        stream = session.stream

        def stream_with_thinking(method: str, url: str, *args: Any, **kwargs: Any):
            request = _web_request.get()
            data = kwargs.get("data")
            if (request and (request.image_generation or request.music_generation or request.task_generation or request.notebooks) and url == Endpoint.GENERATE
                    and not isinstance(data, dict)):
                raise WebWorkflowTransportChanged("Web workflow request is unavailable.")
            if request and request.video_generation and url == Endpoint.GENERATE and not isinstance(data, dict):
                raise VideoTransportChanged("Video generation transport request is unavailable")
            if request and url == Endpoint.GENERATE and isinstance(data, dict):
                kwargs["data"] = inject_web_request_options(data, request)
                headers = dict(kwargs.get("headers") or {})
                if request.thinking_level_id is not None:
                    raw_header = headers.get(MODEL_HEADER_KEY)
                    if raw_header is None:
                        if request.thinking_level_id == 4:
                            raise ValueError("Thinking-level model header is unavailable.")
                    else:
                        try:
                            model_header = orjson.loads(raw_header)
                            # The SDK appends thinking level and session ID to
                            # model headers with either capacity layout.
                            if (not isinstance(model_header, list) or len(model_header) < 17
                                    or type(model_header[-3]) is not int or type(model_header[-2]) is not int
                                    or not isinstance(model_header[-1], str)):
                                raise ValueError
                            if model_header[-2] != request.thinking_level_id:
                                model_header[-2] = request.thinking_level_id
                                headers[MODEL_HEADER_KEY] = orjson.dumps(model_header).decode()
                        except (ValueError, TypeError):
                            raise ValueError("Thinking-level model header has changed.") from None
                headers["x-goog-ext-73010990-jspb"] = "[0,0,0]"
                kwargs["headers"] = headers
            return stream(method, url, *args, **kwargs)

        session.stream = stream_with_thinking
        session._mcp_thinking_stream = True

__all__ = ['_ThinkingScopesMixin']
