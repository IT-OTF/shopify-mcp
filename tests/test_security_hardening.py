"""Regression tests for remote privacy, request budgets and bounded responses."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import threading
import time

import httpx
import pytest
import requests
from starlette.responses import PlainTextResponse

from scalably_shopify_mcp import remote, server
from scalably_shopify_mcp.remote_policy import (
    PolicyError, validate_api_version, validate_graphql, validate_shopifyql,
)


@pytest.mark.parametrize("query,variables", [
    ("{ shop { name currencyCode ianaTimezone } currentAppInstallation { accessScopes { handle } } }", None),
    ("{ products(first: 250) { nodes { title handle variants(first: 50) { nodes { sku price } } } pageInfo { hasNextPage endCursor } } }", None),
    ('query Report($first:Int!, $query:String, $after:String) { orders(first:$first, query:$query, after:$after) { edges { cursor node { id name createdAt displayFinancialStatus test currentTotalPriceSet { shopMoney { amount currencyCode } } totalRefundedSet { shopMoney { amount } } } } pageInfo { hasNextPage endCursor } } }',
     {"first": 250, "query": "created_at:>=2026-12-17 created_at:<2026-12-24"}),
    ("query Daily($n:Int=100) { orders(first:$n) { nodes { ...OrderMoney } } } fragment OrderMoney on Order { totalPriceSet { shopMoney { amount currencyCode } } }", {}),
    ('{ orders(first:100, query:"(financial_status:paid OR financial_status:partially_refunded) AND created_at:>=2026-12-01") { nodes { lineItems(first:250) { nodes { sku quantity discountedTotalSet { shopMoney { amount } } } } } } }', None),
    ('{ inventoryItems(first:100) { nodes { sku inventoryLevels(first:50) { nodes { location { name } quantities(names:["available","on_hand"]) { name quantity } } } } } }', None),
    ("{ companies(first:100) { nodes { name locations(first:10) { nodes { name } } } } }", None),
    ("{ discountNodes(first:20) { nodes { discount { __typename ... on DiscountCodeBasic { title status } } } } }", None),
    ("{ giftCards(first:100) { nodes { enabled expiresOn balance { amount currencyCode } } } }", None),
    ('query ($ids:[ID!]!) { nodes(ids:$ids) { ... on Product { title } ... on Order { totalPriceSet { shopMoney { amount } } } } }', {"ids": ["gid://shopify/Product/1", "gid://shopify/Order/2"]}),
])
def test_normal_business_queries(query, variables):
    validate_graphql(query, variables)


@pytest.mark.parametrize("query,variables", [
    ("{ customers(first:10) { nodes { email } } }", None),
    ("{ orders(first:10) { nodes { email } } }", None),
    ("{ orders(first:10) { nodes { safeAlias: email } } }", None),
    ("{ orders(first:10) { nodes { customer { id name } } } }", None),
    ("{ orders(first:10) { nodes { shippingAddress { phone } } } }", None),
    ("{ orders(first:10) { nodes { note } } }", None),
    ("{ orders(first:10) { nodes { customAttributes { key value } } } }", None),
    ("{ orders(first:10) { nodes { metafields(first:10) { nodes { value } } } } }", None),
    ("{ orders(first:10) { nodes { ...Sensitive } } } fragment Sensitive on Order { hidden: phone }", None),
    ("{ orders(first:10) { nodes { ... on Customer { email } } } }", None),
    ("query { orders(first:1) { nodes { ...Loop } } } fragment Loop on Order { ...Loop }", None),
    ("query { shop { name } } fragment Unused on Order { email }", None),
    ("query One { shop { name } } query Two { shop { name } }", None),
    ("mutation { bulkOperationCancel { bulkOperation { id } } }", None),
    ("mutation { productDelete(input:{}) { deletedProductId } }", None),
    ("{ shopifyqlQuery(query:\"FROM customers SHOW email\") { tableData { rows } } }", None),
    ("{ giftCards(first:5) { nodes { maskedCode } } }", None),
    ("{ companies(first:5) { nodes { mainContact { customer { email } } } } }", None),
    ('{ orders(first:5, query:"email:private@example.test") { nodes { id } } }', None),
    ('query($q:String!) { orders(first:5,query:$q) { nodes { id } } }', {"q": "name:1 OR customer_id:2"}),
    ('{ giftCards(first:5, query:"code:X") { nodes { id } } }', None),
    ("{ products(first:251) { nodes { title } } }", None),
    ("query($n:Int!) { products(first:$n) { nodes { title } } }", {"n": 251}),
    ("{ orders { nodes { id } } }", None),
    ("{ orders(first:250) { nodes { lineItems(first:250) { nodes { id } } } } }", None),
    ('{ node(id:"gid://shopify/Customer/1") { id } }', None),
    ('{ node(id:"gid://shopify/Product/1") { ... on Customer { email } } }', None),
])
def test_block_unapproved_queries(query, variables):
    # 250 x 250 is excessive; 100 x 250 is within the configured fan-out budget.
    with pytest.raises(PolicyError):
        validate_graphql(query, variables)


@pytest.mark.parametrize("query", [
    "FROM sales SHOW total_sales, orders, average_order_value SINCE -7d UNTIL yesterday",
    "FROM sales SHOW total_sales GROUP BY day SINCE 2026-12-17 UNTIL 2026-12-23",
    "FROM sales SHOW net_sales BY product_title ORDER BY net_sales DESC LIMIT 100 SINCE -30d",
    'FROM products SHOW net_items_sold WHERE product_title = "Fruit bar" GROUP BY product_variant_sku SINCE -30d',
    "FROM sessions SHOW sessions, conversion_rate GROUP BY referrer_source SINCE -14d",
])
def test_aggregate_shopifyql(query):
    validate_shopifyql(query)


@pytest.mark.parametrize("query", [
    "FROM customers SHOW email",
    "FROM sales SHOW total_sales GROUP BY customer_email",
    "FROM sales SHOW customer_name",
    'FROM orders SHOW total_sales WHERE email = "sample@example.test"',
    "FROM sales SHOW total_sales; FROM customers SHOW email",
    "FROM sales SHOW sum(customer_name)",
    "FROM sales SHOW total_sales LIMIT 10001",
])
def test_reject_sensitive_shopifyql(query):
    with pytest.raises(PolicyError):
        validate_shopifyql(query)


def test_remote_api_version_pinned():
    validate_api_version(None)
    validate_api_version(server.SHOPIFY_API_VERSION)
    with pytest.raises(PolicyError):
        validate_api_version("unstable")


def test_rate_limits_do_not_lock_out_valid_clients(monkeypatch):
    token = secrets.token_urlsafe(32)
    called = []

    async def app(scope, receive, send):
        called.append(scope["path"])
        await PlainTextResponse("ok")(scope, receive, send)

    gate = remote._BearerGate(app, token, remote.Limits(rpm=240, burst=10, concurrent=2))
    # Separate invalid traffic bucket; force exhaustion without sending a flood.
    gate.invalid_bucket.tokens = 0
    gate.valid_bucket.updated = gate.invalid_bucket.updated = time.monotonic()
    gate.invalid_bucket.rate = gate.valid_bucket.rate = 0
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="http://localhost") as client:
            assert (await client.get("/mcp")).status_code == 429
            valid = {"Authorization": f"Bearer {token}"}
            for _ in range(10):
                assert (await client.post("/mcp", headers=valid)).status_code == 200
            blocked = await client.post("/mcp", headers=valid)
            assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "1"
            assert (await client.get("/healthz")).status_code == 200
            assert len(called) == 10
    asyncio.run(run())


def test_concurrent_requests_are_bounded_and_released():
    token = secrets.token_urlsafe(32)
    async def run():
        release, entered = asyncio.Event(), asyncio.Event()
        running = 0
        async def app(scope, receive, send):
            nonlocal running
            running += 1
            if running == 2:
                entered.set()
            await release.wait()
            await PlainTextResponse("ok")(scope, receive, send)
        gate = remote._BearerGate(app, token, remote.Limits(concurrent=2))
        auth = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="http://localhost") as client:
            tasks = [asyncio.create_task(client.post("/mcp", headers=auth)) for _ in range(2)]
            await asyncio.wait_for(entered.wait(), 2)
            assert (await client.post("/mcp", headers=auth)).status_code == 429
            release.set()
            assert [r.status_code for r in await asyncio.gather(*tasks)] == [200, 200]
            assert gate.in_flight == 0
            assert (await client.post("/mcp", headers=auth)).status_code == 200
    asyncio.run(run())


def test_rate_limit_refills_for_automated_reporting(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(remote.time, "monotonic", lambda: now[0])
    bucket = remote._Bucket(240, 80)
    assert all(bucket.take() for _ in range(80))
    assert not bucket.take()
    for second in range(1, 61):
        now[0] = float(second)
        assert all(bucket.take() for _ in range(4))
        assert not bucket.take()


def test_token_refresh_is_single_flight_for_parallel_jobs(monkeypatch):
    monkeypatch.setattr(server, "_TOKEN_CACHE", {})
    exchanges = []
    lock = threading.Lock()
    def exchange(cfg):
        with lock:
            exchanges.append(cfg["domain"])
        time.sleep(0.02)
        return "mock-token", time.time() + 3600
    monkeypatch.setattr(server, "_exchange_client_credentials", exchange)
    cfg = {"domain":"mock-d2c.myshopify.com"}
    with ThreadPoolExecutor(max_workers=12) as pool:
        tokens = list(pool.map(lambda _: server._get_access_token(cfg), range(30)))
    assert set(tokens) == {"mock-token"}
    assert exchanges == [cfg["domain"]]


def test_response_size_bound_closes_stream(monkeypatch):
    class Response:
        status_code = 200
        closed = False
        def raise_for_status(self):
            pass
        def iter_content(self, chunk_size):
            yield b"x" * 65536
            yield b"x" * 65536
        def close(self):
            self.closed = True
    response = Response()
    def fake_post(*args, **kwargs):
        assert kwargs["stream"] is True
        return response
    monkeypatch.setattr(requests, "post", fake_post)
    cfg = {"domain":"mock-d2c.myshopify.com", "access_token":"mock"}
    marker = server.REMOTE_RESPONSE_LIMIT.set(65536)
    try:
        with pytest.raises(ValueError, match="remote size limit"):
            server._graphql_call(cfg, "{ shop { name } }")
        assert response.closed
    finally:
        server.REMOTE_RESPONSE_LIMIT.reset(marker)


def test_request_limit_configuration(monkeypatch):
    monkeypatch.setenv("MCP_REQUESTS_PER_MINUTE", "600")
    monkeypatch.setenv("MCP_REQUEST_BURST", "150")
    monkeypatch.setenv("MCP_MAX_CONCURRENT", "24")
    limits = remote.Limits.from_env()
    assert (limits.rpm, limits.burst, limits.concurrent) == (600, 150, 24)
    monkeypatch.setenv("MCP_MAX_CONCURRENT", "0")
    with pytest.raises(RuntimeError, match="MCP_MAX_CONCURRENT"):
        remote.Limits.from_env()

@pytest.mark.parametrize("query,variables", [
    ('{ orders(first:20, query:"tag:wholesale AND tag_not:cancelled") { nodes { id tags } } }', None),
    ("""query Report($n:Int!, $q:String!) {
        orders(first:50,query:$q) {
          nodes {
            id tags
            fulfillmentOrders(first:10) {
              nodes {
                status requestStatus fulfillBy
                assignedLocation { name location { id name } }
                deliveryMethod { methodType }
                lineItems(first:20) { nodes { sku totalQuantity remainingQuantity lineItem { id sku } } }
              }
              pageInfo { hasNextPage endCursor }
            }
            fulfillments(first:$n) {
              status displayStatus createdAt deliveredAt estimatedDeliveryAt totalQuantity
              location { id name }
              fulfillmentLineItems(first:10) { nodes { quantity lineItem { sku } } }
            }
            fulfillmentsCount { count }
          }
        }
      }""", {"n": 10, "q": "tag:wholesale"}),
    ('{ fulfillmentOrders(first:25,includeClosed:true,query:"status:OPEN updated_at:>=2026-12-01") { nodes { orderId order { name tags } fulfillments(first:10) { nodes { displayStatus } } } pageInfo { hasNextPage endCursor } } }', None),
    ('{ fulfillmentOrder(id:"gid://shopify/FulfillmentOrder/1") { status assignedLocation { name } } }', None),
    ('{ fulfillment(id:"gid://shopify/Fulfillment/1") { status totalQuantity } }', None),
    ('{ node(id:"gid://shopify/FulfillmentOrder/1") { ... on FulfillmentOrder { status } } }', None),
    ('query ($n:Int=10) { order(id:"gid://shopify/Order/1") { fulfillments(first:$n,query:"created_at:>=2026-12-01") { ...Shipment } } } fragment Shipment on Fulfillment { status createdAt }', {}),
])
def test_approved_fulfillment_reporting(query, variables):
    validate_graphql(query, variables)


@pytest.mark.parametrize("query,variables", [
    ('{ orders(first:10) { nodes { tags email } } }', None),
    ('{ orders(first:10) { nodes { fulfillmentOrders(first:10) { nodes { destination { address1 } } } } } }', None),
    ('{ fulfillmentOrders(first:10) { nodes { private: destination { firstName lastName phone } } } }', None),
    ('{ fulfillmentOrders(first:10) { nodes { assignedLocation { address1 } } } }', None),
    ('{ fulfillmentOrders(first:10) { nodes { deliveryMethod { additionalInformation { instructions } } } } }', None),
    ('{ fulfillmentOrders(first:10) { nodes { order { customer { email } } } } }', None),
    ('{ orders(first:10) { nodes { fulfillments(first:10) { trackingInfo { number url } } } } }', None),
    ('{ orders(first:10) { nodes { fulfillments(first:10) { originAddress { address1 } } } } }', None),
    ('{ fulfillment(id:"gid://shopify/Fulfillment/1") { order { shippingAddress { phone } } } }', None),
    ('{ fulfillmentOrder(id:"gid://shopify/FulfillmentOrder/1") { lineItems(first:10) { nodes { lineItem { customAttributes { key value } } } } } }', None),
    ('{ fulfillmentOrder(id:"gid://shopify/FulfillmentOrder/1") { ...Private } } fragment Private on FulfillmentOrder { masked: destination { email } }', None),
    ('{ fulfillmentOrders(first:10, query:"email:private@example.test") { nodes { id } } }', None),
    ('query ($q:String!) { order(id:"gid://shopify/Order/1") { fulfillments(first:10, query:$q) { status } } }', {"q": "email:private@example.test"}),
    ('{ orders(first:250) { nodes { fulfillments(first:250) { status } } } }', None),
    ('{ orders(first:1) { nodes { fulfillments { status } } } }', None),
    ('query ($n:Int!) { orders(first:1) { nodes { fulfillments(first:$n) { status } } } }', {"n": 251}),
    ('{ orders(first:1) { nodes { fulfillments(first:0) { status } } } }', None),
    ('{ fulfillmentOrders(first:250) { nodes { fulfillments(first:250) { status } } } }', None),
    ('mutation { tagsAdd(id:"gid://shopify/Order/1",tags:["sample"]) { node { id } } }', None),
    ('mutation { fulfillmentCreate(fulfillment:{}) { fulfillment { id } } }', None),
])
def test_fulfillment_reporting_preserves_privacy_and_budgets(query, variables):
    with pytest.raises(PolicyError):
        validate_graphql(query, variables)
