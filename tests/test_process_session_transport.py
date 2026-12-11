"""Offline unit tests for /v1/processSession transport and HTTP API routing."""

from __future__ import annotations

import base64
import asyncio
import hashlib
import json
import uuid
import urllib.parse
from email.utils import formatdate
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from src import http_api
from src.services import process_session_transport as ps


@pytest.mark.parametrize("drift", [None, "account", "session", "closed", "push_id", "reference", "exception", "account_exception"])
def test_text_attachment_upload_is_account_and_session_bound(monkeypatch, tmp_path, drift):
    monkeypatch.setenv("GEMINI_PSID", "upload-owner")
    owner = hashlib.sha256(b"upload-owner").hexdigest()
    session = object()
    client = SimpleNamespace(_running=True, _live_client=session, push_id="feeds/test", cookies={"__Secure-1PSID": "upload-owner"})
    path = tmp_path / "message.txt"
    path.write_text("full context", encoding="utf-8")
    reference = "/contrib_service/ttl_1d/test_attachment"

    async def upload(file, **kwargs):
        assert file == path and file.read_bytes() == b"full context"
        assert kwargs == {"client": session, "push_id": "feeds/test"}
        if drift in {"account", "account_exception"}:
            monkeypatch.setenv("GEMINI_PSID", "other-account")
        elif drift == "session":
            client._live_client = object()
        elif drift == "closed":
            client._running = False
        elif drift == "push_id":
            client.push_id = "feeds/other"
        elif drift == "reference":
            return "https://unverified.invalid/file"
        if drift in {"exception", "account_exception"}:
            raise ConnectionError("upload transport failed")
        return reference

    monkeypatch.setattr(ps, "_sdk_upload_file", upload)

    async def run():
        call = ps._upload_process_session_files(client, [str(path)], expected_account=owner, expected_session=session)
        if drift:
            with pytest.raises(ps.ProcessSessionAttachmentError):
                await call
        else:
            result = await call
            assert len(result) == 1
            assert result[0].reference == reference
            assert result[0].filename == "message.txt"
            assert str(uuid.UUID(result[0].attachment_id)) == result[0].attachment_id

    asyncio.run(run())


