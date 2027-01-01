"""Session, notebook, input normalization, and research-report helpers for assist tools."""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from ..adapters import (
    TextContent,
    append_artifact_block,
    domain_failure_text,
    domain_text,
)
from ..domain import DomainErrorCode, DomainResult, result_from_exception
from ..services import (
    SessionMessageRequest,
    StartSessionRequest,
    UnderstandInput,
    UnderstandInputKind,
)

logger = logging.getLogger(__name__)


def _a() -> Any:
    return importlib.import_module("src.surfaces.assist")


_LEAN_MODEL = "flash"
_LEAN_THINKING = "low"
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".avif", ".svg"})


async def _ask_notebook(
    message: str,
    *,
    model: str,
    thinking_level: str,
    notebook_ids: list[str],
    retain_chat: bool,
    delete_after_seconds: int | None,
    operation_id: str | None,
) -> list[TextContent]:
    from ..services.background import submit_notebook_chat

    result = await submit_notebook_chat(
        {
            "prompt": message,
            "model": model,
            "thinking_level": thinking_level,
            "notebook_ids": notebook_ids,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds,
        },
        operation_id=operation_id,
    )
    handle = result.data.operation_id if result.ok and result.data else None
    text = (
        f"Notebook chat accepted. Operation handle: {handle}"
        if result.ok and handle
        else domain_failure_text(result)
    )
    return domain_text(result, text, use_result_data=True)


def _reject_ask(message: str) -> list[TextContent]:
    invalid = _a()._invalid_argument(message)
    return domain_text(invalid, domain_failure_text(invalid), use_result_data=True)


async def _ask_session(
    message: str,
    *,
    session_id: str | None,
    model: str,
    thinking_level: str,
    retain_chat: bool | None,
    delete_after_seconds: int | None,
    recover_only: bool,
    gem_id: str | None = None,
    learning_mode: str | None = None,
    files: tuple[str, ...] = (),
    compact: bool = False,
) -> list[TextContent]:
    created = session_id is None
    if session_id is None:
        cleaned_gem = gem_id.strip() if gem_id is not None else None
        opened = await _a()._chat_service.start_session(
            StartSessionRequest(
                model=model,
                thinking_level=thinking_level,
                learning_mode=learning_mode,
                gem_id=cleaned_gem,
                retain_chat=bool(retain_chat),
                delete_after_seconds=delete_after_seconds,
                include_gem_argument=bool(cleaned_gem),
            )
        )
        if not opened.ok:
            return domain_text(opened, domain_failure_text(opened), use_result_data=True)
        assert opened.data is not None and opened.data.session_id is not None
        session_id = opened.data.session_id
    try:
        result = await _a()._chat_service.send_session_stream(
            SessionMessageRequest(
                session_id=session_id,
                message=message,
                recover_only=recover_only,
                files=files,
                learning_mode=learning_mode if created else None,
                retain_chat=None if created else retain_chat,
                delete_after_seconds=None if created else delete_after_seconds,
                include_temporary=False,
                cleanup_source="gemini_ask",
            )
        )
    except Exception as error:
        # The first call already allocated a handle. Preserve it for the
        # caller even if sending fails after creating the session.
        result = result_from_exception(error, logger=logger, operation="gemini_ask")
    display_model = result.data.requested_model if result.data is not None else model
    rendered: list[TextContent] = _a()._render_ask_response(
        result,
        display_model,
        session_id=session_id,
        show_session_id=created,
        compact=compact,
    )
    return rendered


