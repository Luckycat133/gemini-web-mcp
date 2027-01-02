"""Explicit, restart-safe recovery of operations started by Gemini tools."""

import logging
from typing import Annotated

from pydantic import Field

from ..adapters import Context, domain_error_boundary, domain_failure_text, domain_text, append_artifact_block, make_progress_callback
from ..adapters.mcp_sdk import MCPServer, TextContent
from gemini_web_core.client_wrapper import get_gemini_client, initialize_client, finalize_remote_chat_cleanup
from ..domain import CleanupState, DomainErrorCode, DomainResult, OperationState
from ..domain.operation_text import TextField, prepare_text_projection, preview_delivered_in_text, selected_text
from gemini_web_core.domain.operations import OperationReadData
from gemini_web_core.infrastructure.operation_store import OperationStore
from ..services.operations import MAX_RESULT_WAIT_SECONDS, OperationService
from ..services.task_inputs import task_auto_approve_enabled
from .annotations import READS_PRIVATE_REMOTE, DESTRUCTIVE_REMOTE

logger = logging.getLogger(__name__)


def _service() -> OperationService:
    return OperationService(OperationStore(), get_gemini_client, initialize_client, finalize_remote_chat_cleanup)


def _present_compact(
    result: DomainResult[OperationReadData],
    data: OperationReadData,
    *,
    preview_omitted: bool,
) -> list[TextContent]:
    """Expose continuation instructions and large output once in the text block."""
    lines = [f"Operation {data.operation_id}: {data.state.value}."]
    if not result.ok:
        lines.insert(0, domain_failure_text(result))
    selected_field, preview = selected_text(data)
    shown_field: TextField | None = None
    if data.setup_required or data.needs_attention:
        app = f" ({data.setup_app_name})" if data.setup_app_name else ""
        action = ("Connect or decline in Gemini" if data.setup_required
                  else "Check the previously observed app setup card in Gemini")
        link = f": {data.setup_url}" if data.setup_url else "."
        lines.append(f"{action}{app}{link}")
    elif data.input_required:
        lines.append("Task input required.")
        if data.input_prompt:
            lines.append(data.input_prompt)
        if data.input_id:
            lines.append(f"input_id: {data.input_id}")
        for option in data.input_options:
            option_id = option.get("input_option_id")
            label = option.get("label") or option.get("choice_label") or "Option"
            field = f" (input_option_id: {option_id})" if option_id else ""
            lines.append(f"{label}{field}: {option.get('prompt', '')}")
        if data.input_url:
            lines.append(f"Open in Gemini: {data.input_url}")
    elif preview:
        shown_field = selected_field
        lines.append(f"\n{preview}")
    elif preview_omitted:
        lines.append("Full text in the verified local artifact.")
    elif data.report_available and not data.artifacts:
        lines.append("Report available. Call get-operation without status_only to retrieve it.")
    elif data.artifact_state is not None and not data.artifacts:
        lines.append(f"Artifact state: {data.artifact_state.value}.")
    if result.ok and data.error_code == DomainErrorCode.RATE_LIMITED.value:
        delay = result.meta.details.get("retry_after_seconds")
        retry = f"Retry after {delay}s." if type(delay) is int and delay > 0 else "Check again later."
        lines.append(f"Read-back rate limited. {retry} Use the same operation ID.")
    if data.verification_status == "wait_elapsed":
        lines.append("Observation window elapsed. Use the same operation ID to check again."
                     if data.continuation_possible else "Observation window elapsed.")
    elif data.state is OperationState.PARTIAL and not data.continuation_possible and not result.warnings and not (
        data.input_required or data.needs_attention or data.setup_required or data.artifacts
    ):
        lines.append("Progress could not be verified.")
    if data.artifacts and data.cleanup is not None and data.cleanup.state in {
        CleanupState.PENDING, CleanupState.FAILED, CleanupState.INVALID_ID,
    } and not any(warning.code.startswith("cleanup_") for warning in result.warnings):
        lines.append("Cleanup unverified.")
    lines.extend(warning.message for warning in result.warnings if warning.code != "task_setup_requires_native_ui")
    payload = result.to_dict()["data"]
    if shown_field is not None:
        payload.pop(shown_field, None)
        result = preview_delivered_in_text(result, shown_field)
    content = domain_text(result, "\n".join(lines), data=payload)
    return append_artifact_block(content, data.artifacts, compact=True)


