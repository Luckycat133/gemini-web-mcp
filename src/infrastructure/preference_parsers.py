"""Pure JSPB parsers for Gemini Web app-permission and preference payloads."""

from __future__ import annotations

from copy import deepcopy
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .rpc_parsers import RPCParseResult


def _result(status: str, value: Any = None, *, warnings: tuple[str, ...] = ()) -> RPCParseResult:
    from .rpc_parsers import RPCParseResult

    return RPCParseResult(status, value=value, warnings=warnings)  # type: ignore[arg-type]


def _permission_record(raw: Any, *, source: str = "stored") -> dict[str, Any] | None:
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], list):
        return None
    native_id = raw[0]
    handle = native_id[0] if native_id else None
    if handle is not None and (not isinstance(handle, list) or len(handle) < 2
                               or any(not isinstance(value, str) for value in handle[:2])):
        return None
    attributes = native_id[9] if len(native_id) > 9 else None
    if attributes is not None and (not isinstance(attributes, list) or any(
            not isinstance(entry, list) or len(entry) < 2
            or not isinstance(entry[0], str) or not isinstance(entry[1], str) for entry in attributes)):
        return None
    native_grant = raw[1] if len(raw) > 1 and raw[1] is not None else []
    if not isinstance(native_grant, list):
        return None
    grant_id = native_grant[0] if native_grant and native_grant[0] is not None else ""
    scope = native_grant[1] if len(native_grant) > 1 and native_grant[1] is not None else 0
    if not isinstance(grant_id, str) or type(scope) is not int:
        return None
    if not grant_id and (not isinstance(handle, list) or not all(value.strip() for value in handle[:2])):
        return None
    context = raw[2] if len(raw) > 2 else None
    if context is not None and not isinstance(context, list):
        return None
    metadata = raw[4] if len(raw) > 4 and raw[4] is not None else []
    if not isinstance(metadata, list):
        return None
    label = metadata[3] if len(metadata) > 3 and metadata[3] is not None else ""
    category = metadata[4] if len(metadata) > 4 else None
    state = raw[5] if len(raw) > 5 and raw[5] is not None else 0
    if not isinstance(label, str) or (category is not None and type(category) is not int) or type(state) is not int:
        return None
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        return None
    return {
        "native_permission_id": deepcopy(native_id),
        "grant_id": grant_id,
        "scope": scope,
        "context": deepcopy(context),
        "state": state,
        "label": label,
        "category": category,
        "native_grant_identity": deepcopy(native_grant),
        "source": source,
    }


def _unique_permissions(records: list[dict[str, Any]]) -> bool:
    grants: set[str] = set()
    identities: set[str] = set()
    for record in records:
        grant = record["grant_id"]
        identity = json.dumps(
            [record["native_permission_id"], record["scope"], record["context"]],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if (grant and grant in grants) or identity in identities:
            return False
        if grant:
            grants.add(grant)
        identities.add(identity)
    return True


def parse_preference_list(body: Any, **_: Any) -> RPCParseResult:
    """One observed ListPermissions response; no inferred pagination completion."""
    # Live metadata has an empty string after the permission rows. Nonempty
    # trailing data remains unknown; it is not a proved pagination contract.
    if not isinstance(body, list) or any(value is not None and value != "" for value in body[1:]):
        return _result("changed_shape")
    entries = body[0] if body and body[0] is not None else []
    if not isinstance(entries, list):
        return _result("changed_shape")
    records: list[dict[str, Any]] = []
    for entry in entries:
        record = _permission_record(entry)
        if record is None:
            return _result("changed_shape")
        records.append(record)
    if not _unique_permissions(records):
        return _result("changed_shape", warnings=("ambiguous_permission_identity",))
    return _result("success" if records else "empty", value=records)


def parse_preference_update(body: Any, **_: Any) -> RPCParseResult:
    """A mutation reply is accepted metadata, never read-back verification."""
    if not isinstance(body, list) or any(value is not None for value in body[1:]):
        return _result("changed_shape")
    if not body or body[0] is None:
        return _result("empty")
    record = _permission_record(body[0])
    return _result("success", value=record) if record is not None else _result("changed_shape")


def parse_preference_catalog(body: Any, **_: Any) -> RPCParseResult:
    """Only native returned actions, recursively through App field18/field23."""
    if not isinstance(body, list):
        return _result("changed_shape")
    apps = body[0] if body and body[0] is not None else []
    if not isinstance(apps, list):
        return _result("changed_shape")
    if not apps and any(value is not None for value in body[1:]):
        return _result("changed_shape")
    records: list[dict[str, Any]] = []

    def collect(app: Any, depth: int) -> bool:
        if (depth > 32 or not isinstance(app, list) or not app
                or not isinstance(app[0], str) or not app[0].strip()):
            return False
        children = app[17] if len(app) > 17 and app[17] is not None else []
        permissions = app[22] if len(app) > 22 and app[22] is not None else []
        if not isinstance(children, list) or not isinstance(permissions, list):
            return False
        for permission in permissions:
            record = _permission_record(permission, source="catalog")
            if record is None:
                return False
            records.append(record)
        return all(collect(child, depth + 1) for child in children)

    if not all(collect(app, 0) for app in apps) or not _unique_permissions(records):
        return _result("changed_shape")
    return _result("success" if records else "empty", value=records)
