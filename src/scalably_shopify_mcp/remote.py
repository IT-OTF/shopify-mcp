"""Authenticated, data-minimized Streamable HTTP entry point.

Run behind Railway's HTTPS proxy. The legacy local stdio entry point is
unchanged and is deliberately not exposed by this server.
"""
from __future__ import annotations

import logging
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import server
from .remote_policy import PolicyError, validate_api_version, validate_graphql, validate_shopifyql

AUDIT = logging.getLogger("shopify-mcp.security")


def _read_config() -> tuple[str, str]:
    token = os.environ.get("MCP_BEARER_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise RuntimeError("MCP_BEARER_TOKEN must be a random URL-safe token of 32-256 characters")
    host = os.environ.get("MCP_PUBLIC_HOST") or os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", host):
        raise RuntimeError("Set MCP_PUBLIC_HOST to the public hostname (no scheme, port or path)")
    return token, host.lower()


def _integer(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class Limits:
    rpm: int = 240
    burst: int = 80
    concurrent: int = 16
    request_bytes: int = 1024 * 1024
    response_bytes: int = 8 * 1024 * 1024

    @classmethod
    def from_env(cls) -> Limits:
        return cls(
            rpm=_integer("MCP_REQUESTS_PER_MINUTE", 240, 30, 1200),
            burst=_integer("MCP_REQUEST_BURST", 80, 10, 300),
            concurrent=_integer("MCP_MAX_CONCURRENT", 16, 2, 64),
            request_bytes=_integer("MCP_MAX_REQUEST_BYTES", 1024 * 1024, 65536, 4 * 1024 * 1024),
            response_bytes=_integer("MCP_MAX_RESPONSE_BYTES", 8 * 1024 * 1024, 1024 * 1024, 32 * 1024 * 1024),
        )


class _Bucket:
    """Bounded-memory token bucket; no user-controlled IP/header keys."""

    def __init__(self, rpm: int, burst: int):
        self.rate = rpm / 60
        self.burst = float(burst)
        self.tokens = float(burst)
        self.updated = time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class _BearerGate:
    """Authenticate before MCP; keep bad requests off the valid-client budget."""

    def __init__(self, app: ASGIApp, token: str, limits: Limits):
        self.app = app
        self.token = token.encode("ascii")
        self.valid_bucket = _Bucket(limits.rpm, limits.burst)
        self.invalid_bucket = _Bucket(120, 120)
        self.limit = limits.concurrent
        self.in_flight = 0
        self.denied = 0
        self.last_denial_log = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        if scope["path"] == "/healthz" and scope["method"] == "GET":
            await PlainTextResponse("ok", headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        values = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
        authorized = False
        if len(values) == 1:
            parts = values[0].split(b" ")
            authorized = (
                len(parts) == 2
                and parts[0].lower() == b"bearer"
                and secrets.compare_digest(parts[1], self.token)
            )
        if not authorized:
            self.denied += 1
            now = time.monotonic()
            if self.last_denial_log == 0.0 or now - self.last_denial_log >= 60:
                AUDIT.warning("auth_rejected count=%d", self.denied)
                self.denied = 0
                self.last_denial_log = now
            if not self.invalid_bucket.take():
                await self._busy(scope, receive, send)
            else:
                await PlainTextResponse(
                    "Unauthorized", status_code=401,
                    headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
                )(scope, receive, send)
            return

        if self.in_flight >= self.limit or not self.valid_bucket.take():
            await self._busy(scope, receive, send)
            return
        self.in_flight += 1
        try:
            async def no_cache(message):
                if message["type"] == "http.response.start":
                    headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                    message = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
                await send(message)

            await self.app(scope, receive, no_cache)
        finally:
            self.in_flight -= 1

    async def _busy(self, scope: Scope, receive: Receive, send: Send):
        await PlainTextResponse(
            "Too Many Requests; retry shortly", status_code=429,
            headers={"Retry-After": "1", "Cache-Control": "no-store"},
        )(scope, receive, send)


def _tools(limits: Limits, host: str) -> FastMCP:
    origins = [f"https://{host}", "https://claude.ai"]
    if host == "localhost":
        origins.extend(["http://localhost", "http://localhost:*"])
    instance = FastMCP(
        "shopify",
        instructions=(
            "Read-only business reporting. List stores first; select each store explicitly. "
            "Use paginated product, inventory, order, company and discount queries. "
            "Do not request customer identities, contact details, free-form private fields or bulk exports. "
            "ShopifyQL is limited to aggregate reporting and requires Shopify's reporting permissions. "
            "Current order totals and native Shopify reports can differ; label the metric source."
        ),
        debug=False,
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        max_request_body_size=limits.request_bytes,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, f"{host}:*"],
            allowed_origins=origins,
        ),
    )

    worker_limit = anyio.CapacityLimiter(limits.concurrent)

    def run(tool, shop, validation, fn):
        start = time.monotonic()
        alias = "all" if tool == "shopify_list_stores" else "unresolved"
        status = "denied"
        reset = server.REMOTE_RESPONSE_LIMIT.set(limits.response_bytes)
        try:
            validation()
            if shop is not None or tool != "shopify_list_stores":
                alias, _ = server._resolve_store(shop)
            status = "upstream_error"
            value = fn()
            if len(value.encode("utf-8")) > limits.response_bytes:
                raise PolicyError("Response is too large; paginate or select fewer fields")
            status = "ok"
            # Log only whether the upstream response contains errors, never
            # the error content, arguments, credentials, or returned records.
            try:
                payload = json.loads(value)
                if isinstance(payload, dict) and payload.get("errors"):
                    status = "shopify_error"
                if isinstance(payload, dict):
                    report = (payload.get("data") or {}).get("shopifyqlQuery") or {}
                    if report.get("parseErrors"):
                        status = "shopify_error"
            except (ValueError, AttributeError, TypeError):
                pass
            return value
        except PolicyError:
            status = "denied"
            raise
        except Exception as exc:
            # Don't surface upstream exception text with potentially sensitive data.
            # Preserve actionable bounded-query errors; Shopify GraphQL JSON errors
            # still return as normal data for the caller to interpret.
            if isinstance(exc, ValueError) and str(exc).startswith("Shopify response exceeded"):
                raise PolicyError("Response is too large; paginate or select fewer fields") from None
            raise ValueError("Shopify request could not complete; verify the shop alias, scopes or connection") from None
        finally:
            server.REMOTE_RESPONSE_LIMIT.reset(reset)
            AUDIT.info("tool=%s shop=%s outcome=%s duration_ms=%d",
                       tool, alias, status, (time.monotonic() - start) * 1000)

    async def shopify_list_stores(refresh: bool = False) -> str:
        """List configured stores, aliases, names and currencies; call first."""
        return await anyio.to_thread.run_sync(
            run, "shopify_list_stores", None, lambda: None, lambda: server.shopify_list_stores(refresh),
            limiter=worker_limit)

    async def shopify_graphql_query(query: str, variables: dict[str, Any] | None = None,
                              shop: str | None = None, api_version: str | None = None) -> str:
        """Read approved business fields with GraphQL. Use first/last 1–250 and pageInfo.
        Supports products, variants, orders, draft orders, inventory, locations,
        companies, gift card balances, discounts and shop metrics. No customer
        contact info, arbitrary private metadata, or mutations. For large
        queries, paginate rather than selecting many nested connections.
        """
        def validate():
            validate_api_version(api_version)
            validate_graphql(query, variables)
        return await anyio.to_thread.run_sync(
            run, "shopify_graphql_query", shop, validate,
            lambda: server.shopify_graphql_query(query, variables, shop, api_version), limiter=worker_limit)

    async def shopify_graphql_introspect(type_name: str | None = None, shop: str | None = None,
                                   api_version: str | None = None) -> str:
        """Inspect the Shopify schema (metadata only). The remote field policy
        may restrict available business fields even if Shopify's schema lists them.
        """
        def validate():
            validate_api_version(api_version)
        return await anyio.to_thread.run_sync(
            run, "shopify_graphql_introspect", shop, validate,
            lambda: server.shopify_graphql_introspect(type_name, shop, api_version), limiter=worker_limit)

    async def shopify_shopifyql(query: str, shop: str | None = None, api_version: str | None = None) -> str:
        """Run approved aggregate ShopifyQL metrics/dimensions for sales, orders,
        products, inventory or sessions. No customer dataset or contact fields.
        Shopify may require protected-data access even for aggregate queries.
        If unavailable, use approved Orders API fields and label the source.
        """
        def validate():
            validate_api_version(api_version)
            validate_shopifyql(query)
        return await anyio.to_thread.run_sync(
            run, "shopify_shopifyql", shop, validate,
            lambda: server.shopify_shopifyql(query, shop, api_version), limiter=worker_limit)

    for fn in (shopify_list_stores, shopify_graphql_query, shopify_graphql_introspect, shopify_shopifyql):
        instance.add_tool(fn, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True), structured_output=False)
    # No remote bulk start/poll/cancel: a presigned export URL bypasses the
    # connector's access controls. Local stdio retains its original tools.
    return instance


def create_app() -> ASGIApp:
    token, host = _read_config()
    limits = Limits.from_env()
    server.initialize()
    # Never enable verbose underlying tool/HTTP logging in the hosted mode.
    for name in ("mcp", "requests", "urllib3", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    server.LOGGER.setLevel(logging.INFO)
    AUDIT.setLevel(logging.INFO)
    return _BearerGate(_tools(limits, host).streamable_http_app(), token, limits)


def main() -> None:
    port = _integer("PORT", 8000, 1, 65535)
    uvicorn.run(create_app(), host="0." * 3 + "0", port=port, access_log=False)


if __name__ == "__main__":
    main()
