"""Offline integration tests exercising MCP over HTTP, not live Shopify stores."""
import asyncio
import json
import os
import secrets
import time
from urllib.parse import urlparse

import httpx
import pytest
import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from scalably_shopify_mcp import remote, server


@pytest.fixture
def remote_config(monkeypatch):
    # Isolate from any credentials in the environment running the test.
    for key in list(os.environ):
        if key.startswith(("SHOPIFY_", "MCP_", "RAILWAY_", "FASTMCP_")):
            monkeypatch.delenv(key, raising=False)
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("MCP_BEARER_TOKEN", token)
    monkeypatch.setenv("MCP_PUBLIC_HOST", "localhost")
    for alias in ("D2C", "B2B"):
        monkeypatch.setenv(f"SHOPIFY_STORE_{alias}_DOMAIN", f"mock-{alias.lower()}.myshopify.com")
        monkeypatch.setenv(f"SHOPIFY_STORE_{alias}_CLIENT_ID", f"mock-{alias}-id")
        monkeypatch.setenv(f"SHOPIFY_STORE_{alias}_CLIENT_SECRET", f"mock-{alias}-secret")
    monkeypatch.setattr(server, "_STORES", {})
    monkeypatch.setattr(server, "_TOKEN_CACHE", {})
    monkeypatch.setattr(server, "_STORE_META", {})
    monkeypatch.setattr(server.mcp, "_session_manager", None)
    monkeypatch.setattr(server.mcp, "settings", server.mcp.settings.model_copy(deep=True))
    return token


@pytest.mark.parametrize("value", ["", "too-short", " " * 40])
def test_missing_or_invalid_token_fails_closed(remote_config, monkeypatch, value):
    monkeypatch.setenv("MCP_BEARER_TOKEN", value)
    with pytest.raises(RuntimeError, match="MCP_BEARER_TOKEN"):
        remote.create_app()


def test_missing_host_fails_closed(remote_config, monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_HOST")
    with pytest.raises(RuntimeError, match="MCP_PUBLIC_HOST"):
        remote.create_app()


def test_railway_domain_fallback(remote_config, monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_HOST")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "example.up.railway.app")
    assert remote._read_config()[1] == "example.up.railway.app"


def test_authentication_and_host_origin(remote_config, monkeypatch):
    def forbidden_network(*args, **kwargs):
        pytest.fail("Unauthorized request reached Shopify")

    monkeypatch.setattr(requests, "post", forbidden_network)
    app = remote.create_app()

    async def run():
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
                auth = {"Authorization": f"Bearer {remote_config}"}
                health = await http.get("/healthz", headers={"Host": "healthcheck.railway.app"})
                assert health.status_code == 200 and health.text == "ok"
                assert health.headers["cache-control"] == "no-store"
                for method in ("GET", "POST", "DELETE", "OPTIONS"):
                    assert (await http.request(method, "/mcp")).status_code == 401
                for invalid in ("Bearer wrong", "Basic " + remote_config, "Bearer " + remote_config + " extra"):
                    assert (await http.post("/mcp", headers={"Authorization": invalid})).status_code == 401
                assert (await http.post("/mcp", params={"token": remote_config})).status_code == 401
                duplicate = [("Authorization", auth["Authorization"]), ("Authorization", auth["Authorization"])]
                assert (await http.post("/mcp", headers=duplicate)).status_code == 401
                headers = {**auth, "Accept": "application/json, text/event-stream"}
                init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1"},
                }}
                assert (await http.post("/mcp", headers={**headers, "Host": "evil.example"}, json=init)).status_code == 421
                assert (await http.post("/mcp", headers={**headers, "Origin": "https://evil.example"}, json=init)).status_code == 403
                result = await http.post("/mcp", headers=headers, json=init)
                assert result.status_code == 200 and result.json()["result"]["serverInfo"]["name"] == "shopify"
                assert result.headers["cache-control"] == "no-store"

    asyncio.run(run())


