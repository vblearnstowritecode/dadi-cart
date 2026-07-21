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
    SwiggyLivePreview,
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
        assert (address_id, product_id) == ("addr-3", "amul_taaza_1l")
        return SwiggyProductVariant(
            spin_id="spin-1",
            sku_id="sku-1",
            name="Amul Taaza Toned Milk",
            pack_size="1 ltr",
            price_display="Rs 77",
            in_stock=True,
        )

    def replace_cart(self, address_id: str, items):
        self.events.append("replace_cart")
        assert address_id == "addr-3"
        assert len(items) == 1
        assert items[0].quantity == 1
        return self.live_cart

    def get_payment_options(self, **kwargs):
        self.events.append("payment_options")
        assert kwargs == {"address_id": "addr-3", "cart_total_paise": 14_800}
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


def test_live_preview_uses_exact_cart_cod_and_clears_before_return() -> None:
    client = FakeSwiggyClient()
    service = SwiggyLivePreviewService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    preview = service.prepare_and_clear("amul_taaza_1l", 1)

    assert preview.payable_total_paise == 14_800
    assert preview.cod_display_name == "Pay on delivery"
    assert preview.cart_cleared is True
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
    [("potato_1kg", 1), ("amul_taaza_1l", 2)],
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
    with pytest.raises(SwiggyPreviewError, match="Only one approved"):
        service.prepare_and_clear(product_id, quantity)
    assert called is False


def test_render_discloses_live_preview_cleanup_and_no_checkout() -> None:
    preview = SwiggyLivePreview(
        product_id="amul_taaza_1l",
        display_name="Amul Taaza Toned Milk 1 ltr",
        pack_size="1 ltr",
        quantity=1,
        unit_price_paise=7700,
        line_total_paise=7700,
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
    assert "checkout जुड़ा नहीं है" in rendered


def test_uncleared_preview_cannot_be_rendered() -> None:
    preview = SwiggyLivePreview(
        product_id="amul_taaza_1l",
        display_name="Milk",
        pack_size="1 ltr",
        quantity=1,
        unit_price_paise=7700,
        line_total_paise=7700,
        bill_lines=(),
        payable_total_paise=14_800,
        cod_display_name="COD",
        cart_cleared=False,
    )
    with pytest.raises(ValueError, match="cleared"):
        render_live_swiggy_preview(preview)
