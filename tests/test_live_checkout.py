from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from dadi_cart.live_checkout import (
    GUARDIAN_APPROVAL_THRESHOLD_PAISE,
    GuardianDecisionOutcome,
    LiveCheckoutError,
    LiveCheckoutOutcome,
    LiveCheckoutResult,
    LiveCheckoutStore,
    LiveConsentOutcome,
    SwiggyLiveCheckoutService,
    has_explicit_cod_checkout_consent,
    render_guardian_live_checkout_fyi,
    render_guardian_approval_request,
)
from dadi_cart.swiggy import (
    SwiggyAddress,
    SwiggyCartItem,
    SwiggyCartSnapshot,
    SwiggyCheckoutReceipt,
    SwiggyFeeLine,
    SwiggyMcpError,
    SwiggyOrderSummary,
    SwiggyPaymentOptions,
    SwiggyProductVariant,
)
from dadi_cart.swiggy_preview import SwiggyLivePreview, SwiggyLivePreviewItem


NOW = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)


def _preview(**changes: object) -> SwiggyLivePreview:
    preview = SwiggyLivePreview(
        items=(
            SwiggyLivePreviewItem(
                product_id="amul_taaza_1l",
                spin_id="spin-1",
                sku_id="sku-1",
                display_name="Amul Taaza Toned Milk",
                pack_size="1 ltr",
                quantity=1,
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
        ),
        bill_lines=(
            ("Item Total", 7700),
            ("Handling Fee", 1200),
            ("Small Cart Fee", 2000),
            ("Delivery Partner Fee", 3000),
            ("GST and Charges", 900),
        ),
        payable_total_paise=14_800,
        cod_display_name="Pay on delivery",
        cart_cleared=True,
    )
    return replace(preview, **changes)


def _multi_preview() -> SwiggyLivePreview:
    return SwiggyLivePreview(
        items=(
            _preview().items[0],
            SwiggyLivePreviewItem(
                product_id="potato_1kg",
                spin_id="spin-2",
                sku_id="sku-2",
                display_name="Potato (Batate)",
                pack_size="1 kg",
                quantity=1,
                unit_price_paise=2500,
                line_total_paise=2500,
            ),
            SwiggyLivePreviewItem(
                product_id="tata_salt_1kg",
                spin_id="spin-3",
                sku_id="sku-3",
                display_name="Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
                pack_size="1 kg",
                quantity=1,
                unit_price_paise=2900,
                line_total_paise=2900,
            ),
        ),
        bill_lines=(
            ("Item Total", 13_100),
            ("Handling Fee", 1200),
        ),
        payable_total_paise=14_300,
        cod_display_name="Pay on delivery",
        cart_cleared=True,
    )


def _five_preview() -> SwiggyLivePreview:
    base = _multi_preview()
    return replace(
        base,
        items=base.items
        + (
            SwiggyLivePreviewItem(
                product_id="fortune_sunflower_oil_1l",
                spin_id="spin-4",
                sku_id="sku-4",
                display_name="Fortune REF Sunflower Oil",
                pack_size="870 g",
                quantity=1,
                unit_price_paise=19_400,
                line_total_paise=19_400,
            ),
            SwiggyLivePreviewItem(
                product_id="parle_g_800g",
                spin_id="spin-5",
                sku_id="sku-5",
                display_name="Parle Parle-G Original Glucose Biscuits",
                pack_size="800 g",
                quantity=1,
                unit_price_paise=8900,
                line_total_paise=8900,
            ),
        ),
        bill_lines=(("Item Total", 41_400), ("Handling Fee", 1200)),
        payable_total_paise=42_600,
    )


def _threshold_preview(total_paise: int) -> SwiggyLivePreview:
    item = replace(
        _preview().items[0],
        unit_price_paise=total_paise,
        line_total_paise=total_paise,
    )
    return replace(
        _preview(),
        items=(item,),
        bill_lines=(("Item Total", total_paise),),
        payable_total_paise=total_paise,
    )


def _present(store: LiveCheckoutStore) -> int:
    return store.present_preview(
        12345,
        _preview(),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=NOW,
    ).quote_id


def _confirm(
    service: SwiggyLiveCheckoutService,
    *,
    update_id: int = 78,
    amount_paise: int = 14_800,
    transcript: str = "148 रुपये, COD से ऑर्डर करो",
):
    return service.confirm(
        12345,
        amount_paise,
        transcript,
        confirmation_update_id=update_id,
        confirmation_message_id=901,
        received_at=NOW + timedelta(seconds=4),
    )


def test_cod_checkout_consent_requires_both_payment_and_order_intent() -> None:
    assert has_explicit_cod_checkout_consent("148 रुपये COD से ऑर्डर करो")
    assert not has_explicit_cod_checkout_consent("148 रुपये")
    assert not has_explicit_cod_checkout_consent("148 रुपये COD")
    assert not has_explicit_cod_checkout_consent("148 रुपये ऑर्डर करो")
    assert not has_explicit_cod_checkout_consent("600 rupees COD order mat karo")
    assert not has_explicit_cod_checkout_consent("do not place COD order for 600")
    assert not has_explicit_cod_checkout_consent("600 रुपये COD से order मत करो")


def test_store_accepts_only_exact_later_cod_consent_and_replays_it(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote_id = _present(store)

    accepted = store.record_consent(
        12345,
        14_800,
        explicit_cod_order=True,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=NOW + timedelta(seconds=4),
    )
    replayed = store.record_consent(
        12345,
        14_800,
        explicit_cod_order=True,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=NOW + timedelta(seconds=4),
    )

    assert accepted.outcome is LiveConsentOutcome.ACCEPTED
    assert accepted.quote is not None and accepted.quote.status == "consented"
    assert replayed.replayed is True
    assert replayed.quote is not None and replayed.quote.quote_id == quote_id
    assert store.reserve_revalidation(quote_id) is True
    assert store.reserve_revalidation(quote_id) is False


def test_store_persists_all_five_exact_live_quote_lines(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _five_preview(),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=NOW,
    )

    assert len(quote.items) == 5
    assert quote.items[-2].pack_size == "870 g"
    assert quote.items[-1].pack_size == "800 g"


@pytest.mark.parametrize(
    ("amount", "explicit", "received", "expected"),
    [
        (14_700, True, NOW + timedelta(seconds=4), LiveConsentOutcome.WRONG_TOTAL),
        (14_800, False, NOW + timedelta(seconds=4), LiveConsentOutcome.COD_NOT_EXPLICIT),
        (14_800, True, NOW + timedelta(seconds=2), LiveConsentOutcome.TOO_EARLY),
        (14_800, True, NOW + timedelta(minutes=5), LiveConsentOutcome.EXPIRED),
    ],
)
def test_store_rejects_unsafe_live_consent(
    tmp_path, amount, explicit, received, expected
) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    result = store.record_consent(
        12345,
        amount,
        explicit_cod_order=explicit,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=received,
    )
    assert result.outcome is expected


class FakeCheckoutClient:
    def __init__(
        self,
        events: list[str],
        *,
        changed_fees: bool = False,
        checkout_error: bool = False,
        reconciled_order: bool = False,
    ) -> None:
        self.events = events
        self.changed_fees = changed_fees
        self.checkout_error = checkout_error
        self.reconciled_order = reconciled_order
        self.history_calls = 0

    def __enter__(self):
        self.events.append("session")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.events.append("close")

    def get_addresses(self):
        self.events.append("addresses")
        return (SwiggyAddress(address_id="addr-1", label="Naya Ghar"),)

    def get_cart(self):
        self.events.append("empty_cart")
        return SwiggyCartSnapshot(
            is_empty=True,
            item_count=0,
            items=(),
            fees=(),
            total_paise=0,
            available_payment_codes=(),
        )

    def resolve_usual(self, address_id: str, product_id: str):
        self.events.append("resolve")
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
        fees = list(_cart().fees)
        if self.changed_fees:
            fees[1] = SwiggyFeeLine(label="Handling Fee", amount_paise=1300)
        return _cart().model_copy(update={"fees": tuple(fees)})

    def get_payment_options(self, **kwargs):
        self.events.append("payment")
        return SwiggyPaymentOptions(
            cod_available=True,
            cod_display_name="Pay on delivery",
            enabled_codes=("Cash", "UPI"),
        )

    def clear_cart(self):
        self.events.append("clear_cart")
        return self.get_cart()

    def get_recent_orders(self, *, count: int = 10, active_only: bool = False):
        self.events.append("history")
        self.history_calls += 1
        if self.reconciled_order and self.history_calls == 2:
            return (
                SwiggyOrderSummary(
                    order_id="order-new", status="PLACED", total_paise=14_800
                ),
            )
        return ()

    def checkout_cod(self, address_id: str):
        self.events.append("checkout")
        if self.checkout_error:
            raise SwiggyMcpError("ambiguous checkout")
        return SwiggyCheckoutReceipt(
            order_ids=("order-1",),
            message="Instamart order placed successfully",
        )


class FakeMultiCheckoutClient(FakeCheckoutClient):
    def resolve_usual(self, address_id: str, product_id: str):
        self.events.append("resolve")
        line = next(
            item for item in _multi_preview().items if item.product_id == product_id
        )
        return SwiggyProductVariant(
            spin_id=line.spin_id,
            sku_id=line.sku_id,
            name=line.display_name,
            pack_size=line.pack_size,
            price_display=None,
            in_stock=True,
        )

    def replace_cart(self, address_id: str, items):
        self.events.append("replace_cart")
        preview = _multi_preview()
        return SwiggyCartSnapshot(
            is_empty=False,
            item_count=3,
            items=tuple(
                SwiggyCartItem(
                    name=line.display_name,
                    quantity=line.quantity,
                    pack_size=None,
                    unit_price_paise=line.unit_price_paise,
                    line_total_paise=line.line_total_paise,
                )
                for line in reversed(preview.items)
            ),
            fees=tuple(
                SwiggyFeeLine(label=label, amount_paise=amount)
                for label, amount in preview.bill_lines
            ),
            total_paise=preview.payable_total_paise,
            available_payment_codes=(),
        )


def _cart() -> SwiggyCartSnapshot:
    return SwiggyCartSnapshot(
        is_empty=False,
        item_count=1,
        items=(
            SwiggyCartItem(
                name="Amul Taaza Toned Milk",
                quantity=1,
                pack_size="1 ltr",
                unit_price_paise=7700,
                line_total_paise=7700,
            ),
        ),
        fees=tuple(SwiggyFeeLine(label=label, amount_paise=amount) for label, amount in _preview().bill_lines),
        total_paise=14_800,
        available_payment_codes=(),
    )


def test_disabled_checkout_persists_consent_without_constructing_client(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    constructed = False

    def forbidden_factory():
        nonlocal constructed
        constructed = True
        raise AssertionError("checkout client must stay inaccessible")

    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        client_factory=forbidden_factory,
    )
    result = _confirm(service)

    assert result.outcome is LiveCheckoutOutcome.CHECKOUT_DISABLED
    assert constructed is False
    assert result.quote is not None and result.quote.status == "consented"


@pytest.mark.parametrize(
    ("total_paise", "expected"),
    [
        (GUARDIAN_APPROVAL_THRESHOLD_PAISE - 1, LiveCheckoutOutcome.CHECKOUT_DISABLED),
        (GUARDIAN_APPROVAL_THRESHOLD_PAISE, LiveCheckoutOutcome.CHECKOUT_DISABLED),
        (GUARDIAN_APPROVAL_THRESHOLD_PAISE + 1, LiveCheckoutOutcome.GUARDIAN_REQUIRED),
    ],
)
def test_guardian_threshold_is_strictly_above_five_hundred(
    tmp_path, total_paise, expected
) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / f"{total_paise}.db")
    store.present_preview(
        12345,
        _threshold_preview(total_paise),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=total_paise > GUARDIAN_APPROVAL_THRESHOLD_PAISE,
        client_factory=lambda: (_ for _ in ()).throw(
            AssertionError("threshold test cannot construct checkout client")
        ),
    )
    result = service.confirm(
        12345,
        total_paise,
        "COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )

    assert result.outcome is expected
    approval = store.get_guardian_approval(result.quote.quote_id)
    assert (approval is not None) is (total_paise > 50_000)


def test_high_value_consent_never_constructs_client_before_guardian(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    constructed = False

    def forbidden_factory():
        nonlocal constructed
        constructed = True
        raise AssertionError("guardian must approve before any MCP checkout client")

    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=forbidden_factory,
    )
    result = service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )

    assert result.outcome is LiveCheckoutOutcome.GUARDIAN_REQUIRED
    assert constructed is False
    assert "APPROVAL REQUIRED" in render_guardian_approval_request(result)
    assert "₹600" in render_guardian_approval_request(result)


def test_checkout_disabled_creates_no_actionable_guardian_request(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
    )
    result = service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )
    assert result.outcome is LiveCheckoutOutcome.CHECKOUT_DISABLED
    assert store.get_guardian_approval(quote.quote_id) is None


