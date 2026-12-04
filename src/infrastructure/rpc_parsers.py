"""Pure parsers for observed Gemini Web RPC response shapes."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from typing import Any, Callable, Literal, Mapping

from ..domain.conversations import is_valid_remote_chat_id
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
    parse_remy_schedule_object,
    parse_remy_schedule_reply,
)
from .response_fields import format_timestamp as _format_timestamp
from .rpc_contracts import GRAPHQL_READ_CONTRACTS, GraphQLReadContract, RPCContract, get_contract
from .task_confirmation import native_confirmation_card, parse_confirmation_replies
from .task_setup import parse_app_setup_card

logger = logging.getLogger(__name__)

try:
    import gemini_webapi.utils as _upstream_utils
except ImportError:  # pragma: no cover - exercised by clean import smoke tests
    _upstream_utils = None  # type: ignore[assignment]


RPCParseStatus = Literal["success", "empty", "rejected", "changed_shape"]


@dataclass(frozen=True, slots=True)
class RPCParseResult:
    """Machine-readable outcome of a pure upstream body parser."""

    status: RPCParseStatus
    value: Any = None
    warnings: tuple[str, ...] = field(default_factory=tuple)
    reject_code: int | None = None
    raw_type: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {"success", "empty"}


@dataclass(frozen=True, slots=True)
class RPCEnvelope:
    """Decoded response bodies and rejection evidence for one RPC id."""

    parsed: bool
    response_parts: int
    bodies: tuple[Any, ...]
    reject_code: int | None = None


def _nested(value: Any, path: list[int]) -> Any:
    if _upstream_utils is not None:
        return _upstream_utils.get_nested_value(value, path)
    current = value
    for index in path:
        if not isinstance(current, (list, tuple)) or index >= len(current):
            return None
        current = current[index]
    return current


def _str_at(seq: Any, index: int, default: str = "") -> str:
    return seq[index] if isinstance(seq, list) and len(seq) > index and isinstance(seq[index], str) else default


def _list_at(seq: Any, index: int) -> list[Any]:
    return seq[index] if isinstance(seq, list) and len(seq) > index and isinstance(seq[index], list) else []


def _bool_at(seq: Any, index: int) -> bool | None:
    return seq[index] if isinstance(seq, list) and len(seq) > index and isinstance(seq[index], bool) else None


def _jspb_timestamp_pair(raw: Any) -> tuple[float | None, str]:
    """Convert a JSPB ``[seconds, nanos]`` tuple into ``(epoch_seconds, formatted_time)``."""
    if isinstance(raw, list) and raw and isinstance(raw[0], (int, float)) and not isinstance(raw[0], bool):
        nanos = raw[1] if len(raw) > 1 and isinstance(raw[1], (int, float)) and not isinstance(raw[1], bool) else 0
        timestamp = float(raw[0]) + (float(nanos) / 1e9)
        return timestamp, _format_timestamp(timestamp)
    return None, ""


def _has_unique_values(values: list[Any]) -> bool:
    return len(set(values)) == len(values)


def _extract_parts(response_text: str) -> list[Any]:
    if _upstream_utils is not None:
        return list(_upstream_utils.extract_json_from_response(response_text))
    clean = response_text.strip()
    if clean.startswith(")]}'"):
        clean = clean.split("\n", 1)[1] if "\n" in clean else ""
    parsed = json.loads(clean or "[]")
    return parsed if isinstance(parsed, list) else [parsed]


def parse_rpc_envelope(response_text: str, rpc_id: str) -> RPCEnvelope:
    """Decode only matching ``wrb.fr`` parts without interpreting body shape."""

    try:
        parts = _extract_parts(response_text)
    except Exception as exc:
        logger.debug("RPC response parse failed for rpcid=%s: %s", rpc_id, exc)
        return RPCEnvelope(parsed=False, response_parts=0, bodies=())

    bodies: list[Any] = []
    reject_code: int | None = None
    for part in parts:
        if _nested(part, [0]) != "wrb.fr" or _nested(part, [1]) != rpc_id:
            continue
        code = _nested(part, [5, 0])
        if isinstance(code, int):
            reject_code = code
        body = _nested(part, [2])
        if isinstance(body, str):
            try:
                bodies.append(json.loads(body))
            except json.JSONDecodeError:
                bodies.append(body)
        elif body is not None:
            bodies.append(body)
    return RPCEnvelope(
        parsed=True,
        response_parts=len(parts),
        bodies=tuple(bodies),
        reject_code=reject_code,
    )


def parse_conversation_presence(body: Any, *, chat_id: str = "", **_: Any) -> RPCParseResult:
    """Verify the identity of one exact turn without returning its content."""
    raw_type = type(body).__name__
    turns = _nested(body, [0])
    if not chat_id.startswith("c_") or not isinstance(turns, list):
        return RPCParseResult("changed_shape", raw_type=raw_type)
    if not turns:
        return RPCParseResult("empty", raw_type=raw_type)
    if len(turns) != 1 or _nested(turns[0], [0, 0]) != chat_id:
        return RPCParseResult("changed_shape", raw_type=raw_type)
    return RPCParseResult("success", raw_type=raw_type)


def extract_rpc_bodies(response_text: str, rpc_id: str) -> list[Any]:
    return list(parse_rpc_envelope(response_text, rpc_id).bodies)


def summarize_rpc_response(response_text: str, rpc_id: str) -> dict[str, Any]:
    envelope = parse_rpc_envelope(response_text, rpc_id)
    return {
        "parsed": envelope.parsed,
        "response_parts": envelope.response_parts,
        "body_count": len(envelope.bodies),
        "reject_code": envelope.reject_code,
    }


def _truncate(value: object, max_chars: int) -> str:
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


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


def parse_native_notebook(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    metadata = _list_at(entry, 1)
    summary = _list_at(entry, 2)
    project_metadata = _list_at(metadata, 12)
    display = _list_at(metadata, 14)
    source_rows = _list_at(_list_at(metadata, 10), 1)
    return {
        "id": _str_at(entry, 0),
        "title": _str_at(metadata, 0),
        "description": _str_at(metadata, 1),
        "summary": _str_at(summary, 0),
        "emoji": _str_at(display, 0),
        "source_count": len(source_rows),
        "project_type": project_metadata[0] if project_metadata else None,
        "project_subtype": project_metadata[4] if len(project_metadata) > 4 else None,
        "pinned": _bool_at(entry, 3),
        "field_count": len(entry),
    }


def parse_notebook_category(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    return {
        "subtype": entry[0] if entry else None,
        "label": _str_at(entry, 1),
    }


def _conversation_project_id(entry: Any) -> str:
    if not isinstance(entry, list):
        return ""
    bot_id = _str_at(entry, 7)
    project_metadata = entry[13] if len(entry) > 13 and isinstance(entry[13], list) else None
    return bot_id if bot_id and project_metadata is not None else ""


def parse_conversation_metadata(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    timestamp, time_text = _jspb_timestamp_pair(entry[5] if len(entry) > 5 else None)
    return {
        "id": _str_at(entry, 0),
        "title": _str_at(entry, 1),
        "is_pinned": bool(entry[2]) if len(entry) > 2 and entry[2] is not None else False,
        "timestamp": timestamp,
        "time": time_text,
        "project_id": _conversation_project_id(entry),
        "bot_id": _str_at(entry, 7),
        "field_count": len(entry),
    }


def parse_remy_goal_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    created_timestamp, created_time = _jspb_timestamp_pair(entry[16] if len(entry) > 16 else None)
    updated_timestamp, updated_time = _jspb_timestamp_pair(entry[17] if len(entry) > 17 else None)
    title = _str_at(entry, 1)
    return {
        "id": _str_at(entry, 13),
        "title": title,
        "description": title,
        "is_pinned": bool(entry[19]) if len(entry) > 19 and entry[19] is not None else False,
        "status": entry[2] if len(entry) > 2 else None,
        "channel": _str_at(entry, 4),
        "created_timestamp": created_timestamp,
        "created_time": created_time,
        "updated_timestamp": updated_timestamp,
        "updated_time": updated_time,
        "field_count": len(entry),
    }


def parse_scheduled_action_create_body(body: Any) -> dict[str, Any]:
    if not isinstance(body, list):
        return {"raw_type": type(body).__name__}
    details = _list_at(body, 1)
    row = _list_at(_list_at(details, 1), 0)
    return {
        "id": _str_at(body, 0),
        "title": _str_at(row, 2),
        "instructions": _str_at(row, 0),
        "schedule_label": _str_at(row, 1),
        "enabled": _bool_at(_list_at(details, 5), 0),
        "field_count": len(body),
    }


SCHEDULED_TASK_STATES = {
    1: "created",
    3: "running",
    4: "paused",
    5: "completed",
    6: "deleted",
    7: "error",
}


def scheduled_task_state(metadata: Any) -> tuple[int | None, str]:
    if not isinstance(metadata, list):
        return None, ""
    state_id: int | None = None
    for index, candidate_state in ((0, 1), (1, 3), (4, 4), (2, 5), (3, 6)):
        if len(metadata) > index and metadata[index] is not None:
            state_id = candidate_state
            break
    return state_id, SCHEDULED_TASK_STATES.get(state_id, "") if state_id is not None else ""


def parse_scheduled_action_task_entry(entry: Any, max_chars: int = 500) -> dict[str, Any]:
    if not isinstance(entry, list):
        return {"raw_type": type(entry).__name__}
    details = _list_at(entry, 1)
    metadata = _list_at(entry, 2)
    row = _list_at(details, 0)
    schedule_rule = _list_at(_list_at(details, 2), 0)
    hour_row = _list_at(_list_at(schedule_rule, 0), 0)
    hour = hour_row[0] if hour_row and isinstance(hour_row[0], int) and not isinstance(hour_row[0], bool) else None
    timezone_name = _str_at(_list_at(schedule_rule, 7), 0)
    source = _list_at(details, 3)
    enabled = _bool_at(_list_at(details, 5), 0)
    created_timestamp, created_time = _jspb_timestamp_pair(metadata[5] if len(metadata) > 5 else None)
    updated_timestamp, updated_time = _jspb_timestamp_pair(metadata[6] if len(metadata) > 6 else None)
    task_state_id, task_state = scheduled_task_state(metadata)
    return {
        "id": _str_at(entry, 0),
        "title": _truncate(_str_at(row, 2), max_chars),
        "instructions": _truncate(_str_at(row, 0), max_chars),
        "schedule_label": _truncate(_str_at(row, 1), max_chars),
        "enabled": enabled,
        "task_state_id": task_state_id,
        "task_state": task_state,
        "is_deleted": task_state_id == 6,
        "hour": hour,
        "timezone_name": timezone_name,
        "source_chat_id": _str_at(source, 0),
        "created_timestamp": created_timestamp,
        "created_time": created_time,
        "updated_timestamp": updated_timestamp,
        "updated_time": updated_time,
        "metadata_field_count": len(metadata),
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


def _result_for_items(body: Any, index: int, item_parser: Callable[[Any], Any]) -> RPCParseResult:
    if not isinstance(body, list) or len(body) <= index or not isinstance(body[index], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    values = [item_parser(item) for item in body[index]]
    return RPCParseResult("success" if values else "empty", value=values)


def _conversation_page_parts(body: Any) -> tuple[str | None, list[Any]] | None:
    if (not isinstance(body, list) or len(body) < 3 or not isinstance(body[2], list)
            or (body[1] is not None and not isinstance(body[1], str))):
        return None
    return body[1] or None, body[2]


def parse_conversation_page(body: Any, **_: Any) -> RPCParseResult:
    parts = _conversation_page_parts(body)
    if parts is None:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    _token, entries = parts
    if any(not isinstance(item, list) or not item or not isinstance(item[0], str) or not item[0].strip()
           for item in entries):
        return RPCParseResult("changed_shape", raw_type="conversation_entry")
    return _result_for_items(body, 2, parse_conversation_metadata)


def parse_notebook_conversation_page(body: Any, **_: Any) -> RPCParseResult:
    # A fresh, empty Notebook returned an explicit [] for its filtered page.
    # That shape has not been verified for unfiltered account history.
    if isinstance(body, list) and not body:
        return RPCParseResult("empty", value=[])
    return parse_conversation_page(body)


def parse_remy_goals_page(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_remy_goal_entry)


def parse_notebook_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or len(body) <= 2 or not isinstance(body[2], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    notebooks = [parse_native_notebook(item) for item in body[2]]
    categories = [parse_notebook_category(item) for item in _list_at(body, 3)]
    return RPCParseResult(
        "success" if notebooks else "empty",
        value={"items": notebooks, "categories": categories},
    )


def parse_notebook_move(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None, None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or len(body) <= 1 or not isinstance(body[1], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    return RPCParseResult("success", value=parse_conversation_metadata(body[1]))


def _chat_control_metadata(entry: Any) -> dict[str, Any] | None:
    if (not isinstance(entry, list) or not entry or not isinstance(entry[0], str)
            or not entry[0].startswith("c_")):
        return None
    pinned = entry[2] if len(entry) > 2 else None
    if isinstance(pinned, int) and not isinstance(pinned, bool) and pinned in (0, 1):
        pinned = bool(pinned)
    return {
        "id": entry[0],
        "title": entry[1] if len(entry) > 1 and isinstance(entry[1], str) else None,
        "is_pinned": pinned if isinstance(pinned, bool) else None,
    }


def parse_chat_metadata_page(body: Any, **_: Any) -> RPCParseResult:
    parts = _conversation_page_parts(body)
    if parts is None:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    next_page_token, entries = parts
    items = [_chat_control_metadata(entry) for entry in entries]
    if any(item is None for item in items):
        return RPCParseResult("changed_shape", warnings=("chat_identity_unavailable",))
    return RPCParseResult("success" if items else "empty",
                          value={"items": items, "next_page_token": next_page_token})


def parse_conversation_update(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None, None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or len(body) < 2:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    metadata = _chat_control_metadata(body[1])
    if metadata is None:
        return RPCParseResult("changed_shape", warnings=("chat_identity_unavailable",))
    return RPCParseResult("success", value=metadata)


def parse_scheduled_registry(body: Any, *, max_chars: int = 500, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, lambda item: parse_scheduled_action_task_entry(item, max_chars))


def scheduled_entry_from_body(body: Any) -> Any:
    if not isinstance(body, list) or not body:
        return None
    first = body[0]
    if isinstance(first, list) and first and isinstance(first[0], str):
        return first
    if isinstance(first, str):
        return body
    return None


_scheduled_entry_from_body = scheduled_entry_from_body


def parse_scheduled_get(body: Any, *, max_chars: int = 500, expected_id: str | None = None, **_: Any) -> RPCParseResult:
    if body == []:
        return RPCParseResult("empty", value=None)
    entry = scheduled_entry_from_body(body)
    if entry is None:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    value = parse_scheduled_action_task_entry(entry, max_chars)
    warnings: tuple[str, ...] = ("returned_id_mismatch",) if expected_id and value.get("id") != expected_id else ()
    return RPCParseResult("success", value=value, warnings=warnings)


def parse_scheduled_create(body: Any, **_: Any) -> RPCParseResult:
    if body == []:
        return RPCParseResult("empty", value=None)
    candidate = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else body
    if not isinstance(candidate, list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    value = parse_scheduled_action_create_body(candidate)
    if not value.get("id"):
        return RPCParseResult("changed_shape", value=value, raw_type=type(body).__name__)
    return RPCParseResult("success", value=value)


def parse_public_links(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_public_link_entry)


def parse_usage_entries(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_usage_entry)


def parse_library_capabilities(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_library_capability)


def parse_tool_modes(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 1, parse_tool_mode_entry)


def _parse_list_or_empty(body: Any, *, empty_value: Any) -> RPCParseResult:
    if body in (None, [], ""):
        return RPCParseResult("empty", value=empty_value)
    if not isinstance(body, list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    return RPCParseResult("success", value=body)


def parse_opaque(body: Any, **_: Any) -> RPCParseResult:
    return _parse_list_or_empty(body, empty_value=body)


def parse_mutation_ack(body: Any, **_: Any) -> RPCParseResult:
    return _parse_list_or_empty(body, empty_value=None)


def _newest_model_turn(body: Any) -> tuple[list[Any], list[list[Any]]] | RPCParseResult | None:
    """Locate the newest turn with model candidates, validating body/turn/candidate list shapes."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    if _upstream_utils is None:
        return RPCParseResult("changed_shape", warnings=("research_parser_unavailable",))
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list) or not candidates:
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            if not isinstance(candidate, list):
                return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
        return turn, candidates
    return None