def _present(
    result: DomainResult[OperationReadData], *, include_text: bool = True, compact: bool = False,
) -> list[TextContent]:
    result, preview_omitted = prepare_text_projection(result, include_text=include_text)
    data = result.data
    if data is None:
        return domain_text(result, domain_failure_text(result), use_result_data=True)
    if compact:
        return _present_compact(result, data, preview_omitted=preview_omitted)
    task_operation = data.operation in {"gemini_run_task", "gemini_notebook_chat"}
    if not result.ok and not task_operation:
        text = _append_output_warnings(domain_failure_text(result), result)
        return append_artifact_block(domain_text(result, text, use_result_data=True), data.artifacts)
    state = getattr(data.state, "value", data.state)
    text = f"Operation {data.operation_id}: {state}."
    if not result.ok:
        text = domain_failure_text(result) + "\n" + text
    _field, preview = selected_text(data)
    if task_operation:
        if data.operation == "gemini_run_task" and task_auto_approve_enabled():
            text += "\n🚩 Background auto-approval is enabled for supported interactive confirmation cards."
        if data.setup_required:
            app = f" ({data.setup_app_name})" if data.setup_app_name else ""
            text += f"\n🚩 The Task needs native app connection setup{app}; it is waiting for attention."
            text += "\nConnect or decline in the original Gemini Task. gemini_run_task text replies cannot connect the app or complete OAuth."
            if data.setup_url:
                text += "\nOpen the Task: " + data.setup_url
        elif data.needs_attention:
            text += "\n🚩 A native app connection card was previously observed. Open the original Task to check its current setup state."
            text += "\nThis metadata-only read does not revalidate the card. Text replies cannot connect the app or complete OAuth."
            if data.setup_url:
                text += "\nOpen the Task: " + data.setup_url
        elif data.input_required:
            text += "\n🚩 The Task requires input; its chat remains protected from cleanup."
            if data.input_prompt:
                text += "\n\n" + data.input_prompt
            for option in data.input_options:
                text += f"\n{option['label']}: {option['prompt']}"
            if data.input_url:
                text += "\nOpen the Task: " + data.input_url
        elif preview:
            text += "\n\n" + preview
        elif preview_omitted:
            text += "\nFull answer in verified local artifact."
        elif data.upstream_status is not None:
            text += f"\nObserved Task status: {data.upstream_status}."
        elif data.operation == "gemini_notebook_chat":
            if state in {"accepted", "queued", "running", "partial"}:
                text += "\nNotebook Chat progress is unverified."
        else:
            text += "\nTask progress is unverified; no generation was repeated."
    elif preview:
        text += "\n\n" + preview
    elif preview_omitted:
        text += "\nFull report in verified local artifact."
    elif data.report_available:
        text += "\n\nThe research report is ready; call gemini_get_operation_result to retrieve it."
    elif data.media_type:
        if data.artifact_state is not None:
            text += f"\nArtifact state: {data.artifact_state.value}."
        elif state == "partial" and data.error_code == "RATE_LIMITED":
            text += "\nRead-back is temporarily limited. Wait and use `get-operation` with this operation ID."
        elif data.worker_active:
            text += "\nA background worker is observing the original generation."
        else:
            text += "\nNo verified artifact is available; the generation will not be submitted again."
    else:
        text += "\nThis read did not return a verified research report; upstream progress is unconfirmed."
    cleanup = getattr(data, "cleanup", None)
    if cleanup is not None and getattr(cleanup.state, "value", cleanup.state) in {"failed", "pending", "invalid_id"}:
        text += "\nAutomatic cleanup is pending verification."
    # Keep the established native setup/input instructions unchanged. Ordinary
    # answer/report reads show their typed warnings to text-only clients too.
    if not (data.input_required or data.setup_required or data.needs_attention):
        text = _append_output_warnings(text, result)
    return append_artifact_block(domain_text(result, text, use_result_data=True), data.artifacts)


def _append_output_warnings(text: str, result: DomainResult[OperationReadData]) -> str:
    seen = set(text.splitlines())
    for warning in result.warnings:
        if warning.code != "task_setup_requires_native_ui" and warning.message not in seen:
            text += "\n" + warning.message
            seen.add(warning.message)
    return text