def test_store_enforces_delivered_unexpired_guardian_approval(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
    )
    pending = service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )
    assert pending.outcome is LiveCheckoutOutcome.GUARDIAN_REQUIRED
    with pytest.raises(LiveCheckoutError, match="guardian approval"):
        store.reserve_revalidation(quote.quote_id)

    not_delivered = store.decide_guardian_approval(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=5),
    )
    assert not_delivered.outcome is GuardianDecisionOutcome.NOT_DELIVERED

    store.mark_guardian_approval_delivered(quote.quote_id, 2001)
    with pytest.raises(LiveCheckoutError, match="wrong message"):
        store.decide_guardian_approval(
            quote.quote_id,
            12345,
            approve=True,
            decision_update_id=79,
            decision_message_id=9999,
            received_at=moment + timedelta(seconds=6),
        )
    approved = store.decide_guardian_approval(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=6),
    )
    replay = store.decide_guardian_approval(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=6),
    )
    assert approved.outcome is GuardianDecisionOutcome.APPROVED
    assert replay.outcome is GuardianDecisionOutcome.APPROVED
    assert replay.replayed is True
    assert store.reserve_revalidation(quote.quote_id) is True
    assert store.reserve_revalidation(quote.quote_id) is False


def test_mum_cancellation_after_guardian_reservation_blocks_dispatch(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
    )
    service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )
    store.mark_guardian_approval_delivered(quote.quote_id, 2001)
    store.decide_guardian_approval(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=6),
    )
    assert store.reserve_revalidation(quote.quote_id) is True
    assert store.cancel_open_quote(12345) is True

    with pytest.raises(LiveCheckoutError, match="cancelled or changed"):
        store.mark_checkout_pending(quote.quote_id)


