from datetime import datetime, timezone
import sqlite3

import pytest

from dadi_cart.cart_store import CartEditRejected, CartStore
from dadi_cart.models import ActionType, CartAction
from dadi_cart.order_store import MockOrderError, MockOrderStore
from dadi_cart.quote_store import QuoteStore


CHAT_ID = 12345


def _presented_quote(database):
    cart_store = CartStore(database)
    cart_store.apply_actions(
        CHAT_ID,
        [
            CartAction(type=ActionType.ADD, product_id="amul_taaza_1l", quantity=1),
            CartAction(type=ActionType.ADD, product_id="potato_1kg", quantity=2),
        ],
        request_key="telegram:12345:77",
    )
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)
    presented = quote_store.mark_presented(
        prepared.quote_id,
        CHAT_ID,
        expected_cart_version=1,
        presented_update_id=77,
        presented_voice_message_id=900,
        spoken_script="exact persisted script",
        presented_at=datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc),
    )
    return cart_store, quote_store, presented


def _confirmed_quote(database):
    cart_store, quote_store, presented = _presented_quote(database)
    confirmation = quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )
    return cart_store, quote_store, presented, confirmation


def test_confirmed_quote_creates_one_immutable_mock_order(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, _, presented, confirmation = _confirmed_quote(database)

    result = MockOrderStore(database).create_from_confirmed_quote(
        CHAT_ID, confirmation.quote_id
    )

    order = result.order
    assert result.replayed is False
    assert order.display_id == "DC-0001"
    assert order.quote_id == presented.quote_id
    assert order.cart_version == 1
    assert order.status == "mock_ordered"
    assert order.subtotal_paise == 13700
    assert order.delivery_fee_paise == 2000
    assert order.handling_fee_paise == 500
    assert order.cod_fee_paise == 0
    assert order.surge_fee_paise == 0
    assert order.payable_total_paise == 16200
    assert order.confirmed_amount_paise == 16200
    assert order.confirmed_update_id == 78
    assert [(line.product_id, line.quantity) for line in order.lines] == [
        ("amul_taaza_1l", 1),
        ("potato_1kg", 2),
    ]
    assert cart_store.get_cart(CHAT_ID).state == "mock_ordered"


def test_same_confirmed_quote_is_idempotent(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _, _, _, confirmation = _confirmed_quote(database)
    store = MockOrderStore(database)

    first = store.create_from_confirmed_quote(CHAT_ID, confirmation.quote_id)
    replay = store.create_from_confirmed_quote(CHAT_ID, confirmation.quote_id)

    assert replay.replayed is True
    assert replay.order == first.order
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM mock_orders").fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM mock_order_lines"
        ).fetchone()[0] == 2


def test_presented_but_unconfirmed_quote_cannot_create_order(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _, _, presented = _presented_quote(database)

    with pytest.raises(MockOrderError, match="must both be confirmed"):
        MockOrderStore(database).create_from_confirmed_quote(
            CHAT_ID, presented.quote_id
        )

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM mock_orders").fetchone()[0] == 0


def test_delivery_evidence_is_first_success_idempotent(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _, _, _, confirmation = _confirmed_quote(database)
    store = MockOrderStore(database)
    order = store.create_from_confirmed_quote(CHAT_ID, confirmation.quote_id).order

    receipt = store.mark_user_receipt_delivered(order.order_id, CHAT_ID, 1001)
    receipt_replay = store.mark_user_receipt_delivered(order.order_id, CHAT_ID, 1999)
    guardian = store.mark_guardian_fyi_delivered(order.order_id, CHAT_ID, 2001)

    assert receipt.user_receipt_message_id == 1001
    assert receipt.user_receipt_delivered_at is not None
    assert receipt_replay.user_receipt_message_id == 1001
    assert guardian.guardian_fyi_message_id == 2001
    assert guardian.guardian_fyi_delivered_at is not None


def test_later_cart_edit_does_not_rewrite_mock_order_snapshot(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, _, _, confirmation = _confirmed_quote(database)
    store = MockOrderStore(database)
    created = store.create_from_confirmed_quote(CHAT_ID, confirmation.quote_id).order

    edited = cart_store.apply_actions(
        CHAT_ID,
        [CartAction(type=ActionType.ADD, product_id="tata_salt_1kg", quantity=1)],
        request_key="telegram:12345:79",
    ).snapshot
    historical = store.get_order(created.order_id)

    assert edited.version == 2
    assert edited.state == "draft"
    assert historical == created


def test_cancelling_mock_order_preserves_snapshot_and_marks_status(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, _, _, confirmation = _confirmed_quote(database)
    order_store = MockOrderStore(database)
    created = order_store.create_from_confirmed_quote(
        CHAT_ID, confirmation.quote_id
    ).order

    cancelled = cart_store.cancel_current(CHAT_ID, request_key="telegram:12345:79")
    historical = order_store.get_order(created.order_id)
    delivered = order_store.mark_guardian_cancel_delivered(
        created.order_id, CHAT_ID, 2002
    )

    assert cancelled.snapshot.version == 2
    assert cancelled.snapshot.state == "cancelled"
    assert cancelled.mock_order_id == created.order_id
    assert historical.status == "mock_cancelled"
    assert historical.cancelled_at is not None
    assert historical.lines == created.lines
    assert delivered.guardian_cancel_message_id == 2002
    assert delivered.guardian_cancel_delivered_at is not None
    assert QuoteStore(database).get_quote(confirmation.quote_id).status == "confirmed"


def test_repeat_last_order_copies_history_into_new_editable_draft(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, _, _, confirmation = _confirmed_quote(database)
    created = MockOrderStore(database).create_from_confirmed_quote(
        CHAT_ID, confirmation.quote_id
    ).order

    repeated = cart_store.repeat_last_order(
        CHAT_ID, request_key="telegram:12345:79"
    )
    historical = MockOrderStore(database).get_order(created.order_id)

    assert repeated.replayed is False
    assert repeated.snapshot.version == 2
    assert repeated.snapshot.state == "draft"
    assert [(line.product_id, line.quantity) for line in repeated.snapshot.lines] == [
        ("amul_taaza_1l", 1),
        ("potato_1kg", 2),
    ]
    assert historical == created


def test_repeat_last_order_refuses_to_overwrite_active_cart(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, _, _ = _presented_quote(database)

    with pytest.raises(CartEditRejected, match="closed session"):
        cart_store.repeat_last_order(CHAT_ID)