def parse_research_chat_progress(body: Any, **_: Any) -> RPCParseResult:
    """Recognize a live research document on the newest model turn only."""
    found = _newest_model_turn(body)
    if isinstance(found, RPCParseResult):
        return found
    if found is None:
        return RPCParseResult("empty", value=False)
    assert _upstream_utils is not None
    _turn, candidates = found
    for candidate in candidates:
        document = _upstream_utils.extract_deep_research_document(candidate)
        status = _nested(candidate, [8, 0])
        if status == 1 and document is not None and not str(document.get("content") or "").strip():
            return RPCParseResult("success", value=True)
    return RPCParseResult("empty", value=False)


def parse_research_chat_plan(body: Any, *, chat_id: str = "", **_: Any) -> RPCParseResult:
    """Read a completed plan from the selected candidate of the newest model turn."""
    if not isinstance(chat_id, str) or not chat_id.strip():
        return RPCParseResult("changed_shape", warnings=("chat_id_missing",))
    found = _newest_model_turn(body)
    if isinstance(found, RPCParseResult):
        return found
    if found is None:
        return RPCParseResult("empty", value=None)
    assert _upstream_utils is not None
    turn, candidates = found
    candidate = candidates[0]
    rid, rcid = _nested(turn, [0, 1]), _nested(candidate, [0])
    if not isinstance(rid, str) or not rid.strip() or not isinstance(rcid, str) or not rcid.strip():
        return RPCParseResult("changed_shape", warnings=("model_turn_identity_missing",))
    if _nested(candidate, [8, 0]) != 2:
        return RPCParseResult("empty", value=None)
    text = _nested(candidate, [1, 0])
    plan = _upstream_utils.extract_deep_research_plan(
        candidate, fallback_text=text if isinstance(text, str) else ""
    )
    if plan is None:
        from ..constants import is_research_refusal_reply

        document = _upstream_utils.extract_deep_research_document(candidate)
        if is_research_refusal_reply(text) and document is None:
            return RPCParseResult("rejected", value={"metadata": [chat_id, rid, rcid]})
        return RPCParseResult("empty", value=None)
    return RPCParseResult("success", value={"plan": plan, "metadata": [chat_id, rid, rcid]})


