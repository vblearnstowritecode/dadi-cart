import json
from typing import Any, Mapping

import pytest

from dadi_cart.swiggy import (
    SwiggyCartRequestItem,
    SwiggyCatalogClient,
    SwiggyCheckoutClient,
    SwiggyInstamartClient,
    SwiggyMcpError,
)


def _result(data: Any) -> dict[str, Any]:
    return {"structuredContent": {"success": True, "data": data}}


class FakeTransport:
    def __init__(self, responses: Mapping[str, list[dict[str, Any]] | dict[str, Any]]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.start_count = 0
        self.close_count = 0

    def start(self) -> None:
        self.start_count += 1

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> dict[str, Any]:
        self.calls.append((tool_name, dict(arguments)))
        response = self.responses[tool_name]
        if isinstance(response, list):
            return response.pop(0)
        return response

    def close(self) -> None:
        self.close_count += 1


def test_catalog_client_rejects_cart_tools_before_transport() -> None:
    transport = FakeTransport({})
    item = SwiggyCartRequestItem(spin_id="spin-1", sku_id="sku-1", quantity=1)

    with SwiggyCatalogClient(transport_factory=lambda: transport) as client:
        forbidden = (
            lambda: client.replace_cart("addr-1", (item,)),
            client.get_cart,
            lambda: client.get_payment_options(
                address_id="addr-1", cart_total_paise=10000
            ),
            client.clear_cart,
        )
        for operation in forbidden:
            with pytest.raises(SwiggyMcpError, match="not allowed"):
                operation()

    assert transport.calls == []


def _cart(*, empty: bool = False) -> dict[str, Any]:
    if empty:
        return {
            "cartAbsent": True,
            "itemCount": 0,
            "cartTotalAmount": "0",
            "items": [],
        }
    return {
        "cartAbsent": False,
        "itemCount": 1,
        "cartTotalAmount": "101",
        "items": [
            {
                "name": "Amul Taaza Milky Milk",
                "quantity": 1,
                "packSize": "500 ml",
                "discountedFinalPrice": 30,
                "phone": "must not survive",
            }
        ],
        "billBreakdown": [
            {"displayName": "Handling", "amount": "12"},
            {"displayName": "Small cart fee", "amount": 20},
            {"displayName": "Delivery", "amount": "Rs 30.00"},
            {"displayName": "GST and charges", "amount": 9},
        ],
        "availablePaymentMethods": ["Cash"],
        "unknownAccountField": "must not survive",
    }


def test_one_context_reuses_one_transport_and_closes_it() -> None:
    transport = FakeTransport(
        {
            "get_addresses": _result(
                [
                    {
                        "addressId": "addr-3",
                        "label": "Naya Ghar",
                        "fullAddress": "private",
                        "phone": "private",
                    }
                ]
            ),
            "search_products": _result(
                {
                    "products": [
                        {
                            "name": "Amul Taaza Milky Milk",
                            "variants": [
                                {
                                    "spinId": "spin-1",
                                    "skuId": "sku-1",
                                    "packSize": "500 ml",
                                    "price": "Rs 30",
                                    "inStock": True,
                                    "description": "untrusted",
                                }
                            ],
                        }
                    ]
                }
            ),
        }
    )
    client = SwiggyInstamartClient(transport_factory=lambda: transport)

    with client:
        addresses = client.get_addresses()
        result = client.search_products(addresses[0].address_id, "  Amul   milk ")

    assert transport.start_count == 1
    assert transport.close_count == 1
    assert [name for name, _ in transport.calls] == [
        "get_addresses",
        "search_products",
    ]
    assert addresses[0].model_dump() == {
        "address_id": "addr-3",
        "label": "Naya Ghar",
    }
    assert result.query == "Amul milk"
    assert result.variants[0].model_dump() == {
        "spin_id": "spin-1",
        "sku_id": "sku-1",
        "name": "Amul Taaza Milky Milk",
        "pack_size": "500 ml",
        "price_display": "Rs 30",
        "in_stock": True,
    }


def test_replace_cart_uses_live_ids_then_reads_authoritative_cart() -> None:
    transport = FakeTransport(
        {
            "update_cart": _result({"updated": True}),
            "get_cart": _result(_cart()),
        }
    )
    item = SwiggyCartRequestItem(
        spin_id="spin-1", sku_id="sku-1", quantity=1
    )

    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        snapshot = client.replace_cart("addr-3", (item,))

    assert transport.calls[0] == (
        "update_cart",
        {
            "selectedAddressId": "addr-3",
            "items": [
                {"spinId": "spin-1", "skuId": "sku-1", "quantity": 1}
            ],
        },
    )
    assert transport.calls[1] == ("get_cart", {})
    assert snapshot.item_count == 1
    assert snapshot.total_paise == 10_100
    assert snapshot.available_payment_codes == ("Cash",)
    assert [fee.amount_paise for fee in snapshot.fees] == [1200, 2000, 3000, 900]
    assert snapshot.items[0].model_dump() == {
        "name": "Amul Taaza Milky Milk",
        "quantity": 1,
        "pack_size": "500 ml",
        "unit_price_paise": 3000,
        "line_total_paise": 3000,
    }


def test_payment_options_require_explicit_live_cod_evidence() -> None:
    available = FakeTransport(
        {
            "get_payment_options": _result(
                {
                    "cod": {"available": True, "displayName": "Pay on delivery"},
                    "allMethods": [
                        {
                            "groupName": "COD",
                            "enabled": True,
                            "payment_code": "Cash",
                        }
                    ],
                }
            )
        }
    )
    unavailable = FakeTransport(
        {
            "get_payment_options": _result(
                {"cod": {"available": False}, "error": {"code": "Cash"}}
            )
        }
    )

    with SwiggyInstamartClient(transport_factory=lambda: available) as client:
        options = client.get_payment_options(
            address_id="addr-3", cart_total_paise=10_100
        )
    with SwiggyInstamartClient(transport_factory=lambda: unavailable) as client:
        no_cod = client.get_payment_options()

    assert options.cod_available is True
    assert options.cod_display_name == "Pay on delivery"
    assert options.enabled_codes == ("Cash",)
    assert available.calls[0] == (
        "get_payment_options",
        {"addressId": "addr-3", "cartAmount": "101.00"},
    )
    assert no_cod.cod_available is False


def test_checkout_and_other_order_tools_are_blocked_even_inside_session() -> None:
    transport = FakeTransport({})
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(SwiggyMcpError, match="not allowed"):
            client._call_tool("checkout", {"paymentMethod": "Cash"})
        with pytest.raises(SwiggyMcpError, match="not allowed"):
            client._call_tool("get_orders", {})
    assert transport.calls == []


def test_checkout_client_sends_only_explicit_cash_and_sanitizes_receipt() -> None:
    transport = FakeTransport(
        {
            "checkout": _result(
                {
                    "success": True,
                    "message": "Instamart order placed successfully",
                    "orders": [{"orderId": "order-123", "phone": "private"}],
                }
            )
        }
    )
    with SwiggyCheckoutClient(transport_factory=lambda: transport) as client:
        receipt = client.checkout_cod("addr-3")

    assert transport.calls == [
        ("checkout", {"addressId": "addr-3", "paymentMethod": "Cash"})
    ]
    assert receipt.order_ids == ("order-123",)
    assert receipt.message == "Instamart order placed successfully"
    assert "private" not in repr(receipt)


def test_checkout_client_reads_minimal_recent_order_history() -> None:
    transport = FakeTransport(
        {
            "get_orders": _result(
                {
                    "orders": [
                        {
                            "orderId": "order-123",
                            "orderStatus": "PLACED",
                            "totalAmount": "148.00",
                            "deliveryAddress": "private",
                            "phone": "private",
                        }
                    ]
                }
            )
        }
    )
    with SwiggyCheckoutClient(transport_factory=lambda: transport) as client:
        orders = client.get_recent_orders()

    assert transport.calls == [
        (
            "get_orders",
            {"count": 10, "orderType": "INSTAMART", "activeOnly": False},
        )
    ]
    assert [order.model_dump() for order in orders] == [
        {"order_id": "order-123", "status": "PLACED", "total_paise": 14_800}
    ]


def test_tool_calls_fail_when_session_is_not_active() -> None:
    transport = FakeTransport({"get_cart": _result(_cart(empty=True))})
    client = SwiggyInstamartClient(transport_factory=lambda: transport)
    with pytest.raises(SwiggyMcpError, match="not active"):
        client.get_cart()
    assert transport.start_count == 0


def test_context_closes_transport_after_failure() -> None:
    transport = FakeTransport({"get_cart": {"isError": True, "content": []}})
    with pytest.raises(SwiggyMcpError):
        with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
            client.get_cart()
    assert transport.close_count == 1


def test_server_error_is_sanitized() -> None:
    transport = FakeTransport(
        {
            "update_cart": {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Item out of stock; account=secret-account-id",
                    }
                ],
            }
        }
    )
    item = SwiggyCartRequestItem(
        spin_id="spin-1", sku_id="sku-1", quantity=1
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(SwiggyMcpError, match="out of stock") as caught:
            client.replace_cart("addr-3", (item,))
    assert "secret-account-id" not in str(caught.value)


def test_text_wrapped_json_is_parsed_without_retaining_unknown_fields() -> None:
    response = {
        "content": [
            {
                "type": "text",
                "text": "Swiggy response:\n```json\n"
                + json.dumps(
                    {
                        "success": True,
                        "data": [
                            {
                                "addressId": "addr-3",
                                "label": "Naya Ghar",
                                "fullAddress": "private",
                            }
                        ],
                    }
                )
                + "\n```",
            }
        ]
    }
    transport = FakeTransport({"get_addresses": response})
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        addresses = client.get_addresses()
    assert addresses[0].model_dump() == {
        "address_id": "addr-3",
        "label": "Naya Ghar",
    }


def test_live_address_and_price_shapes_are_reduced_to_safe_fields() -> None:
    transport = FakeTransport(
        {
            "get_addresses": _result(
                {
                    "addresses": [
                        {
                            "id": "addr-3",
                            "addressTag": "Naya Ghar",
                            "addressLine": "private",
                            "phoneNumber": "private",
                        }
                    ]
                }
            ),
            "search_products": _result(
                {
                    "products": [
                        {
                            "name": "Amul Taaza Milky Milk",
                            "variants": [
                                {
                                    "spinId": "spin-1",
                                    "skuId": "sku-1",
                                    "packSize": "500 ml",
                                    "price": {
                                        "mrp": 32,
                                        "offerPrice": 30,
                                        "internal": "discard",
                                    },
                                    "isInStockAndAvailable": True,
                                }
                            ],
                        }
                    ]
                }
            ),
        }
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        addresses = client.get_addresses()
        products = client.search_products(addresses[0].address_id, "milk")
    assert addresses[0].model_dump() == {
        "address_id": "addr-3",
        "label": "Naya Ghar",
    }
    assert products.variants[0].price_display == "Rs 30"
    assert products.variants[0].in_stock is True


def test_approved_usual_resolves_exact_name_pack_and_stock() -> None:
    transport = FakeTransport(
        {
            "search_products": _result(
                {
                    "products": [
                        {
                            "displayName": "Amul Taaza Milk 1 Ltr",
                            "spinId": "other-spin",
                            "skuId": "other-sku",
                            "quantityDescription": "1 ltr",
                            "isInStockAndAvailable": True,
                        },
                        {
                            "displayName": "Amul Taaza Toned Milk",
                            "spinId": "exact-spin",
                            "skuId": "exact-sku",
                            "quantityDescription": "1 ltr",
                            "isInStockAndAvailable": True,
                        },
                        {
                            "displayName": "Amul Taaza Toned Milk",
                            "spinId": "multi-spin",
                            "skuId": "multi-sku",
                            "quantityDescription": "1 ltr x 4",
                            "isInStockAndAvailable": True,
                        },
                    ]
                }
            )
        }
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        variant = client.resolve_usual("addr-3", "amul_taaza_1l")
    assert variant.spin_id == "exact-spin"
    assert variant.sku_id == "exact-sku"


@pytest.mark.parametrize(
    "variants",
    [
        [
            {
                "displayName": "Amul Taaza Toned Milk",
                "spinId": "out-spin",
                "skuId": "out-sku",
                "quantityDescription": "1 ltr",
                "isInStockAndAvailable": False,
            }
        ],
        [
            {
                "displayName": "Amul Taaza Toned Milk",
                "spinId": "first-spin",
                "skuId": "first-sku",
                "quantityDescription": "1 ltr",
                "isInStockAndAvailable": True,
            },
            {
                "displayName": "Amul Taaza Toned Milk",
                "spinId": "second-spin",
                "skuId": "second-sku",
                "quantityDescription": "1000 ml",
                "isInStockAndAvailable": True,
            },
        ],
    ],
)
def test_usual_resolution_fails_closed_on_no_or_multiple_matches(
    variants: list[dict[str, object]],
) -> None:
    transport = FakeTransport(
        {"search_products": _result({"products": variants})}
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(SwiggyMcpError, match="exactly one in-stock"):
            client.resolve_usual("addr-3", "amul_taaza_1l")


def test_unapproved_usual_never_reaches_swiggy() -> None:
    transport = FakeTransport({})
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(SwiggyMcpError, match="no approved live Swiggy mapping"):
            client.resolve_usual("addr-3", "unknown_product")
    assert transport.calls == []


@pytest.mark.parametrize(
    ("product_id", "display_name", "pack_size"),
    [
        ("potato_1kg", "Potato (Batate)", "1 kg"),
        (
            "tata_salt_1kg",
            "Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
            "1 kg",
        ),
        ("fortune_sunflower_oil_1l", "Fortune REF Sunflower Oil", "870 g"),
        (
            "parle_g_800g",
            "Parle Parle-G Original Glucose Biscuits",
            "800 g",
        ),
    ],
)
def test_new_swiggy_usuals_require_exact_live_name_pack_and_stock(
    product_id: str, display_name: str, pack_size: str
) -> None:
    transport = FakeTransport(
        {
            "search_products": _result(
                {
                    "products": [
                        {
                            "displayName": display_name,
                            "spinId": "exact-spin",
                            "skuId": "exact-sku",
                            "quantityDescription": pack_size,
                            "isInStockAndAvailable": True,
                        },
                        {
                            "displayName": display_name + " alternative",
                            "spinId": "other-spin",
                            "skuId": "other-sku",
                            "quantityDescription": pack_size,
                            "isInStockAndAvailable": True,
                        },
                    ]
                }
            )
        }
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        variant = client.resolve_usual("addr-3", product_id)
    assert (variant.spin_id, variant.sku_id) == ("exact-spin", "exact-sku")


def test_clear_cart_rechecks_empty_state() -> None:
    transport = FakeTransport(
        {
            "clear_cart": _result({"cleared": True}),
            "get_cart": _result(_cart(empty=True)),
        }
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        snapshot = client.clear_cart()
    assert snapshot.is_empty is True
    assert snapshot.total_paise == 0
    assert [name for name, _ in transport.calls] == ["clear_cart", "get_cart"]


@pytest.mark.parametrize(
    ("address_id", "query"),
    [("", "milk"), ("addr\n3", "milk"), ("addr-3", ""), ("addr-3", "x" * 121)],
)
def test_unsafe_search_inputs_are_rejected_before_transport_call(
    address_id: str, query: str
) -> None:
    transport = FakeTransport({})
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises((TypeError, ValueError)):
            client.search_products(address_id, query)
    assert transport.calls == []


def test_cart_request_is_bounded_before_mutation() -> None:
    transport = FakeTransport({})
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(ValueError, match="between 1 and 5"):
            client.replace_cart("addr-3", ())
    assert transport.calls == []


def test_duplicate_live_sku_is_rejected_before_mutation() -> None:
    transport = FakeTransport({})
    item = SwiggyCartRequestItem(
        spin_id="spin-1", sku_id="sku-1", quantity=1
    )
    with SwiggyInstamartClient(transport_factory=lambda: transport) as client:
        with pytest.raises(ValueError, match="duplicate"):
            client.replace_cart("addr-3", (item, item))
    assert transport.calls == []
