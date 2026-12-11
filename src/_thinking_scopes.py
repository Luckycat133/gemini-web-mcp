"""Web request option scopes and context managers for ThinkingLevelGeminiClient."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Iterator

import orjson
from gemini_webapi.constants import Endpoint, MODEL_HEADER_KEY


from .constants import (
    resolve_learning_mode_config,
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
    supported_learning_modes,
)
from .infrastructure.rpc_contracts import (
    VideoTransportChanged, WebWorkflowTransportChanged,
)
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