def _extract_candidate_music_cards(candidate: Any, *, rid: str = "") -> list[dict[str, str]] | RPCParseResult:
    """Extract Lyria ``87`` cards from one candidate's rich content block."""
    if not isinstance(candidate, list):
        return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
    rcid = _nested(candidate, [0])
    card_group = _nested(candidate, [12, 0])
    if card_group is None:
        return []
    if not isinstance(card_group, dict):
        return RPCParseResult("changed_shape", raw_type=type(card_group).__name__)
    cards = card_group.get("87", [])
    if not isinstance(cards, list):
        return RPCParseResult("changed_shape", raw_type=type(cards).__name__)
    media: list[dict[str, str]] = []
    for card in cards:
        title = _nested(card, [1, 2])
        url = _nested(card, [1, 7, 1])
        if not isinstance(url, str) or not url.strip():
            continue
        media.append(
            {
                "title": title if isinstance(title, str) else "[Media]",
                "url": url.strip(),
                "rid": rid if isinstance(rid, str) else "",
                "rcid": rcid if isinstance(rcid, str) else "",
            }
        )
    return media


def _select_exact_turn_candidate(
    body: Any,
    *,
    rid: str,
    rcid: str | None = None,
    strict_turn_chat_id: str | None = None,
    validate_all_turns: bool = True,
    require_nonempty_candidate_rows: bool = False,
    empty_on_missing_turn: bool = True,
    empty_on_missing_rcid: bool = True,
) -> tuple[list[Any], list[Any]] | RPCParseResult:
    """Select one unique turn/candidate pair from ``body[0]`` with configurable strictness."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list) or not isinstance(rid, str) or not rid:
        return RPCParseResult("changed_shape")
    matched_turns: list[list[Any]] = []
    for turn in body[0]:
        if validate_all_turns:
            if not isinstance(turn, list):
                return RPCParseResult("changed_shape")
            if strict_turn_chat_id is not None and (not turn or not isinstance(turn[0], list) or len(turn[0]) < 2):
                return RPCParseResult("changed_shape")
        if _nested(turn, [0, 1]) != rid:
            continue
        if strict_turn_chat_id is not None and _nested(turn, [0, 0]) != strict_turn_chat_id:
            return RPCParseResult("changed_shape")
        matched_turns.append(turn)
    if not matched_turns:
        return RPCParseResult("empty", value=None) if empty_on_missing_turn else RPCParseResult("changed_shape")
    if len(matched_turns) != 1:
        return RPCParseResult("changed_shape")
    candidates = _nested(matched_turns[0], [3, 0])
    if not isinstance(candidates, list):
        return RPCParseResult("changed_shape")
    if validate_all_turns and any(
        not isinstance(item, list) or (require_nonempty_candidate_rows and not item)
        for item in candidates
    ):
        return RPCParseResult("changed_shape")
    selected = [item for item in candidates if not rcid or _nested(item, [0]) == rcid]
    if not selected:
        return (
            RPCParseResult("empty", value=None)
            if (rcid and empty_on_missing_rcid)
            else RPCParseResult("changed_shape")
        )
    if len(selected) != 1 or not isinstance(selected[0], list):
        return RPCParseResult("changed_shape")
    return matched_turns[0], selected[0]


def parse_music_chat_turn_evidence(body: Any, *, rid: str, rcid: str) -> RPCParseResult:
    """Require one completed exact candidate before interpreting absent music cards."""
    if not rid or not rcid:
        return RPCParseResult("changed_shape")
    selected = _select_exact_turn_candidate(
        body,
        rid=rid,
        rcid=rcid,
        validate_all_turns=True,
        empty_on_missing_turn=False,
        empty_on_missing_rcid=False,
    )
    if isinstance(selected, RPCParseResult):
        return selected
    _turn, candidate = selected
    if _nested(candidate, [8, 0]) != 2:
        return RPCParseResult("changed_shape")
    rich = _nested(candidate, [12])
    if rich is not None and not isinstance(rich, list):
        return RPCParseResult("changed_shape")
    group = _nested(candidate, [12, 0])
    if group is None:
        return RPCParseResult("empty", value=[])
    if not isinstance(group, dict) or not isinstance(group.get("87", []), list):
        return RPCParseResult("changed_shape")
    if "73" in group:
        # This shape is observed with a technical failure notice. The caller
        # must independently match that notice before treating it as terminal.
        card = group["73"]
        if (isinstance(rich, list) and len(rich) == 1 and set(group) == {"8", "73"} and group["8"] == []
                and isinstance(card, list) and len(card) == 4 and card[0] is None
                and card[1] == "Generating your track" and card[2] is None
                and type(card[3]) is int and card[3] == 3):
            return RPCParseResult("rejected")
        return RPCParseResult("changed_shape")
    cards = group.get("87", [])
    if any(not isinstance(_nested(card, [1, 7, 1]), str) or not _nested(card, [1, 7, 1]).strip() for card in cards):
        return RPCParseResult("changed_shape")
    extracted = _extract_candidate_music_cards(candidate, rid=rid)
    if isinstance(extracted, RPCParseResult):
        return extracted
    return RPCParseResult("success" if extracted else "empty", value=extracted)


def parse_music_chat(body: Any, **_: Any) -> RPCParseResult:
    """Extract generated music cards from one read-back chat body."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    media: list[dict[str, str]] = []
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        rid = _nested(turn, [0, 1])
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list):
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            extracted = _extract_candidate_music_cards(candidate, rid=rid if isinstance(rid, str) else "")
            if isinstance(extracted, RPCParseResult):
                return extracted
            media.extend(extracted)
    return RPCParseResult("success" if media else "empty", value=media)


