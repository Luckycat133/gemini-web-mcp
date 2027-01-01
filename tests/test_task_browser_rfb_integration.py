"""Real SDK, real RFB byte protocol and local evidence; no transport sockets."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
from pathlib import Path

from mcp import Client
from PIL import Image
import pytest

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rfb import RFBClient
from src.adapters.cli_results import project_cli_result
from src.adapters.mcp_sdk import MCPServer
from src.infrastructure.browser_action_store import BrowserActionStore
from src.onboarding import domain_result_from_call
from src.services.task_browser import TaskBrowserDependencies, TaskBrowserService
from src.tools import task_browser
from tests.test_rfb import _fb_update, _full_handshake_server, _raw_rect_data, queue_reader

CID, RID, RCID = "c_protocol_fixture", "r_protocol_fixture", "rc_protocol_fixture"
ACTION = "action_" + "protocol_fixture_12345"
BEFORE, AFTER = (20, 40, 60), (180, 90, 30)
WIDTH, HEIGHT = 3, 2


def _update(color):
    return _fb_update([(0, 0, WIDTH, HEIGHT, 0, _raw_rect_data(WIDTH, HEIGHT, color))])


def _assert_png(artifact, digest, color):
    path = Path(artifact["local_path"])
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest == artifact["verification"]["details"]["sha256"]
    assert len(raw) == artifact["size_bytes"]
    with Image.open(path) as image:
        image.load()
        assert image.size == (WIDTH, HEIGHT)
        assert all(image.getpixel((x, y)) == color for y in range(HEIGHT) for x in range(WIDTH))


@pytest.mark.parametrize("stale", [False, True])
def test_real_rfb_protocol_through_registered_browser_tool_and_cli_receipt(tmp_path, monkeypatch, stale):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-rfb-integration-owner")
    sent, retired = [], []
    client = object()
    store = BrowserActionStore(tmp_path / "state" / "operations.sqlite")

    async def initialize():
        pass

    async def read_task(_client, cid):
        assert cid == CID and _client is client
        return {"chat_id": CID, "upstream_status": 3}

    async def read_turn(_client, cid, rid, rcid):
        assert _client is client and (cid, rid, rcid) == (CID, RID, RCID)
        metadata = [None] * 12
        metadata[4], metadata[5], metadata[11] = "projects/synthetic", "synthetic-context", "synthetic-token"
        candidate = [None] * 13
        candidate[0], candidate[12] = RCID, [{"62": metadata}]
        return {"chat_id": CID, "response_id": RID, "candidate_id": RCID, "candidate": candidate}

    @asynccontextmanager
    async def connection(_client, observed):
        assert _client is client and observed["candidate_id"] == RCID
        stream = _full_handshake_server(WIDTH, HEIGHT)
        if not sent:
            stream += _update(BEFORE)
        else:
            stream += _update(AFTER if stale else BEFORE)
            if not stale:
                stream += _update(AFTER)
        messages = []
        sent.append(messages)
        rfb = RFBClient(queue_reader(stream), messages.append)
        await rfb.initialize()
        try:
            yield rfb
        finally:
            retired.append(True)

    service = TaskBrowserService(TaskBrowserDependencies(
        initialize, lambda: client, read_turn, read_task, connection=connection,
    ), store=store)
    monkeypatch.setattr(task_browser, "_service", lambda: service)
    mcp = MCPServer("synthetic-rfb-protocol")
    task_browser.register_task_browser_tools(mcp)

    async def run():
        identity = {"chat_id": CID, "response_id": RID, "candidate_id": RCID}
        async with Client(mcp, mode="auto", cache=None) as sdk:
            first = domain_result_from_call(await sdk.call_tool("gemini_task_browser", {**identity, "include_image": False}))
            assert first["ok"] and first["data"]["state"] == "frame_ready"
            digest = first["data"]["frame_sha256"]
            _assert_png(first["data"]["artifacts"][0], digest, BEFORE)

            args = {**identity, "action_id": ACTION, "expected_frame_sha256": digest,
                    "browser_input": {"kind": "click", "x": 1, "y": 1}, "include_image": True}
            result = await sdk.call_tool("gemini_task_browser", args)
            domain = domain_result_from_call(result)
            data = domain["data"]
            assert domain["ok"] is not stale
            assert data["input_sent"] is not stale and data["external_effect_verified"] is False
            assert data["state"] == ("frame_changed" if stale else "input_sent")
            _assert_png(data["artifacts"][0], data["frame_sha256"], AFTER)
            cli = project_cli_result(result, include_images=True)
            assert cli.ok is not stale and len(cli.images) == 1
            assert hashlib.sha256(base64.b64decode(cli.images[0]["data"])).hexdigest() == data["frame_sha256"]
            if stale:
                assert store.read(current_account_key(), ACTION) is None
            else:
                assert store.read(current_account_key(), ACTION)["artifact_id"] == data["artifacts"][0]["id"]
                duplicate = domain_result_from_call(await sdk.call_tool("gemini_task_browser", args))
                assert duplicate["ok"] and duplicate["data"]["state"] == "duplicate"
                assert duplicate["data"]["input_sent"] is False

    asyncio.run(run())
    pointer_events = [item for group in sent for item in group if len(item) == 6 and item[0] == 5]
    assert pointer_events == ([] if stale else [b"\x05\x01\x00\x01\x00\x01", b"\x05\x00\x00\x01\x00\x01"])
    assert len(sent) == len(retired) == 2
