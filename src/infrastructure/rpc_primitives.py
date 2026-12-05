"""Shared JSPB, envelope, and candidate-selection primitives for Gemini Web RPC parsers."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import sys
from typing import Any, Callable, Literal

from .response_fields import format_timestamp as _format_timestamp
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


def resolve_upstream_utils() -> Any:
    """Return active ``gemini_webapi.utils``, honoring ``rpc_parsers._upstream_utils`` monkeypatches."""
    facade = sys.modules.get("src.infrastructure.rpc_parsers")
    if facade is not None and "_upstream_utils" in facade.__dict__:
        return facade.__dict__["_upstream_utils"]
    return _upstream_utils


def _nested(value: Any, path: list[int]) -> Any:
    utils = resolve_upstream_utils()
    if utils is not None:
        return utils.get_nested_value(value, path)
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


def _task_timestamp(value: Any) -> str | None:
    if type(value) not in {int, float}:
        return None
    try:
        return _format_timestamp(value) or None
    except (ValueError, OverflowError, OSError):
        return None


def _has_unique_values(values: list[Any]) -> bool:
    return len(set(values)) == len(values)


def _truncate(value: object, max_chars: int) -> str:
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


def _extract_parts(response_text: str) -> list[Any]:
    utils = resolve_upstream_utils()
    if utils is not None:
        return list(utils.extract_json_from_response(response_text))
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


def _result_for_items(body: Any, index: int, item_parser: Callable[[Any], Any]) -> RPCParseResult:
    if not isinstance(body, list) or len(body) <= index or not isinstance(body[index], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    values = [item_parser(item) for item in body[index]]
    return RPCParseResult("success" if values else "empty", value=values)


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


def _evaluate_workflow_candidate(candidate: list[Any], *, chat_id: str, rid: str) -> RPCParseResult:
    candidate_id, text, state = _nested(candidate, [0]), _nested(candidate, [1, 0]), _nested(candidate, [8, 0])
    if not isinstance(candidate_id, str) or not candidate_id or (text is not None and not isinstance(text, str)):
        return RPCParseResult("changed_shape")
    complete = type(state) is int and state == 2 and isinstance(text, str) and bool(text.strip())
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