def _task_goal_metadata(entry: Any) -> dict[str, Any] | None:
    """Project only fields evidenced by the public RemyGoal schema."""
    if not isinstance(entry, list) or len(entry) < 14:
        return None
    identifier = entry[13]
    if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
        return None
    description = entry[1] if len(entry) > 1 else None
    status = entry[2] if len(entry) > 2 else None
    pinned = entry[19] if len(entry) > 19 else None
    if description is not None and not isinstance(description, str):
        return None
    if status is not None and (type(status) is not int or status < 0):
        return None
    if type(pinned) is int and pinned in {0, 1}:
        pinned = bool(pinned)
    if pinned is not None and type(pinned) is not bool:
        return None
    return {
        "chat_id": identifier,
        "description": description,
        "upstream_status": status,
        "is_pinned": pinned,
        "created_at": _task_timestamp(_nested(entry, [16, 0])),
        "updated_at": _task_timestamp(_nested(entry, [17, 0])),
    }


def _task_timestamp(value: Any) -> str | None:
    if type(value) not in {int, float}:
        return None
    try:
        return _format_timestamp(value) or None
    except (ValueError, OverflowError, OSError):
        return None


def parse_task_goal(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list):
        return RPCParseResult("changed_shape")
    if not body or body[0] is None:
        return RPCParseResult("empty", value=None)
    goal = _task_goal_metadata(body[0])
    if goal is None or not is_valid_remote_chat_id(goal["chat_id"]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=goal)


