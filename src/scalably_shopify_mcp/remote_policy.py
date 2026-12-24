"""Fail-closed data policy for the cloud reporting connector.

This intentionally exposes a narrower Admin API surface than local stdio.
The maps describe the approved selection tree, not the entire Shopify schema.
Unknown roots, object paths and fields require a reviewed policy update.
"""
from __future__ import annotations

import re
from typing import Any

from graphql import GraphQLError, Undefined, parse, value_from_ast_untyped
from graphql.language.ast import (
    FieldNode, FragmentDefinitionNode, FragmentSpreadNode, InlineFragmentNode,
    OperationDefinitionNode, OperationType,
)

from .server import MAX_QUERY_BYTES, SHOPIFY_API_VERSION


class PolicyError(ValueError):
    """A request was rejected before reaching Shopify."""


def fields(scalars: str = "", **children: str) -> dict[str, str | None]:
    return {**dict.fromkeys(scalars.split()), **children}


# Positive path allowlist. In particular, no arbitrary JSON/metafields, customer
# or contact relations, addresses, notes, payment details, or gift card codes.
# Order names and company names are business identifiers, not customer names.
TYPES: dict[str, dict[str, str | None]] = {
    "QueryRoot": fields(
        shop="Shop", currentAppInstallation="AppInstallation", node="Node", nodes="Node",
        products="ProductConnection", product="Product", productsCount="Count",
        productVariants="ProductVariantConnection", productVariant="ProductVariant",
        productVariantsCount="Count", collections="CollectionConnection", collection="Collection",
        orders="OrderConnection", order="Order", ordersCount="Count",
        fulfillmentOrders="FulfillmentOrderConnection", fulfillmentOrder="FulfillmentOrder",
        fulfillment="Fulfillment",
        draftOrders="DraftOrderConnection", draftOrder="DraftOrder",
        inventoryItems="InventoryItemConnection", inventoryItem="InventoryItem",
        inventoryLevel="InventoryLevel", locations="LocationConnection", location="Location",
        discountNodes="DiscountNodeConnection", discountNode="DiscountNode",
        codeDiscountNodes="DiscountCodeNodeConnection", codeDiscountNode="DiscountCodeNode",
        automaticDiscountNodes="DiscountAutomaticNode" + "Connection", automaticDiscountNode="DiscountAutomaticNode",
        companies="CompanyConnection", company="Company",
        giftCards="GiftCardConnection", giftCard="GiftCard",
    ),
    "Shop": fields("id name currencyCode ianaTimezone timezoneOffset timezoneOffsetMinutes",
                   shopPolicies="ShopPolicy"),
    "ShopPolicy": fields("id title url type body"),
    "Node": fields("id"),
    "AppInstallation": fields("id", accessScopes="AccessScope"),
    "AccessScope": fields("handle"),
    "Count": fields("count precision"),
    "PageInfo": fields("hasNextPage hasPreviousPage startCursor endCursor"),
    "MoneyBag": fields(shopMoney="MoneyV2", presentmentMoney="MoneyV2"),
    "MoneyV2": fields("amount currencyCode"),
    "Product": fields(
        "id title handle status vendor productType totalInventory createdAt updatedAt publishedAt "
        "onlineStoreUrl requiresSellingPlan tracksInventory tags description",
        variants="ProductVariantConnection", collections="CollectionConnection",
        options="ProductOption", priceRangeV2="ProductPriceRangeV2", featuredImage="Image",
    ),
    "ProductOption": fields("id name position values", optionValues="ProductOptionValue"),
    "ProductOptionValue": fields("id name hasVariants"),
    "ProductPriceRangeV2": fields(minVariantPrice="MoneyV2", maxVariantPrice="MoneyV2"),
    "Image": fields("id url altText height width"),
    "SelectedOption": fields("name value"),
    "ProductVariant": fields("id title sku barcode price compareAtPrice inventoryQuantity "
                             "availableForSale inventoryPolicy createdAt updatedAt taxable",
                             product="Product", inventoryItem="InventoryItem",
                             selectedOptions="SelectedOption", image="Image"),
    "Collection": fields("id title handle updatedAt", products="ProductConnection", productsCount="Count"),
    "InventoryItem": fields("id sku tracked requiresShipping createdAt updatedAt",
                            variant="ProductVariant", variants="ProductVariantConnection",
                            inventoryLevels="InventoryLevelConnection", inventoryLevel="InventoryLevel",
                            unitCost="MoneyV2"),
    "InventoryLevel": fields("id updatedAt", item="InventoryItem", location="Location",
                             quantities="InventoryQuantity"),
    "InventoryQuantity": fields("id name quantity updatedAt"),
    "Location": fields("id name isActive fulfillsOnlineOrders hasActiveInventory",
                       inventoryLevels="InventoryLevelConnection"),
    "Order": fields(
        "id name number createdAt processedAt updatedAt closedAt cancelledAt cancelReason "
        "displayFinancialStatus displayFulfillmentStatus currencyCode presentmentCurrencyCode "
        "test confirmed taxesIncluded sourceName currentSubtotal" "LineItemsQuantity "
        "subtotalLineItemsQuantity totalWeight discountCodes tags",
        totalPriceSet="MoneyBag", currentTotalPriceSet="MoneyBag",
        subtotalPriceSet="MoneyBag", currentSubtotalPriceSet="MoneyBag",
        totalDiscountsSet="MoneyBag", currentTotalDiscountsSet="MoneyBag",
        totalTaxSet="MoneyBag", currentTotalTaxSet="MoneyBag",
        totalShippingPriceSet="MoneyBag", currentShippingPriceSet="MoneyBag",
        totalRefundedSet="MoneyBag", totalRefundedShippingSet="MoneyBag",
        totalReceivedSet="MoneyBag", netPaymentSet="MoneyBag",
        totalOutstandingSet="MoneyBag", originalTotalPriceSet="MoneyBag",
        currentTotalDutiesSet="MoneyBag", originalTotalDutiesSet="MoneyBag",
        lineItems="LineItemConnection", refunds="Refund", shippingLines="ShippingLineConnection",
        discountApplications="DiscountApplicationConnection", purchasingEntity="PurchasingEntity",
        fulfillmentOrders="FulfillmentOrderConnection", fulfillments="Fulfillment", fulfillmentsCount="Count",
    ),
    # Reporting-only shipment and fulfillment fields. Destination/origin addresses,
    # tracking URLs/numbers, event messages and delivery instructions stay private.
    "FulfillmentOrder": fields(
        "id orderId orderName orderProcessedAt status requestStatus createdAt updatedAt fulfillAt fulfillBy",
        assignedLocation="FulfillmentOrder" + "AssignedLocation", deliveryMethod="DeliveryMethod",
        lineItems="FulfillmentOrderLineItem" + "Connection", fulfillments="FulfillmentConnection", order="Order",
    ),
    "FulfillmentOrder" + "AssignedLocation": fields("name", location="Location"),
    "DeliveryMethod": fields("methodType minDeliveryDateTime maxDeliveryDateTime"),
    "FulfillmentOrderLineItem": fields(
        "id createdAt inventoryItemId productTitle sku variantTitle vendor requiresShipping totalQuantity remainingQuantity",
        lineItem="LineItem", variant="ProductVariant",
    ),
    "Fulfillment": fields(
        "id name status displayStatus createdAt updatedAt deliveredAt estimatedDeliveryAt inTransitAt totalQuantity requiresShipping",
        location="Location", fulfillmentLineItems="FulfillmentLineItemConnection",
        fulfillmentOrders="FulfillmentOrderConnection", order="Order",
    ),
    "FulfillmentLineItem": fields("id createdAt quantity", lineItem="LineItem",
                                  originalTotalSet="MoneyBag", discountedTotalSet="MoneyBag"),
    "LineItem": fields(
        "id title name sku vendor quantity currentQuantity refundableQuantity unfulfilledQuantity "
        "variantTitle taxable requiresShipping isGiftCard",
        product="Product", variant="ProductVariant",
        originalUnitPriceSet="MoneyBag", originalTotalSet="MoneyBag",
        discountedUnitPriceSet="MoneyBag", **{"discountedUnitPriceAfterAll" + "DiscountsSet": "MoneyBag"},
        discountedTotalSet="MoneyBag", totalDiscountSet="MoneyBag",
        discountAllocations="DiscountAllocation", taxLines="TaxLine",
    ),
    "TaxLine": fields("rate title ratePercentage", priceSet="MoneyBag"),
    "DiscountAllocation": fields(allocatedAmountSet="MoneyBag", discountApplication="DiscountApplication"),
    "ShippingLine": fields("id title code", originalPriceSet="MoneyBag", discountedPriceSet="MoneyBag",
                           taxLines="TaxLine"),
    "Refund": fields("id createdAt updatedAt", totalRefundedSet="MoneyBag",
                     refundLineItems="RefundLineItemConnection"),
    "RefundLineItem": fields("quantity restockType", subtotalSet="MoneyBag",
                             totalTaxSet="MoneyBag", lineItem="LineItem"),
    "DraftOrder": fields("id name status createdAt updatedAt completedAt currencyCode taxesIncluded",
                         totalPriceSet="MoneyBag", subtotalPriceSet="MoneyBag",
                         totalTaxSet="MoneyBag", totalDiscountsSet="MoneyBag",
                         lineItems="DraftOrderLineItemConnection", order="Order",
                         purchasingEntity="PurchasingEntity"),
    "DraftOrderLineItem": fields("id title name sku quantity variantTitle taxable",
                                 product="Product", variant="ProductVariant",
                                 originalUnitPriceSet="MoneyBag", discountedTotalSet="MoneyBag"),
    "Company": fields("id name createdAt updatedAt customerSince ordersCount locationsCount",
                      totalSpent="MoneyV2", locations="CompanyLocationConnection"),
    "CompanyLocation": fields("id name createdAt updatedAt ordersCount", company="Company"),
    # The union deliberately excludes PurchasingCustomer and companyContact.
    "PurchasingEntity": {},
    "PurchasingCompany": fields(company="Company", location="CompanyLocation"),
    "GiftCard": fields("id enabled createdAt updatedAt expiresOn",
                       balance="MoneyV2", initialValue="MoneyV2"),
    "DiscountNode": fields("id", discount="Discount"),
    "DiscountCodeNode": fields("id", codeDiscount="Discount"),
    "DiscountAutomaticNode": fields("id", automaticDiscount="Discount"),
    "Discount": {},
    "DiscountCodeBasic": fields("title status startsAt endsAt asyncUsageCount usageLimit appliesOncePerCustomer",
                                combinesWith="DiscountCombinesWith"),
    "DiscountCodeBxgy": fields("title status startsAt endsAt asyncUsageCount usageLimit appliesOncePerCustomer",
                               combinesWith="DiscountCombinesWith"),
    "DiscountCodeFreeShipping": fields("title status startsAt endsAt asyncUsageCount usageLimit appliesOncePerCustomer",
                                       combinesWith="DiscountCombinesWith"),
    "DiscountCodeApp": fields("title status startsAt endsAt asyncUsageCount usageLimit",
                              combinesWith="DiscountCombinesWith"),
    "DiscountAutomaticBasic": fields("title status startsAt endsAt asyncUsageCount", combinesWith="DiscountCombinesWith"),
    "DiscountAutomaticBxgy": fields("title status startsAt endsAt asyncUsageCount", combinesWith="DiscountCombinesWith"),
    "DiscountAutomaticApp": fields("title status startsAt endsAt asyncUsageCount", combinesWith="DiscountCombinesWith"),
    "DiscountAutomaticFreeShipping": fields("title status startsAt endsAt asyncUsageCount",
                                            combinesWith="DiscountCombinesWith"),
    "DiscountCombinesWith": fields("orderDiscounts productDiscounts shippingDiscounts"),
    "DiscountApplication": fields("allocationMethod targetSelection targetType index", value="PricingValue"),
    "DiscountCodeApplication": fields("code"),
    "AutomaticDiscountApplication": fields("title"),
    "ManualDiscountApplication": fields("title"),
    "ScriptDiscountApplication": fields("title"),
    "PricingValue": {},
    "PricingPercentageValue": fields("percentage"),
}
NODE_TYPES = {"Product", "ProductVariant", "Collection", "InventoryItem", "InventoryLevel",
              "Location", "Order", "DraftOrder", "Company", "CompanyLocation", "GiftCard",
              "DiscountNode", "DiscountCodeNode", "DiscountAutomaticNode", "FulfillmentOrder", "Fulfillment"}
