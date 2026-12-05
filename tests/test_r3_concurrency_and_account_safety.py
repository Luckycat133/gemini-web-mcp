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

from src import http_api, http_codecs, skill_server
from src.adapters.mcp_sdk import MCPServer
from src.onboarding import domain_result_from_call
from src.services.cleanup import cleanup_test_artifacts_payload
from src.tools import manage as manage_tools, media as media_tools


# ---------------------------------------------------------------------------
# Fix 1: SSE disconnect immediately releases slot, sticky lock, temp dirs & cleans orphan chat
# ---------------------------------------------------------------------------


def test_fix1_sse_disconnect_releases_slot_lock_tempdirs_and_cleans_orphan(monkeypatch, tmp_path):
    deleted_cids: list[str] = []
    observed_temp_files: list[Path] = []
    first_chunk_emitted = asyncio.Event()
    block_forever = asyncio.Event()

    class FakeChat:
        def __init__(self, metadata=None, model=None):
            self.metadata = list(metadata) if metadata else []
            self.model = model

    class HangingStreamClient:
        client = object()

        def start_chat(self, **kwargs):
            return FakeChat(**kwargs)

        async def generate_content_stream(self, **kwargs):
            chat = kwargs["chat"]
            for fpath in kwargs.get("files") or []:
                observed_temp_files.append(Path(fpath))
            if not chat.metadata:
                chat.metadata = ["c_sse_orphan_1", "r_1", "rc_1"]
            yield SimpleNamespace(
                thoughts_delta="thinking...",
                thoughts="thinking...",
                text_delta="first chunk",
                text="first chunk",
                metadata=chat.metadata,
                images=[],
            )
            first_chunk_emitted.set()
            await block_forever.wait()

    fake_client = HangingStreamClient()
    monkeypatch.setenv("GEMINI_PSID", "sse-test-account")
    monkeypatch.setenv("GEMINI_API_CONTEXT_FILE_BYTES", "40")
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=fake_client))
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(
        http_api,
        "delete_remote_chat",
        AsyncMock(side_effect=lambda cid: deleted_cids.append(cid) or True),
    )

    async def _run() -> None:
        store = http_api.StickyChatStore()
        semaphore = asyncio.Semaphore(1)
        # Pre-seed sticky session to also verify StickyChatStore.lock_for(prev_cid) release on disconnect
        await store.record(
            model="hydrogen",
            thinking_level="medium",
            system_hash=http_codecs._sha256_text("Sys prompt long enough to spill to message.txt"),
            fingerprints=[http_codecs._parse_message({"role": "user", "content": "Turn 1"}).fingerprint],
            metadata=["c_sticky_locked", "r_0", "rc_0"],
        )

        # Case A: Sticky session stream disconnected mid-flight -> lock & semaphore & spillover tempdir released
        msgs_sticky = [
            http_codecs._parse_message({"role": "user", "content": "Turn 1"}),
            http_codecs._parse_message({"role": "user", "content": "Turn 2 with long text to spill over into message.txt attachment"}),
        ]
        hit, prev_cid, events_sticky = await http_api._execute_gemini_stream(
            store=store,
            semaphore=semaphore,
            endpoint="/v1/messages",
            model="hydrogen",
            thinking_level="medium",
            effective_system="Sys prompt long enough to spill to message.txt",
            messages=msgs_sticky,
            allowed_tools=set(),
            media_dir=tmp_path / "media",
            base_url="http://localhost:8000",
        )
        assert hit is True and prev_cid == "c_sticky_locked"
        sse = http_api.stream_anthropic_sse(
            events_sticky,
            msg_id="msg_1",
            requested_model="gemini-4-hydrogen",
            input_tokens=10,
        )
        seen_chunks: list[bytes] = []
        async for raw_chunk in sse:
            seen_chunks.append(raw_chunk)
            if b"text_delta" in raw_chunk:
                # While inside stream, both semaphore and sticky lock are held
                assert semaphore.locked() is True
                assert store.lock_for("c_sticky_locked").locked() is True
                break
        await sse.aclose()

        # Immediately after SSE close, both semaphore and sticky chat lock MUST be released and temp files deleted
        assert semaphore.locked() is False
        assert store.lock_for("c_sticky_locked").locked() is False
        assert observed_temp_files and all(not p.exists() for p in observed_temp_files)

        # Case B: Fresh session stream disconnected mid-flight -> orphan remote chat scheduled & cleaned up
        msgs_fresh = [
            http_codecs._parse_message({"role": "user", "content": "Brand new turn disconnected early"}),
        ]
        hit2, prev_cid2, events_fresh = await http_api._execute_gemini_stream(
            store=store,
            semaphore=semaphore,
            endpoint="/v1/chat/completions",
            model="hydrogen",
            thinking_level="medium",
            effective_system="Different system",
            messages=msgs_fresh,
            allowed_tools=set(),
            media_dir=tmp_path / "media",
            base_url="http://localhost:8000",
        )
        assert hit2 is False and prev_cid2 is None
        oai_sse = http_api.stream_openai_sse(
            events_fresh,
            req_id="chatcmpl-1",
            created=1700000000,
            requested_model="gemini-4-hydrogen",
            prompt_tokens=10,
            include_usage=False,
        )
        async for raw_chunk in oai_sse:
            if b"first chunk" in raw_chunk:
                assert semaphore.locked() is True
                break
        await oai_sse.aclose()
        assert semaphore.locked() is False
        await http_api.drain_background_cleanup_tasks()
        assert "c_sse_orphan_1" in deleted_cids

    asyncio.run(_run())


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
# Fix 2: StickyChatStore owner_account binding & pre-emission auth refresh cross-account fence
# ---------------------------------------------------------------------------


