"""Pure parsers and contract dispatcher for observed Gemini Web RPC response shapes."""

from __future__ import annotations

from typing import Any, Callable, Mapping

from .preference_parsers import (
    _permission_record as _permission_record,
    _unique_permissions as _unique_permissions,
    parse_preference_catalog,
    parse_preference_list,
    parse_preference_update,
)
from .remy_schedule_parsers import (
    _REMY_READ_FIELDS as _REMY_READ_FIELDS,
    _REMY_TRIGGER_FIELDS as _REMY_TRIGGER_FIELDS,
    _REMY_WRITABLE_FIELDS as _REMY_WRITABLE_FIELDS,
    _remy_days as _remy_days,
    _remy_field as _remy_field,
    _remy_time as _remy_time,
    _remy_timestamp as _remy_timestamp,
    _remy_trigger as _remy_trigger,
    parse_remy_schedule_list,
    parse_remy_schedule_object as parse_remy_schedule_object,
    parse_remy_schedule_reply,
)
from .rpc_contracts import GRAPHQL_READ_CONTRACTS, GraphQLReadContract, RPCContract, get_contract
from .rpc_media_research_parsers import (
    CandidateSourceEvidence as CandidateSourceEvidence,
    _contains_media_locator as _contains_media_locator,
    _extract_candidate_music_cards as _extract_candidate_music_cards,
    _is_empty_rich_container as _is_empty_rich_container,
    _newest_model_turn as _newest_model_turn,
    _parse_completed_media_turn as _parse_completed_media_turn,
    attribution_matches_answer as attribution_matches_answer,
    parse_candidate_attribution_sources as parse_candidate_attribution_sources,
    parse_completed_empty_media_turn as parse_completed_empty_media_turn,
    parse_completed_music_failure_turn as parse_completed_music_failure_turn,
    parse_music_chat,
    parse_music_chat_turn_evidence as parse_music_chat_turn_evidence,
    parse_research_chat_plan,
    parse_research_chat_progress,
)
from .rpc_primitives import (
    RPCEnvelope as RPCEnvelope,
    RPCParseResult as RPCParseResult,
    RPCParseStatus as RPCParseStatus,
    _bool_at,
    _evaluate_workflow_candidate as _evaluate_workflow_candidate,
    _extract_parts as _extract_parts,
    _has_unique_values as _has_unique_values,
    _jspb_timestamp_pair,
    _list_at,
    _nested as _nested,
    _parse_list_or_empty as _parse_list_or_empty,
    _result_for_items,
    _select_exact_turn_candidate as _select_exact_turn_candidate,
    _str_at,
    _task_timestamp as _task_timestamp,
    _truncate as _truncate,
    _upstream_utils as _upstream_utils,
    extract_rpc_bodies as extract_rpc_bodies,
    parse_conversation_presence,
    parse_mutation_ack,
    parse_opaque,
    parse_rpc_envelope as parse_rpc_envelope,
    parse_workflow_turn,
    summarize_rpc_response as summarize_rpc_response,
)
from .rpc_task_notebook_parsers import (
    SCHEDULED_TASK_STATES as SCHEDULED_TASK_STATES,
    _chat_control_metadata as _chat_control_metadata,
    _conversation_page_parts as _conversation_page_parts,
    _conversation_project_id as _conversation_project_id,
    _scheduled_entry_from_body as _scheduled_entry_from_body,
    _task_goal_metadata as _task_goal_metadata,
    _task_progress_turn as _task_progress_turn,
    parse_chat_metadata_page,
    parse_conversation_metadata as parse_conversation_metadata,
    parse_conversation_page,
    parse_conversation_update,
    parse_custom_gems,
    parse_managed_skills_get,
    parse_managed_skills_list,
    parse_managed_skills_saved,
    parse_native_notebook as parse_native_notebook,
    parse_notebook_admin_created,
    parse_notebook_admin_project,
    parse_notebook_admin_source_created,
    parse_notebook_category as parse_notebook_category,
    parse_notebook_conversation_page,
    parse_notebook_list,
    parse_notebook_move,
    parse_notebooklm_list,
    parse_notebooklm_picker,
    parse_remy_goal_entry as parse_remy_goal_entry,
    parse_remy_goals_page,
    parse_scheduled_action_create_body as parse_scheduled_action_create_body,
    parse_scheduled_action_task_entry as parse_scheduled_action_task_entry,
    parse_scheduled_create,
    parse_scheduled_get,
    parse_scheduled_registry,
    parse_task_browser_answer,
    parse_task_browser_credentials,
    parse_task_goal,
    parse_task_goal_page,
    parse_task_progress_turn,
    parse_task_progress_turn_list,
    parse_task_schedule_refs,
    scheduled_entry_from_body as scheduled_entry_from_body,
    scheduled_task_state as scheduled_task_state,
)


