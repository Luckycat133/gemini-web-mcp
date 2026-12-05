"""Lightweight local Anthropic + OpenAI HTTP API with sticky Gemini Web sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
import logging
import os
import time
from typing import Any
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from .client_wrapper import (
    delete_remote_chat as delete_remote_chat,
    get_gemini_client as get_gemini_client,
    initialize_client as initialize_client,
    schedule_remote_chat_cleanup as schedule_remote_chat_cleanup,
)
from .http_codecs import (
    _ADVERTISED_MODELS as _ADVERTISED_MODELS,
    _PreparedMessage as _PreparedMessage,
    _SAFE_MEDIA_NAME,
    _api_error_status_and_message,
    _estimate_tokens,
    _extract_tools,
    _format_tools_instructions,
    _media_dir,
    _prepare_conversation,
    _resolve_model_and_thinking,
    build_anthropic_message_payload,
    build_openai_chat_completion_payload,
    build_openai_images_payload,
)
from .http_slots import (
    _BACKGROUND_CLEANUP_TASKS as _BACKGROUND_CLEANUP_TASKS,
    StickyChatStore as StickyChatStore,
    _cleanup_chat_ids as _cleanup_chat_ids,
    _execute_gemini_stream,
    _schedule_background_cleanup as _schedule_background_cleanup,
    _spill_large_prompt_to_file as _spill_large_prompt_to_file,
    _upstream_timeout as _upstream_timeout,
    drain_background_cleanup_tasks,
    execute_image_generation_slot,
)
from .http_streaming import (
    _StreamTagFilter as _StreamTagFilter,
    _anthropic_sse as _anthropic_sse,
    _iter_with_keepalive as _iter_with_keepalive,
    _maybe_aclosing as _maybe_aclosing,
    _openai_sse as _openai_sse,
    collect_stream_events,
    stream_anthropic_sse,
    stream_openai_sse,
)
from .infrastructure.account_identity import current_account_key as current_account_key
from .services.quota import fetch_initialized_quota_summary
from .services.resilience import try_auto_refresh_auth as try_auto_refresh_auth

logger = logging.getLogger(__name__)


def create_app() -> Starlette:
    """Create the ASGI application exposing Anthropic + OpenAI endpoints over Gemini Web."""
    store = StickyChatStore()
    max_concurrency = max(1, int(os.environ.get("GEMINI_API_MAX_CONCURRENCY", "2")))
    semaphore = asyncio.Semaphore(max_concurrency)
    media_dir = _media_dir()

    async def hello(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({
            "status": "ok",
            "service": "gemini-web-api",
            "version": __version__,
            "sticky_sessions": store.active_count,
            "sticky_chats": store.chat_count,
            "sticky_hits": store.hits,
            "sticky_misses": store.misses,
        })

    async def list_models(_request: Request) -> JSONResponse:
        return JSONResponse({"object": "list", "data": list(_ADVERTISED_MODELS)})

    async def quota(_request: Request) -> JSONResponse:
        res = await fetch_initialized_quota_summary(get_gemini_client, initialize_client)
        status = 200 if res.ok else 503
        return JSONResponse(
            {"ok": res.ok, "data": res.data, "error": res.error.message if res.error else None},
            status_code=status,
        )

    async def get_media(request: Request) -> Response:
        name = request.path_params.get("filename", "")
        if not _SAFE_MEDIA_NAME.fullmatch(name):
            return JSONResponse({"error": "Invalid filename"}, status_code=400)
        target = (media_dir / name).resolve()
        if target.parent != media_dir.resolve() or not target.is_file():
            return JSONResponse({"error": "Media not found"}, status_code=404)
        return FileResponse(target)

    async def count_tokens(request: Request) -> JSONResponse:
        body = await request.json()
        body_map: Mapping[str, Any] = body if isinstance(body, Mapping) else {}
        sys_text, msgs = _prepare_conversation(body_map)
        tools, choice_mode = _extract_tools(body_map)
        effective_system = "\n\n".join(p for p in (sys_text, _format_tools_instructions(tools, choice_mode)) if p)
        total = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in msgs)
        return JSONResponse({"input_tokens": max(1, total)})

    async def anthropic_messages(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse(
                {"error": {"type": "invalid_request_error", "message": "Expected JSON object"}},
                status_code=400,
            )
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse(
                {"error": {"type": "invalid_request_error", "message": "messages must not be empty"}},
                status_code=400,
            )
        tools, choice_mode = _extract_tools(body)
        effective_system = "\n\n".join(p for p in (system_text, _format_tools_instructions(tools, choice_mode)) if p)
        allowed_tools = {t["name"] for t in tools}

        raw_out_cfg = body.get("output_config")
        raw_think_cfg = body.get("thinking")
        out_cfg: Mapping[str, Any] = raw_out_cfg if isinstance(raw_out_cfg, Mapping) else {}
        think_cfg: Mapping[str, Any] = raw_think_cfg if isinstance(raw_think_cfg, Mapping) else {}
        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(out_cfg.get("effort") or "") or None,
            thinking_type=str(think_cfg.get("type") or "") or None,
            max_tokens=body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None,
            has_tools=bool(tools),
        )
        base_url = str(request.base_url).rstrip("/")
        input_tokens = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in messages)
        try:
            sticky_hit, chat_id, events = await _execute_gemini_stream(
                store=store,
                semaphore=semaphore,
                endpoint="/v1/messages",
                model=model,
                thinking_level=thinking_level,
                effective_system=effective_system,
                messages=messages,
                allowed_tools=allowed_tools,
                media_dir=media_dir,
                base_url=base_url,
            )
        except Exception as err:
            code, msg = _api_error_status_and_message(err)
            return JSONResponse({"type": "error", "error": {"type": "api_error", "message": msg}}, status_code=code)

        headers = {"X-Gemini-Sticky-Session": "hit" if sticky_hit else "miss"}
        if chat_id:
            headers["X-Gemini-Chat-Id"] = chat_id
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"

        if body.get("stream"):
            return StreamingResponse(
                stream_anthropic_sse(
                    events,
                    msg_id=msg_id,
                    requested_model=requested_model,
                    input_tokens=input_tokens,
                ),
                media_type="text/event-stream",
                headers=headers,
            )

        try:
            thinking_text, done_info = await collect_stream_events(events)
        except Exception as err:
            code, msg = _api_error_status_and_message(err)
            return JSONResponse({"type": "error", "error": {"type": "api_error", "message": msg}}, status_code=code)
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        return JSONResponse(
            build_anthropic_message_payload(
                msg_id=msg_id,
                requested_model=requested_model,
                input_tokens=input_tokens,
                thinking_text=thinking_text,
                done_info=done_info,
            ),
            headers=headers,
        )

    async def openai_chat_completions(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, Mapping):
            return JSONResponse(
                {"error": {"message": "Expected JSON object", "type": "invalid_request_error"}},
                status_code=400,
            )
        system_text, messages = _prepare_conversation(body)
        if not messages:
            return JSONResponse(
                {"error": {"message": "messages must not be empty", "type": "invalid_request_error"}},
                status_code=400,
            )
        tools, choice_mode = _extract_tools(body)
        effective_system = "\n\n".join(p for p in (system_text, _format_tools_instructions(tools, choice_mode)) if p)
        allowed_tools = {t["name"] for t in tools}

        requested_model = str(body.get("model") or "gemini-4-hydrogen")
        raw_oai_max = body.get("max_completion_tokens")
        if not isinstance(raw_oai_max, int):
            raw_oai_max = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None
        model, thinking_level = _resolve_model_and_thinking(
            requested_model,
            effort=str(body.get("reasoning_effort") or "") or None,
            max_tokens=raw_oai_max,
            has_tools=bool(tools),
        )
        base_url = str(request.base_url).rstrip("/")
        prompt_tokens = _estimate_tokens(effective_system) + sum(_estimate_tokens(m.text) for m in messages)
        try:
            sticky_hit, chat_id, events = await _execute_gemini_stream(
                store=store,
                semaphore=semaphore,
                endpoint="/v1/chat/completions",
                model=model,
                thinking_level=thinking_level,
                effective_system=effective_system,
                messages=messages,
                allowed_tools=allowed_tools,
                media_dir=media_dir,
                base_url=base_url,
            )
        except Exception as err:
            code, msg = _api_error_status_and_message(err)
            return JSONResponse({"error": {"message": msg, "type": "api_error"}}, status_code=code)

        headers = {"X-Gemini-Sticky-Session": "hit" if sticky_hit else "miss"}
        if chat_id:
            headers["X-Gemini-Chat-Id"] = chat_id
        req_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        stream_opts = body.get("stream_options")
        include_usage = isinstance(stream_opts, Mapping) and bool(stream_opts.get("include_usage"))

        if body.get("stream"):
            return StreamingResponse(
                stream_openai_sse(
                    events,
                    req_id=req_id,
                    created=created,
                    requested_model=requested_model,
                    prompt_tokens=prompt_tokens,
                    include_usage=include_usage,
                ),
                media_type="text/event-stream",
                headers=headers,
            )

        try:
            _, done_info = await collect_stream_events(events)
        except Exception as err:
            code, msg = _api_error_status_and_message(err)
            return JSONResponse({"error": {"message": msg, "type": "api_error"}}, status_code=code)
        if done_info.get("chat_id"):
            headers["X-Gemini-Chat-Id"] = str(done_info["chat_id"])
        return JSONResponse(
            build_openai_chat_completion_payload(
                req_id=req_id,
                created=created,
                requested_model=requested_model,
                prompt_tokens=prompt_tokens,
                done_info=done_info,
            ),
            headers=headers,
        )

    async def openai_images_generations(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, Mapping) or not str(body.get("prompt") or "").strip():
            return JSONResponse(
                {"error": {"message": "prompt must not be empty", "type": "invalid_request_error"}},
                status_code=400,
            )
        prompt = f"Generate an image: {str(body['prompt']).strip()}"
        model, _ = _resolve_model_and_thinking(str(body.get("model") or "gemini-4-hydrogen"))
        base_url = str(request.base_url).rstrip("/")
        try:
            saved, fallback_error = await execute_image_generation_slot(
                semaphore=semaphore,
                prompt=prompt,
                model=model,
                media_dir=media_dir,
                base_url=base_url,
            )
        except Exception as err:
            code, msg = _api_error_status_and_message(err)
            return JSONResponse({"error": {"message": msg, "type": "api_error"}}, status_code=code)
        if not saved:
            return JSONResponse({"error": {"message": fallback_error, "type": "api_error"}}, status_code=502)
        return JSONResponse(build_openai_images_payload(saved, response_format=body.get("response_format")))

    async def _warmup_client() -> None:
        try:
            await initialize_client()
            logger.info("Gemini Web client warmup complete.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini Web client warmup failed: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        warmup_task: asyncio.Task[None] | None = None
        if os.environ.get("GEMINI_API_SKIP_WARMUP") != "1":
            warmup_task = asyncio.create_task(_warmup_client())
        try:
            yield
        finally:
            if warmup_task is not None and not warmup_task.done():
                warmup_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await warmup_task
            await drain_background_cleanup_tasks()
            await store.close()

    return Starlette(
        routes=[
            Route("/api/hello", hello, methods=["GET", "HEAD"]),
            Route("/health", health, methods=["GET"]),
            Route("/v1/models", list_models, methods=["GET"]),
            Route("/v1/quota", quota, methods=["GET"]),
            Route("/v1/media/{filename}", get_media, methods=["GET"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
            Route("/v1/messages", anthropic_messages, methods=["POST"]),
            Route("/v1/chat/completions", openai_chat_completions, methods=["POST"]),
            Route("/v1/images/generations", openai_images_generations, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
