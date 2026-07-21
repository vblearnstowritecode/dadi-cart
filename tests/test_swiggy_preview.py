import pytest

from dadi_cart.swiggy import (
    SwiggyAddress,
    SwiggyCartItem,
    SwiggyCartSnapshot,
    SwiggyFeeLine,
    SwiggyMcpError,
    SwiggyPaymentOptions,
    SwiggyProductVariant,
)
from dadi_cart.swiggy_preview import (
    SwiggyExactPreviewRequest,
    SwiggyLivePreview,
    SwiggyLivePreviewItem,
    SwiggyLivePreviewService,
    SwiggyPreviewError,
    render_live_swiggy_preview,
)


def _empty_cart() -> SwiggyCartSnapshot:
    return SwiggyCartSnapshot(
        is_empty=True,
        item_count=0,
        items=(),
        fees=(),
        total_paise=0,
        available_payment_codes=(),
    )


def _live_cart() -> SwiggyCartSnapshot:
    return SwiggyCartSnapshot(
        is_empty=False,
        item_count=1,
        items=(
            SwiggyCartItem(
                name="Amul Taaza Toned Milk 1 ltr",
                quantity=1,
                pack_size=None,
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
        ),
        fees=(
            SwiggyFeeLine(label="Item Total", amount_paise=7700),
            SwiggyFeeLine(label="Handling Fee", amount_paise=1200),
            SwiggyFeeLine(label="Small Cart Fee", amount_paise=2000),
            SwiggyFeeLine(label="Delivery Partner Fee", amount_paise=3000),
            SwiggyFeeLine(label="GST and Charges", amount_paise=900),
        ),
        total_paise=14_800,
        available_payment_codes=("Cash", "UPI"),
    )


def _multi_cart() -> SwiggyCartSnapshot:
    return SwiggyCartSnapshot(
        is_empty=False,
        item_count=3,
        items=(
            SwiggyCartItem(
                name="Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
                quantity=1,
                pack_size=None,
                unit_price_paise=2900,
                line_total_paise=2900,
            ),
            SwiggyCartItem(
                name="Amul Taaza Toned Milk 1 ltr",
                quantity=1,
                pack_size=None,
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
            SwiggyCartItem(
                name="Potato (Batate)",
                quantity=1,
                pack_size=None,
                unit_price_paise=2500,
                line_total_paise=2500,
            ),
        ),
        fees=(
            SwiggyFeeLine(label="Item Total", amount_paise=13_100),
            SwiggyFeeLine(label="Handling Fee", amount_paise=1200),
        ),
        total_paise=14_300,
        available_payment_codes=("Cash",),
    )


def _five_cart() -> SwiggyCartSnapshot:
    return SwiggyCartSnapshot(
        is_empty=False,
        item_count=5,
        items=(
            SwiggyCartItem(
                name="Parle Parle-G Original Glucose Biscuits",
                quantity=1,
                pack_size=None,
                unit_price_paise=8900,
                line_total_paise=8900,
            ),
            SwiggyCartItem(
                name="Fortune REF Sunflower Oil",
                quantity=1,
                pack_size=None,
                unit_price_paise=19_400,
                line_total_paise=19_400,
            ),
            *_multi_cart().items,
        ),
        fees=(
            SwiggyFeeLine(label="Item Total", amount_paise=41_400),
            SwiggyFeeLine(label="Handling Fee", amount_paise=1200),
        ),
        total_paise=42_600,
        available_payment_codes=("Cash",),
    )


class FakeSwiggyClient:
    def __init__(
        self,
        *,
        initial_cart: SwiggyCartSnapshot | None = None,
        live_cart: SwiggyCartSnapshot | None = None,
        cod_available: bool = True,
        cleanup_fails: bool = False,
    ) -> None:
        self.initial_cart = initial_cart or _empty_cart()
        self.live_cart = live_cart or _live_cart()
        self.cod_available = cod_available
        self.cleanup_fails = cleanup_fails
        self.events: list[str] = []
        self.closed = False

    def __enter__(self):
        self.events.append("enter")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.events.append("exit")
        self.closed = True

    def get_addresses(self):
        self.events.append("addresses")
        return (SwiggyAddress(address_id="addr-3", label="Naya Ghar"),)

    def get_cart(self):
        self.events.append("initial_cart")
        return self.initial_cart

    def resolve_usual(self, address_id: str, product_id: str):
        self.events.append("resolve")
        assert address_id == "addr-3"
        values = {
            "amul_taaza_1l": ("spin-1", "sku-1", "Amul Taaza Toned Milk", "1 ltr", "Rs 77"),
            "potato_1kg": ("spin-2", "sku-2", "Potato (Batate)", "1 kg", "Rs 25"),
            "tata_salt_1kg": (
                "spin-3",
                "sku-3",
                "Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
                "1 kg",
                "Rs 29",
            ),
            "fortune_sunflower_oil_1l": (
                "spin-4",
                "sku-4",
                "Fortune REF Sunflower Oil",
                "870 g",
                "Rs 194",
            ),
            "parle_g_800g": (
                "spin-5",
                "sku-5",
                "Parle Parle-G Original Glucose Biscuits",
                "800 g",
                "Rs 89",
            ),
        }
        spin_id, sku_id, name, pack_size, price = values[product_id]
        return SwiggyProductVariant(
            spin_id=spin_id,
            sku_id=sku_id,
            name=name,
            pack_size=pack_size,
            price_display=price,
            in_stock=True,
        )

    def replace_cart(self, address_id: str, items):
        self.events.append("replace_cart")
        assert address_id == "addr-3"
        return self.live_cart

    def get_payment_options(self, **kwargs):
        self.events.append("payment_options")
        assert kwargs == {
            "address_id": "addr-3",
            "cart_total_paise": self.live_cart.total_paise,
        }
        return SwiggyPaymentOptions(
            cod_available=self.cod_available,
            cod_display_name="Pay on delivery" if self.cod_available else None,
            enabled_codes=("Cash",) if self.cod_available else ("UPI",),
        )

    def clear_cart(self):
        self.events.append("clear_cart")
        if self.cleanup_fails:
            raise SwiggyMcpError("test cleanup failure")
        return _empty_cart()


def test_exact_current_session_preview_uses_saved_skus_and_clears() -> None:
    client = FakeSwiggyClient(live_cart=_multi_cart())
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )
    requests = (
        SwiggyExactPreviewRequest(
            "catalog:salt", "spin-3", "sku-3",
            "Tata Salt, Iodised Namak, Vacuum Evaporated Salt", "1 kg", 1,
        ),
        SwiggyExactPreviewRequest(
            "catalog:milk", "spin-1", "sku-1",
            "Amul Taaza Toned Milk", "1 ltr", 1,
        ),
        SwiggyExactPreviewRequest(
            "catalog:potato", "spin-2", "sku-2", "Potato (Batate)", "1 kg", 1,
        ),
    )

    preview = service.prepare_exact_many_and_clear(requests)

    assert preview.payable_total_paise == 14_300
    assert [item.product_id for item in preview.items] == [
        "catalog:salt", "catalog:milk", "catalog:potato"
    ]
    assert "resolve" not in client.events
    assert client.events[-2:] == ["clear_cart", "exit"]


def test_live_preview_uses_exact_cart_cod_and_clears_before_return() -> None:
    client = FakeSwiggyClient()
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    preview = service.prepare_and_clear("amul_taaza_1l", 1)

    assert preview.payable_total_paise == 14_800
    assert preview.cod_display_name == "Pay on delivery"
    assert preview.cart_cleared is True
    assert len(preview.items) == 1
    assert client.events == [
        "enter",
        "addresses",
        "initial_cart",
        "resolve",
        "replace_cart",
        "payment_options",
        "clear_cart",
        "exit",
    ]


def test_nonempty_existing_cart_aborts_without_mutation_or_cleanup() -> None:
    client = FakeSwiggyClient(initial_cart=_live_cart())
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )
    with pytest.raises(SwiggyPreviewError, match="not empty"):
        service.prepare_and_clear("amul_taaza_1l", 1)
    assert "replace_cart" not in client.events
    assert "clear_cart" not in client.events


