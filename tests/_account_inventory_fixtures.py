"""Local synthetic, registered wire envelopes for legacy account adapter tests."""

import json
from types import SimpleNamespace

from gemini_web_core.infrastructure.rpc_contracts import get_contract


def account_wire(key, body, *, reject=None, status=200):
    rpc = get_contract(key).rpc_id
    return SimpleNamespace(status_code=status, text=json.dumps([
        ["wrb.fr", rpc, json.dumps(body), None, None, [reject] if reject is not None else None, "generic"]
    ]))


def account_wire_text(key, body, *, reject=None):
    return account_wire(key, body, reject=reject).text


def scheduled_rows(entries):
    """Encode the existing core registry fixture, never mocked parsed identity."""
    result = []
    for entry in entries:
        hour, zone = entry.get("hour"), entry.get("timezone_name", "")
        rule = [None] * 8
        if hour is not None:
            rule[0] = [[hour]]
        if zone:
            rule[7] = [zone]
        details = [
            [entry.get("instructions", ""), entry.get("schedule_label", ""), entry.get("title", "")],
            None, [rule], [], None, [entry.get("enabled")],
        ]
        result.append([entry["id"], details, []])
    return [result]
