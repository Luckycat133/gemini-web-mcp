"""Offline unit tests for /v1/processSession transport and HTTP API routing."""

from __future__ import annotations

import base64


from src.services import process_session_transport as ps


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
    assert ps.process_session_models() == frozenset({"hydrogen"})

    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon,carbon,unknown")
    assert ps.process_session_models() == frozenset({"hydrogen", "neon", "carbon"})

    monkeypatch.setenv("GEMINI_API_PROCESS_SESSION_MODELS", "hydrogen,neon")
    assert ps.process_session_models() == frozenset({"hydrogen", "neon"})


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
