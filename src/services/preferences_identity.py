"""Pure identity, attribute, merge, and desired-state helpers for PreferencesService."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from typing import Any

from ..domain.preferences import PermissionRecord

STATE_ALWAYS_ALLOW = 1
STATE_ALWAYS_ASK = 2
_STATE_NAMES = {1: "always_allow", 2: "always_ask"}
_BROWSER_TOOL_FUNCTION = ("web_browser_agent", "actuate")
BROWSER_ATTRIBUTE_INDEX = 9
ATTR_REMY_CHOICE_ID = "remy_choice_id"
ATTR_USER_CONSENT_STATE = "user_consent_state"
CHOICE_REMOTE_ONLY = "vm"
CHOICE_AUTOMATIC_PREFIX = "local_chrome:"
CHOICE_AUTOMATIC_CANONICAL = "local_chrome:"
MIN_LIMIT, MAX_LIMIT, DEFAULT_LIMIT = 1, 50, 20
MIN_OFFSET, MAX_OFFSET, MAX_LABEL = 0, 1000, 160
_HEX64 = frozenset("0123456789abcdef")
_BROWSER_MODES = frozenset({"automatic", "remote_only"})
_PERMISSIONS = frozenset({"always_ask", "always_allow"})
_SETTING_EVIDENCE = {"behavior_verified": False, "verification_scope": "stored_preference"}
_Records = tuple[PermissionRecord, ...]


class _PreferencesIdentityMixin:
    """Pure comparison, hashing, catalog-merge, and desired-state logic."""

    @staticmethod
    def _opaque_handle(account_key: str, native_permission_id: list[Any]) -> str:
        material = account_key + "|" + json.dumps(native_permission_id, default=str, sort_keys=True)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _revision(account_key: str, record: PermissionRecord) -> str:
        identity = [
            record.native_permission_id,
            record.grant_id,
            record.scope,
            record.context,
            record.state,
            record.native_grant_identity,
            record.source,
        ]
        material = account_key + "|" + json.dumps(identity, default=str, sort_keys=True)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _is_opaque64(value: Any) -> bool:
        return isinstance(value, str) and len(value) == 64 and all(char in _HEX64 for char in value)

    @staticmethod
    def _valid_limit(value: Any) -> bool:
        return type(value) is int and MIN_LIMIT <= value <= MAX_LIMIT

    @staticmethod
    def _valid_offset(value: Any) -> bool:
        return type(value) is int and MIN_OFFSET <= value <= MAX_OFFSET

    @staticmethod
    def _state_name(state: int) -> str:
        return _STATE_NAMES.get(state, str(state)) if type(state) is int else "unknown"

    @staticmethod
    def _is_global(record: PermissionRecord) -> bool:
        return (
            record.context is None
            and type(record.scope) is int
            and (
                (record.source == "stored" and record.scope == 2)
                or (record.source == "catalog" and record.scope in (0, 2))
            )
        )

    @classmethod
    def _records_differ(cls, a: PermissionRecord, b: PermissionRecord) -> bool:
        return a != b or cls._revision("", a) != cls._revision("", b)

    @classmethod
    def _same_native(cls, a: list[Any], b: list[Any]) -> bool:
        return cls._opaque_handle("", a) == cls._opaque_handle("", b)

    @classmethod
    def _native_without_derived_ask_marker(cls, record: PermissionRecord) -> list[Any]:
        native = record.native_permission_id
        if type(record.state) is not int or record.state != STATE_ALWAYS_ASK or len(native) <= BROWSER_ATTRIBUTE_INDEX:
            return native
        attributes = native[BROWSER_ATTRIBUTE_INDEX]
        if not isinstance(attributes, list):
            return native
        consent = [
            index
            for index, pair in enumerate(attributes)
            if isinstance(pair, list) and pair and pair[0] == ATTR_USER_CONSENT_STATE
        ]
        if len(consent) != 1 or attributes[consent[0]] != [ATTR_USER_CONSENT_STATE, "always_ask"]:
            return native
        normalized = deepcopy(native)
        normalized[BROWSER_ATTRIBUTE_INDEX] = attributes[: consent[0]] + attributes[consent[0] + 1 :]
        return normalized

    @classmethod
    def _same_readback_identity(cls, desired: PermissionRecord, observed: PermissionRecord) -> bool:
        if cls._same_native(desired.native_permission_id, observed.native_permission_id):
            return True
        if (
            type(desired.state) is not int
            or desired.state != STATE_ALWAYS_ASK
            or len(desired.native_permission_id) <= BROWSER_ATTRIBUTE_INDEX
        ):
            return False
        wanted = desired.native_permission_id[BROWSER_ATTRIBUTE_INDEX]
        if not isinstance(wanted, list):
            return False
        if any(isinstance(pair, list) and pair and pair[0] == ATTR_USER_CONSENT_STATE for pair in wanted):
            return False
        return cls._same_native(desired.native_permission_id, cls._native_without_derived_ask_marker(observed))

    @staticmethod
    def _is_browser_record(record: PermissionRecord) -> bool:
        return (record.tool_name, record.function_name) == _BROWSER_TOOL_FUNCTION

    @staticmethod
    def _browser_attributes(native_permission_id: list[Any]) -> tuple[tuple[str, str], ...]:
        raw = native_permission_id[BROWSER_ATTRIBUTE_INDEX] if len(native_permission_id) > BROWSER_ATTRIBUTE_INDEX else None
        if not isinstance(raw, list):
            return ()
        return tuple(
            (pair[0], pair[1])
            for pair in raw
            if isinstance(pair, list) and len(pair) >= 2 and isinstance(pair[0], str) and isinstance(pair[1], str)
        )

    @staticmethod
    def _get_attr_value(attributes: tuple[tuple[str, str], ...], key: str) -> str | None:
        return next((value for name, value in attributes if name == key), None)

    @staticmethod
    def _has_duplicate_attr(attributes: tuple[tuple[str, str], ...], key: str) -> bool:
        return sum(name == key for name, _ in attributes) > 1

    @classmethod
    def _browser_mode(cls, attributes: tuple[tuple[str, str], ...]) -> str | None:
        value = cls._get_attr_value(attributes, ATTR_REMY_CHOICE_ID)
        if value is None:
            return None
        if value == CHOICE_REMOTE_ONLY:
            return "remote_only"
        return "automatic" if value.startswith(CHOICE_AUTOMATIC_PREFIX) else "unknown"

    @classmethod
    def _effective_permission(cls, record: PermissionRecord) -> str:
        if type(record.state) is not int or record.state not in _STATE_NAMES:
            return "unknown"
        attributes = cls._browser_attributes(record.native_permission_id)
        if record.state == STATE_ALWAYS_ALLOW and cls._get_attr_value(attributes, ATTR_USER_CONSENT_STATE) != "always_ask":
            return "always_allow"
        return "always_ask"

    @staticmethod
    def _truncate_label(label: str) -> str:
        return label if len(label) <= MAX_LABEL else label[: MAX_LABEL - 1] + "…"

    @classmethod
    def _merge(cls, stored: _Records, catalog: _Records) -> _Records | None:
        """Stored overrides match exact catalog identities before a known ask alias."""
        layers: list[dict[str, PermissionRecord]] = []
        for records in (catalog, stored):
            layer: dict[str, PermissionRecord] = {}
            grants: set[str] = set()
            aliases: set[str] = set()
            for record in records:
                key = json.dumps(record.native_permission_id, default=str, sort_keys=True)
                alias = json.dumps(cls._native_without_derived_ask_marker(record), default=str, sort_keys=True)
                if key in layer or alias in aliases or (record.grant_id and record.grant_id in grants):
                    return None
                layer[key] = record
                aliases.add(alias)
                if record.grant_id:
                    grants.add(record.grant_id)
            layers.append(layer)
        defaults, overrides = layers
        for key, record in overrides.items():
            matched = key
            if matched not in defaults:
                matched = json.dumps(cls._native_without_derived_ask_marker(record), default=str, sort_keys=True)
            default = defaults.get(matched)
            if default is not None and (not cls._is_global(default) or not cls._is_global(record)):
                return None
            if default is not None:
                del defaults[matched]
        return tuple({**defaults, **overrides}.values())

    @classmethod
    def _desired_preference(cls, record: PermissionRecord, browser: str | None, permission: str | None) -> PermissionRecord:
        native = deepcopy(record.native_permission_id)
        raw = native[9] if len(native) > 9 and native[9] is not None else []
        if not isinstance(raw, list) or any(
            not isinstance(pair, list) or len(pair) < 2 or not all(isinstance(value, str) for value in pair[:2])
            for pair in raw
        ):
            raise ValueError("Invalid preference attributes.")
        if sum(pair[0] == ATTR_USER_CONSENT_STATE for pair in raw) > 1:
            raise ValueError("Ambiguous consent attributes.")
        choice = CHOICE_REMOTE_ONLY if browser == "remote_only" else CHOICE_AUTOMATIC_CANONICAL
        current = cls._get_attr_value(record.attributes, ATTR_REMY_CHOICE_ID)
        if browser == "automatic" and current is not None and current.startswith(CHOICE_AUTOMATIC_PREFIX):
            choice = current
        patched: list[Any] = []
        found = False
        for original in raw:
            pair = deepcopy(original)
            if pair[0] == ATTR_REMY_CHOICE_ID and browser is not None:
                pair[1], found = choice, True
            if pair[0] == ATTR_USER_CONSENT_STATE and pair[1] == "always_ask" and permission == "always_allow":
                if len(pair) != 2:
                    raise ValueError("Unknown browser consent metadata cannot be discarded.")
                continue
            patched.append(pair)
        if browser is not None and not found:
            patched.append([ATTR_REMY_CHOICE_ID, choice])
        if patched != raw:
            native.extend([None] * max(0, 10 - len(native)))
            native[9] = patched
        state = record.state if permission is None else (1 if permission == "always_allow" else 2)
        if type(state) is not int or state not in (1, 2):
            raise ValueError("An explicit known permission is needed for an unknown browser state.")
        return replace(record, native_permission_id=native, state=state)
