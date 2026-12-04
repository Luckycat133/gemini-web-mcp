"""Unit tests for the lightweight Gemini Web HTTP API with sticky sessions."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from starlette.testclient import TestClient

from src import http_api


def _make_fake_client(calls: list[dict], *, images_on_turn: bool = False):
    class FakeChat:
        def __init__(self, metadata=None, model=None):
            self.metadata = list(metadata) if metadata else []
            self.model = model

    class FakeImage:
        title = "Render"

        async def save(self, path="temp", filename=None, verbose=False, client=None):
            target = Path(path) / (filename or "gen.png")
            target.write_bytes(b"PNGDATA")
            return str(target)

    class FakeClient:
        client = object()

        def start_chat(self, **kwargs):
            return FakeChat(**kwargs)

        async def generate_content_stream(self, **kwargs):
            chat = kwargs["chat"]
            calls.append({**kwargs, "initial_metadata": list(chat.metadata)})
            is_followup = bool(chat.metadata)
            if not is_followup:
                chat.metadata = ["c_sticky_1", "r_1", "rc_1"]
                yield SimpleNamespace(
                    thoughts_delta="plan...", thoughts="plan...", text_delta="Hello ", text="Hello ",
                    metadata=chat.metadata, images=[],
                )
                yield SimpleNamespace(
                    thoughts_delta="", thoughts="plan...", text_delta="world", text="Hello world",
                    metadata=chat.metadata, images=[FakeImage()] if images_on_turn else [],
                )
            else:
                chat.metadata = ["c_sticky_1", "r_2", "rc_2"]
                yield SimpleNamespace(
                    thoughts_delta="", thoughts="", text_delta="Second turn!", text="Second turn!",
                    metadata=chat.metadata, images=[],
                )

        async def generate_content(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                text="",
                metadata=["c_img_only", "r_i", "rc_i"],
                images=[FakeImage()],
            )

    return FakeClient()


def test_http_api_health_models_and_sticky_anthropic_reuse(monkeypatch, tmp_path):
    calls: list[dict] = []
    fake_client = _make_fake_client(calls, images_on_turn=True)
    deleted: list[str] = []

    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=fake_client))
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(http_api, "delete_remote_chat", AsyncMock(side_effect=lambda cid: deleted.append(cid) or True))

    with TestClient(http_api.create_app()) as tc:
        h = tc.get("/health")
        assert h.status_code == 200 and h.json()["service"] == "gemini-web-api"

        models = tc.get("/v1/models").json()["data"]
        assert any(m["id"] == "gemini-4-hydrogen" for m in models)

        # Turn 1 (miss) + multimodal image input + generated image output
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
        r1 = tc.post("/v1/messages", json={
            "model": "gemini-4-neon[1m]",
            "output_config": {"effort": "high"},
            "system": [{"type": "text", "text": "Be concise", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                {"type": "text", "text": "Turn one question"},
            ]}],
        })
        assert r1.status_code == 200
        assert r1.headers["x-gemini-sticky-session"] == "miss"
        assert r1.headers["x-gemini-chat-id"] == "c_sticky_1"
        body1 = r1.json()
        assert body1["content"][0] == {"type": "thinking", "thinking": "plan..."}
        text1 = body1["content"][1]["text"]
        assert "Hello world" in text1 and "/v1/media/" in text1
        assert calls[0]["model"] == "neon" and calls[0]["thinking_level"] == "high"
        assert len(calls[0]["files"]) == 1

        # Verify generated image downloadable via /v1/media/{filename}
        media_name = text1.split("/v1/media/")[1].split(")")[0]
        img_resp = tc.get(f"/v1/media/{media_name}")
        assert img_resp.status_code == 200 and img_resp.content == b"PNGDATA"

        # Turn 2 with prefix [U1, A1] -> sticky HIT, sends ONLY delta user prompt
        r2 = tc.post("/v1/messages", json={
            "model": "gemini-4-neon",
            "output_config": {"effort": "high"},
            "system": "Be concise",
            "messages": [
                {"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                    {"type": "text", "text": "Turn one question"},
                ]},
                {"role": "assistant", "content": [{"type": "text", "text": text1}]},
                {"role": "user", "content": "Followup question"},
            ],
        })
        assert r2.status_code == 200
        assert r2.headers["x-gemini-sticky-session"] == "hit"
        assert r2.headers["x-gemini-chat-id"] == "c_sticky_1"
        assert calls[1]["prompt"] == "Followup question"
        assert calls[1]["initial_metadata"] == ["c_sticky_1", "r_1", "rc_1"]
        assert "Second turn!" in r2.json()["content"][0]["text"]

    # Shutdown cleans up owned remote chat once
    assert deleted == ["c_sticky_1"]


def test_http_api_anthropic_sse_and_openai_routes(monkeypatch, tmp_path):
    calls: list[dict] = []
    fake_client = _make_fake_client(calls, images_on_turn=False)
    monkeypatch.setenv("GEMINI_API_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setattr(http_api, "initialize_client", AsyncMock(return_value=fake_client))
    monkeypatch.setattr(http_api, "get_gemini_client", lambda: fake_client)
    monkeypatch.setattr(http_api, "delete_remote_chat", AsyncMock(return_value=True))

    with TestClient(http_api.create_app()) as tc:
        # Anthropic SSE stream
        sse_resp = tc.post("/v1/messages", json={
            "model": "gemini-4-hydrogen-medium",
            "stream": True,
            "messages": [{"role": "user", "content": "Stream test"}],
        })
        assert sse_resp.status_code == 200
        raw = sse_resp.text
        assert "event: message_start" in raw
        assert '"type": "thinking_delta"' in raw
        assert '"type": "text_delta"' in raw
        assert "event: message_stop" in raw

        # OpenAI SSE stream
        oai = tc.post("/v1/chat/completions", json={
            "model": "gemini-4-hydrogen",
            "stream": True,
            "messages": [{"role": "user", "content": "OpenAI stream"}],
        })
        assert oai.status_code == 200
        assert "data: [DONE]" in oai.text
        data_lines = [line[6:] for line in oai.text.splitlines() if line.startswith("data: ") and line != "data: [DONE]"]
        parsed = [json.loads(item) for item in data_lines]
        assert any(p["choices"][0]["delta"].get("content") for p in parsed)

        # OpenAI image generations
        im = tc.post("/v1/images/generations", json={
            "model": "gemini-4-hydrogen",
            "prompt": "A small boat",
            "response_format": "b64_json",
        })
        assert im.status_code == 200
        im_data = im.json()["data"][0]
        assert "/v1/media/" in im_data["url"]
        assert base64.b64decode(im_data["b64_json"]) == b"PNGDATA"
