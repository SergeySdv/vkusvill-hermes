import asyncio
import json
import logging
import os
import re
from datetime import timedelta
from importlib.resources import files
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult
from pydantic import TypeAdapter

from vv.auth import AuthStore, credentials, is_public_context
from vv.availability import context_info, stock_fields
from vv.errors import Code, VVError
from vv.models import CartPayload, ProductSnapshot, Request
from vv.normalize import normalize_product

ENDPOINT = "https://mcp.vkusvill.ru/mcp"
TOOLS = {
    "search": "vkusvill_products_search",
    "get": "vkusvill_product_details",
    "analogs": "vkusvill_product_analogs",
    "link": "vkusvill_cart_link_create",
    "barcode": "vkusvill_product_barcode",
    "discount": "vkusvill_products_discount",
    "recipes": "vkusvill_recipes",
    "shops": "vkusvill_shops",
    "orders": "vkusvill_orders_history",
    "favorite": "vkusvill_get_loved_product",
    "personal": "vkusvill_discounts_personal",
}


def configured_endpoint() -> str:
    value = os.environ.get("VV_MCP_TEST_URL")
    if value is None:
        return ENDPOINT
    parsed = urlsplit(value)
    if (
        os.environ.get("VV_TEST_MODE") != "1"
        or parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "::1")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/mcp"
        or parsed.query
        or parsed.fragment
    ):
        raise VVError(Code.INVALID_INPUT, "Test MCP requires explicit test mode and loopback /mcp.")
    return value


def transport_error(error: Exception, *, side_effect: bool = False) -> VVError:
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403):
        return VVError(Code.AUTH_REQUIRED, "This operation requires trusted OAuth onboarding.")
    if side_effect:
        return VVError(Code.OUTCOME_UNKNOWN, "Mutation outcome is unknown; do not retry blindly.")
    if isinstance(error, (httpx.TransportError, TimeoutError)) or (
        isinstance(error, McpError) and error.error.code == httpx.codes.REQUEST_TIMEOUT
    ):
        return VVError(Code.NETWORK_ERROR, "Provider connection failed.", retryable=True)
    return VVError(Code.PROVIDER_ERROR, "Provider request failed.")


def unpack_result(result: CallToolResult) -> dict:
    if result.isError:
        raise VVError(Code.PROVIDER_ERROR, "MCP tool returned an error.")
    if result.structuredContent is not None:
        return result.structuredContent
    if len(result.content) != 1 or result.content[0].type != "text":
        raise VVError(Code.SCHEMA_CHANGED, "Expected one JSON text block or structured content.")
    try:
        data = json.loads(result.content[0].text)
    except (ValueError, TypeError):
        raise VVError(Code.SCHEMA_CHANGED, "MCP response is not expected JSON.") from None
    if not isinstance(data, dict):
        raise VVError(Code.SCHEMA_CHANGED, "MCP response must be an object.")
    return data


def provider_data(result: CallToolResult, *, tool: str | None = None) -> dict:
    envelope = unpack_result(result)
    if envelope.get("ok") is False:
        error = envelope.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        code = code.upper() if isinstance(code, str) else None
        status = error.get("http_status") if isinstance(error, dict) else None
        if code in ("AUTH_REQUIRED", "UNAUTHORIZED") or status in (401, 403):
            raise VVError(Code.AUTH_REQUIRED, "Provider requires authentication.")
        if status == 404 or code == "NOT_FOUND":
            raise VVError(Code.NOT_FOUND, "Provider could not find the requested resource.")
        if code == "INVALID_INPUT":
            raise VVError(Code.INVALID_INPUT, "Provider rejected the supplied arguments.")
        raise VVError(Code.PROVIDER_ERROR, "Provider reported an unsuccessful result.")
    data = envelope.get("data")
    if tool == TOOLS["favorite"] and envelope.get("ok") is True and isinstance(data, list):
        if not data:
            return {"product": None}
        if not all(
            isinstance(product, dict)
            and all(
                isinstance(product.get(key), str) and product[key] for key in ("id", "name", "unit")
            )
            and isinstance(product.get("price"), dict)
            for product in data
        ):
            raise VVError(Code.SCHEMA_CHANGED, "Favorite product list shape changed.")
        return {"products": data}
    if envelope.get("ok") is not True or not isinstance(envelope.get("data"), dict):
        raise VVError(Code.SCHEMA_CHANGED, "Provider envelope changed.")
    return envelope["data"]