def test_text_attachment_refuses_unrelated_client_before_upload(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_PSID", "current-account")
    session = object()
    client = SimpleNamespace(_running=True, _live_client=session, push_id="feeds/test", cookies={"__Secure-1PSID": "old-account"})
    uploaded = []

    async def upload(*args, **kwargs):
        uploaded.append(args)

    monkeypatch.setattr(ps, "_sdk_upload_file", upload)

    async def run():
        with pytest.raises(ps.ProcessSessionAttachmentScopeChanged):
            await ps._upload_process_session_files(client, [str(tmp_path / "message.txt")], expected_account=hashlib.sha256(b"current-account").hexdigest(), expected_session=session)

    asyncio.run(run())
    assert uploaded == []


def test_init_frame_encodes_text_file_alongside_continuation():
    attachment = ps.ProcessSessionFile("/contrib_service/ttl_1d/test_attachment", "message.txt", "00000000-0000-4000-8000-000000000001")
    frame = ps.build_init_frame(model_id="95a4c0abcba24364", model_number=8, thinking_level_id=4, req_uuid="REQ-FILE", temporary=True, continuation=("c_test", "CONT"), files=(attachment,))

    def nested(data, *fields):
        for field in fields:
            data = next(value for number, wire, value in ps.iter_pb_fields(data) if number == field and wire == 2)
        return data

    inner = nested(frame, 1, 8, 5, 1)
    file_data = nested(inner, 1, 4)
    assert nested(file_data, 1, 1).decode() == attachment.reference
    assert nested(file_data, 2).decode() == "message.txt"
    assert nested(file_data, 1, 4).decode() == "text/plain"
    assert nested(file_data, 1, 5).decode() == attachment.attachment_id
    assert next(value for number, wire, value in ps.iter_pb_fields(nested(file_data, 1)) if number == 2) == 1
    prompt_frame = ps.build_prompt_frame("Read the context", files=(attachment,))
    assert nested(prompt_frame, 2, 9, 3, 3) == file_data
    assert nested(prompt_frame, 2, 9, 1).decode() == "Read the context"
    assert nested(inner, 72, 1).decode() == "c_test"
    assert nested(inner, 72, 8).decode() == "CONT"


@pytest.mark.parametrize("phase", ["shell", "handshake", "init", "init_error", "init_cancel", "init_timeout", "prompt_timeout", "get_error", "get_empty", "complete", "poll_timeout", "poll_empty", "poll_503", "poll_date", "poll_after_content", "late_content", "partial_close"])
def test_attachment_transport_preserves_owner_and_native_dispatch(monkeypatch, tmp_path, phase):
    from src import client_manager
    from curl_cffi import requests

    monkeypatch.setenv("GEMINI_PSID", "upload-owner")
    cookies = {"__Secure-1PSID": "upload-owner", "SAPISID": "test-auth"}
    session = object()
    client = SimpleNamespace(_running=True, _live_client=session, push_id="feeds/test", cookies=cookies, build_label="boq_test")
    path = tmp_path / "message.txt"
    path.write_text("private full context")
    posts = []
    polls = []
    delays = []
    submitted = asyncio.Event()
    clock_offset = [0.0]
    real_monotonic = ps.time.monotonic
    if phase == "late_content":
        monkeypatch.setattr(ps.time, "monotonic", lambda: real_monotonic() + clock_offset[0])
    successful = {"complete", "init_timeout", "prompt_timeout", "poll_timeout", "poll_empty", "poll_503", "poll_date", "poll_after_content", "late_content"}
    real_sleep = asyncio.sleep
    if phase in {"poll_503", "poll_date"}:
        async def record_sleep(delay):
            delays.append(delay)
            await real_sleep(0)
        monkeypatch.setattr(asyncio, "sleep", record_sleep)

    async def shell(*_args, **_kwargs):
        if phase == "shell":
            monkeypatch.setenv("GEMINI_PSID", "other-account")
            raise ConnectionError("shell failed")
        return "test-api-key", None

    async def upload(*_args, **_kwargs):
        return "/contrib_service/ttl_1d/test_attachment"

    class Response:
        def __init__(self, number):
            self.number = number
            self.headers = {"Retry-After": formatdate(ps.time.time() + 120, usegmt=True) if phase == "poll_date" else "120"}
            self.status_code = 503 if phase == "get_error" or (phase in {"poll_503", "poll_date"} and number == 1) else 200

        async def __aenter__(self):
            if phase == "get_error":
                monkeypatch.setenv("GEMINI_PSID", "other-account")
            if phase == "poll_timeout" and self.number == 1:
                raise requests.exceptions.Timeout("observation expired", code=28)
            return self

        async def __aexit__(self, *args):
            monkeypatch.setenv("GEMINI_PSID", "upload-owner")

        async def aiter_content(self):
            if phase == "poll_empty" and self.number == 1:
                return
            if phase in successful or phase == "partial_close":
                await submitted.wait()
                if phase == "late_content":
                    clock_offset[0] = 240.0
                partial = phase == "partial_close" or (phase == "poll_after_content" and self.number == 1)
                if phase == "poll_after_content" and self.number == 2:
                    replay = json.dumps([[6, [base64.b64encode(b"old candidate").decode()]], [7, [base64.b64encode(b"partial candidate").decode()]]])
                    yield f"{len(replay)}\n{replay}\n".encode()
                batch = json.dumps([[7 if partial else 8, [base64.b64encode(b"partial candidate" if partial else b"synthetic candidate").decode()]]])
                yield f"{len(batch)}\n{batch}\n".encode()
                if phase == "partial_close":
                    batch = json.dumps([[8, ["close"]]])
                    yield f"{len(batch)}\n{batch}\n".encode()
                    return
                if partial:
                    raise requests.exceptions.Timeout("poll interrupted after a complete batch", code=28)
                return
            monkeypatch.setenv("GEMINI_PSID", "other-account")
            if False:
                yield b""

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            posts.append(kwargs)
            assert kwargs["timeout"] > 0  # zero disables the generation cutoff, not network I/O
            form = urllib.parse.parse_qs(kwargs.get("data", ""))
            is_prompt = form.get("ofs") == ["1"] or form.get("count") == ["2"]
            if is_prompt:
                submitted.set()
            if is_prompt and phase in {"init_timeout", "prompt_timeout"}:
                raise requests.exceptions.Timeout("prompt response lost after acceptance", code=28)
            if phase == "handshake" or (phase == "init" and len(posts) == 2):
                monkeypatch.setenv("GEMINI_PSID", "other-account")
                raise ConnectionError("transport failed")
            if len(posts) == 2 and phase in {"init_error", "init_cancel"}:
                if phase == "init_cancel":
                    raise asyncio.CancelledError
                raise ConnectionError("batch response failed after submission")
            batch = '[[0,["c","test-sid"]]]'
            return SimpleNamespace(status_code=200, headers={"x-http-session-id": "test-session"}, text=f"{len(batch)}\n{batch}\n")

        def stream(self, *args, **kwargs):
            polls.append(kwargs)
            return Response(len(polls))

    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)
    monkeypatch.setattr(ps, "_ensure_shell_config", shell)
    monkeypatch.setattr(ps, "_sdk_upload_file", upload)
    monkeypatch.setattr(requests, "AsyncSession", Session)
    monkeypatch.setattr(ps, "parse_process_session_frame", lambda raw: ps.ProcessSessionFrame(
        text="Read partial" if raw == b"partial candidate" else "Read full attachment", cid="c_test",
        continuation_token=None if raw == b"partial candidate" else "TEST_CONTINUATION",
    ))

    async def run():
        if phase in successful:
            chunks = [chunk async for chunk in ps.stream_process_session(client=client, prompt="Read attached context", files=None if phase == "prompt_timeout" else [str(path)], timeout=0)]
            assert chunks[-1].text == "Read full attachment"
            if phase == "poll_after_content":
                assert [chunk.text for chunk in chunks] == ["Read partial", "Read full attachment"]
            return
        if phase in {"init_error", "init_cancel", "partial_close"}:
            with pytest.raises(asyncio.CancelledError if phase == "init_cancel" else ps.ProcessSessionUncertainError) as caught:
                async for _ in ps.stream_process_session(client=client, prompt="Read attached context", files=[str(path)]):
                    pass
            if phase == "init_cancel":
                assert caught.value.process_session_uncertain is True
            return
        with pytest.raises(ps.ProcessSessionAttachmentScopeChanged):
            async for _ in ps.stream_process_session(client=client, prompt="Read attached context", files=[str(path)]):
                pass

    asyncio.run(run())
    dispatch_posts = [post for post in posts if "ofs=2" not in post.get("data", "") and post.get("params", {}).get("TYPE") != "terminate"]
    if phase in {"shell", "handshake", "init"}:
        assert all("ofs=1" not in post.get("data", "") for post in dispatch_posts)
        assert len(dispatch_posts) == {"shell": 0, "handshake": 1, "init": 2}[phase]
    if phase in {"init", "init_error", "init_cancel"}:
        assert any("ofs=2" in post.get("data", "") for post in posts)
        assert any(post.get("params", {}).get("TYPE") == "terminate" for post in posts)
    if phase in successful and phase != "prompt_timeout":
        forms = [urllib.parse.parse_qs(post.get("data", "")) for post in posts]
        turns = [form for form in forms if form.get("ofs") == ["0"]]
        assert len(turns) == 1 and turns[0]["count"] == ["2"]
        assert not any(form.get("ofs") == ["1"] for form in forms)
        def nested(data, *path):
            for number in path:
                data = next(value for field, wire, value in ps.iter_pb_fields(data) if field == number and wire == 2)
            return data
        init = base64.b64decode(turns[0]["req0___data__"][0])
        prompt = base64.b64decode(turns[0]["req1___data__"][0])
        assert nested(init, 1, 8, 5, 1, 1, 4) == nested(prompt, 2, 9, 3, 3)
    if phase.startswith("poll_"):
        assert len(polls) == 2
        assert {poll["params"]["SID"] for poll in polls} == {"test-sid"}
        assert polls[-1]["params"]["AID"] == ("7" if phase == "poll_after_content" else "0")
    if phase in {"poll_503", "poll_date"}:
        assert any(119 <= delay <= 120 for delay in delays)
    if phase == "prompt_timeout":
        assert sum("ofs=1" in post.get("data", "") for post in posts) == 1


