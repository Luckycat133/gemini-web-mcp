"""Domain failures retain their evidence and error flag over real stdio."""

import asyncio
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from scripts.smoke_mcp_protocol import _safe_environment
from src.onboarding import domain_result_from_call


_SERVER = """
import sys
sys.path.insert(0, sys.argv[1])
from src.domain import DomainErrorCode, DomainResult, LongOperationData, OperationState
from src.surfaces import assist, function

async def rejected(*args, **kwargs):
    return DomainResult.failure(
        DomainErrorCode.AUTH_REQUIRED,
        'Google rejected the Gemini session read from the browser.',
        details={'auth_reason': 'BROWSER_COOKIE_AUTH_REJECTED'},
    )

async def pending(*args, **kwargs):
    return DomainResult.success(LongOperationData(
        operation='gemini_generate_image', state=OperationState.ACCEPTED,
        operation_id='op_' + 'a' * 32,
    ), operation_state=OperationState.ACCEPTED)

assist._chat_service.generate_stream = rejected
function.submit_media = pending
function.main()
"""


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_stdio_domain_failure_sets_error_without_changing_payload(tmp_path, mode):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", _SERVER, str(Path(__file__).resolve().parents[1])],
        env=_safe_environment("function", tmp_path),
        cwd=tmp_path,
    )

    async def run():
        async with asyncio.timeout(30):
            async with Client(stdio_client(parameters), mode=mode, cache=None) as client:
                failure = await client.call_tool("ask-gemini", {"prompt": "synthetic"})
                rejected = await client.call_tool("ask-gemini", {"prompt": ""})
                pending = await client.call_tool("generate-image", {"prompt": "synthetic", "wait_seconds": 0})
                return failure, rejected, pending

    failure, rejected, pending = asyncio.run(run())
    assert failure.is_error is True
    payload = domain_result_from_call(failure)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert payload["error"]["message"] == "Google rejected the Gemini session read from the browser."
    assert "BROWSER_COOKIE_AUTH_REJECTED" in str(payload)
    # Unified MCP tools return a single actionable text block with typed _meta.domain_result.
    assert failure.structured_content is None
    assert len(failure.content) == 1
    assert "Google rejected the Gemini session read from the browser." in failure.content[0].text
    assert rejected.is_error is True
    assert domain_result_from_call(rejected)["error"]["code"] == "INVALID_ARGUMENT"
    assert pending.is_error is False
    assert domain_result_from_call(pending)["ok"] is True
    assert domain_result_from_call(pending)["data"]["operation_id"] == "op_" + "a" * 32