async def _handle_research_report_action(
    *,
    operation_id: str,
    report_action: Literal[
        "list_actions", "webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app",
    ],
    output_dir: str,
) -> list[TextContent]:
    from ..domain import ArtifactResultData, ArtifactState
    from ..services import (
        artifact_exception_result,
        artifact_from_local_path,
        artifact_result,
        artifact_save_failure_result,
    )
    from ..services.research_reports import resolve_research_report
    from ..tools.research import (
        _create_research_report_artifact,
        _fetch_deep_research_immersive_report,
        _research_artifact_kind,
        _research_report_actions_payload,
    )

    assist_mod = _a()
    source, unavailable = await resolve_research_report(
        chat_id=None,
        operation_id=operation_id,
        client_provider=assist_mod.get_gemini_client,
        client_initializer=assist_mod.initialize_client,
        fetch_report=_fetch_deep_research_immersive_report,
    )
    if source is None:
        assert unavailable is not None
        return domain_text(
            unavailable,
            domain_failure_text(unavailable)
            if not unavailable.ok
            else f"Report unavailable. Use get-operation with operation_id={operation_id}.",
            use_result_data=True,
        )
    if not source.account_matches():
        return domain_text(
            DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
            "Report account changed.",
            use_result_data=True,
        )
    if report_action == "list_actions":
        payload = _research_report_actions_payload(source.output, source.chat_id)
        if source.operation_id:
            payload.update(operation_id=source.operation_id, report_source="verified_local_artifact")
        result = DomainResult.success(payload, verification_status="research_artifact_verified")
        actions = ", ".join(f"`{action['type']}`" for action in payload["actions"])
        return domain_text(
            result,
            f"Local report actions for operation_id={operation_id}: {actions}.",
            use_result_data=True,
        )
    chat_id = source.chat_id
    try:
        artifact = _create_research_report_artifact(
            report_output=source.output,
            artifact_type=report_action,
            chat_id=chat_id,
            output_dir=output_dir,
        )
        if source.operation_id:
            artifact.update(operation_id=source.operation_id, report_source="verified_local_artifact")
    except OSError as error:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            request_model=report_action,
            effective_backend="MCP local renderer",
            observed_backend="filesystem",
            source_chat_id=chat_id,
            media_type="research_report",
        )
        return domain_text(
            artifact_save_failure_result(error, data, logger=logger, operation="_a().gemini_research"),
            "Research report artifact creation failed. Check the output directory and retry.",
            use_result_data=True,
        )
    except Exception as error:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            request_model=report_action,
            effective_backend="MCP local renderer",
            source_chat_id=chat_id,
            media_type="research_report",
        )
        return domain_text(
            artifact_exception_result(error, data, logger=logger, operation="_a().gemini_research"),
            "Research report artifact creation failed.",
            use_result_data=True,
        )
    if not source.account_matches():
        return domain_text(
            DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
            "Report account changed.",
            use_result_data=True,
        )
    typed_artifact = artifact_from_local_path(
        _research_artifact_kind(artifact["path"]),
        artifact["path"],
        title=artifact["title"],
        source_chat_id=chat_id,
        request_model=report_action,
        effective_backend="MCP local renderer",
        observed_backend="filesystem",
    )
    data = ArtifactResultData(
        state=typed_artifact.state,
        artifacts=(typed_artifact,),
        request_model=report_action,
        effective_backend="MCP local renderer",
        observed_backend="filesystem",
        source_chat_id=chat_id,
        media_type="research_report",
    )
    save_failures = ("post_write_verification",) if typed_artifact.state == ArtifactState.FAILED else ()
    artifact_domain_result = artifact_result(data, save_failures=save_failures)
    text = (
        f"Saved research {report_action} from operation_id={operation_id}."
        if artifact_domain_result.ok
        else domain_failure_text(artifact_domain_result)
    )
    content = domain_text(artifact_domain_result, text, use_result_data=True)
    return append_artifact_block(content, data.artifacts, compact=True)


def _normalize_understand_inputs(items: list[str | UnderstandInput]) -> tuple[UnderstandInput, ...]:
    normalized: list[UnderstandInput] = []
    for idx, item in enumerate(items, 1):
        if isinstance(item, UnderstandInput):
            normalized.append(item)
            continue
        raw = item.strip()
        input_id = f"input_{idx}"
        if raw.startswith(("http://", "https://")):
            suffix = Path(urlsplit(raw).path).suffix.lower()
            kind = UnderstandInputKind.IMAGE if suffix in _IMAGE_EXTS else UnderstandInputKind.URL
            normalized.append(UnderstandInput(id=input_id, kind=kind, url=raw))
        elif raw:
            suffix = Path(raw).suffix.lower()
            if suffix in _IMAGE_EXTS:
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.IMAGE, path=raw))
            elif "/" in raw or "\\" in raw or raw.startswith(("~", ".")) or Path(raw).expanduser().exists():
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.FILE, path=raw))
            else:
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.TEXT, text=raw))
        else:
            normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.TEXT, text=""))
    return tuple(normalized)