def test_fix2_sticky_store_owner_account_isolation_and_eviction_fence(monkeypatch):
    live_deleted: list[str] = []
    deferred_scheduled: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        http_api,
        "delete_remote_chat",
        AsyncMock(side_effect=lambda cid: live_deleted.append(cid) or True),
    )
    monkeypatch.setattr(
        http_api,
        "schedule_remote_chat_cleanup",
        lambda cid, **_kw: deferred_scheduled.append((cid, _kw.get("_owner_account"))),
    )

    async def _run() -> None:
        store = http_api.StickyChatStore(max_sessions=8)
        monkeypatch.setenv("GEMINI_PSID", "account-alpha")
        alpha_key = http_api.current_account_key()
        await store.record(
            model="hydrogen",
            thinking_level="medium",
            system_hash="sys1",
            fingerprints=["fp_u1", "fp_a1"],
            metadata=["c_alpha_1", "r_1", "rc_1"],
        )

        # Same account matches prefix
        hit_same = await store.match_prefix(
            model="hydrogen",
            thinking_level="medium",
            system_hash="sys1",
            fingerprints=["fp_u1", "fp_a1", "fp_u2"],
        )
        assert hit_same is not None and hit_same[2] == "c_alpha_1"

        # Switch active account -> must NOT match Account Alpha's sticky entry
        monkeypatch.setenv("GEMINI_PSID", "account-beta")
        hit_cross = await store.match_prefix(
            model="hydrogen",
            thinking_level="medium",
            system_hash="sys1",
            fingerprints=["fp_u1", "fp_a1", "fp_u2"],
        )
        assert hit_cross is None

        # Closing/evicting while Account Beta is active must NOT call live delete_remote_chat on Beta;
        # instead it schedules deferred cleanup scoped to Account Alpha.
        await store.close()
        assert live_deleted == []
        assert deferred_scheduled == [("c_alpha_1", alpha_key)]

    asyncio.run(_run())