def present_legacy_read(
    result: DomainResult[OperationReadData], *, include_text: bool = True,
    task_details: bool = False,
) -> list[TextContent]:
    """Reuse the normal result projection on older Research/session endpoints.

    The session endpoint has always presented full Task input/setup state. The
    Research endpoint keeps its existing status-only treatment of Task handles;
    this compatibility branch does not add any input or approval behavior.
    """
    data = result.data
    if data is not None and data.operation == "gemini_run_task" and not task_details:
        result, omitted = prepare_text_projection(result, include_text=include_text)
        data = result.data
        assert data is not None
        text = f"Operation {data.operation_id}: {data.state.value}." if result.ok else domain_failure_text(result)
        if not (data.input_required or data.setup_required or data.needs_attention):
            _field, preview = selected_text(data)
            if preview:
                text += "\n\n" + preview
            elif omitted:
                text += "\nFull answer in verified local artifact."
            text = _append_output_warnings(text, result)
        return append_artifact_block(domain_text(result, text, use_result_data=True), data.artifacts)
    return _present(result, include_text=include_text)


def register_operation_tools(mcp: MCPServer) -> None:
    @mcp.tool(annotations=READS_PRIVATE_REMOTE)
    @domain_error_boundary("gemini_get_operation_status", logger)
    async def gemini_get_operation_status(operation_id: str) -> list[TextContent]:
        """Read status for one saved operation_id across restarts.

        Reads only the resource recorded for that handle. Missing results mean
        unconfirmed progress. Polling never repeats generation or reads account history.
        """
        return _present(await _service().get_status(operation_id))

    @mcp.tool(annotations=DESTRUCTIVE_REMOTE)
    @domain_error_boundary("gemini_get_operation_result", logger)
    async def gemini_get_operation_result(
        operation_id: str, include_text: bool = True,
        wait_seconds: Annotated[int, Field(ge=0, le=MAX_RESULT_WAIT_SECONDS)] = 0,
    ) -> list[TextContent]:
        """Recover verified media, research, Task or Notebook Chat for one saved operation_id.

        Resumes observation without repeating generation. Unknown or expired handles
        fail before remote access. Media files are reverified after restart.
        Nonempty research and exact-turn answers return a bounded preview plus the
        complete verified local artifact before unretained chat cleanup. Cached files
        are rehashed and remain usable after cleanup. Cached research reads need no
        remote authentication. Missing or altered files stay unverified. Research
        derivatives use this same operation_id. Set include_text=false to omit a
        preview when the full verified file is returned.
        wait_seconds waits on the original worker for up to 300 seconds without
        repeating generation. Zero returns the current result immediately.
        """
        if wait_seconds:
            return _present(await _service().get_result(operation_id, wait_seconds=wait_seconds), include_text=include_text)
        return _present(await _service().get_result(operation_id), include_text=include_text)


def register_lean_operation_tool(mcp: MCPServer) -> None:
    @mcp.tool(name="get-operation", annotations=DESTRUCTIVE_REMOTE, structured_output=False)
    @domain_error_boundary("get-operation", logger)
    async def get_operation(
        operation_id: str,
        wait_seconds: Annotated[int, Field(ge=0, le=MAX_RESULT_WAIT_SECONDS)] = 0,
        status_only: bool = False,
        include_text: bool = True,
        ctx: Context | None = None,
    ) -> list[TextContent]:
        """Check status or recover verified outputs for a saved operation_id.

        Never repeats generation. Use status_only=true for metadata status, or pass
        wait_seconds (0-300) to wait for and download verified media/research/task artifacts.
        """
        if status_only and wait_seconds > 0:
            invalid: DomainResult[OperationReadData] = DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "status_only=true cannot be combined with wait_seconds > 0.",
            )
            return _present(invalid, compact=True)
        if status_only:
            return _present(await _service().get_status(operation_id), compact=True)
        if wait_seconds:
            progress_cb = make_progress_callback(ctx)
            service = _service()
            result = await (
                service.get_result(operation_id, wait_seconds=wait_seconds, on_progress=progress_cb)
                if progress_cb is not None
                else service.get_result(operation_id, wait_seconds=wait_seconds)
            )
            return _present(result, include_text=include_text, compact=True)
        return _present(await _service().get_result(operation_id), include_text=include_text, compact=True)
