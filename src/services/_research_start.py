"""Shared Deep Research application service for assistance surfaces.

The service owns the asynchronous Deep Research start workflow — fresh research
chat, transport model resolution, plan creation with capability-probe recovery,
and start-with-recovery — below the MCP presentation layers. ``start`` never
waits for the final report: it returns a typed
:class:`~src.domain.LongOperationData` handle immediately, and recoverability
rides on the preserved upstream identifiers instead of any connection-local
MCP state. The plan/start orchestration is shared with the compatibility
``gemini_deep_research`` tool through
:func:`run_deep_research_start_phase`, so both surfaces share upstream observation, recovery,
and chat-cleanup scheduling.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from ..constants import (
    gemini_4_model_family,
)
from ..infrastructure.response_fields import has_ready_research_report
from .cleanup_scope import observe_cleanup_frames
from .deadlines import await_before_deadline, consume_finished_task as consume_finished_task
from .model_policy import model_policy_scope

logger = logging.getLogger(__name__)



from ._research_cleanup import (  # noqa: E402
    _SafeResearchLogger as _SafeResearchLogger,
    _safe_failure_logger as _safe_failure_logger,
    RESEARCH_CLEANUP_SOURCE as RESEARCH_CLEANUP_SOURCE,
    RESEARCH_DEFERRED_CLEANUP_SECONDS as RESEARCH_DEFERRED_CLEANUP_SECONDS,
    ResearchCleanupPreconditionError as ResearchCleanupPreconditionError,
    _NativeResearchOutcomeUnknown as _NativeResearchOutcomeUnknown,
    _ResearchPlanRejection as _ResearchPlanRejection,
    _ResearchPlanRejectedError as _ResearchPlanRejectedError,
    research_cleanup_checkpoint as research_cleanup_checkpoint,
    research_late_cleanup_checkpoint as research_late_cleanup_checkpoint,
    ResearchCleanupCheckpoints as ResearchCleanupCheckpoints,
    make_research_cleanup_checkpoints as make_research_cleanup_checkpoints,
    ResearchServiceDependencies as ResearchServiceDependencies,
    ResearchRequest as ResearchRequest,
    DeepResearchStart as DeepResearchStart,
    nonempty_identifier as nonempty_identifier,
    research_chat_id as research_chat_id,
)
from ._research_helpers import (  # noqa: E402
    research_thinking_scope as research_thinking_scope,
    has_native_research_api as has_native_research_api,
    research_start_outcome_unknown as research_start_outcome_unknown,
    research_unknown_result as research_unknown_result,
    research_domain_result as research_domain_result,
    research_timed_out_result as research_timed_out_result,
    read_existing_research_plan as read_existing_research_plan,
    create_deep_research_plan as create_deep_research_plan,
    start_fresh_research_chat as start_fresh_research_chat,
    start_deep_research_with_recovery as start_deep_research_with_recovery,
)
from ._research_errors import (  # noqa: E402
    is_capability_probe_false_negative as is_capability_probe_false_negative,
    is_default_deep_research_transport as is_default_deep_research_transport,
    resolve_deep_research_transport_model as resolve_deep_research_transport_model,
    format_research_query as format_research_query,
    null_scope as null_scope,
    _input_rejected as _input_rejected,
    _capability_unavailable as _capability_unavailable,
    _failure_from_exception as _failure_from_exception,
    _safe_research_failure_reason as _safe_research_failure_reason,
    research_operation_data as research_operation_data,
    upstream_state as upstream_state,
    operation_state_from_upstream as operation_state_from_upstream,
)

def _research_svc_mod():
    from . import research
    return research


def native_research_enabled(client: Any) -> bool:
    """Use headless Chrome submission in live sessions so BotGuard attestation passes."""
    selected = os.environ.get("GEMINI_WEB_RESEARCH_TRANSPORT", "").strip().lower()
    if selected == "sdk":
        return False
    if selected == "native":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    from ..client_manager import get_extra_cookies
    from ..thinking_client import ThinkingLevelGeminiClient

    return isinstance(client, ThinkingLevelGeminiClient) and bool(get_extra_cookies().get("__Secure-1PSID"))


def _native_research_model_label(client: Any, requested_model: str, research_model: Any) -> str:
    target = (requested_model or "flash").strip().lower()
    if target in {"flash", "fast", "thinking", "auto"}:
        # Leave Gemini Web's active Deep Research default selector untouched unless explicitly overridden.
        return ""
    if isinstance(research_model, str) and not is_default_deep_research_transport(research_model):
        name = research_model
        display = ""
    else:
        name = str(getattr(research_model, "model_name", "") or target)
        display = str(getattr(research_model, "display_name", "") or "")
    family = gemini_4_model_family(name) or gemini_4_model_family(target)
    if family:
        return f"4 {family.title()}"
    if display:
        return display
    registry = getattr(client, "_model_registry", None)
    if isinstance(registry, dict):
        for item in registry.values():
            if getattr(item, "model_name", None) == name and getattr(item, "display_name", None):
                return str(item.display_name)
    return ""


async def _run_native_research_start(
    client: Any,
    *,
    query: str,
    requested_model: str,
    research_model: Any,
    thinking_level: str,
    operation: str,
    operation_id: str | None,
    schedule_chat_cleanup: Callable[..., Any],
    retain_chat: bool,
    delete_after_seconds: int | None,
    cleanup_source: str,
    checkpoint: Callable[[Any, Any, Any], str] | None = None,
    early_checkpoint: Callable[[Any], None] | None = None,
    claim_confirmation: Callable[[], bool] | None = None,
) -> DeepResearchStart:
    from ..client_manager import get_extra_cookies
    from ..infrastructure.account_identity import current_account_key
    from ..infrastructure.native_research_browser import run_native_research_browser

    expected_account = current_account_key()
    raw_client_cookies = getattr(client, "cookies", None)
    client_cookie_map = dict(raw_client_cookies.items()) if raw_client_cookies is not None and hasattr(raw_client_cookies, "items") else {}
    cookies = {**dict(get_extra_cookies()), **client_cookie_map}
    model_label = _native_research_model_label(client, requested_model, research_model)
    observed_cid: str | None = None
    checkpointed_cid: str | None = None
    start_attempted = False

    async def on_chat(cid: str) -> None:
        nonlocal observed_cid
        observed_cid = cid
        if early_checkpoint is not None:
            early_checkpoint(SimpleNamespace(cid=cid, metadata=[cid]))

    def claim_confirm(cid: str) -> bool:
        nonlocal checkpointed_cid, start_attempted
        chat_obj = SimpleNamespace(cid=cid, metadata=[cid])
        plan_obj = SimpleNamespace(cid=cid, title=None, metadata=[cid], research_id=None)
        if checkpoint is not None:
            checkpointed_cid = checkpoint(plan_obj, chat_obj, None)
        start_attempted = True
        if claim_confirmation is not None and not claim_confirmation():
            return False
        return True

    obs = await run_native_research_browser(
        query,
        model_label,
        cookies,
        account_matches=lambda: bool(expected_account and current_account_key() == expected_account),
        thinking_level=thinking_level,
        on_chat=on_chat,
        claim_confirmation=claim_confirm,
    )
    cid = obs.chat_id or observed_cid
    chat_obj = SimpleNamespace(cid=cid, metadata=[cid]) if cid else None
    plan_obj = (
        SimpleNamespace(cid=cid, title=obs.title, metadata=[cid], research_id=None)
        if cid else None
    )
    if cid and cid != checkpointed_cid:
        try:
            if checkpoint is not None and obs.state == "started":
                checkpoint(plan_obj, chat_obj, None)
            elif checkpoint is None:
                schedule_chat_cleanup(
                    cid,
                    retain_chat=retain_chat,
                    delete_after_seconds=(
                        delete_after_seconds if retain_chat else
                        max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)
                    ),
                    source=cleanup_source,
                )
        except Exception:
            logger.exception("Native research cleanup backstop could not be registered")

    if obs.state == "rejected":
        return DeepResearchStart(
            chat_obj,
            None,
            None,
            error=_ResearchPlanRejectedError(cid=cid, message=obs.error_message or "Deep Research request was rejected."),
            start_attempted=False,
            failure_phase="plan",
        )
    if obs.state == "started" and cid:
        start_output = SimpleNamespace(cid=cid, metadata=[cid], state="running", text="")
        return DeepResearchStart(chat_obj, plan_obj, start_output, start_attempted=True)
    if obs.submitted:
        return DeepResearchStart(
            chat_obj,
            plan_obj,
            error=_NativeResearchOutcomeUnknown(),
            start_attempted=start_attempted,
            failure_phase="start" if start_attempted or obs.confirmed else "plan",
        )
    if obs.error_code == "TIMED_OUT":
        return DeepResearchStart(
            chat_obj,
            plan_obj,
            None,
            timed_out=research_timed_out_result(
                operation=operation, operation_id=operation_id, plan=plan_obj, chat=chat_obj,
            ),
            start_attempted=start_attempted,
            failure_phase="start" if obs.confirmed else "plan",
        )
    return DeepResearchStart(
        chat_obj,
        plan_obj,
        None,
        error=RuntimeError(obs.error_message or "Native Deep Research start could not be verified."),
        start_attempted=start_attempted,
        failure_phase="start" if obs.confirmed else "plan",
    )


async def run_deep_research_start_phase(
    client: Any,
    *,
    query: str,
    requested_model: str,
    resolved_model: str,
    research_model: Any,
    model_note: str,
    thinking_level: str,
    operation: str,
    operation_id: str | None,
    schedule_chat_cleanup: Callable[..., Any],
    retain_chat: bool,
    delete_after_seconds: int | None,
    cleanup_source: str,
    checkpoint: Callable[[Any, Any, Any], str] | None = None,
    late_checkpoint: Callable[[Any, Any, Any], None] | None = None,
    early_checkpoint: Callable[[Any], None] | None = None,
    claim_confirmation: Callable[[], bool] | None = None,
) -> DeepResearchStart:
    """Run the shared Deep Research plan/start phases for both surfaces.

    The asynchronous ``gemini_research`` service and the compatibility
    ``gemini_deep_research`` tool start Deep Research identically: fresh
    research chat, optional thinking scope, plan creation and confirmation.
    Time spent generating either response does not end the operation.
    This coroutine also captures transport errors and schedules retention-aware
    chat cleanup in ``finally``.
    """
    svc = _research_svc_mod()
    if svc.native_research_enabled(client):
        native_result: DeepResearchStart = await svc._run_native_research_start(
            client,
            query=query,
            requested_model=requested_model,
            research_model=research_model,
            thinking_level=thinking_level,
            operation=operation,
            operation_id=operation_id,
            schedule_chat_cleanup=schedule_chat_cleanup,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            cleanup_source=cleanup_source,
            checkpoint=checkpoint,
            early_checkpoint=early_checkpoint,
            claim_confirmation=claim_confirmation,
        )
        return native_result

    chat = None
    plan = None
    start_output = None
    start_attempted = False
    checkpointed_chat_id: str | None = None
    observed_chat: Any = None
    active = True
    phase = "chat_setup"

    def observe_identity(value: Any) -> None:
        nonlocal observed_chat, checkpointed_chat_id
        if phase != "plan" or early_checkpoint is None:
            return
        cid = research_chat_id(chat=value, response=value)
        if not cid:
            return
        if observed_chat is not None and observed_chat.cid != cid:
            raise ResearchCleanupPreconditionError("Research chat identity changed")
        metadata = getattr(value, "metadata", None)
        metadata = list(metadata) if isinstance(metadata, (list, tuple)) else [cid]
        if not metadata:
            metadata = [cid]
        metadata[0] = cid
        observed_chat = SimpleNamespace(cid=cid, metadata=metadata)
        if not active and late_checkpoint is not None:
            late_checkpoint(None, observed_chat, None)
        elif active and early_checkpoint is not None:
            early_checkpoint(observed_chat)
            checkpointed_chat_id = cid

    def safe_chat() -> Any:
        return observed_chat if observed_chat is not None and research_chat_id(chat=chat) != observed_chat.cid else chat

    def checkpoint_late(done: asyncio.Future[Any]) -> None:
        try:
            output = done.result()
        except BaseException:
            output = None
        late_id = research_chat_id(plan=plan, chat=chat, response=output)
        if not late_id:
            return
        if late_id == checkpointed_chat_id:
            # The pre-confirmation checkpoint already durably registered this
            # exact chat. A late cancellation must not enqueue it again.
            return
        if late_checkpoint is not None:
            late_checkpoint(plan, chat, output)
        else:
            schedule_chat_cleanup(
                late_id, retain_chat=retain_chat,
                delete_after_seconds=(delete_after_seconds if retain_chat else
                                      max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
                source=cleanup_source,
            )

    try:
        chat = svc.start_fresh_research_chat(client, research_model)
        scope = svc.research_thinking_scope(client, research_model, resolved_model, thinking_level)
        with scope, observe_cleanup_frames(observe_identity), model_policy_scope("research"):
            phase = "plan"
            plan = await await_before_deadline(
                svc.create_deep_research_plan(
                    client,
                    format_research_query(query, requested_model, model_note),
                    chat=chat,
                    model=research_model,
                ),
                timeout=None,
                on_late=checkpoint_late,
            )
            if observed_chat is not None and research_chat_id(plan=plan, chat=chat) != observed_chat.cid:
                raise ResearchCleanupPreconditionError("Research chat identity changed")
            phase = "checkpoint"
            if checkpoint is not None:
                checkpointed_chat_id = checkpoint(plan, chat, None)
            start_attempted = True
            if claim_confirmation is not None and not claim_confirmation():
                raise RuntimeError("Research confirmation was already claimed or is unavailable")
            phase = "start"
            start_output = await svc.start_deep_research_with_recovery(
                client,
                plan,
                chat,
                on_late=checkpoint_late,
            )
            if getattr(start_output, "timeout_during_start", False):
                return DeepResearchStart(
                    chat,
                    plan,
                    start_output,
                    timed_out=research_timed_out_result(
                        operation=operation,
                        operation_id=operation_id,
                        plan=plan,
                        chat=chat,
                        start_output=start_output,
                    ),
                    start_attempted=start_attempted,
                    failure_phase=phase,
                )
    except asyncio.TimeoutError:
        return DeepResearchStart(
            safe_chat(),
            plan,
            start_output,
            timed_out=research_timed_out_result(
                operation=operation,
                operation_id=operation_id,
                plan=plan,
                chat=safe_chat(),
                start_output=start_output,
            ),
            start_attempted=start_attempted,
            failure_phase=phase,
        )
    except Exception as error:
        # The SDK may receive a completed research document on the plan turn,
        # then raise because no plan was present. Preserve that exact output;
        # do not synthesize a plan or submit a confirmation.
        output = getattr(chat, "last_output", None) if chat is not None else None
        if (phase == "plan" and _safe_research_failure_reason(error) in {"plan_missing", "research_no_output", "no_output"}
                and has_ready_research_report(output)):
            try:
                if checkpoint is not None:
                    checkpointed_chat_id = checkpoint(None, chat, output)
                elif not research_chat_id(plan=None, chat=chat, response=output):
                    raise RuntimeError("Ready research document has no recoverable chat ID")
                return DeepResearchStart(chat, None, output, start_attempted=False)
            except Exception as checkpoint_error:
                return DeepResearchStart(chat, None, output, error=checkpoint_error, start_attempted=True,
                                         failure_phase="checkpoint")
        return DeepResearchStart(safe_chat(), plan, start_output, error=error, start_attempted=start_attempted,
                                 failure_phase=phase)
    finally:
        active = False
        # Backstop any ID first seen after the pre-confirmation checkpoint.
        chat_id = research_chat_id(plan=plan, chat=safe_chat(), response=start_output)
        if chat_id is not None and chat_id != checkpointed_chat_id:
            try:
                if checkpoint is not None:
                    # Guard the newly observed CID before making its cleanup
                    # visible to any process. Never enqueue an unguarded chat.
                    checkpoint(plan, safe_chat(), start_output)
                else:
                    schedule_chat_cleanup(
                        chat_id,
                        retain_chat=retain_chat,
                        delete_after_seconds=(
                            delete_after_seconds if retain_chat else
                            max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)
                        ),
                        source=cleanup_source,
                    )
            except Exception:
                logger.exception("Research cleanup backstop could not be registered")
    return DeepResearchStart(chat, plan, start_output, start_attempted=start_attempted)

__all__ = ['logger', 'native_research_enabled', '_native_research_model_label', '_run_native_research_start', 'run_deep_research_start_phase']