def test_sapisidhash_and_api_key_extraction():
    auth = ps.compute_sapisidhash_header(
        {
            "SAPISID": "secret-a",
            "__Secure-1PAPISID": "secret-b",
            "__Secure-3PAPISID": "secret-c",
        },
        origin="https://gemini.google.com",
        timestamp=1700000000,
    )
    parts = auth.split(" ")
    assert parts[0] == "SAPISIDHASH"
    assert parts[1].startswith("1700000000_")
    assert parts[2] == "SAPISID1PHASH"
    assert parts[4] == "SAPISID3PHASH"

    html = '{"other":"123","d2zJAe":"AIzaSyAPW83vTESTKEY1234567890abcdefg","PI9WOb":"CAMS0gYV_TEST_SERVER_TOKEN_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ","x":1}'
    assert ps.extract_process_session_api_key(html) == "AIzaSyAPW83vTESTKEY1234567890abcdefg"
    assert ps.extract_process_session_api_key("<html></html>") is None
    assert ps.extract_process_session_server_token(html) == "CAMS0gYV_TEST_SERVER_TOKEN_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert ps.extract_process_session_server_token("<html></html>") is None


def test_process_session_models_default_and_override(monkeypatch):
    monkeypatch.delenv("GEMINI_API_PROCESS_SESSION_MODELS", raising=False)
    assert ps.process_session_models() == frozenset({"hydrogen", "neon", "carbon"})

    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon,carbon,unknown")
    assert ps.process_session_models() == frozenset({"hydrogen", "neon", "carbon"})

    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon")
    assert ps.process_session_models() == frozenset({"hydrogen", "neon"})

    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen")
    assert ps.process_session_models() == frozenset({"hydrogen"})