def structural_schema(value):
    if isinstance(value, dict):
        return {
            key: structural_schema(item)
            for key, item in value.items()
            if key not in ("description", "title")
        }
    if isinstance(value, list):
        return [structural_schema(item) for item in value]
    return value


def require_schema(actual: dict, reviewed: dict) -> None:
    if structural_schema(actual) != structural_schema(reviewed):
        raise VVError(Code.SCHEMA_CHANGED, "MCP schema differs from the reviewed snapshot.")


# The mobile basket marker is a bare flag. Query parsers can silently
# discard it, empty fields, or duplicate keys. Match the complete wire URL.
_CART_ORIGIN = re.compile(r"https://(?:www\.)?vkusvill\.ru(?=[/?])", re.ASCII | re.I)
_CART_TARGET = re.compile(r"(?:/?\?share_basket=[0-9]+|/mobile/?\?basket&share=[A-Za-z0-9_-]+)")


def valid_link(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 2000:
        raise VVError(Code.SCHEMA_CHANGED, "Missing or invalid cart link.")
    origin = _CART_ORIGIN.match(value)
    if not origin:
        raise VVError(Code.SCHEMA_CHANGED, "Unexpected cart link origin.")
    if not _CART_TARGET.fullmatch(value, origin.end()):
        raise VVError(Code.SCHEMA_CHANGED, "Unexpected cart link path or parameters.")
    return value


def cart_response_link(data: dict) -> str:
    # Provider call already returned. An unusable result must never invite a retry.
    link, url = data.get("link"), data.get("url")
    if link is not None and url is not None and link != url:
        reason = "Conflicting cart link fields."
    else:
        try:
            return valid_link(link if link is not None else url)
        except VVError as error:
            reason = error.message
    raise VVError(Code.OUTCOME_UNKNOWN, f"{reason} Cart may exist. Do not retry.")


def leaves(error: Exception) -> list[Exception]:
    if isinstance(error, ExceptionGroup):
        return [leaf for child in error.exceptions for leaf in leaves(child)]
    return [error]


async def discover_public() -> list[dict]:
    async with httpx.AsyncClient(timeout=20) as client:
        async with streamable_http_client(ENDPOINT, http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                discovered = []
                cursor = None
                while True:
                    result = await session.list_tools(cursor=cursor)
                    discovered.extend(tool.model_dump(mode="json") for tool in result.tools)
                    cursor = result.nextCursor
                    if cursor is None:
                        return discovered


class MCPProvider:
    def __init__(self):
        self.endpoint = configured_endpoint()
        session = AuthStore().read()
        self.auth_context = session["context"] if session else "public"
        self.headers = {}
        self.schemas = json.loads(files("vv").joinpath("schemas.json").read_text())
        for logger_name in ("mcp", "httpx", "httpcore"):
            logging.getLogger(logger_name).setLevel(logging.CRITICAL)

    async def _batch(self, calls: list[tuple[str, dict]]) -> list[dict]:
        sent_mutation = False
        try:
            async with asyncio.timeout(90):
                async with httpx.AsyncClient(
                    timeout=30,
                    headers=self.headers,
                    follow_redirects=False,
                    trust_env=getattr(self, "trust_env", True),
                ) as client:
                    async with streamable_http_client(self.endpoint, http_client=client) as streams:
                        async with ClientSession(
                            streams[0], streams[1], read_timeout_seconds=timedelta(seconds=30)
                        ) as session:
                            await session.initialize()
                            discovered = {}
                            cursor = None
                            cursors = set()
                            while True:
                                listed = await session.list_tools(cursor=cursor)
                                discovered.update(
                                    {tool.name: tool.inputSchema for tool in listed.tools}
                                )
                                cursor = listed.nextCursor
                                if cursor is None:
                                    break
                                if cursor in cursors or len(cursors) >= 100:
                                    raise VVError(Code.SCHEMA_CHANGED, "Invalid MCP pagination.")
                                cursors.add(cursor)
                            for name, _ in calls:
                                if name not in self.schemas or name not in discovered:
                                    raise VVError(
                                        Code.SCHEMA_CHANGED, "Required MCP tool is missing."
                                    )
                                require_schema(discovered[name], self.schemas[name])
                            results = []
                            for name, arguments in calls:
                                sent_mutation = name in (TOOLS["link"], TOOLS["personal"])
                                result = await session.call_tool(name, arguments)
                                results.append(provider_data(result, tool=name))
                            return results
        except Exception as error:
            nested = leaves(error)
            for leaf in nested:
                if isinstance(leaf, VVError):
                    if sent_mutation and leaf.code in (Code.PROVIDER_ERROR, Code.SCHEMA_CHANGED):
                        raise VVError(
                            Code.OUTCOME_UNKNOWN,
                            "Mutation outcome is unknown; do not retry blindly.",
                        ) from None
                    raise leaf from None
            raise transport_error(nested[0], side_effect=sent_mutation) from None

    def batch(self, calls: list[tuple[str, dict]]) -> list[dict]:
        with credentials(self.endpoint) as (headers, context):
            if context != self.auth_context:
                raise VVError(Code.REVIEW_REQUIRED, "OAuth context changed; repeat and review.")
            self.headers = headers
            try:
                return asyncio.run(self._batch(calls))
            finally:
                self.headers = {}

    def health(self) -> dict:
        self.search("молоко", 1)
        return {
            "public_mcp": "ok",
            "auth": "not_configured" if is_public_context(self.auth_context) else "configured",
            "catalog_scope": "public_unverified"
            if is_public_context(self.auth_context)
            else "unverified",
        }

    def read_tool(self, operation: str, arguments: dict, *, paginated: bool = False) -> dict:
        name = TOOLS[operation]
        schema = {**self.schemas[name], "additionalProperties": False}
        if not Draft202012Validator(schema).is_valid(arguments):
            raise VVError(Code.INVALID_INPUT, "Arguments do not match the reviewed tool schema.")
        data = self.batch([(name, arguments)])[0]
        if not isinstance(data, dict):
            raise VVError(Code.SCHEMA_CHANGED, "Expected a provider data object.")
        if operation == "orders" and "orders" in data:
            if "items" in data:
                raise VVError(Code.SCHEMA_CHANGED, "Ambiguous provider order lists.")
            data = {key: value for key, value in data.items() if key != "orders"} | {
                "items": data["orders"]
            }
        if paginated and (
            not isinstance(data.get("items"), list)
            or not all(isinstance(item, dict) for item in data["items"])
            or not isinstance(data.get("meta"), dict)
        ):
            raise VVError(Code.SCHEMA_CHANGED, "Expected provider items and pagination metadata.")
        return data

    def _product(self, data, meta=None):
        return normalize_product(
            data, authenticated=not is_public_context(self.auth_context), meta=meta
        )

    def barcode(self, barcode: str) -> dict:
        if not isinstance(barcode, str) or re.fullmatch(r"[0-9]{13}", barcode) is None:
            raise VVError(Code.INVALID_INPUT, "Barcode must contain exactly 13 ASCII digits.")
        data = self.read_tool("barcode", {"barcode": barcode})
        return self._product(data).model_dump(mode="json")

    def discounts(
        self, page: int = 1, sort: str = "popularity", kind: str = "card", vvonly: int = 1
    ) -> dict:
        return self.read_tool(
            "discount", {"page": page, "sort": sort, "type": kind, "vvonly": vvonly}, paginated=True
        )

    def recipes(self, query: str = "", page: int = 1, sort: str = "popularity", **filters) -> dict:
        arguments = {
            "q": query,
            "page": page,
            "sort": sort,
            "id_feature_filter": 0,
            "id_cooking_time_filter": 0,
            "id_cooking_method_filter": 0,
            "id_complexity_filter": 0,
            "id_category_filter": 0,
            "id_exclude_allergens_filter": [],
            **filters,
        }
        return self.read_tool("recipes", arguments, paginated=True)

    def shops(self, page: int = 1, **filters) -> dict:
        return self.read_tool("shops", {"page": page, **filters}, paginated=True)

    def orders(self, page: int = 1) -> dict:
        return self.read_tool("orders", {"page": page}, paginated=True)

    def favorite(self) -> dict:
        data = self.read_tool("favorite", {})
        if "items" not in data:
            if "products" in data or "product" in data:
                return data
            raise VVError(Code.SCHEMA_CHANGED, "Unknown loved product response.")
        items, meta = data["items"], data.get("meta")
        if (
            not isinstance(items, list)
            or not isinstance(meta, dict)
            or meta.get("personalized") is False
            or "product" in data
            or "products" in data
        ):
            raise VVError(Code.SCHEMA_CHANGED, "Invalid loved product response.")
        if not items:
            return {"product": None}
        products = []
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
            ):
                raise VVError(Code.SCHEMA_CHANGED, "Invalid loved product.")
            product = {
                k: v
                for k, v in item.items()
                if k not in {"meta", "available_quantity", "availability_context", "availability"}
            }
            if not is_public_context(self.auth_context):
                product.update(
                    TypeAdapter(dict).dump_python(
                        stock_fields(item, item.get("meta", meta)), mode="json"
                    )
                )
            products.append(product)
        return {"products": products}

    def personal_discounts(self, confirm: bool = False) -> dict:
        if not confirm:
            raise VVError(Code.REVIEW_REQUIRED, "Personal discounts may change; pass --confirm.")
        if is_public_context(self.auth_context):
            raise VVError(Code.AUTH_REQUIRED, "Personal discounts require explicit OAuth login.")
        return self.read_tool("personal", {})

    def search(self, query: str, limit: int, page: int = 1) -> dict:
        if not 1 <= len(query) <= 255 or not 1 <= limit <= 10 or not 1 <= page <= 99999:
            raise VVError(
                Code.INVALID_INPUT, "Search needs 1–255 characters, limit 1–10 and valid page."
            )
        data = self.batch(
            [(TOOLS["search"], {"q": query, "limit": limit, "mode": "full", "page": page})]
        )[0]
        if not isinstance(data.get("items"), list) or not isinstance(data.get("meta"), dict):
            raise VVError(Code.SCHEMA_CHANGED, "Search response shape changed.")
        meta = dict(data["meta"])
        meta.pop("availability_context", None)
        if not is_public_context(self.auth_context) and (ctx := context_info(data["meta"])):
            meta["availability_context"] = ctx.model_dump(mode="json")
        return {
            "items": [
                self._product(item, data.get("meta")).model_dump(mode="json")
                for item in data["items"]
            ],
            "meta": meta,
        }

    def get(self, product_id: int) -> dict:
        return self.products([product_id])[0].model_dump(mode="json")

    def products(self, identifiers: list[int]) -> list[ProductSnapshot]:
        data = self.batch([(TOOLS["get"], {"id": identifier}) for identifier in identifiers])
        snapshots = [self._product(item) for item in data]
        if [item.product_id for item in snapshots] != identifiers:
            raise VVError(Code.SCHEMA_CHANGED, "Provider returned an unexpected product id.")
        return snapshots

    def analogs(self, product_id: int) -> dict:
        data = self.batch([(TOOLS["analogs"], {"id": product_id})])[0]
        if data.get("product_id") != product_id or not isinstance(data.get("products"), list):
            raise VVError(Code.SCHEMA_CHANGED, "Analogs response shape changed.")
        return {
            "product_id": product_id,
            "items": [
                self._product(item, data.get("meta")).model_dump(mode="json")
                for item in data["products"]
            ],
        }

    def refresh(self, request: Request) -> list[ProductSnapshot]:
        return self.products([item.product_id for item in request.items])

    def create_link(self, payload: CartPayload) -> str:
        if any(item.id is None for item in payload.products):
            raise VVError(Code.REVIEW_REQUIRED, "Legacy cart identifiers require check --refresh.")
        arguments = {"products": [{"id": item.id, "q": float(item.q)} for item in payload.products]}
        data = self.batch([(TOOLS["link"], arguments)])[0]
        return cart_response_link(data)
