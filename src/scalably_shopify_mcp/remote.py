"""Authenticated Streamable HTTP entry point for a private remote pilot.

The original console script remains stdio. Run this module behind Railway's
HTTPS proxy; never expose an unencrypted public endpoint.
"""
import os
import re
import secrets

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import server


def _read_config() -> tuple[str, str]:
    token = os.environ.get("MCP_BEARER_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise RuntimeError("MCP_BEARER_TOKEN must be a random URL-safe token of 32-256 characters")
    host = os.environ.get("MCP_PUBLIC_HOST") or os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", host):
        raise RuntimeError("Set MCP_PUBLIC_HOST to the public hostname (no scheme, port or path)")
    return token, host.lower()


class _BearerGate:
    """Reject every unauthenticated HTTP method before it reaches MCP."""

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.token = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        # Railway probes may use its healthcheck hostname. No store data here.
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
            await PlainTextResponse(
                "Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        # Also prevent intermediaries from caching any authenticated response.
        async def no_cache(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                message = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
            await send(message)

        await self.app(scope, receive, no_cache)


def create_app() -> ASGIApp:
    """Validate auth first; then configure the existing six tools for HTTP."""
    token, host = _read_config()
    server.initialize()
    settings = server.mcp.settings
    settings.debug = False
    settings.streamable_http_path = "/mcp"
    settings.stateless_http = True
    settings.json_response = True
    origins = [f"https://{host}", "https://claude.ai"]
    if host == "localhost":
        origins.extend(["http://localhost", "http://localhost:*"])
    settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[host, f"{host}:*"],
        allowed_origins=origins,
    )
    return _BearerGate(server.mcp.streamable_http_app(), token)


def main() -> None:
    # Railway injects PORT. TLS is terminated at its public HTTPS proxy.
    port = int(os.environ.get("PORT", "8000"))
    if not 1 <= port <= 65535:
        raise RuntimeError("PORT must be between 1 and 65535")
    uvicorn.run(create_app(), host="0." * 3 + "0", port=port, access_log=False)


if __name__ == "__main__":
    main()
