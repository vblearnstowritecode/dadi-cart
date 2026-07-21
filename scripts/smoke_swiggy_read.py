"""Read-only live smoke test for the persistent Swiggy Instamart client."""

from __future__ import annotations

import argparse

from dotenv import load_dotenv

from dadi_cart.swiggy import SwiggyInstamartClient, SwiggyMcpError


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("query", nargs="?", help="optional product search phrase")
    parser.add_argument(
        "--address-label",
        help="exact saved-address label required when a query is supplied",
    )
    args = parser.parse_args()
    if bool(args.query) != bool(args.address_label):
        parser.error("query and --address-label must be provided together")

    load_dotenv()
    try:
        with SwiggyInstamartClient() as client:
            addresses = client.get_addresses()
            cart = client.get_cart()
            print(f"Saved address labels: {', '.join(item.label for item in addresses)}")
            print(
                "Current cart: "
                f"items={cart.item_count}, total=Rs {cart.total_paise / 100:.2f}"
            )
            if args.query:
                matches = [
                    item for item in addresses if item.label == args.address_label
                ]
                if len(matches) != 1:
                    raise SwiggyMcpError(
                        "Saved-address label did not resolve to exactly one address"
                    )
                result = client.search_products(matches[0].address_id, args.query)
                print(f"Validated variants: {len(result.variants)}")
                for variant in result.variants[:10]:
                    price = variant.price_display or "price unavailable"
                    pack = variant.pack_size or "pack unavailable"
                    print(f"- {variant.name} | {pack} | {price}")
    except SwiggyMcpError as exc:
        print(f"Swiggy read-only smoke test failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