def test_init_frame_temporary_and_continuation_encoding():
    temp_pb = ps.build_init_frame(
        model_id="56fdd199312815e2",
        model_number=1,
        thinking_level_id=4,
        req_uuid="REQ-UUID-1",
        temporary=True,
    )
    # Extract inner message: outer[1] -> field 8 -> field 5 -> field 1
    m1 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(temp_pb) if wt == 2)
    m8 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(m1[1]) if wt == 2)
    m5 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(m8[8]) if wt == 2)
    m_in = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(m5[5]) if wt == 2)
    inner_fields = {fn: val for fn, _, val in ps.iter_pb_fields(m_in[1])}
    assert inner_fields[46] == 1
    assert inner_fields[80] == 1
    assert inner_fields[81] == 4
    assert inner_fields[97] == 1
    assert 72 not in inner_fields

    cont_pb = ps.build_init_frame(
        model_id="56fdd199312815e2",
        model_number=1,
        thinking_level_id=4,
        req_uuid="REQ-UUID-2",
        temporary=False,
        continuation=("c_1122334455667788", "AwAAAAAAAAAQANM7mBjXKZQp46NCJBo"),
    )
    cm1 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(cont_pb) if wt == 2)
    cm8 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(cm1[1]) if wt == 2)
    cm5 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(cm8[8]) if wt == 2)
    cm_in = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(cm5[5]) if wt == 2)
    c_fields = {fn: val for fn, _, val in ps.iter_pb_fields(cm_in[1])}
    assert 46 not in c_fields
    assert c_fields[97] == 0
    f72 = {fn: val.decode("utf-8") for fn, wt, val in ps.iter_pb_fields(c_fields[72]) if wt == 2}
    assert f72 == {1: "c_1122334455667788", 8: "AwAAAAAAAAAQANM7mBjXKZQp46NCJBo"}

    # Temporary multi-turn continuation keeps field 46 == 1 alongside field 72
    temp_cont_pb = ps.build_init_frame(
        model_id="56fdd199312815e2",
        model_number=1,
        thinking_level_id=4,
        req_uuid="REQ-UUID-3",
        temporary=True,
        continuation=("c_1122334455667788", "AwAAAAAAAAAQANM7mBjXKZQp46NCJBo"),
    )
    tcm1 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(temp_cont_pb) if wt == 2)
    tcm8 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(tcm1[1]) if wt == 2)
    tcm5 = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(tcm8[8]) if wt == 2)
    tcm_in = dict((fn, val) for fn, wt, val in ps.iter_pb_fields(tcm5[5]) if wt == 2)
    tc_fields = {fn: val for fn, _, val in ps.iter_pb_fields(tcm_in[1])}
    assert tc_fields[46] == 1
    assert tc_fields[97] == 0
    assert 72 in tc_fields


