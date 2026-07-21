"""Fail-closed, read-only access to Zepto product search over MCP."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import re
import signal
import subprocess
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator


ZEPTO_MCP_URL = "https://mcp.zepto.co.in/mcp"
INSPECTOR_PACKAGE = "@modelcontextprotocol/inspector@1.0.0"
MCP_REMOTE_PACKAGE = "mcp-remote@0.1.38"


class ZeptoCatalogError(RuntimeError):
    """Raised when live catalog data cannot be used safely."""


class ZeptoProduct(BaseModel):
    """The only Zepto product fields allowed into Dadi-Cart."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    product_id: str = Field(alias="id", min_length=1, max_length=256)
    product_variant_id: str = Field(
        alias="productVariantId", min_length=1, max_length=256
    )
    store_product_id: str = Field(
        alias="storeProductId", min_length=1, max_length=256
    )
    name: str = Field(min_length=1, max_length=200)
    pack_size: str = Field(alias="packSize", min_length=1, max_length=100)
    price_paise: StrictInt = Field(alias="price", gt=0, le=10_000_000)
    mrp_paise: StrictInt | None = Field(
        default=None, alias="mrp", gt=0, le=10_000_000
    )
    available_quantity: StrictInt | None = Field(
        default=None, alias="availableQuantity", ge=0, le=100_000
    )

    @model_validator(mode="after")
    def mrp_cannot_be_below_price(self) -> ZeptoProduct:
        if self.mrp_paise is not None and self.mrp_paise < self.price_paise:
            raise ValueError("MRP cannot be below the selling price")
        return self


class ZeptoSearchResult(BaseModel):
    """Validated search data returned to the rest of the application."""

    model_config = ConfigDict(frozen=True)

    query: str
    products: tuple[ZeptoProduct, ...]
    total_count: StrictInt = Field(ge=0)


Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ZeptoUsual:
    """An explicit local usual mapped to a constrained live Zepto search."""

    product_id: str
    query: str
    required_name_tokens: frozenset[str]
    pack_size_pattern: re.Pattern[str]


ZEPTO_USUALS = {
    "amul_taaza_1l": ZeptoUsual(
        product_id="amul_taaza_1l",
        query="Amul Taaza Milk 1L",
        required_name_tokens=frozenset({"amul", "taaza", "milk"}),
        pack_size_pattern=re.compile(r"(?:\b1\s*l\b|\b1000\s*ml\b)", re.IGNORECASE),
    )
}


