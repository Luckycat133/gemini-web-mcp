"""Unit tests for src/error_handler.py and src/resources.py."""

from __future__ import annotations

import asyncio
import json

from src.error_handler import (
    ERROR_CODES,
    GeminiError,
    format_error_response,
    handle_error,
    wrap_tool_error,
)
from src.resources import default_prompts_resource, read_default_prompts


def test_gemini_error_attributes() -> None:
    err = GeminiError("NO_COOKIE", "missing psid", "set GEMINI_PSID")
    assert err.code == "NO_COOKIE"
    assert str(err) == "missing psid"
    assert err.solution == "set GEMINI_PSID"


def test_handle_error_patterns() -> None:
    assert handle_error(RuntimeError("psid is not set")) == ERROR_CODES["NO_COOKIE"]
    assert handle_error(RuntimeError("cookie expired")) == ERROR_CODES["INVALID_COOKIE"]
    assert handle_error(TimeoutError("request timeout")) == ERROR_CODES["NETWORK_ERROR"]
    assert handle_error(KeyError("session not found")) == ERROR_CODES["SESSION_NOT_FOUND"]
    assert handle_error(ValueError("model unavailable")) == ERROR_CODES["MODEL_UNAVAILABLE"]
    assert handle_error(RuntimeError("rate limit exceeded")) == ERROR_CODES["RATE_LIMIT"]
    assert handle_error(RuntimeError("pillow image load failed")) == ERROR_CODES["IMAGE_LOAD_FAILED"]

    fallback = handle_error(ValueError("unexpected failure"))
    assert fallback["actionable"] is False
    assert fallback["error_type"] == "ValueError"
    assert fallback["tool"] is None


def test_format_error_response_includes_tool_and_solution() -> None:
    content = format_error_response(ERROR_CODES["NO_COOKIE"])
    assert content.type == "text"
    assert "GEMINI_PSID" in content.text
    assert "gemini_get_cookie_from_browser" in content.text


def test_wrap_tool_error_catches_exceptions() -> None:
    @wrap_tool_error
    async def failing_tool() -> list:
        raise RuntimeError("cookie invalid")

    result = asyncio.run(failing_tool())
    assert len(result) == 1
    assert "Cookie" in result[0].text


def test_resources_default_prompts_readable() -> None:
    resource = default_prompts_resource()
    assert resource.is_file()
    raw = read_default_prompts()
    parsed = json.loads(raw)
    assert isinstance(parsed, (dict, list))