def test_cod_unavailable_still_clears_temporary_cart() -> None:
    client = FakeSwiggyClient(cod_available=False)
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )
    with pytest.raises(SwiggyPreviewError, match="unavailable"):
        service.prepare_and_clear("amul_taaza_1l", 1)
    assert "clear_cart" in client.events
    assert client.closed is True


def test_unexpected_live_cart_still_clears() -> None:
    unexpected = _live_cart().model_copy(
        update={
            "items": (
                SwiggyCartItem(
                    name="Different milk",
                    quantity=1,
                    pack_size=None,
                    unit_price_paise=7700,
                    line_total_paise=7700,
                ),
            )
        }
    )
    client = FakeSwiggyClient(live_cart=unexpected)
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )
    with pytest.raises(SwiggyPreviewError, match="unexpected item"):
        service.prepare_and_clear("amul_taaza_1l", 1)
    assert "clear_cart" in client.events


def test_cleanup_failure_is_reported_as_uncertain() -> None:
    client = FakeSwiggyClient(cleanup_fails=True)
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )
    with pytest.raises(SwiggyPreviewError) as caught:
        service.prepare_and_clear("amul_taaza_1l", 1)
    assert caught.value.cleanup_uncertain is True


@pytest.mark.parametrize(
    ("product_id", "quantity"),
    [("unknown_product", 1), ("amul_taaza_1l", 6)],
)
def test_unapproved_request_never_opens_swiggy(
    product_id: str, quantity: int
) -> None:
    called = False

    def factory():
        nonlocal called
        called = True
        return FakeSwiggyClient()

    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=factory
    )
    with pytest.raises(SwiggyPreviewError, match="unique approved"):
        service.prepare_and_clear(product_id, quantity)
    assert called is False