def parse_task_goal_page(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    token = body[1] if len(body) > 1 else None
    if token is not None and not isinstance(token, str):
        return RPCParseResult("changed_shape")
    goals = [_task_goal_metadata(entry) for entry in body[0]]
    if any(goal is None for goal in goals):
        return RPCParseResult("changed_shape")
    goals_with_metadata = [goal for goal in goals if goal is not None]
    if not _has_unique_values([goal["chat_id"] for goal in goals_with_metadata]) or (token and not goals_with_metadata):
        return RPCParseResult("changed_shape")
    items = [goal for goal in goals_with_metadata if is_valid_remote_chat_id(goal["chat_id"])]
    return RPCParseResult(
        "success" if goals_with_metadata else "empty",
        value={
            "items": items,
            "next_page_token": token or None,
            "unaddressable_count": len(goals_with_metadata) - len(items),
        },
    )


def parse_task_schedule_refs(body: Any, **_: Any) -> RPCParseResult:
    goal = parse_task_goal(body)
    if not goal.ok or goal.value is None:
        return goal
    rows = body[1] if len(body) > 1 and body[1] is not None else []
    if not isinstance(rows, list):
        return RPCParseResult("changed_shape")
    ids: list[str] = []
    for row in rows:
        parsed = parse_remy_schedule_object(row)
        if not parsed.ok:
            return RPCParseResult("changed_shape")
        associated = parsed.value["conversation_id"]
        if associated and associated != goal.value["chat_id"]:
            return RPCParseResult("changed_shape")
        ids.append(parsed.value["schedule_id"])
    if not _has_unique_values(ids):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value={"chat_id": goal.value["chat_id"], "schedule_ids": ids})


