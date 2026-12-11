"""Task, Remy goal, scheduled action, conversation, notebook, skills, and Gems RPC parsers."""

from __future__ import annotations

from typing import Any

from ..domain.conversations import is_valid_remote_chat_id
from .remy_schedule_parsers import parse_remy_schedule_object
from .rpc_primitives import (
    RPCParseResult,
    _bool_at,
    _has_unique_values,
    _jspb_timestamp_pair,
    _list_at,
    _nested,
    _result_for_items,
    _str_at,
    _task_timestamp,
    _truncate,
)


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
    result: dict[str, Any] = {"chat_id": metadata[0], "response_id": metadata[1], "candidates": candidates}
    turn_meta = turn[2]
    if isinstance(turn_meta, list) and len(turn_meta) > 4 and isinstance(turn_meta[4], str) and turn_meta[4].strip():
        result["model_id"] = turn_meta[4].strip()
    return result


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
