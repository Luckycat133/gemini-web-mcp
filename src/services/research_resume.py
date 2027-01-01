"""Existing-plan resume workflow for ResearchService."""

from __future__ import annotations

from dataclasses import replace
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
)
from gemini_web_core.infrastructure.account_identity import (
    operation_account_matches as _default_operation_account_matches,
)
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.services.model_policy import model_policy_scope
from .research_helpers import (
    _ResearchPlanRejection,
    _has_ready_research_document,
    is_default_deep_research_transport,
    operation_state_from_upstream,
    read_existing_research_plan as _default_read_existing_research_plan,
    research_domain_result,
    research_operation_data,
    research_thinking_scope as _default_research_thinking_scope,
    research_unknown_result,
    resolve_deep_research_transport_model as _default_resolve_deep_research_transport_model,
    start_deep_research_with_recovery as _default_start_deep_research_with_recovery,
)

if TYPE_CHECKING:
    from .research import ResearchServiceDependencies


def _resolve_research(name: str, default: Any) -> Any:
    mod = sys.modules.get("src.services.research")
    return getattr(mod, name, default) if mod is not None else default


class _ResearchResumeMixin:
    _dependencies: ResearchServiceDependencies

    if TYPE_CHECKING:
        async def _prepare_client(self, record: Any) -> Any: ...

    async def _resume_existing_plan(self, store: OperationStore, record: Any) -> DomainResult[LongOperationData]:
        """Confirm an observed original plan once, without submitting its query again."""
        account_matches = _resolve_research("operation_account_matches", _default_operation_account_matches)
        read_plan = _resolve_research("read_existing_research_plan", _default_read_existing_research_plan)
        resolve_transport = _resolve_research(
            "resolve_deep_research_transport_model", _default_resolve_deep_research_transport_model
        )
        thinking_scope = _resolve_research("research_thinking_scope", _default_research_thinking_scope)
        start_with_recovery = _resolve_research(
            "start_deep_research_with_recovery", _default_start_deep_research_with_recovery
        )
        if not account_matches(record):
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            )
        original = research_unknown_result(
            record.operation, record.operation_id, None, SimpleNamespace(cid=record.upstream_chat_id)
        )
        try:

            async def prepare_and_read() -> tuple[Any, Any]:
                client = await self._prepare_client(record)
                if not account_matches(record):
                    return client, None
                return client, await read_plan(client, record.upstream_chat_id)

            client, plan = await prepare_and_read()
            if plan is None:
                return original
            if isinstance(plan, _ResearchPlanRejection):
                cid, rid, rcid = plan.metadata
                if (
                    not account_matches(record)
                    or not record.account_key
                    or not store.reject_research_turn(
                        record.operation_id,
                        account_key=record.account_key,
                        chat_id=cid,
                        response_id=rid,
                        candidate_id=rcid,
                    )
                ):
                    return original
                cleanup = None
                if self._dependencies.finalize_chat_cleanup is not None and account_matches(record):
                    try:
                        cleanup = await self._dependencies.finalize_chat_cleanup(
                            cid,
                            retain_chat=record.retain_chat,
                            delete_after_seconds=record.delete_after_seconds,
                            source=record.operation,
                        )
                        if account_matches(record):
                            store.update_cleanup(record.operation_id, cleanup.state.value)
                    except Exception:
                        pass
                data = LongOperationData(
                    operation=record.operation,
                    state=OperationState.FAILED,
                    operation_id=record.operation_id,
                    upstream_chat_id=cid,
                    cleanup=cleanup,
                    error_code="UPSTREAM_REJECTED",
                )
                return DomainResult.failure(
                    DomainErrorCode.UPSTREAM_REJECTED,
                    "The research plan request was rejected.",
                    data=data,
                    operation_state=OperationState.FAILED,
                    verification_status="research_rejection_observed",
                )
            metadata = getattr(plan, "metadata", None)
            if (
                not isinstance(metadata, (list, tuple))
                or len(metadata) < 3
                or metadata[0] != record.upstream_chat_id
                or getattr(plan, "cid", None) != record.upstream_chat_id
                or (record.upstream_response_id and metadata[1] != record.upstream_response_id)
                or (record.upstream_candidate_id and metadata[2] != record.upstream_candidate_id)
            ):
                return original
            model, _note = resolve_transport(record.requested_model, client)
            # A fallback unspecified model cannot prove preservation of the
            # original selection, so do not confirm on that basis.
            if is_default_deep_research_transport(model):
                return original
            registry = getattr(client, "_model_registry", None)
            if not isinstance(registry, dict):
                return original
            if isinstance(model, str):
                exact = [
                    item for item in registry.values() if str(getattr(item, "model_name", "")).lower() == model.lower()
                ]
                if len(exact) != 1:
                    return original
                model = exact[0]
            if not any(model is item for item in registry.values()):
                return original
            chat = client.start_chat(metadata=list(plan.metadata), cid=plan.cid, model=model)
        except Exception:
            return original

        # A crash after this commit is intentionally not retried: it may have
        # sent the confirmation even when its response was lost.
        if not account_matches(record):
            return original
        if not store.claim_research_confirmation(record.operation_id, expected_phase="plan_outcome_unverified"):
            return original
        try:
            with (
                thinking_scope(
                    client, model, self._dependencies.resolve_model(record.requested_model), record.thinking_level
                ),
                model_policy_scope("research"),
            ):
                output = await start_with_recovery(
                    client,
                    plan,
                    chat,
                )
            if not account_matches(record):
                return original
            state = (
                OperationState.COMPLETED
                if _has_ready_research_document(output)
                else operation_state_from_upstream(getattr(output, "state", None))
            )
            if getattr(output, "timeout_during_start", False):
                state = OperationState.PARTIAL
            data = research_operation_data(
                state,
                operation=record.operation,
                operation_id=record.operation_id,
                plan=plan,
                chat=chat,
                response=output,
            )
            store.update(
                record.operation_id,
                state=data.state.value,
                phase="confirmation_returned",
                upstream_chat_id=data.upstream_chat_id,
                upstream_operation_id=data.upstream_operation_id,
                verification_status="report_observed" if data.report_available else "start_outcome_unverified",
            )
            result = research_domain_result(data)
            return replace(
                result,
                warnings=(
                    *result.warnings,
                    DomainWarning(
                        code="operation_already_exists",
                        message="The saved plan was confirmed; the new query was ignored.",
                    ),
                ),
            )
        except Exception:
            return original