def _task_progress_turn(turn: Any) -> dict[str, Any] | None:
    if not isinstance(turn, list) or len(turn) < 4:
        return None
    metadata = turn[0]
    if (not isinstance(metadata, list) or len(metadata) < 2 or not isinstance(metadata[0], str)
            or not metadata[0].startswith("c_") or not isinstance(metadata[1], str) or not metadata[1].startswith("r_")):
        return None
    response = turn[3]
    if not isinstance(response, list) or not response or not isinstance(response[0], list):
        return None
    candidates = response[0]
    ids = []
    for candidate in candidates:
        if not isinstance(candidate, list) or not candidate or not isinstance(candidate[0], str) or not candidate[0].startswith("rc_"):
            return None
        ids.append(candidate[0])
    if not _has_unique_values(ids):
        return None
    return {"chat_id": metadata[0], "response_id": metadata[1], "candidates": candidates}


def parse_task_progress_turn(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or not body:
        return RPCParseResult("changed_shape")
    turn = _task_progress_turn(body[0])
    return RPCParseResult("success", value=turn) if turn is not None else RPCParseResult("changed_shape")


def parse_task_progress_turn_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    items = [_task_progress_turn(turn) for turn in body[0]]
    if any(item is None for item in items):
        return RPCParseResult("changed_shape")
    if not _has_unique_values([item["response_id"] for item in items if item is not None]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)


def parse_task_browser_credentials(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list) or len(body[0]) > 32:
        return RPCParseResult("changed_shape")
    for server in body[0]:
        if (not isinstance(server, list) or not server or len(server) > 3 or not isinstance(server[0], list)
                or not server[0] or len(server[0]) > 32
                or any(not isinstance(url, str) or len(url) > 2048 or not url.startswith(("stun:", "stuns:", "turn:", "turns:")) for url in server[0])
                or any(value is not None and (not isinstance(value, str) or len(value) > 16384) for value in server[1:])):
            return RPCParseResult("changed_shape")
    return RPCParseResult("success" if body[0] else "empty", value=body[0])


def parse_task_browser_answer(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None]:
        return RPCParseResult("empty", value=None)
    if (not isinstance(body, list) or len(body) < 3 or not isinstance(body[0], str)
            or not body[0].startswith("v=0") or len(body[0]) > 262144 or body[1] != "answer"
            or not isinstance(body[2], str) or not body[2] or len(body[2]) > 8192):
        return RPCParseResult("changed_shape")
    candidates = body[3] if len(body) > 3 and body[3] is not None else []
    if not isinstance(candidates, list) or len(candidates) > 256:
        return RPCParseResult("changed_shape")
    for row in candidates:
        if (not isinstance(row, list) or not row or not isinstance(row[0], str) or len(row[0]) > 8192
                or (len(row) > 2 and row[2] is not None and not isinstance(row[2], str))
                or (len(row) > 3 and row[3] is not None and (type(row[3]) is not int or not 0 <= row[3] <= 128))):
            return RPCParseResult("changed_shape")
    return RPCParseResult("success", value={"sdp": body[0], "type": body[1], "session_id": body[2], "candidates": candidates})


def parse_notebooklm_picker(body: Any, **_: Any) -> RPCParseResult:
    """Validate the observed persisted-query envelope without hiding GraphQL errors."""
    if isinstance(body, list):
        if len(body) != 1 or not isinstance(body[0], dict) or body[0].get("path") != []:
            return RPCParseResult("changed_shape")
        body = body[0]
    if not isinstance(body, dict):
        return RPCParseResult("changed_shape")
    if body.get("errors"):
        return RPCParseResult("rejected")
    try:
        viewer = body["data"]["viewer"]
        if viewer.get("errors") or viewer["rpcs"].get("errors"):
            return RPCParseResult("rejected")
        entries = viewer["rpcs"]["listNotebooks"]["notebooks"]
    except (KeyError, TypeError, AttributeError):
        return RPCParseResult("changed_shape")
    if not isinstance(entries, list):
        return RPCParseResult("changed_shape")
    items = []
    for entry in entries:
        if not isinstance(entry, dict):
            return RPCParseResult("changed_shape")
        identifier, title = entry.get("id"), entry.get("displayName")
        count, created = entry.get("sourceCount"), entry.get("createTime")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
            return RPCParseResult("changed_shape")
        if not isinstance(title, str) or (created is not None and not isinstance(created, str)):
            return RPCParseResult("changed_shape")
        if count is not None:
            if type(count) is int:
                if count < 0:
                    return RPCParseResult("changed_shape")
            elif type(count) is not float or count < 0 or not count.is_integer():
                return RPCParseResult("changed_shape")
        items.append({
            "notebook_id": identifier,
            "title": title,
            "source_count": int(count) if count is not None else None,
            "created_at": created,
        })
    if not _has_unique_values([item["notebook_id"] for item in items]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)


def parse_notebooklm_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    items = []
    for entry in body[0]:
        if not isinstance(entry, list) or len(entry) < 2:
            return RPCParseResult("changed_shape")
        identifier, title = entry[:2]
        count = entry[3] if len(entry) > 3 else None
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
            return RPCParseResult("changed_shape")
        if not isinstance(title, str) or (count is not None and (type(count) is not int or count < 0)):
            return RPCParseResult("changed_shape")
        items.append({
            "notebook_id": identifier,
            "title": title,
            "source_count": count,
            "created_at": _task_timestamp(_nested(entry, [2, 0])),
        })
    if not _has_unique_values([item["notebook_id"] for item in items]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)


def _evaluate_workflow_candidate(candidate: list[Any], *, chat_id: str, rid: str) -> RPCParseResult:
    candidate_id, text, state = _nested(candidate, [0]), _nested(candidate, [1, 0]), _nested(candidate, [8, 0])
    if not isinstance(candidate_id, str) or not candidate_id or (text is not None and not isinstance(text, str)):
        return RPCParseResult("changed_shape")
    complete = type(state) is int and state == 2 and isinstance(text, str) and bool(text.strip())
    # A completed message can be a confirmation card, not the Task's final
    # answer. This marker was observed on the native Remy confirmation card.
    input_required = complete and isinstance(text, str) and "googleusercontent.com/action_card_content/" in text
    confirmation: dict[str, Any] = {"input_options": []}
    card = native_confirmation_card(candidate)
    if isinstance(card, list):
        input_required = complete
        if complete:
            confirmation = parse_confirmation_replies(
                card, chat_id=chat_id, response_id=rid, candidate_id=candidate_id,
            )
    setup = parse_app_setup_card(candidate)
    if setup["setup_card_present"]:
        # App connection and OAuth have their own native UI flow. Never turn
        # these cards into final answers or userQuery approval options.
        input_required = False
        confirmation = {"input_options": []}
    completed_answer = complete and not input_required and not setup["setup_card_present"]
    return RPCParseResult(
        "success",
        value={
            "chat_id": chat_id,
            "rid": rid,
            "rcid": candidate_id,
            "completed": completed_answer,
            "text": text if completed_answer else None,
            "input_required": input_required,
            **confirmation,
            **setup,
            "input_prompt": text if input_required else None,
        },
    )


def parse_workflow_turn(
    body: Any, *, chat_id: str = "", rid: str = "", rcid: str | None = None, **_: Any,
) -> RPCParseResult:
    """Read one explicit reply; missing identity or alternative candidates are not completion."""
    if not isinstance(chat_id, str) or not chat_id.startswith("c_") or not isinstance(rid, str) or not rid:
        return RPCParseResult("changed_shape")
    selected = _select_exact_turn_candidate(
        body,
        rid=rid,
        rcid=rcid,
        validate_all_turns=False,
        empty_on_missing_turn=True,
        empty_on_missing_rcid=True,
    )
    if isinstance(selected, RPCParseResult):
        return selected
    _turn, candidate = selected
    return _evaluate_workflow_candidate(candidate, chat_id=chat_id, rid=rid)


def parse_completed_empty_media_turn(
    body: Any, *, chat_id: str, rid: str, rcid: str, text: str, reject_code: int | None = None,
) -> RPCParseResult:
    """Prove one exact completed reply has only empty rich-content containers."""
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, reject_code=reject_code)


