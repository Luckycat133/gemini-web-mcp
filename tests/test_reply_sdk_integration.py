"""Real installed Gemini SDK parser and MCP SDK over an offline byte stream.

Only the HTTP transport, credential maintenance and external cleanup are
synthetic. The request generation, wire framing, candidate attribution parser,
session collector, registered tool dispatch and public result are production
code. This is not a live-account or normal installed server startup gate.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from mcp import Client
from gemini_webapi.types import AvailableModel

from gemini_web_core import client_wrapper
from gemini_web_core.session_manager import SessionService
from src.adapters.mcp_sdk import MCPServer
from src.onboarding import domain_result_from_call
from src.services.search import SearchService
from src.surfaces import assist, function
from src.tools.chat import _register_streaming_tools
from tests.test_session_sdk_recovery import Response, _client, _service, offline_sdk  # noqa: F401

CID = "c_sdk_synthetic_reply"
RID = "r_sdk_synthetic_reply"
RCID = "rc_sdk_synthetic_reply"
OLD = "The synthetic measured count is 19 items."
FINAL = "The synthetic measured count is 27 items."
OLD_SOURCE = "https://example.invalid/old-evidence"
FINAL_SOURCE = "https://example.invalid/final-evidence"


def _encoded_frame(text, url, *, complete):
    # Synthetic values in the actual pinned SDK candidate layout; the core's
    # registered attribution parser (not an adapter mock) reads these spans.
    snippet = [text, None, None, [[0, len(text)]]]
    candidate = [None] * 9
    candidate[0] = RCID
    candidate[1] = [text]
    candidate[2] = [None, [[snippet, None, [[url, "Synthetic source", "favicon", None, [snippet]]]]]]
    candidate[8] = [2 if complete else 1]
    inner = [None] * 26
    inner[1] = [CID, RID]
    inner[4] = [candidate]
    if complete:
        inner[25] = "synthetic-context"
    payload = json.dumps([[None, None, json.dumps(inner, separators=(",", ":"))]], separators=(",", ":"))
    return (str(len(payload) + 1) + "\n" + payload).encode("ascii")


@pytest.mark.parametrize("surface", ["unified_ask", "assist_search", "legacy_stream", "legacy_session_stream"])
def test_native_sdk_cumulative_reply_through_registered_mcp_surface(monkeypatch, surface):
    wire = _encoded_frame(OLD, OLD_SOURCE, complete=False) + _encoded_frame(FINAL, FINAL_SOURCE, complete=True)
    transport_client = _client(Response(wire=wire))
    sessions = SessionService()
    service = _service(transport_client, sessions)
    # No production service maintenance or browser/approval activity occurs in
    # this explicitly synthetic in-memory client/server session.
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_maintenance_hooks", [])
    monkeypatch.setattr(client_wrapper, "_shutdown_hooks", [])
    if surface == "unified_ask":
        # Discover the unified route's real default in the synthetic SDK
        # registry, rather than bypassing the membership/model resolver.
        transport_client._model_registry["helium"] = AvailableModel(
            model_id="synthetic-helium", model_name="gemini-4-helium",
            display_name="Helium", description="", capacity=1,
        )
        monkeypatch.setattr(assist, "_chat_service", service)
        server, name, arguments = function.mcp, "ask-gemini", {"prompt": "Synthetic count?"}
    elif surface == "assist_search":
        monkeypatch.setattr(assist, "_search_service", SearchService(service))
        server, name, arguments = assist.mcp, "gemini_search", {"query": "Synthetic count?"}
    else:
        server = MCPServer("synthetic-installed-sdk-stream")
        _register_streaming_tools(server, service)
        if surface == "legacy_session_stream":
            state = sessions.store_session("sess_sdk_synthetic", transport_client.start_chat(model="flash"))
            state.account_key = "account"
            name, arguments = "gemini_send_message_stream", {
                "session_id": state.session_id, "message": "Synthetic count?",
            }
        else:
            name, arguments = "gemini_chat_stream", {"message": "Synthetic count?"}

    async def run():
        async with Client(server, mode="auto", cache=None) as client:
            return await client.call_tool(name, arguments)

    result = asyncio.run(run())
    assert not result.is_error
    assert transport_client.client.requests == 1
    assert len(result.content) == 1 and FINAL in result.content[0].text
    assert OLD not in result.content[0].text and FINAL + FINAL not in result.content[0].text
    domain = domain_result_from_call(result)
    assert domain["ok"]
    if surface in {"unified_ask", "assist_search"}:
        # The earlier source was retrieved, but its old text span no longer
        # supports the rewritten answer. The final source does.
        sources = {item["url"]: item["role"] for item in domain["data"]["sources"]}
        assert sources == {OLD_SOURCE: "retrieved_only", FINAL_SOURCE: "source_attribution"}
        assert domain["data"]["grounding_state"] == "grounded"
    else:
        assert domain["data"]["stream"]["text_length"] == len(FINAL)
        assert domain["data"]["stream"]["chunk_count"] == 2
    if surface == "legacy_session_stream":
        assert state.pending_turn is None
        assert state.upstream_chat_id == CID