def test_fix2_auth_refresh_account_switch_forces_retry_fresh_without_cross_account_cid(monkeypatch, tmp_path):
    calls: list[dict] = []
    live_deleted: list[str] = []
    deferred_scheduled: list[tuple[str, str | None]] = []

    class FakeChat:
        def __init__(self, metadata=None, model=None):
            self.metadata = list(metadata) if metadata else []
            self.model = model

    class AccountSwitchingClient:
        client = object()

        def start_chat(self, **kwargs):
            return FakeChat(**kwargs)

        async def generate_content_stream(self, **kwargs):
            chat = kwargs["chat"]
            calls.append({
                "account_psid": os.environ.get("GEMINI_PSID"),
                "prompt": kwargs["prompt"],
                "initial_metadata": list(chat.metadata),
            })
            turn_idx = len(calls)
            if turn_idx == 1:
                chat.metadata = ["c_acct_a_chat", "r_a1", "rc_a1"]
                yield SimpleNamespace(
                    thoughts_delta="",
                    thoughts="",
                    text_delta="Alpha answer",
                    text="Alpha answer",
                    metadata=chat.metadata,
                    images=[],
                )
                return
            if turn_idx == 2:
                # Sticky hit attempt on Account A fails with AuthError before emitting any chunks
                raise AuthError("Cookies expired on account A")
            # Turn 3: retried after auto-refresh switched to Account B -> must be fresh chat!
            chat.metadata = ["c_acct_b_chat", "r_b1", "rc_b1"]
            yield SimpleNamespace(
                thoughts_delta="",
                thoughts="",
                text_delta="Beta fresh answer",
                text="Beta fresh answer",
                metadata=chat.metadata,
                images=[],
            )

    fake_client = AccountSwitchingClient()

    async def fake_refresh(_err: Exception) -> bool:
        monkeypatch.setenv("GEMINI_PSID", "account-B")
        return True

    monkeypatch.setenv("GEMINI_PSID", "account-A")
    acct_a_key = http_api.current_account_key()
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=fake_client))
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(http_api, "try_auto_refresh_auth", fake_refresh)
    monkeypatch.setattr(
        http_api,
        "delete_remote_chat",
        AsyncMock(side_effect=lambda cid: live_deleted.append(cid) or True),
    )
    monkeypatch.setattr(
        http_api,
        "schedule_remote_chat_cleanup",
        lambda cid, **_kw: deferred_scheduled.append((cid, _kw.get("_owner_account"))),
    )

    with TestClient(http_api.create_app()) as tc:
        r1 = tc.post("/v1/messages", json={
            "model": "gemini-4-hydrogen",
            "system": "Invariant system instructions",
            "messages": [{"role": "user", "content": "First question"}],
        })
        assert r1.status_code == 200
        assert r1.headers["x-gemini-chat-id"] == "c_acct_a_chat"

        r2 = tc.post("/v1/messages", json={
            "model": "gemini-4-hydrogen",
            "system": "Invariant system instructions",
            "messages": [
                {"role": "user", "content": "First question"},
                {"role": "assistant", "content": "Alpha answer"},
                {"role": "user", "content": "Second question"},
            ],
        })
        assert r2.status_code == 200
        assert "Beta fresh answer" in r2.json()["content"][0]["text"]
        assert r2.headers["x-gemini-chat-id"] == "c_acct_b_chat"

        # Call 2 tried sticky metadata on account-A; Call 3 after switching to account-B MUST reset to fresh!
        assert calls[1]["initial_metadata"] == ["c_acct_a_chat", "r_a1", "rc_a1"]
        assert calls[2]["account_psid"] == "account-B"
        assert calls[2]["initial_metadata"] == []
        assert "[System Instructions]\nInvariant system instructions" in calls[2]["prompt"]
        assert "First question" in calls[2]["prompt"]
        assert "Second question" in calls[2]["prompt"]

    # Account A's chat was deferred under acct_a_key (never live-deleted under Account B),
    # while Account B's chat was live-deleted on shutdown under Account B.
    assert ("c_acct_a_chat", acct_a_key) in deferred_scheduled
    assert live_deleted == ["c_acct_b_chat"]


# ---------------------------------------------------------------------------
# Fix 3: /v1/images/generations no_hang_scope, 401/502 errors, finally cleanup & strong-ref tasks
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
        assert r401.json()["error"]["type"] == "api_error"
        assert entered_no_hang == 1
        assert "c_img_auth_error" in deleted

        mode = "upstream_boom"
        r502 = tc.post("/v1/images/generations", json={"prompt": "A lighthouse"})
        assert r502.status_code == 502
        assert r502.json()["error"]["type"] == "api_error"
        assert entered_no_hang == 2
        assert "c_img_upstream_boom" in deleted

    # Also verify mid-flight CancelledError holds strong ref in _BACKGROUND_CLEANUP_TASKS and cleans orphan chat
    cleanup_started = asyncio.Event()
    allow_cleanup_finish = asyncio.Event()
    cancelled_deleted: list[str] = []

    async def slow_delete(cid: str) -> bool:
        cleanup_started.set()
        await allow_cleanup_finish.wait()
        cancelled_deleted.append(cid)
        return True

    monkeypatch.setattr(http_api, "delete_remote_chat", slow_delete)

    async def _run_cancel() -> None:
        nonlocal mode
        mode = "hang"
        sem = asyncio.Semaphore(1)
        gen_task = asyncio.create_task(
            http_api.execute_image_generation_slot(
                semaphore=sem,
                prompt="Generate an image: test",
                model="hydrogen",
                media_dir=tmp_path / "media",
                base_url="http://localhost:8000",
            )
        )
        await asyncio.sleep(0.02)
        gen_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gen_task

        await cleanup_started.wait()
        # Task MUST be strongly referenced in _BACKGROUND_CLEANUP_TASKS while in flight
        assert len(http_api._BACKGROUND_CLEANUP_TASKS) == 1
        assert sem.locked() is False
        allow_cleanup_finish.set()
        await http_api.drain_background_cleanup_tasks()
        assert len(http_api._BACKGROUND_CLEANUP_TASKS) == 0
        assert cancelled_deleted == ["c_img_hang"]

    asyncio.run(_run_cancel())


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
