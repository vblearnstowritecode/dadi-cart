"""Run one authenticated, read-only Zepto catalog search."""

import argparse

from dadi_cart.zepto import ZeptoCatalogClient, ZeptoCatalogError


def _rupees(paise: int) -> str:
    return f"Rs {paise // 100}.{paise % 100:02d}"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Search one normalized product phrase through Zepto MCP."
    )
    parser.add_argument("query", nargs="*", help="One concrete product phrase")
    parser.add_argument(
        "--usual",
        choices=("amul_taaza_1l",),
        help="Resolve one explicitly approved Dadi-Cart usual",
    )
    args = parser.parse_args()

    if args.usual and args.query:
        parser.error("provide either a query or --usual, not both")
    if not args.usual and not args.query:
        parser.error("provide a query or --usual")

    try:
        client = ZeptoCatalogClient()
        if args.usual:
            product = client.resolve_usual(args.usual)
            availability = f"stock {product.available_quantity}"
            print(f"Live Zepto usual: {args.usual}")
            print(
                f"1. {product.name} - {product.pack_size} - "
                f"{_rupees(product.price_paise)} - {availability}"
            )
            return
        result = client.search_products(" ".join(args.query))
    except ZeptoCatalogError as exc:
        raise SystemExit(f"Zepto search failed safely: {exc}") from exc

    print(f"Live Zepto results for: {result.query}")
    if not result.products:
        print("No valid products returned.")
        return
    for index, product in enumerate(result.products[:5], start=1):
        availability = (
            "stock unknown"
            if product.available_quantity is None
            else f"stock {product.available_quantity}"
        )
        print(
            f"{index}. {product.name} - {product.pack_size} - "
            f"{_rupees(product.price_paise)} - {availability}"
        )


if __name__ == "__main__":
    main()
