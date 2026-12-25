"""Regression contract for MCP SDK 2.4+ UntitledJsonSchema wrapper vs business schema titles."""

from __future__ import annotations

import asyncio

from mcp.server.mcpserver import MCPServer as SDKMCPServer
from pydantic import BaseModel

from src.adapters.mcp_sdk import ImageContent, MCPServer, TextContent


class _BusinessOutput(BaseModel):
    summary: str


def test_content_block_output_schema_carries_no_generated_top_level_title_and_preserves_business_title() -> None:
    """SDK 2.4+ strips generated wrapper titles while keeping adapter output schema parity."""

    async def capture() -> list[TextContent | ImageContent]:
        return [TextContent(type="text", text="Frame ready")]

    async def report() -> _BusinessOutput:
        return _BusinessOutput(summary="ok")

    async def tools_for(server):
        server.tool(structured_output=True)(capture)
        server.tool(structured_output=True)(report)
        return {tool.name: tool for tool in await server.list_tools()}

    sdk = asyncio.run(tools_for(SDKMCPServer("SDK")))
    compact = asyncio.run(tools_for(MCPServer("Project")))
    before = sdk["capture"].output_schema
    after = compact["capture"].output_schema
    assert before is not None and after is not None
    assert "title" not in before
    assert "title" not in after
    assert sdk["report"].output_schema is not None
    assert compact["report"].output_schema is not None
    assert compact["report"].output_schema.get("title") == sdk["report"].output_schema.get("title")
    assert compact["report"].output_schema == sdk["report"].output_schema