def parse_public_link_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    return {
        "id": _str_at(entry, 0),
        "title": _str_at(entry, 1),
        "disabled": bool(entry[2]) if len(entry) > 2 else False,
        "url": _str_at(entry, 4),
        "field_count": len(entry),
    }


def parse_usage_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    reset_timestamp, reset_time = _jspb_timestamp_pair(entry[3] if len(entry) > 3 else None)
    return {
        "key": entry[0] if entry else None,
        "status": entry[1] if len(entry) > 1 else None,
        "tier": entry[2] if len(entry) > 2 else None,
        "reset_timestamp": reset_timestamp,
        "reset_time": reset_time,
        "limit_value": entry[4] if len(entry) > 4 else None,
        "remaining_value": entry[5] if len(entry) > 5 else None,
        "field_count": len(entry),
    }


def parse_library_capability(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    return {
        "aliases": [alias for alias in _list_at(entry, 0) if isinstance(alias, str)],
        "name": _str_at(entry, 1),
        "description": _str_at(entry, 2),
        "details": _str_at(entry, 3),
        "field_count": len(entry),
    }


def parse_tool_mode_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    return {
        "mode_id": entry[0] if entry else None,
        "available": _bool_at(entry, 1),
        "quota_value": entry[2] if len(entry) > 2 else None,
        "used_value": entry[3] if len(entry) > 3 else None,
        "reset_or_extra": entry[4] if len(entry) > 4 else None,
        "state": entry[5] if len(entry) > 5 else None,
        "field_count": len(entry),
    }


def parse_public_links(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_public_link_entry)


def parse_usage_entries(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_usage_entry)


def parse_library_capabilities(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_library_capability)


def parse_tool_modes(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 1, parse_tool_mode_entry)


PARSER_FUNCTIONS: Mapping[str, Callable[..., RPCParseResult]] = {
    "custom_gems": parse_custom_gems,
    "notebook_admin_created": parse_notebook_admin_created,
    "notebook_admin_project": parse_notebook_admin_project,
    "notebook_admin_source_created": parse_notebook_admin_source_created,
    "managed_skills_list": parse_managed_skills_list,
    "managed_skills_get": parse_managed_skills_get,
    "managed_skills_saved": parse_managed_skills_saved,
    "preference_list": parse_preference_list,
    "preference_update": parse_preference_update,
    "preference_catalog": parse_preference_catalog,
    # The public RevokePermission caller ignores its empty response message.
    # This only acknowledges an envelope, never verifies grant absence.
    "preference_revoke": parse_mutation_ack,
    "task_browser_credentials": parse_task_browser_credentials,
    "task_browser_answer": parse_task_browser_answer,
    "task_schedule_refs": parse_task_schedule_refs,
    "task_progress_turn": parse_task_progress_turn,
    "task_progress_turn_list": parse_task_progress_turn_list,
    "remy_schedule_reply": parse_remy_schedule_reply,
    "remy_schedule_list": parse_remy_schedule_list,
    "workflow_turn": parse_workflow_turn,
    "conversation_presence": parse_conversation_presence,
    "task_goal": parse_task_goal,
    "task_goal_update": parse_task_goal,
    "task_goal_page": parse_task_goal_page,
    "notebooklm_picker": parse_notebooklm_picker,
    "notebooklm_list": parse_notebooklm_list,
    "conversation_page": parse_conversation_page,
    "notebook_conversation_page": parse_notebook_conversation_page,
    "remy_goals_page": parse_remy_goals_page,
    "notebook_list": parse_notebook_list,
    "notebook_move": parse_notebook_move,
    "chat_metadata_page": parse_chat_metadata_page,
    "conversation_update": parse_conversation_update,
    "scheduled_registry": parse_scheduled_registry,
    "scheduled_get": parse_scheduled_get,
    "scheduled_create": parse_scheduled_create,
    "public_links": parse_public_links,
    "usage_entries": parse_usage_entries,
    "library_capabilities": parse_library_capabilities,
    "tool_modes": parse_tool_modes,
    "opaque": parse_opaque,
    "mutation_ack": parse_mutation_ack,
    "music_chat": parse_music_chat,
    "research_chat_progress": parse_research_chat_progress,
    "research_chat_plan": parse_research_chat_plan,
}


def parse_contract_body(
    contract: str | RPCContract | GraphQLReadContract,
    body: Any,
    *,
    reject_code: int | None = None,
    **arguments: Any,
) -> RPCParseResult:
    resolved = (GRAPHQL_READ_CONTRACTS.get(contract) or get_contract(contract)) if isinstance(contract, str) else contract
    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code, raw_type=type(body).__name__)
    parser = PARSER_FUNCTIONS[resolved.parser]
    return parser(body, **arguments)
