"""Live read-only arbitrary-item search with before/after cart verification."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from dadi_cart.catalog_discovery import SwiggyCatalogDiscoveryService
from dadi_cart.swiggy import SwiggyInstamartClient


def _cart_is_empty(*, auth_dir: str, address_label: str) -> bool:
    with SwiggyInstamartClient(auth_dir=auth_dir) as client:
        addresses = tuple(
            address for address in client.get_addresses() if address.label == address_label
        )
        if len(addresses) != 1:
            raise RuntimeError("saved address label did not resolve uniquely")
        cart = client.get_cart()
        return cart.is_empty and cart.item_count == 0 and cart.total_paise == 0


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    load_dotenv(project_root / ".env")
    auth_dir = os.environ.get("DADI_CART_SWIGGY_MCP_AUTH_DIR", "").strip()
    address_label = os.environ.get("DADI_CART_SWIGGY_ADDRESS_LABEL", "").strip()
    if not auth_dir or not address_label:
        raise RuntimeError("Swiggy auth directory and address label are required")
    queries = tuple(" ".join(value.split()) for value in sys.argv[1:] if value.strip())
    if not queries:
        queries = ("brown bread", "whole wheat bread")
    if len(queries) > 3:
        raise RuntimeError("provide at most three search queries")

    before_empty = _cart_is_empty(auth_dir=auth_dir, address_label=address_label)
    if not before_empty:
        raise RuntimeError("Swiggy cart was not empty before read-only discovery")

    result = SwiggyCatalogDiscoveryService(
        address_label=address_label,
        auth_dir=auth_dir,
    ).discover(queries[0], queries[1:])

    after_empty = _cart_is_empty(auth_dir=auth_dir, address_label=address_label)
    if not after_empty:
        raise RuntimeError("Swiggy cart changed during read-only discovery")

    print(f"Queries used: {', '.join(result.queries)}")
    for index, choice in enumerate(result.choices, start=1):
        availability = (
            "available"
            if choice.in_stock is True
            else "not available"
            if choice.in_stock is False
            else "unknown"
        )
        print(
            f"{index}. {choice.name} | {choice.pack_size or 'pack not shown'} | "
            f"{choice.price_display or 'price not shown'} | {availability}"
        )
    print("Cart before: empty")
    print("Cart after: empty")
    print("No cart, payment, checkout, history, or order tool was called by discovery.")


if __name__ == "__main__":
    main()