def parse_completed_music_failure_turn(
    body: Any, *, chat_id: str, rid: str, rcid: str, text: str, reject_code: int | None = None,
) -> RPCParseResult:
    """Prove the observed technical music failure card accompanies known NoTool text."""
    from ..constants import is_music_tool_unavailable_reply

    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if not is_music_tool_unavailable_reply(text):
        return RPCParseResult("changed_shape")
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, music_error_card=True)


def _is_empty_rich_container(item: Any) -> bool:
    return item is None or isinstance(item, list) and all(_is_empty_rich_container(child) for child in item)


def _contains_media_locator(item: Any) -> bool:
    if isinstance(item, str):
        lower = item.lower()
        return any(prefix in lower for prefix in ("https://", "http://", "blob:", "data:"))
    if isinstance(item, (list, tuple)):
        return any(_contains_media_locator(child) for child in item)
    if isinstance(item, dict):
        return any(_contains_media_locator(child) for child in item.values())
    return False


def _parse_completed_media_turn(
    body: Any,
    *,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
    reject_code: int | None = None,
    music_error_card: bool = False,
) -> RPCParseResult:
    """Share exact completion/identity/URI guards without widening the empty-media proof."""
    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if not is_valid_remote_chat_id(chat_id) or not rid or not rcid or not isinstance(text, str) or not text.strip():
        return RPCParseResult("changed_shape")
    selected = _select_exact_turn_candidate(
        body,
        rid=rid,
        rcid=rcid,
        strict_turn_chat_id=chat_id,
        validate_all_turns=True,
        require_nonempty_candidate_rows=True,
        empty_on_missing_turn=True,
        empty_on_missing_rcid=True,
    )
    if isinstance(selected, RPCParseResult):
        return RPCParseResult(selected.status)
    _turn, candidate = selected
    if len(candidate) <= 12:
        return RPCParseResult("changed_shape")
    observed = _evaluate_workflow_candidate(candidate, chat_id=chat_id, rid=rid)
    value = observed.value
    if (not observed.ok or not isinstance(value, dict) or value.get("completed") is not True
            or value.get("text") != text or type(_nested(candidate, [8, 0])) is not int):
        return RPCParseResult("changed_shape")
    rich_verified = (
        parse_music_chat_turn_evidence(body, rid=rid, rcid=rcid).status == "rejected"
        if music_error_card
        else _is_empty_rich_container(candidate[12])
    )
    if not rich_verified or _contains_media_locator(candidate):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=value)