POLYMORPHIC = {
    "Node": NODE_TYPES,
    "PurchasingEntity": {"PurchasingCompany"},
    "Discount": {"DiscountCodeBasic", "DiscountCodeBxgy", "DiscountCodeFreeShipping",
                 "DiscountCodeApp", "DiscountAutomaticBasic", "DiscountAutomaticBxgy",
                 "DiscountAutomaticApp", "DiscountAutomaticFreeShipping"},
    "DiscountApplication": {"DiscountCodeApplication", "AutomaticDiscountApplication",
                            "ManualDiscountApplication", "ScriptDiscountApplication"},
    "PricingValue": {"MoneyV2", "PricingPercentageValue"},
}
CONNECTION_NODES = (
    "Product", "ProductVariant", "Collection", "InventoryItem", "InventoryLevel", "Location", "Order",
    "LineItem", "ShippingLine", "RefundLineItem", "DraftOrder", "DraftOrderLineItem",
    "FulfillmentOrder", "Fulfillment", "FulfillmentOrderLineItem", "FulfillmentLineItem",
    "Company", "CompanyLocation", "GiftCard", "DiscountNode", "DiscountCodeNode", "DiscountAutomaticNode", "DiscountApplication",
)
for node in CONNECTION_NODES:
    TYPES[node + "Connection"] = fields(nodes=node, edges=node + "Edge", pageInfo="PageInfo")
    TYPES[node + "Edge"] = fields("cursor", node=node)