def test_guardian_decline_and_expiry_never_reserve_checkout(tmp_path) -> None:
    for approve, seconds, expected in (
        (False, 6, GuardianDecisionOutcome.DECLINED),
        (True, 305, GuardianDecisionOutcome.EXPIRED),
    ):
        moment = datetime.now(timezone.utc)
        store = LiveCheckoutStore(tmp_path / f"{expected.value}.db")
        quote = store.present_preview(
            12345,
            _threshold_preview(60_000),
            address_label="Naya Ghar",
            presented_update_id=77,
            presented_message_id=900,
            presented_at=moment,
        )
        service = SwiggyLiveCheckoutService(
            store,
            address_label="Naya Ghar",
            checkout_enabled=False,
            guardian_dry_run_enabled=True,
        )
        service.confirm(
            12345,
            60_000,
            "600 रुपये, COD से ऑर्डर करो",
            confirmation_update_id=78,
            confirmation_message_id=901,
            received_at=moment + timedelta(seconds=4),
        )
        store.mark_guardian_approval_delivered(quote.quote_id, 2001)
        decision = store.decide_guardian_approval(
            quote.quote_id,
            12345,
            approve=approve,
            decision_update_id=79,
            decision_message_id=2001,
            received_at=moment + timedelta(seconds=seconds),
        )
        assert decision.outcome is expected
        with pytest.raises(LiveCheckoutError):
            store.reserve_revalidation(quote.quote_id)