def parse_managed_skills_list(body: Any, **_: Any) -> RPCParseResult:
    from .managed_skills import parse_list

    return parse_list(body)


def parse_managed_skills_get(
    body: Any, *, skill_id: str = "", include_instructions: bool = False, **_: Any,
) -> RPCParseResult:
    from .managed_skills import parse_get

    return parse_get(body, skill_id=skill_id, include_instructions=include_instructions)


def parse_managed_skills_saved(body: Any, **_: Any) -> RPCParseResult:
    if body in (None, []):
        return RPCParseResult("empty")
    if (not isinstance(body, list) or not body or not isinstance(body[0], str)
            or not body[0].strip() or len(body[0]) > 256):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=body[0])


def parse_notebook_admin_created(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_created

    return parse_created(body, **arguments)


def parse_notebook_admin_project(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_project

    return parse_project(body, **arguments)


def parse_notebook_admin_source_created(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_source_created

    return parse_source_created(body, **arguments)


def parse_custom_gems(body: Any, *, include_instructions_for: str | None = None, **_: Any) -> RPCParseResult:
    """Parse one complete custom-Gem catalog; missing field 3 is not an empty list."""
    if not isinstance(body, list) or len(body) < 3 or not isinstance(body[2], list):
        return RPCParseResult("changed_shape")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in body[2]:
        if (not isinstance(entry, list) or len(entry) < 3 or not isinstance(entry[0], str)
                or not entry[0].strip() or entry[0] in seen or not isinstance(entry[1], list)
                or len(entry[1]) < 2 or not isinstance(entry[1][0], str)
                or (entry[1][1] is not None and not isinstance(entry[1][1], str))):
            return RPCParseResult("changed_shape")
        seen.add(entry[0])
        item = {"id": entry[0], "name": entry[1][0], "description": entry[1][1] or ""}
        if entry[0] == include_instructions_for:
            prompt = entry[2]
            if not isinstance(prompt, list) or not prompt or not isinstance(prompt[0], str):
                return RPCParseResult("changed_shape")
            item["instructions"] = prompt[0]
        items.append(item)
    return RPCParseResult("success" if items else "empty", value=items)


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


@dataclass(frozen=True, slots=True)
class CandidateSourceEvidence:
    """Source record with transient text-span evidence, never serialized to callers."""

    url: str
    title: str | None
    snippet: str
    spans: tuple[tuple[int, int], ...]


def attribution_matches_answer(evidence: CandidateSourceEvidence, answer: str) -> bool:
    """Check every observed span against the answer in code points or UTF-16 units."""
    if not evidence.snippet or not evidence.spans or not isinstance(answer, str):
        return False
    encoded = answer.encode("utf-16-le")
    for start, end in evidence.spans:
        codepoint_match = 0 <= start <= end <= len(answer) and answer[start:end] == evidence.snippet
        utf16_match = False
        if 0 <= start <= end <= len(encoded) // 2:
            try:
                utf16_match = encoded[start * 2 : end * 2].decode("utf-16-le") == evidence.snippet
            except UnicodeDecodeError:
                pass
        if not (codepoint_match or utf16_match):
            return False
    return True


def parse_candidate_attribution_sources(candidate: Any) -> tuple[CandidateSourceEvidence, ...]:
    """Extract only source records linked to the observed candidate attribution block."""
    from urllib.parse import urlsplit

    groups = _nested(candidate, [2, 1])
    if not isinstance(groups, list):
        return ()
    found: list[CandidateSourceEvidence] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 3:
            continue
        snippet, records = group[0], group[2]
        if not isinstance(snippet, list) or not snippet or not isinstance(snippet[0], str):
            continue
        if not snippet[0].strip() or not isinstance(records, list):
            continue
        raw_spans = snippet[3] if len(snippet) > 3 else None
        spans: tuple[tuple[int, int], ...] = ()
        if isinstance(raw_spans, list) and raw_spans and all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(value, int) and not isinstance(value, bool) for value in pair)
            for pair in raw_spans
        ):
            spans = tuple((pair[0], pair[1]) for pair in raw_spans)
        for record in records:
            if not isinstance(record, list) or len(record) < 5:
                continue
            url, title, favicon, _, associations = record[:5]
            if not isinstance(url, str) or not isinstance(title, str):
                continue
            if not isinstance(favicon, str) or not isinstance(associations, list):
                continue
            if snippet not in associations:
                continue
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
                continue
            if parsed.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".ico")):
                continue
            if "favicon" in parsed.path.lower() or url in seen:
                continue
            seen.add(url)
            found.append(CandidateSourceEvidence(url, title.strip() or None, snippet[0], spans))
    return tuple(found)