def test_webchannel_batch_draining_and_frame_parsing():
    # Build synthetic candidate protobuf with text + thoughts + continuation token
    cand = (
        ps.pb_str(1, "rc_abc123")
        + ps.pb_bytes(2, ps.pb_str(1, "Answer is 391."))
        + ps.pb_bytes(38, ps.pb_bytes(1, ps.pb_str(1, "17 * 23 = 391")))
    )
    ids = ps.pb_str(1, "c_deadbeef12345678") + ps.pb_str(2, "r_feedface12345678")
    m4_4 = ps.pb_bytes(2, ids) + ps.pb_bytes(5, cand) + ps.pb_str(26, "AwAAA_CONT_TOKEN")
    m7_1 = ps.pb_varint(1, 1) + ps.pb_bytes(4, ps.pb_bytes(4, m4_4))
    raw_pb = ps.pb_bytes(2, ps.pb_bytes(7, ps.pb_bytes(1, m7_1)))

    frame = ps.parse_process_session_frame(raw_pb)
    assert frame.cid == "c_deadbeef12345678"
    assert frame.rid == "r_feedface12345678"
    assert frame.rcid == "rc_abc123"
    assert frame.text == "Answer is 391."
    assert frame.thoughts == "17 * 23 = 391"
    assert frame.continuation_token == "AwAAA_CONT_TOKEN"
    assert frame.is_final_candidate is True

    b64 = base64.b64encode(raw_pb).decode("ascii")
    payload = f'[[1,["{b64}"]]]'
    framed = f"{len(payload)}\n{payload}\n"
    # Split mid-payload to verify incremental buffering
    b1, rem = ps.drain_webchannel_batches(framed[:12])
    assert b1 == [] and rem == framed[:12]
    b2, rem2 = ps.drain_webchannel_batches(rem + framed[12:])
    assert len(b2) == 1 and rem2 == ""
    assert b2[0][0][1][0] == b64