def test_all_six_tools_and_store_isolation(remote_config, monkeypatch):
    exchanges = {"d2c": 0, "b2b": 0}
    calls = []

    def fake_post(url, **kwargs):
        alias = urlparse(url).hostname.split(".")[0].split("-")[1]
        response = requests.Response()
        response.status_code = 200
        if url.endswith("/oauth/access_token"):
            assert kwargs["data"] == {"client_id": f"mock-{alias.upper()}-id",
                                     "client_secret": f"mock-{alias.upper()}-secret",
                                     "grant_type": "client_credentials"}
            exchanges[alias] += 1
            payload = {"access_token": f"mock-{alias}-token-{exchanges[alias]}", "expires_in": 86400}
        else:
            assert kwargs["headers"]["X-Shopify-Access-Token"] == f"mock-{alias}-token-{exchanges[alias]}"
            assert not kwargs["allow_redirects"]
            body = json.loads(kwargs["data"])
            query = body["query"]
            calls.append((alias, query))
            if "shop { name currencyCode }" in query:
                data = {"shop": {"name": f"Fixture {alias.upper()}", "currencyCode": "USD"}}
            elif "IntrospectType" in query:
                data = {"__type": {"name": body["variables"]["name"]}}
            elif "BulkExport" in query:
                assert "products" in body["variables"]["q"]
                data = {"bulkOperationRunQuery": {"bulkOperation": {"id": "gid://shopify/BulkOperation/7", "status": "CREATED"}}}
            elif "PollBulk" in query:
                data = {"node": {"id": body["variables"]["id"], "status": "COMPLETED"}}
            elif "ShopifyQL" in query:
                data = {"shopifyqlQuery": {"tableData": {"rows": [{"sales": 17 if alias == "d2c" else 29}]}}}
            else:
                data = {"products": {"nodes": [{"title": f"Product {alias.upper()}"}]}}
            payload = {"data": data}
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests, "post", fake_post)
    app = remote.create_app()

    async def run():
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {remote_config}"},
            ) as http:
                async with streamable_http_client("http://localhost/mcp", http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        tools = await client.list_tools()
                        assert {t.name for t in tools.tools} == {
                            "shopify_list_stores", "shopify_graphql_query",
                            "shopify_graphql_introspect", "shopify_bulk_query",
                            "shopify_bulk_poll", "shopify_shopifyql",
                        }

                        async def call(name, args):
                            result = await client.call_tool(name, args)
                            assert not result.isError, result
                            return json.loads(result.content[0].text)

                        stores = await call("shopify_list_stores", {})
                        assert {s["alias"]: s["name"] for s in stores} == {
                            "d2c": "Fixture D2C", "b2b": "Fixture B2B",
                        }
                        assert all(s["auth_mode"] == "client_credentials" for s in stores)
                        query = "{ products(first: 1) { nodes { title } } }"
                        for alias in ("d2c", "b2b"):
                            result = await call("shopify_graphql_query", {"shop": alias, "query": query})
                            assert result["data"]["products"]["nodes"][0]["title"] == f"Product {alias.upper()}"
                            result = await call("shopify_graphql_introspect", {"shop": alias, "type_name": "Product"})
                            assert result["data"]["__type"]["name"] == "Product"
                            result = await call("shopify_shopifyql", {"shop": alias, "query": "FROM sales SHOW total_sales"})
                            assert result["data"]["shopifyqlQuery"]["tableData"]["rows"][0]["sales"] == (17 if alias == "d2c" else 29)
                        result = await call("shopify_bulk_query", {"shop": "d2c", "query": query})
                        operation_id = result["data"]["bulkOperationRunQuery"]["bulkOperation"]["id"]
                        result = await call("shopify_bulk_poll", {"shop": "d2c", "operation_id": operation_id})
                        assert result["data"]["node"]["status"] == "COMPLETED"

                        before = len(calls)
                        for args in ({"query": query}, {"query": query, "shop": "unknown"},
                                     {"query": 'mutation { productDelete(input: {}) { deletedProductId } }', "shop": "d2c"}):
                            result = await client.call_tool("shopify_graphql_query", args)
                            assert result.isError, result
                        assert len(calls) == before
                        assert exchanges == {"d2c": 1, "b2b": 1}
                        # Expire only one shop token and confirm separate renewal.
                        server._TOKEN_CACHE["mock-d2c.myshopify.com"]["expires_at"] = time.time() - 1
                        await call("shopify_graphql_query", {"shop": "d2c", "query": query})
                        await call("shopify_graphql_query", {"shop": "b2b", "query": query})
                        assert exchanges == {"d2c": 2, "b2b": 1}

    asyncio.run(run())