def test_render_discloses_live_preview_cleanup_and_no_checkout() -> None:
    preview = SwiggyLivePreview(
        items=(
            SwiggyLivePreviewItem(
                product_id="amul_taaza_1l",
                spin_id="spin-1",
                sku_id="sku-1",
                display_name="Amul Taaza Toned Milk 1 ltr",
                pack_size="1 ltr",
                quantity=1,
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
        ),
        bill_lines=(("Handling Fee", 1200),),
        payable_total_paise=14_800,
        cod_display_name="Pay on delivery",
        cart_cleared=True,
    )
    rendered = render_live_swiggy_preview(preview)
    assert "LIVE SWIGGY PREVIEW" in rendered
    assert "₹148" in rendered
    assert "Pay on delivery" in rendered
    assert "साफ कर दिया गया" in rendered
    assert "COD से ऑर्डर करो" in rendered
    assert "checkout switch बंद है" in rendered


def test_uncleared_preview_cannot_be_rendered() -> None:
    preview = SwiggyLivePreview(
        items=(
            SwiggyLivePreviewItem(
                product_id="amul_taaza_1l",
                spin_id="spin-1",
                sku_id="sku-1",
                display_name="Milk",
                pack_size="1 ltr",
                quantity=1,
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
        ),
        bill_lines=(),
        payable_total_paise=14_800,
        cod_display_name="COD",
        cart_cleared=False,
    )
    with pytest.raises(ValueError, match="cleared"):
        render_live_swiggy_preview(preview)


def test_three_item_preview_matches_cart_order_independently_and_clears() -> None:
    client = FakeSwiggyClient(live_cart=_multi_cart())
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    preview = service.prepare_many_and_clear(
        (
            ("amul_taaza_1l", 1),
            ("potato_1kg", 1),
            ("tata_salt_1kg", 1),
        )
    )

    assert [item.product_id for item in preview.items] == [
        "amul_taaza_1l",
        "potato_1kg",
        "tata_salt_1kg",
    ]
    assert preview.payable_total_paise == 14_300
    assert client.events.count("resolve") == 3
    assert "clear_cart" in client.events


def test_five_item_preview_uses_the_complete_menu_and_clears() -> None:
    client = FakeSwiggyClient(live_cart=_five_cart())
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    preview = service.prepare_many_and_clear(
        (
            ("amul_taaza_1l", 1),
            ("potato_1kg", 1),
            ("tata_salt_1kg", 1),
            ("fortune_sunflower_oil_1l", 1),
            ("parle_g_800g", 1),
        )
    )

    assert len(preview.items) == 5
    assert preview.items[3].pack_size == "870 g"
    assert preview.items[4].pack_size == "800 g"
    assert preview.payable_total_paise == 42_600
    assert client.events.count("resolve") == 5
    assert "clear_cart" in client.events