# Search expressions on protected/business records must use explicitly allowed
# filters; no customer/email/address searches or free-form matching.
SENSITIVE_FILTERS = {
    "Order": {"id", "name", "created_at", "updated_at", "processed_at", "cancelled_at",
              "closed_at", "financial_status", "fulfillment_status", "status", "source_name",
              "test", "location_id", "sku", "discount_code", "sales_channel", "return_status", "tag", "tag_not"},
    "FulfillmentOrder": {"id", "assigned_location_id", "status", "updated_at"},
    "Fulfillment": {"created_at", "updated_at"},
    "DraftOrder": {"id", "name", "created_at", "updated_at", "status", "source_name"},
    "Company": {"id", "name", "created_at", "updated_at"},
    "CompanyLocation": {"id", "name", "created_at", "updated_at"},
    "GiftCard": {"id", "created_at", "updated_at", "expires_on", "status", "enabled", "balance"},
}
# Shopify filters support unquoted/quoted values, date comparators, Boolean
# operators and parenthesized groups. No arbitrary field names on these roots.
FILTER_TOKEN = re.compile(
    r"""\s*(?:(?P<field>[A-Za-z_][A-Za-z_0-9]*):(?:[<>]=?|=)?"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s()]+)|(?P<op>AND|OR)\b|(?P<group>[()]))""",
    re.IGNORECASE,
)