def _run_process_tree_safe(
    command: list[str],
    *,
    check: bool,
    capture_output: bool,
    text: bool,
    encoding: str,
    errors: str,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run an MCP bridge and kill its descendants too if it times out."""

    if not capture_output or not text:
        raise ValueError("Zepto subprocess output must be captured as text")

    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": encoding,
        "errors": errors,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    process = subprocess.Popen(command, **popen_kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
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
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        raise subprocess.TimeoutExpired(
            command, timeout, output=stdout, stderr=stderr
        ) from exc

    completed = subprocess.CompletedProcess(
        command,
        process.returncode,
        stdout=stdout,
        stderr=stderr,
    )
    if check and completed.returncode != 0:
        raise subprocess.CalledProcessError(
            completed.returncode,
            command,
            output=stdout,
            stderr=stderr,
        )
    return completed


class ZeptoCatalogClient:
    """Invoke only Zepto's read-only product-search tool.

    OAuth is handled by Zepto's documented ``mcp-remote`` bridge. The bridge keeps
    credentials outside this repository; this client never reads or logs them.
    """

    _ALLOWED_TOOLS = frozenset({"search_products"})

    def __init__(
        self,
        *,
        runner: Runner | None = None,
        timeout_seconds: int = 60,
        npx_command: str | None = None,
    ) -> None:
        if not 5 <= timeout_seconds <= 180:
            raise ValueError("timeout_seconds must be between 5 and 180")
        self._runner = runner or _run_process_tree_safe
        self._timeout_seconds = timeout_seconds
        self._npx_command = npx_command or ("npx.cmd" if os.name == "nt" else "npx")

    def search_products(self, query: str, *, page_number: int = 0) -> ZeptoSearchResult:
        """Search one normalized product phrase without touching cart or history."""

        normalized_query = self._validate_query(query)
        if not 0 <= page_number <= 20:
            raise ValueError("page_number must be between 0 and 20")

        response = self._call_tool(
            "search_products",
            {"query": normalized_query, "pageNumber": page_number},
        )
        payload = self._extract_payload(response)
        raw_products = payload.get("products")
        if not isinstance(raw_products, list):
            raise ZeptoCatalogError("Zepto search response has no product list")

        products: list[ZeptoProduct] = []
        seen_ids: set[str] = set()
        for raw_product in raw_products:
            try:
                product = ZeptoProduct.model_validate(raw_product)
            except ValidationError:
                continue
            if product.product_id in seen_ids:
                continue
            seen_ids.add(product.product_id)
            products.append(product)

        if raw_products and not products:
            raise ZeptoCatalogError("Zepto returned products, but none passed validation")

        total_count = payload.get("totalCount", len(products))
        if isinstance(total_count, bool) or not isinstance(total_count, int):
            raise ZeptoCatalogError("Zepto search response has an invalid result count")

        return ZeptoSearchResult(
            query=normalized_query,
            products=tuple(products),
            total_count=total_count,
        )

    def resolve_usual(self, product_id: str) -> ZeptoProduct:
        """Resolve one explicitly configured usual to exactly one in-stock live SKU."""

        usual = ZEPTO_USUALS.get(product_id)
        if usual is None:
            raise ZeptoCatalogError("Product has no approved live Zepto mapping")

        result = self.search_products(usual.query)
        matches = []
        for product in result.products:
            name_tokens = frozenset(re.findall(r"[a-z0-9]+", product.name.lower()))
            if not usual.required_name_tokens.issubset(name_tokens):
                continue
            if not usual.pack_size_pattern.search(product.pack_size):
                continue
            if product.available_quantity is None or product.available_quantity <= 0:
                continue
            matches.append(product)

        if len(matches) != 1:
            raise ZeptoCatalogError(
                "Approved usual did not resolve to exactly one in-stock Zepto product"
            )
        return matches[0]

    def _call_tool(self, tool_name: str, arguments: dict[str, object]) -> dict[str, Any]:
        if tool_name not in self._ALLOWED_TOOLS:
            raise ZeptoCatalogError("Zepto tool is not allowed by the read-only client")

        command = [
            self._npx_command,
            "-y",
            INSPECTOR_PACKAGE,
            "--cli",
            self._npx_command,
            "-y",
            MCP_REMOTE_PACKAGE,
            ZEPTO_MCP_URL,
            "--method",
            "tools/call",
            "--tool-name",
            tool_name,
        ]
        for key, value in arguments.items():
            command.extend(("--tool-arg", f"{key}={value}"))

        try:
            completed = self._runner(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._timeout_seconds,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ZeptoCatalogError("Zepto MCP client could not run") from exc

        if completed.returncode != 0:
            raise ZeptoCatalogError("Zepto MCP client exited unsuccessfully")

        try:
            response = json.loads(completed.stdout)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ZeptoCatalogError("Zepto MCP client returned invalid JSON") from exc
        if not isinstance(response, dict):
            raise ZeptoCatalogError("Zepto MCP client returned an invalid response")
        if response.get("isError"):
            raise ZeptoCatalogError(self._safe_server_error(response))
        return response

    @staticmethod
    def _validate_query(query: str) -> str:
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if any(ord(character) < 32 for character in query):
            raise ValueError("query cannot contain control characters")
        normalized = " ".join(query.split())
        if not normalized:
            raise ValueError("query cannot be empty")
        if len(normalized) > 120:
            raise ValueError("query cannot exceed 120 characters")
        return normalized

    @staticmethod
    def _extract_payload(response: dict[str, Any]) -> dict[str, Any]:
        structured = response.get("structuredContent")
        if isinstance(structured, dict):
            return structured

        content = response.get("content")
        if not isinstance(content, list):
            raise ZeptoCatalogError("Zepto search response has no structured content")
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            try:
                candidate = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and isinstance(candidate.get("products"), list):
                return candidate
        raise ZeptoCatalogError("Zepto search response has no structured product data")

    @staticmethod
    def _safe_server_error(response: dict[str, Any]) -> str:
        texts = [
            block.get("text", "")
            for block in response.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        combined = " ".join(texts).lower()
        if "store not selected" in combined:
            return "Zepto store is not selected"
        if "unauthor" in combined or "authentication" in combined:
            return "Zepto authentication is required"
        return "Zepto MCP rejected the product search"
