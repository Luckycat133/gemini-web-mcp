"""Metadata-only background media execution and identity-bound recovery."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
import fcntl
import logging
import os
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

from ..constants import (
    is_generation_failure_reply, is_image_tool_unavailable_reply, is_music_notation_reply,
    is_music_text_blueprint_reply, is_music_tool_unavailable_reply, resolve_media_request,
)
from ..client_manager import ClientAuthenticationRequired
from ..domain import ArtifactKind, ArtifactState, result_from_exception
from ..domain.results import classify_exception
from ..infrastructure.account_identity import current_account_key, operation_account_matches
from ..infrastructure.rpc_contracts import (
    VideoTransportChanged, WebWorkflowTransportChanged, read_completed_empty_media_turn, read_completed_music_failure_turn,
)
from ..tools.utils import validate_image_paths
from .artifacts import is_response_queued, observed_backend_from_response, response_chat_id
from .client_timeouts import client_readback_scope
from .deadlines import await_before_deadline
from .media_generation import (
    VideoModeUnavailable, compose_media_prompt, generate_media_response,
    music_option_arguments, music_options_error,
)
from .media_inputs import MediaSourceUnavailable, source_image_upload
from .media_cleanup import reconcile_owned_media_cleanup
from .media_storage import ImageDecoderUnavailable, _save_generated_media, _valid_media_filename, require_image_decoder
from .model_policy import model_selection_from_response
from .music_recovery import MusicErrorCardObserved, fetch_music_media_from_chat, music_response_identity
from .native_media_generation import NativeMediaGenerationError, native_media_enabled, read_native_media_response
from .web_context_transport import fetch_workflow_turn

MEDIA_READBACK_TIMEOUT_SECONDS = 60.0
MEDIA_READBACK_MAX_ATTEMPTS = 3
MEDIA_READBACK_RETRY_DELAYS = (1.0, 2.0)
logger = logging.getLogger(__name__)

_QUOTA_REJECTION = "I can create more images as soon as your limit resets. Check your usage in Settings."
_VIDEO_QUOTA_REJECTION = "I can create more videos as soon as your limit resets. Check your usage in Settings."
_VIDEO_CAPACITY_REJECTION = (
    "I couldn't do that because I'm getting a lot of requests right now. Please try again later."
)
_VIDEO_CAPACITY_REJECTIONS = frozenset({
    _VIDEO_CAPACITY_REJECTION,
    "I'm sorry, I'm experiencing unusually high traffic right now generating videos and am at full capacity. Please try again later.",
})
_IMAGE_CHAT_REFUSAL = "我是一个语言模型，这超出了我的设计用途。"
_VIDEO_REFUSAL = "请恕我爱莫能助，我只是一个语言模型，不能理解或回复你的这个问题。"
_MUSIC_ERROR_NOTICE = "生成这段钢琴和弦乐纯音乐时出现了一些问题。你要不要现在再重新尝试一次？"
_MUSIC_REFUSAL_ABC = ("I cannot render or stream playable audio files (such as MP3 or WAV) directly within this text "
                      "interface, but I can provide the complete original composition in standard ABC notation and a "
                      "playable script so you can hear ")
_MUSIC_QUOTA_PREFIX = "很抱歉，目前的音乐生成额度已达上限，暂时无法为你生成"
_MUSIC_REFUSAL = ("I'm unable to directly generate or output audio files here, as I don't have a built-in "
                  "direct audio synthesis tool attached to this chat interface.")
_MUSIC_NO_TOOL_PREFIX = "I don't have access to an audio or music generation tool in this session,"
_MUSIC_NATIVE_NO_TOOL_PREFIX = "I don't have a built-in audio generation tool available right now to render a playable sound file directly"
_MUSIC_NATIVE_SESSION_REFUSAL = "I can't generate or output an audio file directly right now because the music generation tool isn't available in this session."
_REJECTIONS = {"UPSTREAM_LIMIT_EXCEEDED": "upstream_limit_message_observed",
               "ARTIFACT_NOT_RETURNED": "model_media_refusal_observed",
               "UPSTREAM_REJECTED": "upstream_media_error_card_observed"}


from ._media_jobs_save import *  # noqa: F401,F403


async def execute_media_job(request: dict, *, operation_id: str, store: Any, worker_token: str) -> None:
    """Generate once; record turn identity as soon as the stream provides it."""
    from ..client_wrapper import get_gemini_client, initialize_client, schedule_remote_chat_cleanup_from_response

    media_type = request["media_type"]
    settings = resolve_media_request(request.get("model", "flash"), media_type, request.get("thinking_level", "standard"))
    filename = request.get("filename") or operation_id
    if (media_type not in {"image", "video", "music"} or not _valid_media_filename(filename)
            or music_options_error(
                media_type=media_type,
                music_duration=request.get("music_duration"),
                music_vocals=request.get("music_vocals"),
                music_genre=request.get("music_genre"),
            )):
        store.finish_worker(operation_id, worker_token=worker_token, state="failed", phase="input_rejected",
                            verification_status="input_rejected", error_code="INVALID_ARGUMENT")
        return
    record = store.get(operation_id) if hasattr(store, "get") else None
    if not store.is_worker_owner(operation_id, worker_token) or (record is not None and not operation_account_matches(record)):
        return
    store.configure_media(operation_id, media_type, request.get("output_dir"), filename,
                          settings["request_model"], settings["backend_label"], worker_token=worker_token)
    if media_type == "image":
        try:
            require_image_decoder()
        except ImageDecoderUnavailable:
            if store.finish_worker(operation_id, worker_token=worker_token, state="failed",
                                   phase="image_decoder_unavailable", verification_status="image_decoder_unavailable",
                                   error_code="CAPABILITY_UNAVAILABLE") and (record is None or not record.upstream_chat_id):
                store.release_cleanup(operation_id)
            return
    try:
        account_key = (getattr(record, "account_key", None) if record is not None else None) or current_account_key()
        async with _media_account_lock(store, account_key=account_key, media_type=media_type):
            if not store.is_worker_owner(operation_id, worker_token):
                return
            record = store.get(operation_id) if hasattr(store, "get") else record
            if record is not None and not operation_account_matches(record):
                return
            for init_attempt in range(2):
                try:
                    client = get_gemini_client()
                    await await_before_deadline(initialize_client(), timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
                    break
                except ClientAuthenticationRequired as error:
                    if init_attempt == 0:
                        from .resilience import try_auto_refresh_auth

                        if await try_auto_refresh_auth(error):
                            continue
                    if (store.is_worker_owner(operation_id, worker_token)
                            and (record is None or operation_account_matches(record))):
                        if store.finish_worker(operation_id, worker_token=worker_token, state="failed",
                                               phase="authentication_required", verification_status="auth_required_before_dispatch",
                                               error_code="AUTH_REQUIRED"):
                            store.release_cleanup(operation_id)
                    return
                except asyncio.TimeoutError:
                    if (store.is_worker_owner(operation_id, worker_token)
                            and (record is None or operation_account_matches(record))):
                        _unknown(store, operation_id, worker_token, phase="media_initialize_timeout", code="TIMED_OUT")
                    return
                except Exception as error:
                    from .resilience import is_transient_error

                    if init_attempt == 0 and is_transient_error(error) and not isinstance(error, TimeoutError):
                        await asyncio.sleep(0.05)
                        continue
                    raise
            if not store.is_worker_owner(operation_id, worker_token) or (record is not None and not operation_account_matches(record)):
                return
            source_operation = getattr(record, "source_operation_id", None)
            source_artifact = getattr(record, "source_artifact_id", None)
            valid, files, _ = validate_image_paths(request.get("image_paths"))
            if not valid:
                raise MediaSourceUnavailable("A local image reference is no longer available.")
            if request.get("image_path"):
                files.append(request["image_path"])
            with ExitStack() as stack:
                if source_operation and source_artifact:
                    files.insert(0, stack.enter_context(source_image_upload(store, source_operation, source_artifact)))
                transport = request.get("web_media_transport")
                prompt = request["prompt"]
                if media_type == "image" and (image_aspect := request.get("aspect_ratio")):
                    if image_aspect not in prompt:
                        prompt = f"{prompt.rstrip()} (aspect ratio {image_aspect})"
                if not native_media_enabled(client, media_type, transport):
                    if request.get("edit") or source_operation:
                        prefix = ("Edit the first attached image using the other images as references: "
                                  if len(files) > 1 else "Edit this image: ")
                        prompt = prefix + prompt
                    else:
                        prompt = compose_media_prompt(media_type, prompt)
                if not store.is_worker_owner(operation_id, worker_token) or (record is not None and not operation_account_matches(record)):
                    return
                generation_arguments = dict(prompt=prompt, files=files or None, model=settings["request_model"],
                                            thinking_level=request.get("thinking_level", "standard"))
                if transport is not None:
                    generation_arguments["web_media_transport"] = transport
                response = await generate_media_response(
                    client, arguments=generation_arguments,
                    schedule_cleanup=schedule_remote_chat_cleanup_from_response,
                    retain_chat=request.get("retain_chat", False),
                    delete_after_seconds=request.get("delete_after_seconds"), source="media_job",
                    media_type=media_type, duration_seconds=request.get("duration_seconds"),
                    aspect_ratio=request.get("aspect_ratio"),
                    **music_option_arguments(
                        request.get("music_duration"),
                        request.get("music_vocals"),
                        request.get("music_genre"),
                    ),
                    checkpoint=lambda response: _checkpoint(store, operation_id, worker_token, response),
                )
            if not store.is_worker_owner(operation_id, worker_token):
                return
            record = store.get(operation_id)
            if record is not None:
                await _save_response(client, response, record, store=store, token=worker_token)
    except _LostMediaLease:
        return
    except NativeMediaGenerationError as error:
        saved_record = store.get(operation_id)
        if saved_record is None or not operation_account_matches(saved_record):
            return
        if not error.submitted and not saved_record.upstream_chat_id:
            if store.finish_worker(operation_id, worker_token=worker_token, state="failed",
                                   phase=(f"native_media_{error.stage}_not_submitted" if error.stage else
                                          "native_media_not_submitted"), verification_status="not_dispatched",
                                   error_code=error.code):
                store.release_cleanup(operation_id)
        else:
            phase = ("native_media_submitted" if saved_record.upstream_chat_id and
                     not saved_record.upstream_response_id else "native_media_outcome_unverified")
            _unknown(store, operation_id, worker_token, phase=phase, code=error.code)
    except MediaSourceUnavailable:
        if (record is not None and operation_account_matches(record) and not record.upstream_chat_id
                and store.finish_worker(operation_id, worker_token=worker_token, state="failed",
                                        phase="image_input_unavailable", verification_status="input_rejected",
                                        error_code="CAPABILITY_UNAVAILABLE")):
            store.release_cleanup(operation_id)
    except (VideoTransportChanged, VideoModeUnavailable) as error:
        code = "UPSTREAM_CHANGED" if isinstance(error, VideoTransportChanged) else "CAPABILITY_UNAVAILABLE"
        _unknown(store, operation_id, worker_token, phase="video_transport_unverified", code=code)
    except WebWorkflowTransportChanged:
        _unknown(store, operation_id, worker_token, phase="media_transport_unverified", code="UPSTREAM_CHANGED")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure = result_from_exception(exc, logger=logger, operation="media_job")
        _unknown(store, operation_id, worker_token,
                 code=failure.error.code.value if failure.error is not None else "INTERNAL_ERROR")


async def recover_media_job(record: Any, *, store: Any, worker_token: str) -> None:
    """Read one exact turn and candidate; never send a generation request again."""
    from ..client_wrapper import get_gemini_client, initialize_client

    if not operation_account_matches(record):
        return
    if reconcile_owned_media_cleanup(store, record):
        return
    if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
        return
    cid, rid, rcid = record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id
    rejection_checkpointed = (getattr(record, "phase", None) == "media_rejected"
                              and getattr(record, "error_code", None) in _REJECTIONS)
    native_identity_pending = (getattr(record, "phase", None) == "native_media_submitted"
                               and record.media_type in {"video", "music"} and not rid and not rcid)
    if not cid:
        _unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
        return
    if not rejection_checkpointed and not native_identity_pending and (not rid or not rcid):
        try:
            client = get_gemini_client()
            await await_before_deadline(initialize_client(), timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
            if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
                return
            read_history = getattr(client, "read_chat_for_media", client.read_chat)
            history = await await_before_deadline(
                read_history(cid, limit=10), timeout=MEDIA_READBACK_TIMEOUT_SECONDS,
            )
        except Exception as error:
            if _rate_limited_read(error, record, store=store, token=worker_token):
                return
            if operation_account_matches(record):
                _unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
            return
        if not operation_account_matches(record):
            return
        recovered = _recover_exact_chat_response(history, cid, rid) if history is not None else None
        if recovered is None:
            _unknown(store, record.operation_id, worker_token, phase="media_identity_incomplete")
            return
        _checkpoint(store, record.operation_id, worker_token, recovered)
        current = store.get(record.operation_id)
        if current is not None and store.is_worker_owner(record.operation_id, worker_token):
            await _save_response(client, recovered, current, store=store, token=worker_token,
                                 readback_timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
        return
    try:
        client = get_gemini_client()
        try:
            await await_before_deadline(initialize_client(), timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            if operation_account_matches(record):
                _unknown(store, record.operation_id, worker_token, phase="media_initialize_timeout", code="TIMED_OUT")
            return
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        if rejection_checkpointed:
            await _finish_media_rejection(client, SimpleNamespace(cid=cid), record, store=store, token=worker_token,
                                          code=record.error_code,
                                          verification_status=getattr(record, "verification_status", None))
            return
        if native_identity_pending:
            try:
                response = await read_native_media_response(
                    client, cid, record.media_type, timeout=MEDIA_READBACK_TIMEOUT_SECONDS,
                )
            except Exception as error:
                if _rate_limited_read(error, record, store=store, token=worker_token):
                    return
                response = None
            if not operation_account_matches(record):
                return
            if response is None:
                _unknown(store, record.operation_id, worker_token, phase="native_media_submitted",
                         code="READBACK_UNVERIFIED")
                return
            _checkpoint(store, record.operation_id, worker_token, response)
            current = store.get(record.operation_id)
            if current is not None and store.is_worker_owner(record.operation_id, worker_token):
                await _save_response(client, response, current, store=store, token=worker_token,
                                     readback_timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
            return
        read_history = getattr(client, "read_chat_for_media", client.read_chat)
        matched: Any | None = None
        for attempt in range(MEDIA_READBACK_MAX_ATTEMPTS):
            if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
                return
            if reconcile_owned_media_cleanup(store, record):
                return
            try:
                history = await await_before_deadline(
                    read_history(cid, limit=10), timeout=MEDIA_READBACK_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                if operation_account_matches(record):
                    _unknown(store, record.operation_id, worker_token, phase="media_readback_timeout", code="TIMED_OUT")
                return
            except (OSError, ConnectionError):
                # Transient network/connection error: bounded retry only.
                if attempt + 1 < MEDIA_READBACK_MAX_ATTEMPTS:
                    await asyncio.sleep(MEDIA_READBACK_RETRY_DELAYS[attempt])
                    continue
                if operation_account_matches(record):
                    _unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
                return
            if not operation_account_matches(record):
                return
            if history is None:
                # Upstream index is still lagging; report readback unverified
                # without fabricating a match. Maintenance re-runs this job on
                # subsequent ticks when history is None.
                _unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
                return
            matched = _matching_response(history, cid, rid, rcid)
            if matched is not None:
                break
            # Wrong turn / no exact (cid, rid, rcid) match: identity is
            # unverified; never retry on a mismatched history.
            _unknown(store, record.operation_id, worker_token, phase="media_identity_unverified")
            return
        if matched is None:
            _unknown(store, record.operation_id, worker_token, phase="media_readback_unverified")
            return
        if store.is_worker_owner(record.operation_id, worker_token):
            await _save_response(client, matched, record, store=store, token=worker_token,
                                 readback_timeout=MEDIA_READBACK_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if _rate_limited_read(error, record, store=store, token=worker_token):
            return
        if operation_account_matches(record):
            _unknown(store, record.operation_id, worker_token, phase="media_readback_error", code="READBACK_UNVERIFIED")