def _check_filter(value: Any, object_type: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or len(value) > 8192:
        raise PolicyError("Search filter must be a bounded string")
    allowed = SENSITIVE_FILTERS.get(object_type)
    if not allowed:
        return
    index = 0
    while index < len(value):
        if not value[index:].strip():
            break
        token = FILTER_TOKEN.match(value, index)
        if not token:
            raise PolicyError("Use explicit approved search filters on orders, companies and gift cards")
        if token["field"] and token["field"].lower() not in allowed:
            raise PolicyError("Search filter is not allowed for this resource")
        index = token.end()


def validate_api_version(api_version: str | None) -> None:
    if api_version not in (None, SHOPIFY_API_VERSION):
        raise PolicyError("Remote queries must use the server's reviewed Shopify API version")


def validate_graphql(query: str, variables: dict[str, Any] | None = None) -> None:
    """Validate actual field names, fragments, arguments and bounded pagination."""
    if not isinstance(query, str) or len(query.encode("utf-8")) > MAX_QUERY_BYTES:
        raise PolicyError("GraphQL query exceeds the maximum size")
    if variables is not None and not isinstance(variables, dict):
        raise PolicyError("GraphQL variables must be an object")
    try:
        document = parse(query, max_tokens=8000)
    except (GraphQLError, RecursionError):
        raise PolicyError("Invalid or overly complex GraphQL document") from None
    operations = [d for d in document.definitions if isinstance(d, OperationDefinitionNode)]
    if len(operations) != 1 or operations[0].operation != OperationType.QUERY:
        raise PolicyError("Exactly one read-only GraphQL query is permitted")
    op = operations[0]
    fragments = {}
    for definition in document.definitions:
        if isinstance(definition, FragmentDefinitionNode):
            name = definition.name.value
            if name in fragments:
                raise PolicyError("Duplicate GraphQL fragment")
            fragments[name] = definition
        elif definition is not op:
            raise PolicyError("Only queries and their fragments are permitted")
    values = {v.variable.name.value: value_from_ast_untyped(v.default_value)
              for v in op.variable_definitions or () if v.default_value is not None}
    values.update(variables or {})
    selections = 0
    estimated_rows = 0
    used_fragments = set()

    def select_type(current: str, condition: str | None) -> str:
        if condition is None or condition == current:
            return current
        if condition in POLYMORPHIC.get(current, set()):
            return condition
        raise PolicyError("Fragment type is not approved for this selection")

    def walk(selection_set, current: str, depth: int, rows: int, active: frozenset[str]):
        nonlocal selections, estimated_rows
        if depth > 18:
            raise PolicyError("Query nesting is too deep; split into smaller requests")
        for selection in selection_set.selections:
            selections += 1
            if selections > 500:
                raise PolicyError("Query contains too many fields; split into smaller requests")
            if isinstance(selection, FragmentSpreadNode):
                name = selection.name.value
                if name in active or name not in fragments:
                    raise PolicyError("Recursive or undefined fragment")
                fragment = fragments[name]
                used_fragments.add(name)
                walk(fragment.selection_set, select_type(current, fragment.type_condition.name.value),
                     depth + 1, rows, active | {name})
                continue
            if isinstance(selection, InlineFragmentNode):
                walk(selection.selection_set,
                     select_type(current, selection.type_condition.name.value if selection.type_condition else None),
                     depth + 1, rows, active)
                continue
            if not isinstance(selection, FieldNode):
                raise PolicyError("Unknown GraphQL selection")
            name = selection.name.value  # Never trust the output alias.
            if name == "__typename":
                if selection.selection_set or selection.arguments:
                    raise PolicyError("Invalid type-name field")
                continue
            if name not in TYPES[current]:
                raise PolicyError(f"A requested field on {current} is not available in remote reporting mode")
            child = TYPES[current][name]
            args = {}
            for argument in selection.arguments or ():
                key = argument.name.value
                if key in args:
                    raise PolicyError("Duplicate GraphQL argument")
                args[key] = value_from_ast_untyped(argument.value, values)
            args = {k: v for k, v in args.items() if v is not Undefined}
            next_rows = rows
            if current == "QueryRoot" and name in {"node", "nodes"}:
                ids = [args.get("id")] if name == "node" else args.get("ids")
                if not isinstance(ids, list) or not 1 <= len(ids) <= 250:
                    raise PolicyError("Node lookups require 1–250 approved object IDs")
                for gid in ids:
                    match = re.fullmatch(r"gid://shopify/([A-Za-z]+)/(?:[0-9]+)", gid) if isinstance(gid, str) else None
                    if not match or match.group(1) not in NODE_TYPES:
                        raise PolicyError("Node ID is not an approved business resource")
                next_rows *= len(ids)
                estimated_rows += next_rows
            if "query" in args:
                search_type = (child or "").removesuffix("Connection")
                if name == "ordersCount":
                    search_type = "Order"
                _check_filter(args["query"], search_type)
            if current == "Order" and name == "fulfillments":
                # This Shopify field is a list, not a cursor connection. Require
                # an explicit first limit and include it in the fan-out budget.
                page = args.get("first")
                if "last" in args or type(page) is not int or not 1 <= page <= 250:
                    raise PolicyError("Order.fulfillments requires first between 1 and 250")
                next_rows *= page
                estimated_rows += next_rows
                if next_rows > 25000 or estimated_rows > 50000:
                    raise PolicyError("Query has too much nested fan-out; fetch smaller pages")
            if child and child.endswith("Connection"):
                bare = child.removesuffix("Connection")
                # Standard Shopify pagination: allow full pages, but cap combined
                # nested connection fan-out. Larger jobs can paginate/drill down.
                page = args.get("first", args.get("last"))
                if ("first" in args and "last" in args) or type(page) is not int or not 1 <= page <= 250:
                    raise PolicyError("Connections require first or last between 1 and 250")
                next_rows *= page
                estimated_rows += next_rows
                if next_rows > 25000 or estimated_rows > 50000:
                    raise PolicyError("Query has too much nested fan-out; fetch smaller pages")
                if "query" in args:
                    _check_filter(args["query"], bare)
            if child is None:
                if selection.selection_set:
                    raise PolicyError("Scalar field cannot contain further selections")
            elif selection.selection_set is None:
                raise PolicyError("Object fields require an explicit selection")
            else:
                walk(selection.selection_set, child, depth + 1, next_rows, active)

    walk(op.selection_set, "QueryRoot", 0, 1, frozenset())
    if set(fragments) != used_fragments:
        raise PolicyError("Unused GraphQL fragments are not permitted")


# ShopifyQL uses a separate grammar. Only aggregate reporting data is allowed;
# do not expose the customers dataset or arbitrary personally identifying
# dimensions. No macros/functions/free-form SQL. Filters use safe dimensions.
METRICS = {
    "total_sales", "net_sales", "gross_sales", "orders", "average_order_value", "discounts",
    "returns", "refunds", "taxes", "shipping_charges", "total_discounts", "net_items_sold",
    "quantity_ordered", "units_sold", "sessions", "conversion_rate", "online_store_visitors",
    "gross_profit", "gross_margin", "cost_of_goods_sold", "returning_customer_rate",
    "new_customers", "returning_customers", "inventory_quantity", "ending_inventory_units",
}
DIMENSIONS = {
    "day", "week", "month", "quarter", "year", "hour", "product_title", "product_variant_title",
    "product_variant_sku", "product_type", "product_vendor", "sales_channel", "channel",
    "order_source", "location_name", "inventory_location", "country", "region", "referrer_source",
}
DATASETS = {"sales", "orders", "products", "inventory", "sessions"}
# Use strict tokenization; quoted literals may not introduce identifiers.
QL_TOKEN = re.compile(r"""\s*(?:("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(\d{4}-\d{2}-\d{2}|-\d+[dwmqy]|-?\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z_0-9]*)|(>=|<=|!=|=|>|<|,|\(|\)))""")


def validate_shopifyql(query: str) -> None:
    if not isinstance(query, str) or not query.strip() or len(query) > 16000:
        raise PolicyError("ShopifyQL reporting query must be a bounded string")
    tokens = []
    index = 0
    while index < len(query):
        if not query[index:].strip():
            break
        m = QL_TOKEN.match(query, index)
        if not m:
            raise PolicyError("ShopifyQL uses an unsupported expression")
        tokens.append((next(i for i, g in enumerate(m.groups(), 1) if g is not None), m.group(0).strip()))
        index = m.end()
    if len(tokens) > 500:
        raise PolicyError("ShopifyQL query is too complex")
    pos = 0

    def peek():
        return tokens[pos][1].lower() if pos < len(tokens) else None

    def pop():
        nonlocal pos
        if pos >= len(tokens):
            raise PolicyError("Incomplete ShopifyQL query")
        token = tokens[pos]
        pos += 1
        return token

    def require(value):
        if pop()[1].lower() != value:
            raise PolicyError("Unexpected ShopifyQL clause")

    def ident(allowed):
        kind, value = pop()
        if kind != 3 or value.lower() not in allowed:
            raise PolicyError("ShopifyQL field or dataset is not approved for aggregate reporting")

    def names(allowed):
        ident(allowed)
        while peek() == ",":
            pop()
            ident(allowed)

    def date():
        kind, value = pop()
        if kind == 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}|-\d+[dwmqy]", value, re.I):
            return
        if kind == 1 and re.fullmatch(r"""["']\d{4}-\d{2}-\d{2}["']""", value):
            return
        if kind == 3 and value.lower() in {"today", "yesterday", "this_week", "last_week", "this_month",
                                          "last_month", "this_quarter", "last_quarter", "this_year", "last_year"}:
            return
        raise PolicyError("Unsupported ShopifyQL date")

    require("from")
    ident(DATASETS)
    require("show")
    names(METRICS)
    seen = set()
    while pos < len(tokens):
        clause = pop()[1].lower()
        if clause in seen:
            raise PolicyError("Duplicate ShopifyQL clause")
        seen.add(clause)
        if clause == "group":
            require("by")
            names(DIMENSIONS)
        elif clause == "by":
            names(DIMENSIONS)
        elif clause in {"since", "until"}:
            date()
        elif clause == "order":
            require("by")
            names(METRICS | DIMENSIONS)
            if peek() in {"asc", "desc"}:
                pop()
        elif clause == "limit":
            kind, limit = pop()
            if kind != 2 or not limit.isdigit() or not 1 <= int(limit) <= 10000:
                raise PolicyError("ShopifyQL LIMIT must be 1–10000")
        elif clause == "with":
            require("totals")
        elif clause == "where":
            # Simple AND/OR comparisons on approved business dimensions only.
            while True:
                ident(DIMENSIONS)
                if pop()[1] not in {"=", "!=", ">", "<", ">=", "<="}:
                    raise PolicyError("Unsupported ShopifyQL filter operator")
                if pop()[0] not in {1, 2}:
                    raise PolicyError("Filter values must be quoted strings or numeric literals")
                if peek() not in {"and", "or"}:
                    break
                pop()
        else:
            raise PolicyError("ShopifyQL clause is not approved for aggregate reporting")
