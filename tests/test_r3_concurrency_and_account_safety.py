"""Regression tests for Round 2 module seams and Round 3 concurrency & account-safety fixes."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gemini_webapi.exceptions import AuthError
import pytest
from starlette.testclient import TestClient

from src import http_api, skill_server
from src.adapters.mcp_sdk import MCPServer
from src.onboarding import domain_result_from_call
from src.services.cleanup import cleanup_test_artifacts_payload
from src.tools import manage as manage_tools, media as media_tools


# ---------------------------------------------------------------------------
# Fix 1: Keepalive iterator cleanly closes upstream generator on cancellation
# ---------------------------------------------------------------------------


def test_fix1_iter_with_keepalive_propagates_cancelled_error_cleanly():
    closed = False

    async def _upstream():
        nonlocal closed
        try:
            yield ("text", "hello")
            await asyncio.sleep(60)
        finally:
            closed = True

    async def _run() -> None:
        gen = http_api._iter_with_keepalive(_upstream(), interval=10.0)
        first = await gen.__anext__()
        assert first == ("text", "hello")
        await gen.aclose()
        assert closed is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Fix 3: /v1/images/generations no_hang_scope, 401/502 errors & orphan cleanup
# ---------------------------------------------------------------------------


def test_fix3_images_generations_hang_scope_structured_errors_and_cleanup(monkeypatch, tmp_path):
    deleted: list[str] = []
    entered_no_hang = 0
    mode = "auth_error"

    class FakeChat:
        def __init__(self, model=None):
            self.metadata: list[str] = []
            self.model = model

    class ScopeTracker:
        def __enter__(self):
            nonlocal entered_no_hang
            entered_no_hang += 1
            return self

        def __exit__(self, *_args):
            return False

    class ImageClient:
        client = object()

        def start_chat(self, **kwargs):
            return FakeChat(**kwargs)

        def no_hang_scope(self):
            return ScopeTracker()

        async def generate_content(self, **kwargs):
            kwargs["chat"].metadata = [f"c_img_{mode}", "r_1", "rc_1"]
            if mode == "auth_error":
                raise AuthError("Cookies expired")
            if mode == "upstream_boom":
                raise RuntimeError("Upstream 502 failure")
            await asyncio.sleep(60)

    fake_client = ImageClient()
    monkeypatch.setenv("GEMINI_PSID", "img-account")
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=fake_client))
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(
        http_api,
        "delete_remote_chat",
        AsyncMock(side_effect=lambda cid: deleted.append(cid) or True),
    )

    with TestClient(http_api.create_app()) as tc:
        r401 = tc.post("/v1/images/generations", json={"prompt": "A lighthouse"})
        assert r401.status_code == 401
        assert r401.json()["error"]["type"] == "authentication_error"
        assert entered_no_hang == 1
        assert "c_img_auth_error" in deleted

        mode = "upstream_boom"
        r502 = tc.post("/v1/images/generations", json={"prompt": "A lighthouse"})
        assert r502.status_code == 502
        assert r502.json()["error"]["type"] == "api_error"
        assert entered_no_hang == 2
        assert "c_img_upstream_boom" in deleted


# ---------------------------------------------------------------------------
# Fix 4: Destructive batch cleanup & skill scheduled write cross-account circuit breaker
# ---------------------------------------------------------------------------


def test_fix4_cleanup_dry_run_false_halts_on_account_switch_for_chats_and_scheduled(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "cleanup-acc-1")
    deleted_chats: list[str] = []

    async def switching_delete_chat(cid: str) -> None:
        deleted_chats.append(cid)
        monkeypatch.setenv("GEMINI_PSID", "cleanup-acc-2")

    chat_client = SimpleNamespace(
        list_chats=lambda: [
            {"id": "c_codex_1", "title": "codex-one"},
            {"id": "c_codex_2", "title": "codex-two"},
        ],
        delete_chat=AsyncMock(side_effect=switching_delete_chat),
    )

    with pytest.raises(PermissionError):
        asyncio.run(
            cleanup_test_artifacts_payload(
                chat_client,
                markers="codex-",
                target="chats",
                dry_run=False,
            )
        )
    # Must halt immediately after detecting drift on item 1 before touching item 2
    assert deleted_chats == ["c_codex_1"]

    # MCP tool gemini_cleanup_test_artifacts(dry_run=False) translates drift into AUTH_REQUIRED
    monkeypatch.setenv("GEMINI_PSID", "cleanup-acc-1")
    monkeypatch.setattr(manage_tools, "get_gemini_client", lambda: chat_client)
    monkeypatch.setattr(manage_tools, "initialize_client", AsyncMock(return_value=chat_client))
    mcp = MCPServer("cleanup-fence-test")
    manage_tools.register_manage_tools(mcp, layers=["all"])
    call_res = asyncio.run(
        mcp.call_tool(
            "gemini_cleanup_test_artifacts",
            {"markers": "codex-", "target": "chats", "dry_run": False},
        )
    )
    parsed = domain_result_from_call(call_res)
    assert parsed["ok"] is False and parsed["error"]["code"] == "AUTH_REQUIRED"

    # Scheduled batch cleanup mid-loop drift also raises PermissionError before deleting second task
    monkeypatch.setenv("GEMINI_PSID", "cleanup-acc-1")
    deleted_sched_rpcs: list[str] = []

    async def switching_batch_execute(rpcs, **_kw):
        deleted_sched_rpcs.append(rpcs[0].rpcid)
        monkeypatch.setenv("GEMINI_PSID", "cleanup-acc-2")
        return SimpleNamespace(status_code=200, text="[]")

    sched_client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=switching_batch_execute))
    entries = [
        {"id": "sched_1", "title": "codex-s1", "instructions": "", "schedule_label": ""},
        {"id": "sched_2", "title": "codex-s2", "instructions": "", "schedule_label": ""},
    ]
    with pytest.raises(PermissionError):
        asyncio.run(
            cleanup_test_artifacts_payload(
                sched_client,
                markers="codex-",
                target="scheduled",
                dry_run=False,
                fetch_registry=AsyncMock(return_value=(entries, {})),
                fetch_by_id=AsyncMock(return_value=({"task_state_id": 6}, {})),
                extract_bodies=lambda *_a: [["ok"]],
            )
        )
    assert len(deleted_sched_rpcs) == 1


def test_fix4_skill_scheduled_mutations_and_cleanup_circuit_break_on_account_drift(monkeypatch):
    batch_mock = AsyncMock(return_value=SimpleNamespace(status_code=200, text="[]"))
    fake_client = SimpleNamespace(_batch_execute=batch_mock)

    async def drift_on_init():
        monkeypatch.setenv("GEMINI_PSID", "skill-acc-drifted")

    monkeypatch.setattr(skill_server, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(skill_server, "initialize_client", AsyncMock(side_effect=drift_on_init))

    # 1. scheduled(action="create") blocks before _batch_execute when initialize_client switches account
    monkeypatch.setenv("GEMINI_PSID", "skill-acc-origin")
    res_create = asyncio.run(
        skill_server.scheduled(action="create", title="Daily", instructions="Check", hour=8)
    )
    assert res_create[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    assert batch_mock.await_count == 0

    # 2. scheduled(action="delete") blocks before _batch_execute when initialize_client switches account
    monkeypatch.setenv("GEMINI_PSID", "skill-acc-origin")
    res_delete = asyncio.run(skill_server.scheduled(action="delete", action_id="sched_123"))
    assert res_delete[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    assert batch_mock.await_count == 0

    # 3. cleanup(dry_run=False) blocks when initialize_client switches account
    monkeypatch.setenv("GEMINI_PSID", "skill-acc-origin")
    cleanup_spy = AsyncMock(return_value={})
    monkeypatch.setattr(skill_server, "_cleanup_test_artifacts_payload", cleanup_spy)
    res_cleanup = asyncio.run(skill_server.cleanup(dry_run=False))
    assert res_cleanup[0].meta["domain_result"]["error"]["code"] == "AUTH_REQUIRED"
    assert cleanup_spy.await_count == 0


# ---------------------------------------------------------------------------
# Fix 5: Mid-stream CancelledError persists :interrupted cleanup via progress.last_chat_id
# ---------------------------------------------------------------------------


def test_fix5_sync_media_mid_stream_cancelled_error_persists_interrupted_cleanup(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_PSID", "media-cancel-acc")

    class MidStreamCancelClient:
        def video_generation_scope(self, **_kwargs):
            from contextlib import nullcontext

            return nullcontext()

        async def generate_content_stream(self, **_kwargs):
            yield SimpleNamespace(metadata=["c_mid_stream_cancel", "r_1", "rc_1"], text="generating...")
            raise asyncio.CancelledError()

    client = MidStreamCancelClient()

    # A. Primary media tool (src/tools/media.py)
    primary_calls: list[tuple[str | None, dict]] = []

    def track_primary_schedule(resp, **kwargs):
        cid = getattr(resp, "metadata", [None])[0]
        primary_calls.append((cid, kwargs))
        return cid

    monkeypatch.setattr(media_tools, "get_gemini_client", lambda: client)
    monkeypatch.setattr(media_tools, "initialize_client", AsyncMock())
    monkeypatch.setattr(media_tools, "cleanup_due_remote_chats", AsyncMock())
    monkeypatch.setattr(media_tools, "schedule_remote_chat_cleanup_from_response", track_primary_schedule)

    mcp = MCPServer("media-cancel-test")
    media_tools.register_media_tools(mcp)
    tool_fn = mcp._tool_manager._tools["gemini_generate_media"].fn if hasattr(mcp, "_tool_manager") else None

    async def _invoke_primary() -> None:
        if tool_fn is not None:
            await tool_fn(prompt="Ocean waves", media_type="video", background=False)
        else:
            await mcp.call_tool("gemini_generate_media", {"prompt": "Ocean waves", "media_type": "video", "background": False})

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_invoke_primary())

    assert any(
        cid == "c_mid_stream_cancel"
        and kw.get("retain_chat") is True
        and kw.get("source") == "gemini_generate_media:video:interrupted"
        for cid, kw in primary_calls
    ), f"Expected :interrupted protective cleanup in primary media tool, got {primary_calls}"

    # B. Skill compact server (src/skill_media_bridge.py via src/skill_server.py)
    skill_calls: list[tuple[str | None, dict]] = []

    def track_skill_schedule(resp, **kwargs):
        cid = getattr(resp, "metadata", [None])[0]
        skill_calls.append((cid, kwargs))
        return cid

    monkeypatch.setattr(skill_server, "get_gemini_client", lambda: client)
    monkeypatch.setattr(skill_server, "initialize_client", AsyncMock())
    monkeypatch.setattr(skill_server, "cleanup_due_remote_chats", AsyncMock())
    monkeypatch.setattr(skill_server, "schedule_remote_chat_cleanup_from_response", track_skill_schedule)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(skill_server.create(prompt="Ocean waves", type="video", background=False))

    assert any(
        cid == "c_mid_stream_cancel"
        and kw.get("retain_chat") is True
        and kw.get("source") == "skill_create:video:interrupted"
        for cid, kw in skill_calls
    ), f"Expected :interrupted protective cleanup in skill_server.create, got {skill_calls}"

    img_file = tmp_path / "ref.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    skill_calls.clear()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(skill_server.edit(image_path=str(img_file), prompt="Add sunset", background=False))

    assert any(
        cid == "c_mid_stream_cancel"
        and kw.get("retain_chat") is True
        and kw.get("source") == "skill_edit:interrupted"
        for cid, kw in skill_calls
    ), f"Expected :interrupted protective cleanup in skill_server.edit, got {skill_calls}"
