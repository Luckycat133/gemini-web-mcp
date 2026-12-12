"""Observe one durable Task operation per HTTP turn without replaying its prompt."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any, TypeGuard
import uuid

from ..constants import gemini_4_model_family, resolve_thinking_level_id
from ..infrastructure.account_identity import current_account_key, operation_account_matches
from ..infrastructure.operation_store import OperationRecord, OperationStore
from .background import submit_task, worker_active
from .operations import OperationService
from .process_session_transport import ProcessSessionUncertainError
from .task_result_storage import TaskResultUnavailable, load_task_files, load_task_result

TASK_CONTINUATION_PREFIX = "task:"
_HANDLE = re.compile(r"op_[0-9a-f]{32}\Z")
_SUBMISSIONS: set[asyncio.Task[Any]] = set()


class HttpTaskUncertainError(ProcessSessionUncertainError):
    """The original durable operation remains recoverable; never replay its prompt."""

    def __init__(self, operation_id: str, cid: str | None = None):
        super().__init__(f"The original Task outcome is not verified; recover operation {operation_id}.")
        self.operation_id = operation_id
        self.process_session_cid = cid
        self.process_session_uncertain = True


class HttpTaskTerminalError(RuntimeError):
    """A verified terminal Task failure has no saved answer to deliver."""

    def __init__(self, operation_id: str, cid: str | None, code: str | None, answer: str | None = None):
        super().__init__(answer or f"The original Task operation failed ({code or 'UPSTREAM_REJECTED'}); operation {operation_id}.")
        self.operation_id = operation_id
        self.process_session_cid = cid
        self.code = code or "UPSTREAM_REJECTED"
        self.answer = answer
        self.completed_failure = True


@dataclass
class HttpTaskChunk:
    text: str
    cid: str
    rid: str
    rcid: str
    operation_id: str
    thoughts: str = ""
    is_final: bool = True
    images: list[Any] = field(default_factory=list)

    @property
    def metadata(self) -> list[str]:
        return [self.cid, self.rid, self.rcid, TASK_CONTINUATION_PREFIX + self.operation_id]


def is_task_session_metadata(metadata: Sequence[str] | None) -> bool:
    return bool(
        isinstance(metadata, (list, tuple)) and len(metadata) >= 4
        and all(isinstance(value, str) and value for value in metadata[:3])
        and isinstance(metadata[3], str) and metadata[3].startswith(TASK_CONTINUATION_PREFIX)
        and _HANDLE.fullmatch(metadata[3][len(TASK_CONTINUATION_PREFIX):])
    )


def _model_family(value: str) -> str:
    family = gemini_4_model_family(value)
    if family is None and value in {"hydrogen", "neon", "carbon"}:
        family = value
    if family not in {"hydrogen", "neon", "carbon"}:
        raise ValueError("Unsupported HTTP Task model.")
    return family


def _operation_matches(
    record: OperationRecord | None, *, owner: str, model: str, thinking_level: str,
) -> TypeGuard[OperationRecord]:
    if (record is None or current_account_key() != owner or not operation_account_matches(record)
            or record.operation != "gemini_run_task"):
        return False
    try:
        matches = (_model_family(record.requested_model or "") == model
                   and resolve_thinking_level_id(record.thinking_level or "") == resolve_thinking_level_id(thinking_level))
        if record.request_model:
            matches = matches and _model_family(record.request_model) == model
        return matches
    except ValueError:
        return False


def _attachment_snapshot(files: list[str] | None) -> list[dict[str, Any]]:
    attachments = []
    names: set[str] = set()
    for value in files or ():
        path = Path(value)
        name = path.name
        if (not path.is_file() or not name or name in {".", ".."} or name in names
                or any(ord(char) < 32 for char in name) or "\\" in name):
            raise ValueError("HTTP Task attachment is invalid.")
        data = path.read_bytes()
        names.add(name)
        attachments.append({"filename": name, "data_base64": base64.b64encode(data).decode("ascii"),
                            "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)})
    return attachments


def _full_answer(store: OperationStore, record: Any) -> str | None:
    if not store.task_files_committed(record.operation_id):
        return None
    saved = load_task_result(store, record, include_text=False)
    if saved is None:
        return None
    load_task_files(store, record)
    artifact, _ = saved
    if not artifact.local_path:
        raise TaskResultUnavailable("Task answer location is unavailable.")
    data = Path(artifact.local_path).read_bytes()
    if (len(data) != artifact.size_bytes
            or hashlib.sha256(data).hexdigest() != artifact.verification.details.get("sha256")
            or not operation_account_matches(record)):
        raise TaskResultUnavailable("Task answer changed during delivery.")
    return data.decode("utf-8")


def _submission_done(task: asyncio.Task[Any]) -> None:
    _SUBMISSIONS.discard(task)
    if not task.cancelled():
        task.exception()  # Observe a late submission error after an HTTP disconnect.


async def stream_task_session(
    *, client: Any, prompt: str, model: str, thinking_level: str, files: list[str] | None = None,
    continuation: Sequence[str] | None = None, temporary: bool = False, timeout: float = 0,
    first_content_timeout: float | None = None,
) -> AsyncIterator[HttpTaskChunk]:
    """Submit once, then read the same durable handle until its complete answer verifies.

    HTTP observation cancellation does not cancel the anonymous-pipe dispatch or
    the accepted worker. The compatibility timeout arguments do not impose a
    new generation deadline. Native Task has no Temporary Chat claim: retention
    is handed back to the HTTP owner's existing per-CID cleanup lease.
    """
    owner = current_account_key()
    family = _model_family(model)
    if not owner or not isinstance(prompt, str) or not prompt.strip() or resolve_thinking_level_id(thinking_level) is None:
        raise ValueError("HTTP Task requires a bound account, prompt, model and thinking level.")
    store = OperationStore()
    context = None
    previous_id = None
    if continuation is not None:
        if not is_task_session_metadata(continuation):
            raise ValueError("HTTP Task continuation metadata is invalid.")
        previous_id = continuation[3][len(TASK_CONTINUATION_PREFIX):]
        previous = store.get(previous_id)
        if (not _operation_matches(previous, owner=owner, model=family, thinking_level=thinking_level)
                or previous.state not in {"completed", "failed"}
                or list(continuation[:3]) != [previous.upstream_chat_id, previous.upstream_response_id, previous.upstream_candidate_id]
                or previous.cleanup_state in {"completed", "already_completed"}
                or _full_answer(store, previous) is None):
            raise ValueError("HTTP Task continuation does not match its verified original turn.")
        context = list(continuation[:3])
    attachments = _attachment_snapshot(files)
    if current_account_key() != owner:
        raise ValueError("HTTP Task account changed before dispatch.")
    operation_id = "op_" + uuid.uuid4().hex
    request: dict[str, Any] = {
        "prompt": prompt, "model": family, "thinking_level": thinking_level,
        "retain_chat": True, "http_files": attachments, "http_expected_account_key": owner,
    }
    if context is not None:
        request.update(chat_context=context, http_previous_operation_id=previous_id)
    submission = asyncio.create_task(submit_task(request, operation_id=operation_id))
    _SUBMISSIONS.add(submission)
    submission.add_done_callback(_submission_done)
    cid = context[0] if context else None
    try:
        accepted = await asyncio.shield(submission)
        if not accepted.ok:
            code = accepted.error.code.value if accepted.error is not None else None
            raise HttpTaskTerminalError(operation_id, cid, code)
        from ..client_wrapper import finalize_remote_chat_cleanup, get_gemini_client, initialize_client
        reader = OperationService(store, get_gemini_client, initialize_client, finalize_remote_chat_cleanup)
        while True:
            record = store.get(operation_id)
            if record is not None:
                cid = record.upstream_chat_id or cid
            if not _operation_matches(record, owner=owner, model=family, thinking_level=thinking_level):
                raise HttpTaskUncertainError(operation_id, cid)
            result = await reader.get_result(operation_id, wait_seconds=30)
            record = store.get(operation_id)
            if record is not None:
                cid = record.upstream_chat_id or cid
            if not _operation_matches(record, owner=owner, model=family, thinking_level=thinking_level):
                raise HttpTaskUncertainError(operation_id, cid)
            data = result.data
            if data is not None and any((data.input_required, data.needs_attention, data.setup_required)):
                raise HttpTaskUncertainError(operation_id, cid)
            if record.state in {"completed", "failed"}:
                answer = _full_answer(store, record)
                if answer is not None:
                    if record.state == "failed":
                        raise HttpTaskTerminalError(operation_id, cid, record.error_code, answer)
                    final_cid, final_rid, final_rcid = (
                        record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id,
                    )
                    if not final_cid or not final_rid or not final_rcid:
                        raise HttpTaskUncertainError(operation_id, cid)
                    yield HttpTaskChunk(answer, final_cid, final_rid, final_rcid, operation_id)
                    return
            if record.state in {"cancelled", "timed_out"}:
                raise HttpTaskUncertainError(operation_id, cid)
            if record.state in {"failed", "unavailable"}:
                raise HttpTaskTerminalError(operation_id, cid, record.error_code)
            if (not result.ok and data is None) or (not cid and not worker_active(record, now=store.clock())):
                raise HttpTaskUncertainError(operation_id, cid)
            await asyncio.sleep(0.5)
    except HttpTaskTerminalError:
        raise
    except HttpTaskUncertainError:
        raise
    except (asyncio.CancelledError, Exception):
        try:
            record = store.get(operation_id)
            cid = record.upstream_chat_id if record is not None and record.upstream_chat_id else cid
        except Exception:
            pass
        raise HttpTaskUncertainError(operation_id, cid) from None