def test_http_api_defaults_all_chat_models_to_process_session_and_returns_native_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION", "1")
    monkeypatch.delenv("GEMINI_API_PROCESS_SESSION_MODELS", raising=False)

    ps_calls: list[dict[str, Any]] = []
    sg_calls: list[dict[str, Any]] = []
    deleted: list[str] = []
    scheduled: list[tuple[str, dict[str, Any]]] = []
    fail_next_ps = False

    async def fake_ps(**kwargs):
        ps_calls.append(kwargs)
        if fail_next_ps:
            raise RuntimeError("transient processSession error")
        if kwargs.get("continuation"):
            cont_cid, cont_tok = kwargs["continuation"]
            assert cont_cid == "c_mt_ps" and cont_tok == "TOK_T1"
            yield ps.ProcessSessionChunk(
                text="REMEMBERED_8842",
                cid="c_mt_ps",
                rid="r_t2",
                rcid="rc_t2",
                continuation_token="TOK_T2",
                is_final=True,
            )
            return
        if "TEMP_PONG" in kwargs.get("prompt", ""):
            yield ps.ProcessSessionChunk(
                text="TEMP_PONG",
                cid="c_temp_ps",
                rid="r_temp_ps",
                rcid="rc_temp_ps",
                continuation_token="TOK_TEMP",
                is_final=True,
            )
            return
        yield ps.ProcessSessionChunk(
            text="OK_T1",
            cid="c_mt_ps",
            rid="r_t1",
            rcid="rc_t1",
            continuation_token="TOK_T1",
            is_final=True,
        )

    class FakeClient:
        _running = True
        build_label = "boq_test_bl"

        def start_chat(self, metadata=None, model=None):
            return SimpleNamespace(metadata=list(metadata) if metadata else [], model=model)

        async def generate_content_stream(self, **kwargs):
            sg_calls.append(kwargs)
            chat = kwargs["chat"]
            chat.metadata = ["c_sg_fallback", "r_sg", "rc_sg"]
            yield SimpleNamespace(
                text="SG_FALLBACK_OK",
                thoughts="",
                metadata=list(chat.metadata),
                images=[],
            )

    fake_client = FakeClient()

    async def fake_init():
        return fake_client

    async def fake_delete(cid: str) -> bool:
        deleted.append(cid)
        return True

    monkeypatch.setattr(http_api, "initialize_client", fake_init)
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(http_api, "_stream_process_session", fake_ps)
    monkeypatch.setattr(http_api, "delete_remote_chat", fake_delete)
    monkeypatch.setattr(http_api, "schedule_remote_chat_cleanup", lambda cid, **kw: scheduled.append((cid, kw)))

    app = http_api.create_app()
    with TestClient(app) as tc:
        # 1. One-shot Hydrogen -> processSession temporary=True STILL actively deletes any server-assigned c_... ID!
        r1 = tc.post("/v1/chat/completions", json={
            "model": "gemini-4-hydrogen",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Say TEMP_PONG"}],
        })
        assert r1.status_code == 200
        assert r1.json()["choices"][0]["message"]["content"] == "TEMP_PONG"
        assert ps_calls[-1]["temporary"] is True
        assert "c_temp_ps" in deleted
        temp_policies = [options for cid, options in scheduled if cid == "c_temp_ps"]
        assert temp_policies[0]["retain_chat"] is True
        assert temp_policies[-1]["retain_chat"] is False
        assert temp_policies[-1]["delete_after_seconds"] == 0

        # 2. Multi-turn Hydrogen -> Turn 1 + Turn 2 sticky continuation via ps: token (native temporary=True by default)
        r2a = tc.post("/v1/messages", json={
            "model": "gemini-4-hydrogen",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "Remember 8842"}],
        })
        assert r2a.status_code == 200
        assert r2a.json()["content"][0]["text"] == "OK_T1"
        assert r2a.headers["X-Gemini-Temporary-Chat"] == "1"
        assert ps_calls[-1]["temporary"] is True

        r2b = tc.post("/v1/messages", json={
            "model": "gemini-4-hydrogen",
            "max_tokens": 256,
            "messages": [
                {"role": "user", "content": "Remember 8842"},
                {"role": "assistant", "content": "OK_T1"},
                {"role": "user", "content": "What was the code?"},
            ],
        })
        assert r2b.status_code == 200
        assert r2b.headers["X-Gemini-Sticky-Session"] == "hit"
        assert r2b.json()["content"][0]["text"] == "REMEMBERED_8842"
        assert ps_calls[-1]["temporary"] is True

        # 2b. Neon defaults to native Chat without requiring a model allowlist override.
        r2n_default = tc.post("/v1/messages", json={
            "model": "gemini-4-neon",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "Neon default native chat"}],
        })
        assert r2n_default.status_code == 200
        assert r2n_default.json()["content"][0]["text"] == "OK_T1"
        assert r2n_default.headers["X-Gemini-Temporary-Chat"] == "1"
        assert ps_calls[-1]["model"] == "neon"
        assert ps_calls[-1]["temporary"] is True
        assert sg_calls == []

        monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon")
        r2n = tc.post("/v1/messages", json={
            "model": "gemini-4-neon",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "Neon opt-in non-task chat"}],
        })
        assert r2n.status_code == 200
        assert r2n.json()["content"][0]["text"] == "OK_T1"
        assert r2n.headers["X-Gemini-Temporary-Chat"] == "1"
        assert ps_calls[-1]["model"] == "neon"
        assert ps_calls[-1]["temporary"] is True
        monkeypatch.delenv("GEMINI_API_PROCESS_SESSION_MODELS", raising=False)

        # 3. Carbon also defaults to native Chat with native temporary=True.
        r3 = tc.post("/v1/chat/completions", json={
            "model": "gemini-4-carbon",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Carbon check"}],
        })
        assert r3.status_code == 200
        assert r3.json()["choices"][0]["message"]["content"] == "OK_T1"
        assert ps_calls[-1]["model"] == "carbon"
        assert ps_calls[-1]["temporary"] is True
        assert sg_calls == []

        # /health reports process_session_models and process_session_cooldowns
        r_health = tc.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["process_session_models"] == ["carbon", "hydrogen", "neon"]
        assert r_health.json()["chat_only"] is True
        assert r_health.json()["automatic_transport_fallback"] is False
        assert r_health.json()["process_session_cooldowns"] == {}
        assert r_health.json()["process_session_max_prompt_bytes"] == http_api._DEFAULT_PS_MAX_PROMPT_BYTES

        # 4. A native Chat failure preserves the original error and transport.
        fail_next_ps = True
        r4 = tc.post("/v1/chat/completions", json={
            "model": "gemini-4-hydrogen",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Fallback check"}],
        })
        assert r4.status_code == 502
        assert r4.json()["error"]["message"] == "transient processSession error"
        assert sg_calls == []


