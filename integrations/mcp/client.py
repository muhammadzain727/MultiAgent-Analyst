import sys
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def create_client() -> Client:
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "integrations.mcp.ecommerce_server"],
        cwd=str(PROJECT_ROOT),
    )
    return Client(transport)


async def call_tool(tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
    async with create_client() as client:
        result = await client.call_tool(tool_name, arguments)
        if result.structured_content is None:
            raise RuntimeError(f"MCP tool '{tool_name}' returned no structured data.")
        return result.structured_content