def test_guardian_approval_dry_run_stays_checkout_disabled(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
        client_factory=lambda: (_ for _ in ()).throw(
            AssertionError("dry-run approval cannot construct checkout client")
        ),
    )
    service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )
    store.mark_guardian_approval_delivered(quote.quote_id, 2001)
    result = service.guardian_decide(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=6),
    )
    assert result.outcome is LiveCheckoutOutcome.CHECKOUT_DISABLED
    assert store.get_quote(quote.quote_id).status == "consented"
    repeated_mum_confirmation = service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=80,
        confirmation_message_id=902,
        received_at=moment + timedelta(seconds=7),
    )
    assert (
        repeated_mum_confirmation.outcome
        is LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED
    )


def test_guardian_approval_is_rechecked_at_irreversible_dispatch(tmp_path) -> None:
    moment = datetime.now(timezone.utc)
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _threshold_preview(60_000),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
    )
    service.confirm(
        12345,
        60_000,
        "600 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=moment + timedelta(seconds=4),
    )
    approval = store.mark_guardian_approval_delivered(quote.quote_id, 2001)
    store.decide_guardian_approval(
        quote.quote_id,
        12345,
        approve=True,
        decision_update_id=79,
        decision_message_id=2001,
        received_at=moment + timedelta(seconds=6),
    )
    assert store.reserve_revalidation(quote.quote_id) is True
    with pytest.raises(LiveCheckoutError, match="expired before checkout"):
        store.mark_checkout_pending(quote.quote_id, at=approval.expires_at)