def test_process_session_health_cooldowns_and_refusal_preserve_native_chat(monkeypatch, tmp_path):
    limiter = http_api._ConcurrencyLimiter(max_concurrent=2, max_queued=4, queue_timeout=2.0)
    # 1st failure does not trip cooldown yet
    assert limiter.note_process_session_failure("neon", threshold=2, cooldown_seconds=60.0) == 0.0
    assert limiter.is_process_session_cooling_down("neon") is False
    # 2nd consecutive failure opens per-model cooldown without affecting hydrogen
    rem = limiter.note_process_session_failure("neon", threshold=2, cooldown_seconds=60.0)
    assert rem > 0.0
    assert limiter.is_process_session_cooling_down("neon") is True
    assert limiter.is_process_session_cooling_down("hydrogen") is False
    assert "neon" in limiter.process_session_cooldowns()
    # Success resets streak and clears cooldown
    limiter.note_process_session_success("neon")
    assert limiter.is_process_session_cooling_down("neon") is False
    assert limiter.process_session_cooldowns() == {}

    # A completed native refusal is returned directly without SDK generation.
    monkeypatch.setenv("GEMINI_API_SKIP_WARMUP", "1")
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION", "1")
    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon")
    ps_attempts = 0
    sg_attempts = 0

    async def refusing_ps(**kwargs):
        nonlocal ps_attempts
        ps_attempts += 1
        assert kwargs.get("first_content_timeout") is None
        yield ps.ProcessSessionChunk(
            text="I seem to be encountering an error. Can I try something else for you?",
            cid="c_refused_ps",
            rid="r_ref",
            rcid="rc_ref",
            continuation_token="TOK_REF",
            is_final=True,
        )

    class FakeClient:
        _running = True
        build_label = "boq_test_bl"

        def start_chat(self, metadata=None, model=None):
            return SimpleNamespace(metadata=list(metadata) if metadata else [], model=model)

        async def generate_content_stream(self, **kwargs):
            nonlocal sg_attempts
            sg_attempts += 1
            chat = kwargs["chat"]
            chat.metadata = ["c_sg_after_refusal", "r_sg", "rc_sg"]
            yield SimpleNamespace(text="TASK_FALLBACK_OK", thoughts="", metadata=list(chat.metadata), images=[])

    fake_client = FakeClient()

    async def fake_init():
        return fake_client

    async def fake_delete(_cid: str) -> bool:
        return True

    monkeypatch.setattr(http_api, "initialize_client", fake_init)
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(http_api, "_stream_process_session", refusing_ps)
    monkeypatch.setattr(http_api, "delete_remote_chat", fake_delete)
    monkeypatch.setattr(http_api, "schedule_remote_chat_cleanup", lambda *a, **kw: None)

    with TestClient(http_api.create_app()) as tc:
        r = tc.post("/v1/messages", json={
            "model": "gemini-4-neon",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "Hello neon"}],
        })
        assert r.status_code == 502
        assert r.json()["error"]["message"] == "I seem to be encountering an error. Can I try something else for you?"
        assert ps_attempts == 1
        assert sg_attempts == 0
