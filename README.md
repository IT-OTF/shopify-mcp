# Shopify MCP

![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)
![MCP](https://img.shields.io/badge/Model_Context_Protocol-compatible-01e9ac)
![Shopify Admin API](https://img.shields.io/badge/Shopify_Admin_GraphQL-2026--04-black)

A single MCP server exposing the full Shopify Admin GraphQL API read surface (version `2026-04`) through 6 universal tools. Read-only is enforced at the query-parser level: mutations are rejected before they ever reach Shopify, not merely discouraged. Multi-store by design: one server instance can serve many shops.

Built and maintained by [Scalably](https://scalably.io). Runs on the [Model Context Protocol](https://modelcontextprotocol.io). License: MIT.

> **Why read-only at the parser level?** Giving an AI agent write access to a live store is how you end up with a deleted product or a wrong-priced variant. This server enforces read-only by *parsing* every query and rejecting mutations before they leave the process, not by trusting the model to behave, and not by relying on Shopify-side scopes alone. It's the safety boundary an agent in production actually needs. ([more on the pattern](https://scalably.io/blog/how-to-build-mcp-server-python))

<!-- mcp-name: io.scalably/shopify-mcp -->

## Install

Claude Code:

```bash
claude mcp add shopify -e SHOPIFY_DOMAIN=my-store.myshopify.com -e SHOPIFY_ACCESS_TOKEN=shpat_... -- uvx scalably-shopify-mcp
```

Codex:

```bash
codex mcp add shopify --env SHOPIFY_DOMAIN=my-store.myshopify.com --env SHOPIFY_ACCESS_TOKEN=shpat_... -- uvx scalably-shopify-mcp
```

Claude Desktop: download `shopify-mcp.mcpb` from the latest GitHub release and open it.

## Setup

### Single store (simplest)

- `SHOPIFY_DOMAIN` or `SHOPIFY_SHOP_DOMAIN` - `<shop>.myshopify.com`
- Auth path A: `SHOPIFY_ACCESS_TOKEN` (legacy `shpat_`)
- Auth path B: `SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET` (Dev Dashboard custom app, client-credentials OAuth, 24h tokens auto-refreshed)

The single store registers under alias `default`; callers can omit the `shop` argument on tool calls.

### Multi-store (agency setups)

Set `SHOPIFY_STORES` to a JSON object mapping alias to store config:

```json
{
  "main":   {"domain": "my-store.myshopify.com",        "client_id": "...", "client_secret": "..."},
  "outlet": {"domain": "my-store-outlet.myshopify.com", "client_id": "...", "client_secret": "..."},
  "legacy": {"domain": "legacy-store.myshopify.com",    "access_token": "shpat_..."}
}
```

- Each store can use either `client_id` + `client_secret` (Dev Dashboard OAuth) or `access_token` (legacy `shpat_`).
- Aliases: `[a-z0-9][a-z0-9_-]{0,63}`, lowercase-normalized on load.
- Token cache is per-store-domain; one throttled store doesn't block others.

### Scopes needed (read-only)

Minimum viable: `read_products read_orders read_customers`.

Recommended baseline: `read_products read_orders read_customers read_inventory read_locations read_fulfillments read_discounts read_content read_themes read_files read_markets read_metaobjects read_metaobject_definitions read_reports read_translations read_locales read_shipping`.

Add `read_all_orders` for order history older than 60 days. Enable Protected customer data access in Dev Dashboard, Configuration, if the agent needs customer PII.

## Tools (6)

| Tool | What it does |
|---|---|
| `shopify_list_stores` | List all Shopify stores configured for this agent. Call first. |
| `shopify_graphql_query` | Arbitrary read-only GraphQL. Mutations rejected by the parser. |
| `shopify_graphql_introspect` | Schema introspection, full catalog or a single type. |
| `shopify_bulk_query` | Launch an async bulk export (JSONL). |
| `shopify_bulk_poll` | Poll a bulk operation status and download URL. |
| `shopify_shopifyql` | ShopifyQL analytics (SQL-like; requires `read_reports`). |

Every non-list tool takes an optional `shop` argument (alias or domain). Required when more than one store is configured; auto-selected when exactly one.

## Coverage

The full Admin GraphQL API read surface: any object, field, or connection accessible with the token's scopes is reachable via `shopify_graphql_query`. Anything large-scale (more than 10k records) should use `shopify_bulk_query`. Analytics goes through `shopify_shopifyql`.

## Configuration

| Variable | Required | Purpose |
|---|---|---|
| `SHOPIFY_DOMAIN`, `SHOPIFY_SHOP_DOMAIN` | one of these or `SHOPIFY_STORES` | Single-store admin domain, `<shop>.myshopify.com` |
| `SHOPIFY_ACCESS_TOKEN` | see above | Legacy `shpat_` access token (single-store auth path B) |
| `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` | see above | Dev Dashboard custom-app credentials (single-store auth path A) |
| `SHOPIFY_STORES` | no | JSON object mapping alias to store config; takes precedence over the single-store variables above |
| `SHOPIFY_STORE_<ALIAS>_DOMAIN`, `_CLIENT_ID`, `_CLIENT_SECRET`, `_ACCESS_TOKEN` | no | Prefix-key alternative to `SHOPIFY_STORES` for multi-store setups; one set of keys per store alias |
| `SHOPIFY_REQUEST_TIMEOUT_SECONDS` | no | HTTP request timeout in seconds (default 60) |
| `SHOPIFY_LOG_LEVEL` | no | INFO (default) or DEBUG |

## Read-only enforcement

Every query is parsed with `graphql-core` before transmission. The parser rejects:
- `subscription` operations (not supported by the Admin API anyway)
- Any top-level `mutation` except `bulkOperationCancel` (cancels an in-flight bulk job, no shop-data write)
- Malformed GraphQL (syntax errors)
- Queries over 100KB

`bulkOperationRunQuery` is not in the generic parser allowlist. Legitimate bulk exports go through the dedicated `shopify_bulk_query` tool, which validates the inner query with the same read-only check before wrapping it in the bulk mutation. Single source of truth, no reliance on Shopify-side validation.

## Rate limiting

Per-store cost-based leaky bucket (Shopify's model). Each response includes `extensions.cost.throttleStatus`. On `THROTTLED` errors, the server sleeps `ceil((requestedQueryCost - currentlyAvailable) / restoreRate)` seconds (minimum 1s) and retries up to 3 times before surfacing the error. Buckets are independent per store: a throttle on one store doesn't affect another.

## Reply shape

Tool replies mirror the underlying call rather than a uniform envelope. `shopify_list_stores` returns a JSON array of `{alias, domain, name, currency, auth_mode}`; every GraphQL-backed tool (`shopify_graphql_query`, `shopify_graphql_introspect`, `shopify_bulk_query`, `shopify_bulk_poll`, `shopify_shopifyql`) returns the raw Shopify Admin API response, `{"data": ..., "errors": ..., "extensions": ...}`, unwrapped. Tool-level failures (bad input, redacted transport errors) raise a plain error.

## Limits

100KB query size ceiling. Bulk exports: exactly one top-level connection per query, max 5 total connections, max depth 2, every nested connection node selects `id` without an alias; one bulk operation at a time per shop on API versions through 2025-10, up to 5 on 2026-01 and later. API version defaults to `2026-04`; override per call with `api_version="YYYY-MM"`.

## Verify

Each release lists the package version, the `.mcpb` sha256 and the production commit it was derived from in CHANGELOG.md. CI runs the tests and a clean install of the built wheel on every push.

## Privacy Policy (local mode)

In local mode, this connector runs locally, on your own machine, under your own Shopify credentials. It is a thin read-only bridge between your MCP client and Shopify's Admin API.

- **Data collection:** The connector collects no personal data and contains no telemetry, analytics, or external reporting. It does not phone home.
- **Data usage:** Shopify store data you query is returned to your local MCP client to fulfill your request, and is not used for any other purpose.
- **Data storage:** The connector stores nothing persistently. Access tokens are held in memory only for the life of the process and are never written to disk. The only network destination is Shopify's own API (`*.myshopify.com`), enforced by a domain allowlist.
- **Third-party sharing:** None. Data flows only between your machine and Shopify. No third party, including the connector's author, ever receives your data or credentials.
- **Retention:** No data is retained by the connector after the process exits.
- **Secret handling:** Access tokens, client secrets, and all Shopify token prefixes are redacted from logs and error messages.
- **Contact:** hello@scalably.io

The canonical hosted version of this policy: https://scalably.io/connector-privacy.html

## License

MIT. Copyright Scalably.

## Learn more

We write about building production MCP servers and AI agents at [scalably.io/blog](https://scalably.io/blog):
- [How to build an MCP server in Python](https://scalably.io/blog/how-to-build-mcp-server-python), the read-only enforcement pattern used here, from a server we run in production
- [What is an MCP server?](https://scalably.io/blog/what-is-an-mcp-server), the host/client/server model
- [MCP Inspector: debug your MCP server](https://scalably.io/blog/mcp-inspector-debug-mcp-server), the silent failures to watch for

## References

- [Shopify Admin GraphQL API](https://shopify.dev/docs/api/admin-graphql)
- [Client credentials grant](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant)
- [Rate limits](https://shopify.dev/docs/api/usage/rate-limits)
- [Bulk operations](https://shopify.dev/docs/api/usage/bulk-operations/queries)
- [ShopifyQL](https://shopify.dev/docs/api/shopifyql)

## Private remote pilot (Railway + Claude)

This fork supports the original local stdio command and a separate authenticated
Streamable HTTP entry point at `/mcp`. The original six-tool local mode is unchanged. The remote mode provides four
reporting tools: store discovery, approved GraphQL reads, schema introspection
and aggregate ShopifyQL. The remote server denies every mutation and does not
expose bulk export URLs. This is read-only reporting, not store editing.

### Configure Railway

1. In Railway, create a service from this GitHub fork and choose the
   security review branch in an isolated test service. Do not change the
   working deployment's branch until the review is approved. Railway automatically detects
   the Dockerfile, which configures the non-root Python runtime and startup.
   In the Deploy settings, set Healthcheck Path to `/healthz`, timeout to 120
   seconds, and restart on failure. New Railway services no longer support
   legacy railway.toml config; the dashboard settings are sufficient.
   Dependencies used for remote hosting are constrained to the tested
   versions in `requirements-railway.txt`.
2. Generate a public HTTPS domain in the service networking settings. Railway
   terminates TLS and injects `PORT` and `RAILWAY_PUBLIC_DOMAIN`. If using a
   custom domain, set `MCP_PUBLIC_HOST` to that hostname (no protocol or path).
3. In Railway Variables, set `MCP_BEARER_TOKEN` to a unique random credential
   generated locally with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   Save it securely. The service refuses to start without a valid token and
   hostname. Never include it in a URL, screenshot, commit or chat.
4. Configure both shops via the following Railway Variables. The app must be
   installed on each corresponding store, with only necessary read scopes.
   Use separate credentials for each shop when appropriate.

   | Alias | Variables |
   |---|---|
   | `d2c` | `SHOPIFY_STORE_D2C_DOMAIN`, `SHOPIFY_STORE_D2C_CLIENT_ID`, `SHOPIFY_STORE_D2C_CLIENT_SECRET` |
   | `b2b` | `SHOPIFY_STORE_B2B_DOMAIN`, `SHOPIFY_STORE_B2B_CLIENT_ID`, `SHOPIFY_STORE_B2B_CLIENT_SECRET` |

   Use each shop's `.myshopify.com` admin domain, not its storefront URL.
   For legacy access tokens, use the corresponding `_ACCESS_TOKEN` variable
   instead of the client ID/secret pair. Do not commit a populated .env file.
   The server can start without store credentials to test the MCP handshake;
   it cannot read Shopify until credentials are supplied.

5. Deploy and confirm Railway reports healthy. `GET /healthz` returns only
   `ok`; it does not establish that Shopify credentials are correct.
   All MCP requests, including initialization and tool listing, require the
   bearer credential.

### Connect Claude

Add a custom remote MCP connector with URL
`https://<railway-public-host>/mcp`. Use its Request headers settings
to set `Authorization` to `Bearer <your MCP token>` (not Shopify's token).
See [Claude's connector instructions](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities).

This fixed credential authorizes both shops: keep the pilot restricted to a
trusted individual; do not enable team-wide access. If multiple users need
different permissions, replace the shared credential with per-user OAuth
and store-level authorization before sharing it. Rotate the bearer token
in Railway and Claude immediately if it is exposed.

Try `shopify_list_stores`, then ask Claude for a product count in each alias
separately and compare against the correct Shopify admin. Ask for a small sales
report for each shop and compare against Shopify's reporting dashboard.
Do not enable unnecessary customer PII or broad read scopes. Use cursor pagination for large reports. Remote bulk operations are disabled
because signed export URLs would move access outside this connector's security
boundary. The remote policy allows only reviewed business field paths.

### Local tests (no real Shopify credentials)

```sh
python -m venv .venv
. .venv/bin/activate
pip install -c requirements-railway.txt '.[dev,remote]'
pytest -q
```

The offline tests cover the original read-only parser and manifests, the
authenticated MCP handshake and the four remote tools through mocked Shopify responses,
separate alias routing and token refresh, invalid credentials, and request
host/origin validation, privacy-policy bypass cases, paginated reporting, rate
limits, parallel token refresh, and local subprocess smoke tests for both entry points. An actual Railway deployment and Claude-to-Shopify
acceptance test are separate steps requiring service accounts and credentials.

### Remote hosting privacy

The upstream Privacy Policy above describes the local-only mode. In remote mode,
Railway hosts the server and Claude connects over HTTPS; queried Shopify data
is sent to the requesting MCP client. The service stores credentials in its
environment and tokens in memory, not in Git; access logs are disabled.
Railway and the MCP client have their own data processing and retention
policies. Keep real credentials out of the public repository, restrict
connector access and review the providers' data policies before production use.

## Remote production security

### Data boundary

Remote mode checks the requested GraphQL field paths, including fields inside
aliases and fragments, before any Shopify call. Only the reviewed API version
is accepted. Orders, line items, refunds, products and variants, inventory,
locations, discounts, draft orders, B2B companies and gift-card balances are
available through approved fields. Order tags, fulfillment-order status and quantities,
assigned warehouse names, shipment status and delivery timestamps are also approved. Direct customer and contact objects,
addresses, private notes, arbitrary metafields/JSON, payment details and gift
card codes are denied. Search filters on customer-related business resources
are restricted. The policy can be extended via reviewed code changes when
a reporting integration needs additional fields. Schema introspection is
metadata only; it does not override this access policy.

ShopifyQL accepts only approved aggregate metrics, business dimensions and
simple filters on those dimensions. It rejects the customers dataset and
personal contact fields. Shopify may require Level 2 protected-customer-data
access even for aggregate ShopifyQL. Do not enable that solely because it is
available. Shopify data returned by the connector is still commercially
sensitive; permitted titles, business names and other merchant-entered fields
may contain personal data. The policy is not a guarantee of PII-free text, nor
a replacement for individual access decisions.



For order-based fulfillment reporting, use a bounded selection such as:

```graphql
{
  orders(first: 50, query: "tag:wholesale") {
    nodes {
      id
      name
      tags
      fulfillmentOrders(first: 10) {
        nodes {
          status
          requestStatus
          assignedLocation { name location { id } }
          lineItems(first: 20) { nodes { sku totalQuantity remainingQuantity } }
        }
        pageInfo { hasNextPage endCursor }
      }
      fulfillments(first: 10) {
        status
        displayStatus
        createdAt
        deliveredAt
        totalQuantity
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
```

Use an explicit `first` between 1 and 250 for the shipment list; it is not a
cursor connection. Normal nested fan-out limits still apply. When complete
fulfillment-order coverage is required, Shopify also requires the appropriate
read-only fulfillment-order scopes for the locations used by the store
(`read_merchant_managed_fulfillment_orders` and/or
`read_third_party_fulfillment_orders`, or
`read_assigned_fulfillment_orders` for fulfillment services). Shopify may
return only the subset permitted by the app scopes. No write scope is needed.
Do not put contact information or other sensitive details in order tags.
Delivery addresses, tracking numbers/URLs, private fulfillment instructions,
and notes are not approved fields.

Remote bulk export launch, poll, and cancel are not exposed. Signed download
URLs can grant direct access to a large export without the MCP bearer token.
Use cursor pagination for normal reporting. If a very large workflow
requires streaming exports, design an authenticated export delivery path
before enabling bulk functionality. Do not silently re-enable the local tools.

### Capacity and dashboard workloads

Limits apply per running replica, shared by users of the connector:

| Variable | Default | Valid range | Purpose |
|---|---:|---:|---|
| MCP_REQUESTS_PER_MINUTE | 240 | 30–1200 | Sustained authenticated HTTP requests across both stores |
| MCP_REQUEST_BURST | 80 | 10–300 | Short bursts at dashboard refresh |
| MCP_MAX_CONCURRENT | 16 | 2–64 | In-flight authenticated requests and bounded blocking API workers |
| MCP_MAX_REQUEST_BYTES | 1048576 | 65536–4194304 | MCP request-body ceiling |
| MCP_MAX_RESPONSE_BYTES | 8388608 | 1048576–33554432 | Decoded Shopify response and tool-result ceiling |

Authenticated over-limit requests receive HTTP 429 with Retry-After; retry
with backoff. Invalid credentials use a separate bounded global budget and
cannot consume the authenticated request budget. Health probes disclose only
process health. Upstream throttling remains separate, and normal GraphQL
cursor pagination supports Shopify's 250-item page size. Nested fan-out
and exceptionally complex selections are bounded; split very wide queries
across pages or stores. Automatic token refresh synchronizes per Shopify
domain so concurrent reporting jobs share tokens safely. Shopify's plan,
query cost limits, app scopes, and store permissions still apply. Raising
these settings increases resource usage; set a Railway usage cap and monitor
real dashboard performance before raising capacity.

### Hosting and operational controls

- Seal bearer and Shopify client secret variables in Railway after securely
  recording or preparing to rotate them. They still reach deployed code;
  they are not copied into PR previews/duplicated services. Never copy live
  credentials into a security-test environment.
- The bearer token remains a shared credential, not an individual identity.
  Store-level access cannot be inferred from Claude's connector user. Restrict
  the Claude connector to trusted users authorized for both stores; replace
  shared authorization with per-user OAuth before granting differing access.
- Add an inbound Railway edge rule allowing Claude's published outbound IP
  ranges if the plan supports it. Keep bearer auth enabled: these ranges
  identify Anthropic infrastructure, not an individual organization.
  Do not rely on unverified forwarded IP headers inside application code.
  Reference: https://platform.claude.com/docs/en/api/ip-addresses and
  https://docs.railway.com/networking/edge-rules .
- Shopify's separate app IP allowlist restricts Admin API access to approved
  source networks. Railway stable **outbound** IPs require its Pro plan;
  do not enable a Shopify allowlist until a fixed outbound address is verified.
  Reference: https://help.shopify.com/en/manual/apps/securing-custom-apps and
  https://docs.railway.com/networking/static-outbound-ips .
- Require MFA/passkeys and reviewed changes on the GitHub deployment branch.
  Avoid automatic deploys from a review branch containing unverified changes.
  Keep Railway access restricted. Anyone authorized to deploy code may be able
  to access runtime credentials, including sealed variables.
- Review Railway logs for tool name, configured shop alias, outcome and
  duration. Authentication rejects are sampled and aggregated. Application
  audit logs do not record bearer values, request bodies, GraphQL arguments,
  or Shopify responses. Railway and Claude have separate logging/retention
  policies; do not share private chat outputs outside the intended workspace.
- Re-run the test suite and dependency audit before each release. Keep the
  container base image and pinned packages patched. The allowlist and tests
  are defense-in-depth, not a guarantee against future vulnerabilities.
- If a credential may have leaked, rotate the bearer in Railway and Claude,
  rotate the Shopify app secret (update both aliases), and review access logs.
  To stop access immediately, disable the connector/service or uninstall the
  Shopify app from both affected stores as appropriate.
