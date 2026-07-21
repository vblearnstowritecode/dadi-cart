"""Persistent, fail-closed Swiggy Instamart MCP boundary.

The client deliberately exposes catalog, cart, and payment-discovery operations only.
Real checkout is not part of this module's public API or allowlist.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import threading
from typing import Any, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError


SWIGGY_INSTAMART_MCP_URL = "https://mcp.swiggy.com/im"
MCP_REMOTE_PACKAGE = "mcp-remote@0.1.37"
MCP_PROTOCOL_VERSION = "2025-06-18"


class SwiggyMcpError(RuntimeError):
    """Raised when Swiggy MCP cannot be used safely."""


class SwiggyAddress(BaseModel):
    """Minimal saved-address data allowed into Dadi-Cart."""

    model_config = ConfigDict(frozen=True)

    address_id: str = Field(min_length=1, max_length=256)
    label: str = Field(min_length=1, max_length=100)


class SwiggyProductVariant(BaseModel):
    """Minimal live SKU data used to build a cart request."""

    model_config = ConfigDict(frozen=True)

    spin_id: str = Field(min_length=1, max_length=256)
    sku_id: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=200)
    pack_size: str | None = Field(default=None, max_length=100)
    price_display: str | None = Field(default=None, max_length=50)
    in_stock: StrictBool | None = None


class SwiggySearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    query: str
    variants: tuple[SwiggyProductVariant, ...]


class SwiggyCartRequestItem(BaseModel):
    """A bounded cart item accepted by the mutating cart call."""

    model_config = ConfigDict(frozen=True)

    spin_id: str = Field(min_length=1, max_length=256)
    sku_id: str = Field(min_length=1, max_length=256)
    quantity: StrictInt = Field(ge=1, le=5)


class SwiggyCartItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=200)
    quantity: StrictInt = Field(ge=1, le=100)
    pack_size: str | None = Field(default=None, max_length=100)
    unit_price_paise: StrictInt = Field(gt=0, le=10_000_000)
    line_total_paise: StrictInt = Field(gt=0, le=10_000_000)


class SwiggyFeeLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str = Field(min_length=1, max_length=100)
    amount_paise: StrictInt = Field(ge=-10_000_000, le=10_000_000)


class SwiggyCartSnapshot(BaseModel):
    """Sanitized, authoritative cart summary."""

    model_config = ConfigDict(frozen=True)

    is_empty: StrictBool
    item_count: StrictInt = Field(ge=0, le=100)
    items: tuple[SwiggyCartItem, ...]
    fees: tuple[SwiggyFeeLine, ...]
    total_paise: StrictInt = Field(ge=0, le=10_000_000)
    available_payment_codes: tuple[str, ...]


class SwiggyPaymentOptions(BaseModel):
    model_config = ConfigDict(frozen=True)

    cod_available: StrictBool
    cod_display_name: str | None = Field(default=None, max_length=100)
    enabled_codes: tuple[str, ...]


class SwiggyCheckoutReceipt(BaseModel):
    """Minimal successful COD checkout data allowed across the MCP boundary."""

    model_config = ConfigDict(frozen=True)

    order_ids: tuple[str, ...] = Field(min_length=1, max_length=5)
    message: str = Field(min_length=1, max_length=500)


class SwiggyOrderSummary(BaseModel):
    """Minimal order-history data used only for ambiguous-result reconciliation."""

    model_config = ConfigDict(frozen=True)

    order_id: str = Field(min_length=1, max_length=256)
    status: str | None = Field(default=None, max_length=100)
    total_paise: StrictInt | None = Field(default=None, ge=0, le=10_000_000)


@dataclass(frozen=True)
class SwiggyUsual:
    """One explicit local usual mapped to a constrained live Swiggy search."""

    product_id: str
    query: str
    exact_normalized_name: str
    pack_size_pattern: re.Pattern[str]


SWIGGY_USUALS = {
    "amul_taaza_1l": SwiggyUsual(
        product_id="amul_taaza_1l",
        query="Amul Taaza Milk 1L",
        exact_normalized_name="amul taaza toned milk",
        pack_size_pattern=re.compile(
            r"(?:1\s*l(?:tr)?|1000\s*ml)", re.IGNORECASE
        ),
    ),
    "potato_1kg": SwiggyUsual(
        product_id="potato_1kg",
        query="Potato Batate 1 kg",
        exact_normalized_name="potato batate",
        pack_size_pattern=re.compile(r"(?:1\s*kg|1000\s*g(?:m|ms|rams?)?)", re.IGNORECASE),
    ),
    "tata_salt_1kg": SwiggyUsual(
        product_id="tata_salt_1kg",
        query="Tata Salt Iodised Namak Vacuum Evaporated Salt 1 kg",
        exact_normalized_name="tata salt iodised namak vacuum evaporated salt",
        pack_size_pattern=re.compile(r"(?:1\s*kg|1000\s*g(?:m|ms|rams?)?)", re.IGNORECASE),
    ),
    "fortune_sunflower_oil_1l": SwiggyUsual(
        product_id="fortune_sunflower_oil_1l",
        query="Fortune REF Sunflower Oil 870 g",
        exact_normalized_name="fortune ref sunflower oil",
        pack_size_pattern=re.compile(r"870\s*g(?:m|ms|rams?)?", re.IGNORECASE),
    ),
    "parle_g_800g": SwiggyUsual(
        product_id="parle_g_800g",
        query="Parle Parle-G Original Glucose Biscuits 800 g",
        exact_normalized_name="parle parle g original glucose biscuits",
        pack_size_pattern=re.compile(r"800\s*g(?:m|ms|rams?)?", re.IGNORECASE),
    ),
}


class McpTransport(Protocol):
    def start(self) -> None: ...

    def call_tool(self, tool_name: str, arguments: Mapping[str, object]) -> dict[str, Any]: ...

    def close(self) -> None: ...


class StdioMcpTransport:
    """One long-lived stdio bridge to Swiggy's Streamable HTTP MCP server."""

    _EOF = object()

    def __init__(
        self,
        *,
        auth_dir: Path | str | None = None,
        timeout_seconds: int = 60,
        npx_command: str | None = None,
    ) -> None:
        if not 5 <= timeout_seconds <= 180:
            raise ValueError("timeout_seconds must be between 5 and 180")
        configured_auth_dir = auth_dir or os.getenv("DADI_CART_SWIGGY_MCP_AUTH_DIR")
        self._auth_dir = Path(configured_auth_dir) if configured_auth_dir else (
            Path.home() / ".mcp-auth-dadi-cart-swiggy"
        )
        self._timeout_seconds = timeout_seconds
        self._npx_command = npx_command or ("npx.cmd" if os.name == "nt" else "npx")
        self._process: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any] | object] = queue.Queue()
        self._next_id = 1
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._process is not None:
            raise SwiggyMcpError("Swiggy MCP transport is already started")
        environment = os.environ.copy()
        environment["MCP_REMOTE_CONFIG_DIR"] = str(self._auth_dir.resolve())
        command = [
            self._npx_command,
            "-y",
            MCP_REMOTE_PACKAGE,
            SWIGGY_INSTAMART_MCP_URL,
            "--transport",
            "http-only",
        ]
        popen_kwargs: dict[str, object] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": environment,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        try:
            self._process = subprocess.Popen(command, **popen_kwargs)
        except OSError as exc:
            raise SwiggyMcpError("Swiggy MCP bridge could not start") from exc

        assert self._process.stdout is not None
        assert self._process.stderr is not None
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._discard_stderr, daemon=True).start()
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "dadi-cart", "version": "0.0.1"},
                },
            )
            self._notify("notifications/initialized", {})
        except Exception:
            self.close()
            raise

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> dict[str, Any]:
        response = self._request(
            "tools/call", {"name": tool_name, "arguments": dict(arguments)}
        )
        if not isinstance(response, dict):
            raise SwiggyMcpError("Swiggy MCP returned an invalid tool response")
        return response

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.poll() is None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                else:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if os.name != "nt":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        process.kill()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def _request(self, method: str, params: Mapping[str, object]) -> dict[str, Any]:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": dict(params),
                }
            )
            while True:
                try:
                    message = self._messages.get(timeout=self._timeout_seconds)
                except queue.Empty as exc:
                    raise SwiggyMcpError("Swiggy MCP request timed out") from exc
                if message is self._EOF:
                    raise SwiggyMcpError("Swiggy MCP bridge closed unexpectedly")
                assert isinstance(message, dict)
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise SwiggyMcpError("Swiggy MCP rejected the request")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise SwiggyMcpError("Swiggy MCP returned an invalid response")
                return result

    def _notify(self, method: str, params: Mapping[str, object]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": dict(params)})

    def _write(self, message: Mapping[str, object]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.poll() is not None:
            raise SwiggyMcpError("Swiggy MCP transport is not running")
        try:
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise SwiggyMcpError("Swiggy MCP bridge closed unexpectedly") from exc

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self._messages.put(self._EOF)
                    return
                if isinstance(message, dict):
                    self._messages.put(message)
        finally:
            self._messages.put(self._EOF)

    def _discard_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for _ in process.stderr:
            pass


TransportFactory = Callable[[], McpTransport]


class SwiggyInstamartClient(AbstractContextManager["SwiggyInstamartClient"]):
    """Allowlisted operations sharing one authenticated Swiggy MCP session."""

    _ALLOWED_TOOLS = frozenset(
        {
            "get_addresses",
            "search_products",
            "update_cart",
            "get_cart",
            "get_payment_options",
            "clear_cart",
        }
    )

    def __init__(
        self,
        *,
        transport_factory: TransportFactory | None = None,
        auth_dir: Path | str | None = None,
        timeout_seconds: int = 60,
    ) -> None:
        self._transport_factory = transport_factory or (
            lambda: StdioMcpTransport(
                auth_dir=auth_dir, timeout_seconds=timeout_seconds
            )
        )
        self._transport: McpTransport | None = None

    def __enter__(self) -> Self:
        if self._transport is not None:
            raise SwiggyMcpError("Swiggy session is already active")
        transport = self._transport_factory()
        transport.start()
        self._transport = transport
        return self

    def __exit__(self, *exc_info: object) -> None:
        transport = self._transport
        self._transport = None
        if transport is not None:
            transport.close()

    def get_addresses(self) -> tuple[SwiggyAddress, ...]:
        payload = self._call_tool("get_addresses", {})
        records = _find_records(payload, required_any=("addressId", "id"))
        addresses: list[SwiggyAddress] = []
        seen: set[str] = set()
        for record in records:
            address_id = _first_string(record, "addressId", "id")
            label = _first_string(
                record,
                "label",
                "addressLabel",
                "addressTag",
                "addressCategory",
                "type",
                "name",
            )
            if not address_id or not label or address_id in seen:
                continue
            seen.add(address_id)
            try:
                addresses.append(SwiggyAddress(address_id=address_id, label=label))
            except ValidationError:
                continue
        if not addresses:
            raise SwiggyMcpError("Swiggy returned no usable saved addresses")
        return tuple(addresses)

    def search_products(
        self, address_id: str, query: str, *, offset: int = 0
    ) -> SwiggySearchResult:
        safe_address_id = _validate_identifier(address_id, "address_id")
        safe_query = _validate_query(query)
        if not 0 <= offset <= 500:
            raise ValueError("offset must be between 0 and 500")
        payload = self._call_tool(
            "search_products",
            {"addressId": safe_address_id, "query": safe_query, "offset": offset},
        )
        records = _find_variant_records(payload)
        variants: list[SwiggyProductVariant] = []
        seen: set[tuple[str, str]] = set()
        for record in records:
            spin_id = _first_string(record, "spinId")
            sku_id = _first_string(record, "skuId")
            name = _first_string(record, "name", "displayName", "productName", "title")
            if not spin_id or not sku_id or not name:
                continue
            key = (spin_id, sku_id)
            if key in seen:
                continue
            seen.add(key)
            pack_size = _first_string(record, "packSize", "quantityDescription", "variant")
            price = record.get("price") or record.get("displayPrice") or record.get("priceText")
            price_display = _format_price_display(price)
            stock_value = record.get(
                "isInStockAndAvailable",
                record.get("inStock", record.get("available")),
            )
            in_stock = stock_value if isinstance(stock_value, bool) else None
            try:
                variant = SwiggyProductVariant(
                    spin_id=spin_id,
                    sku_id=sku_id,
                    name=name,
                    pack_size=pack_size,
                    price_display=price_display,
                    in_stock=in_stock,
                )
            except ValidationError:
                continue
            variants.append(variant)
        if not variants:
            raise SwiggyMcpError("Swiggy returned no usable product variants")
        return SwiggySearchResult(query=safe_query, variants=tuple(variants))

    def resolve_usual(self, address_id: str, product_id: str) -> SwiggyProductVariant:
        """Resolve one approved usual to exactly one in-stock live Swiggy SKU."""

        usual = SWIGGY_USUALS.get(product_id)
        if usual is None:
            raise SwiggyMcpError("Product has no approved live Swiggy mapping")
        result = self.search_products(address_id, usual.query)
        matches = [
            variant
            for variant in result.variants
            if _normalize_words(variant.name) == usual.exact_normalized_name
            and variant.pack_size is not None
            and usual.pack_size_pattern.fullmatch(variant.pack_size.strip())
            and variant.in_stock is True
        ]
        if len(matches) != 1:
            raise SwiggyMcpError(
                "Approved usual did not resolve to exactly one in-stock Swiggy SKU"
            )
        return matches[0]

    def replace_cart(
        self, address_id: str, items: tuple[SwiggyCartRequestItem, ...]
    ) -> SwiggyCartSnapshot:
        safe_address_id = _validate_identifier(address_id, "address_id")
        if not 1 <= len(items) <= 5:
            raise ValueError("items must contain between 1 and 5 lines")
        item_keys = {(item.spin_id, item.sku_id) for item in items}
        if len(item_keys) != len(items):
            raise ValueError("items cannot contain duplicate live SKUs")
        arguments = {
            "selectedAddressId": safe_address_id,
            "items": [
                {
                    "spinId": item.spin_id,
                    "skuId": item.sku_id,
                    "quantity": item.quantity,
                }
                for item in items
            ],
        }
        self._call_tool("update_cart", arguments)
        return self.get_cart()

    def get_cart(self) -> SwiggyCartSnapshot:
        payload = self._call_tool("get_cart", {})
        item_records = _find_named_list(payload, ("items", "cartItems"))
        items: list[SwiggyCartItem] = []
        for record in item_records:
            name = _first_string(
                record,
                "name",
                "itemName",
                "displayName",
                "productName",
                "title",
            )
            quantity = record.get("quantity", record.get("count"))
            if not name or isinstance(quantity, bool) or not isinstance(quantity, int):
                continue
            if quantity < 1:
                continue
            raw_unit_price = next(
                (
                    record[key]
                    for key in (
                        "discountedFinalPrice",
                        "unitPrice",
                        "offerPrice",
                        "price",
                    )
                    if key in record
                ),
                None,
            )
            unit_price_paise = _rupees_to_paise(raw_unit_price)
            if unit_price_paise is None or unit_price_paise <= 0:
                continue
            try:
                item = SwiggyCartItem(
                    name=name,
                    quantity=quantity,
                    pack_size=_first_string(record, "packSize", "quantityDescription"),
                    unit_price_paise=unit_price_paise,
                    line_total_paise=unit_price_paise * quantity,
                )
            except ValidationError:
                continue
            items.append(item)

        raw_count = _find_first_value(payload, ("item_count", "itemCount", "totalItems"))
        valid_count = isinstance(raw_count, int) and not isinstance(raw_count, bool)
        item_count = (
            raw_count if valid_count else sum(item.quantity for item in items)
        )
        absent = _find_first_value(payload, ("cartAbsent", "isCartAbsent"))
        is_empty = absent is True or item_count == 0
        total_value = _find_first_value(
            payload, ("cartTotalAmount", "toPay", "payableAmount", "totalAmount", "total")
        )
        total_paise = _rupees_to_paise(total_value)
        if total_paise is None:
            if is_empty:
                total_paise = 0
            else:
                raise SwiggyMcpError("Swiggy cart has no valid payable total")

        fees = _extract_fee_lines(payload)
        payment_codes = _extract_payment_codes(payload)
        return SwiggyCartSnapshot(
            is_empty=is_empty,
            item_count=item_count,
            items=tuple(items),
            fees=fees,
            total_paise=total_paise,
            available_payment_codes=payment_codes,
        )

    def get_payment_options(
        self, *, address_id: str | None = None, cart_total_paise: int | None = None
    ) -> SwiggyPaymentOptions:
        arguments: dict[str, object] = {}
        if address_id is not None:
            arguments["addressId"] = _validate_identifier(address_id, "address_id")
        if cart_total_paise is not None:
            if isinstance(cart_total_paise, bool) or not 0 <= cart_total_paise <= 10_000_000:
                raise ValueError("cart_total_paise is out of range")
            arguments["cartAmount"] = str(
                (Decimal(cart_total_paise) / Decimal(100)).quantize(Decimal("0.01"))
            )
        payload = self._call_tool("get_payment_options", arguments)
        cod_record = _find_named_mapping(payload, ("cod", "COD"))
        available = False
        display_name: str | None = None
        if cod_record is not None:
            candidate = cod_record.get("available", cod_record.get("enabled"))
            available = candidate is True
            display_name = _first_string(cod_record, "displayName", "name", "label")
        codes = _extract_payment_codes(payload)
        if any(code.lower() in {"cash", "cod", "cash on delivery"} for code in codes):
            available = True
        return SwiggyPaymentOptions(
            cod_available=available,
            cod_display_name=display_name,
            enabled_codes=codes,
        )

    def clear_cart(self) -> SwiggyCartSnapshot:
        self._call_tool("clear_cart", {})
        snapshot = self.get_cart()
        if not snapshot.is_empty or snapshot.item_count != 0:
            raise SwiggyMcpError("Swiggy cart did not become empty")
        return snapshot

    def _call_tool(self, tool_name: str, arguments: Mapping[str, object]) -> Any:
        if tool_name not in self._ALLOWED_TOOLS:
            raise SwiggyMcpError("Swiggy tool is not allowed by this client")
        transport = self._transport
        if transport is None:
            raise SwiggyMcpError("Swiggy session is not active")
        result = transport.call_tool(tool_name, arguments)
        if result.get("isError") is True:
            raise SwiggyMcpError(_safe_tool_error(tool_name, result))
        payload = _extract_tool_payload(result)
        if isinstance(payload, dict) and payload.get("success") is False:
            raise SwiggyMcpError(_safe_tool_error(tool_name, result))
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload


class SwiggyCatalogClient(SwiggyInstamartClient):
    """Hard read-only boundary for arbitrary catalogue discovery."""

    _ALLOWED_TOOLS = frozenset({"get_addresses", "search_products"})


class SwiggyCheckoutClient(SwiggyInstamartClient):
    """Explicit destructive boundary used only by the guarded live-checkout service.

    This class is intentionally separate from ``SwiggyInstamartClient`` so catalog and
    preview callers can never acquire checkout capability accidentally.
    """

    _ALLOWED_TOOLS = SwiggyInstamartClient._ALLOWED_TOOLS | frozenset(
        {"checkout", "get_orders"}
    )

    def checkout_cod(self, address_id: str) -> SwiggyCheckoutReceipt:
        """Place the current Instamart cart once using explicit Cash/COD."""

        payload = self._call_tool(
            "checkout",
            {
                "addressId": _validate_identifier(address_id, "address_id"),
                "paymentMethod": "Cash",
            },
        )
        order_ids: list[str] = []
        seen: set[str] = set()
        for record in _find_records(payload, required_any=("orderId", "order_id")):
            order_id = _first_string(record, "orderId", "order_id")
            if order_id and order_id not in seen:
                seen.add(order_id)
                order_ids.append(order_id)
        direct_order_id = _find_first_value(payload, ("orderId", "order_id"))
        if isinstance(direct_order_id, (str, int)):
            normalized = str(direct_order_id).strip()
            if normalized and normalized not in seen:
                order_ids.append(normalized)
        if not order_ids:
            raise SwiggyMcpError(
                "Swiggy checkout returned no usable order ID; result is ambiguous"
            )
        raw_message = _find_first_value(payload, ("message", "displayMessage"))
        message = (
            " ".join(raw_message.split())[:500]
            if isinstance(raw_message, str) and raw_message.strip()
            else "Instamart order placed successfully"
        )
        return SwiggyCheckoutReceipt(order_ids=tuple(order_ids), message=message)

    def get_recent_orders(
        self, *, count: int = 10, active_only: bool = False
    ) -> tuple[SwiggyOrderSummary, ...]:
        """Read recent order IDs for before/after reconciliation; never mutates."""

        if not 1 <= count <= 20:
            raise ValueError("count must be between 1 and 20")
        payload = self._call_tool(
            "get_orders",
            {"count": count, "orderType": "INSTAMART", "activeOnly": active_only},
        )
        orders: list[SwiggyOrderSummary] = []
        seen: set[str] = set()
        for record in _find_records(payload, required_any=("orderId", "order_id")):
            order_id = _first_string(record, "orderId", "order_id")
            if not order_id or order_id in seen:
                continue
            seen.add(order_id)
            raw_total = next(
                (
                    record[name]
                    for name in ("totalAmount", "orderTotal", "total", "amount")
                    if name in record
                ),
                None,
            )
            try:
                orders.append(
                    SwiggyOrderSummary(
                        order_id=order_id,
                        status=_first_string(record, "status", "orderStatus"),
                        total_paise=_rupees_to_paise(raw_total),
                    )
                )
            except ValidationError:
                continue
        return tuple(orders)


def _extract_tool_payload(result: Mapping[str, Any]) -> Any:
    structured = result.get("structuredContent")
    if isinstance(structured, (dict, list)):
        return structured
    content = result.get("content")
    if not isinstance(content, list):
        raise SwiggyMcpError("Swiggy tool response has no usable content")
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        candidate = _decode_embedded_json(text)
        if isinstance(candidate, (dict, list)):
            return candidate
    raise SwiggyMcpError("Swiggy tool response has no structured data")


def _decode_embedded_json(text: str) -> Any | None:
    decoder = json.JSONDecoder()
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    for index, character in enumerate(text):
        if character not in "[{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, (dict, list)):
            return candidate
    return None


def _safe_tool_error(tool_name: str, result: Mapping[str, Any]) -> str:
    combined = " ".join(
        str(block.get("text", ""))
        for block in result.get("content", [])
        if isinstance(block, dict)
    ).lower()
    if "auth" in combined or "unauthor" in combined:
        return "Swiggy authentication is required"
    if "out of stock" in combined:
        return "Swiggy reports an item is out of stock"
    if "not serviceable" in combined:
        return "Swiggy reports the address is not serviceable"
    if "minimum order" in combined:
        return "Swiggy minimum order requirement is not met"
    return f"Swiggy MCP rejected {tool_name}"


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{field_name} cannot contain control characters")
    normalized = value.strip()
    if not normalized or len(normalized) > 256:
        raise ValueError(f"{field_name} is invalid")
    return normalized


def _validate_query(query: str) -> str:
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    if any(ord(character) < 32 for character in query):
        raise ValueError("query cannot contain control characters")
    normalized = " ".join(query.split())
    if not normalized or len(normalized) > 120:
        raise ValueError("query must contain between 1 and 120 characters")
    return normalized


def _normalize_words(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def _walk(value: Any) -> list[Any]:
    found: list[Any] = []
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack and len(found) < 10_000:
        current, depth = stack.pop()
        found.append(current)
        if depth >= 12:
            continue
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)
    return found


def _find_records(
    payload: Any,
    *,
    required_all: tuple[str, ...] = (),
    required_any: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    records = []
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        if required_all and not all(key in value for key in required_all):
            continue
        if required_any and not any(key in value for key in required_any):
            continue
        records.append(value)
    return records


def _find_variant_records(payload: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        variants = value.get("variants")
        if isinstance(variants, list):
            parent = {key: item for key, item in value.items() if key != "variants"}
            for variant in variants:
                if isinstance(variant, dict):
                    records.append({**parent, **variant})
        if "spinId" in value and "skuId" in value:
            records.append(value)
    return records


def _find_named_list(payload: Any, names: tuple[str, ...]) -> list[dict[str, Any]]:
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        for name in names:
            candidate = value.get(name)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
    return []


def _find_named_mapping(
    payload: Any, names: tuple[str, ...]
) -> dict[str, Any] | None:
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        for name in names:
            candidate = value.get(name)
            if isinstance(candidate, dict):
                return candidate
    return None


def _find_first_value(payload: Any, names: tuple[str, ...]) -> Any | None:
    for value in _walk(payload):
        if not isinstance(value, dict):
            continue
        for name in names:
            if name in value:
                return value[name]
    return None


def _first_string(record: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = record.get(name)
        if isinstance(value, str):
            normalized = " ".join(value.split())
            if normalized:
                return normalized
    return None


def _rupees_to_paise(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        cleaned = value.replace(",", "")
        cleaned = "".join(
            character
            for character in cleaned
            if character.isdigit() or character in ".-"
        )
    elif isinstance(value, (int, float, Decimal)):
        cleaned = str(value)
    else:
        return None
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if amount < 0 or amount > Decimal("100000"):
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _format_price_display(value: Any) -> str | None:
    if isinstance(value, dict):
        value = next(
            (
                value[name]
                for name in ("offerPrice", "price", "unitLevelPrice", "mrp")
                if name in value
            ),
            None,
        )
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return f"Rs {value}"
    if isinstance(value, str):
        normalized = " ".join(value.split())
        return normalized[:50] or None
    return None


def _extract_fee_lines(payload: Any) -> tuple[SwiggyFeeLine, ...]:
    records = _find_named_list(
        payload, ("fees", "lineItems", "billDetails", "billBreakdown", "charges")
    )
    fees: list[SwiggyFeeLine] = []
    seen: set[str] = set()
    for record in records:
        label = _first_string(record, "label", "displayName", "name", "title")
        raw_amount = next(
            (record[name] for name in ("amount", "value", "price") if name in record),
            None,
        )
        amount_paise = _rupees_to_paise(raw_amount)
        if not label or amount_paise is None or label.lower() in seen:
            continue
        seen.add(label.lower())
        try:
            fee = SwiggyFeeLine(label=label, amount_paise=amount_paise)
        except ValidationError:
            continue
        fees.append(fee)
    return tuple(fees)


def _extract_payment_codes(payload: Any) -> tuple[str, ...]:
    codes: list[str] = []
    seen: set[str] = set()
    for record in _find_records(payload, required_any=("payment_code", "paymentCode")):
        enabled = record.get("enabled", record.get("available", True))
        if enabled is not True:
            continue
        code = _first_string(record, "payment_code", "paymentCode")
        if code and code.lower() not in seen:
            seen.add(code.lower())
            codes.append(code)
    direct = _find_first_value(payload, ("availablePaymentMethods",))
    if isinstance(direct, list):
        for value in direct:
            if isinstance(value, str) and value.lower() not in seen:
                seen.add(value.lower())
                codes.append(value)
    return tuple(codes)