def test_exact_revalidation_commits_pending_before_one_checkout(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    events: list[str] = []
    client = FakeCheckoutClient(events)

    original_checkout = client.checkout_cod

    def assert_pending_then_checkout(address_id: str):
        quote = store.get_open_quote(12345)
        assert quote is not None and quote.status == "checkout_started"
        return original_checkout(address_id)

    client.checkout_cod = assert_pending_then_checkout  # type: ignore[method-assign]
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=lambda: client,
    )
    result = _confirm(service)

    assert result.outcome is LiveCheckoutOutcome.ORDERED
    assert result.order_ids == ("order-1",)
    assert events.count("checkout") == 1
    assert events.index("history") < events.index("checkout")
    assert result.quote is not None and result.quote.status == "ordered"


def test_same_total_with_changed_fee_blocks_checkout_and_clears(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    events: list[str] = []
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=lambda: FakeCheckoutClient(events, changed_fees=True),
    )
    result = _confirm(service)

    assert result.outcome is LiveCheckoutOutcome.QUOTE_CHANGED
    assert "clear_cart" in events
    assert "checkout" not in events


def test_ambiguous_checkout_reconciles_one_new_order_without_retry(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    events: list[str] = []
    client = FakeCheckoutClient(
        events, checkout_error=True, reconciled_order=True
    )
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=lambda: client,
    )
    result = _confirm(service)

    assert result.outcome is LiveCheckoutOutcome.RECONCILED
    assert result.order_ids == ("order-new",)
    assert events.count("checkout") == 1
    assert events.count("history") == 2


def test_ambiguous_checkout_without_history_match_stays_unknown_on_replay(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    _present(store)
    events: list[str] = []
    client = FakeCheckoutClient(events, checkout_error=True)
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=lambda: client,
    )
    first = _confirm(service)
    replay = _confirm(service)

    assert first.outcome is LiveCheckoutOutcome.UNKNOWN
    assert replay.outcome is LiveCheckoutOutcome.ALREADY_STARTED
    assert replay.consent_outcome is LiveConsentOutcome.ACCEPTED
    assert events.count("checkout") == 1


def test_guardian_fyi_distinguishes_ordered_from_unknown(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.get_quote(_present(store))
    ordered = render_guardian_live_checkout_fyi(
        LiveCheckoutResult(
            LiveCheckoutOutcome.ORDERED,
            quote,
            LiveConsentOutcome.ACCEPTED,
            order_ids=("order-1",),
            provider_message="Instamart order placed successfully",
        )
    )
    unknown = render_guardian_live_checkout_fyi(
        LiveCheckoutResult(
            LiveCheckoutOutcome.UNKNOWN,
            quote,
            LiveConsentOutcome.ACCEPTED,
        )
    )

    assert "LIVE ORDER FYI" in ordered
    assert "₹148" in ordered
    assert "order-1" in ordered
    assert "cannot cancel" in ordered
    assert "URGENT CHECK" in unknown
    assert "will NOT retry" in unknown


def test_three_item_quote_persists_and_revalidates_as_one_checkout(tmp_path) -> None:
    store = LiveCheckoutStore(tmp_path / "cart.db")
    quote = store.present_preview(
        12345,
        _multi_preview(),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=NOW,
    )
    assert [item.product_id for item in quote.items] == [
        "amul_taaza_1l",
        "potato_1kg",
        "tata_salt_1kg",
    ]

    events: list[str] = []
    service = SwiggyLiveCheckoutService(
        store,
        address_label="Naya Ghar",
        checkout_enabled=True,
        client_factory=lambda: FakeMultiCheckoutClient(events),
    )
    result = service.confirm(
        12345,
        14_300,
        "143 रुपये, COD से ऑर्डर करो",
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=NOW + timedelta(seconds=4),
    )

    assert result.outcome is LiveCheckoutOutcome.ORDERED
    assert events.count("resolve") == 3
    assert events.count("replace_cart") == 1
    assert events.count("checkout") == 1
