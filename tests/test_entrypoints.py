"""Start actual local processes, without any real Shopify configuration."""
import asyncio
import os
import secrets
import socket
import subprocess
import sys
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client


TOOL_NAMES = {
    "shopify_list_stores", "shopify_graphql_query", "shopify_graphql_introspect",
    "shopify_bulk_query", "shopify_bulk_poll", "shopify_shopifyql",
}


REMOTE_TOOL_NAMES = TOOL_NAMES - {"shopify_bulk_query", "shopify_bulk_poll"}


def clean_env():
    return {key: value for key, value in os.environ.items()
            if not key.startswith(("SHOPIFY_", "MCP_", "RAILWAY_", "FASTMCP_"))}


def test_stdio_entrypoint():
    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "scalably_shopify_mcp"],
                                       env=clean_env())
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                assert {t.name for t in (await client.list_tools()).tools} == TOOL_NAMES

    asyncio.run(run())


def test_remote_entrypoint():
    with socket.socket() as sock:
        sock.bind(("localhost", 0))
        port = sock.getsockname()[1]
    token = secrets.token_urlsafe(32)
    base = f"http://localhost:{port}"
    env = {**clean_env(), "PORT": str(port), "MCP_PUBLIC_HOST": "localhost", "MCP_BEARER_TOKEN": token}
    proc = subprocess.Popen([sys.executable, "-m", "scalably_shopify_mcp.remote"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        with httpx.Client(trust_env=False, timeout=1) as http:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    if http.get(base + "/healthz").status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                raise AssertionError("Remote service did not become healthy")
            assert http.post(base + "/mcp").status_code == 401

        async def run():
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, trust_env=False
            ) as http:
                async with streamable_http_client(base + "/mcp", http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        assert {t.name for t in (await client.list_tools()).tools} == REMOTE_TOOL_NAMES
                        result = await client.call_tool("shopify_list_stores", {})
                        assert not result.isError and result.content[0].text == "[]"

        asyncio.run(run())
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
