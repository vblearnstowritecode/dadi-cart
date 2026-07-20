import sqlite3
from datetime import datetime, timezone

import pytest

from dadi_cart.cart_store import CartStore
from dadi_cart.models import ActionType, CartAction
from dadi_cart.quote_store import QuotePreparationError, QuoteStore


CHAT_ID = 12345


def _seed_cart(database) -> CartStore:
    cart_store = CartStore(database)
    cart_store.apply_actions(
        CHAT_ID,
        [
            CartAction(
                type=ActionType.ADD,
                product_id="amul_taaza_1l",
                quantity=1,
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="potato_1kg",
                quantity=2,
            ),
        ],
        request_key="telegram:12345:77",
    )
    return cart_store


def test_prepared_quote_is_immutable_persistent_and_not_consent_ready(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store = _seed_cart(database)
    quote_store = QuoteStore(database)

    quote = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)
    reopened = QuoteStore(database).get_quote(quote.quote_id)

    assert reopened == quote
    assert quote.status == "prepared"
    assert quote.cart_version == 1
    assert quote.payable_total_paise == 16200
    assert quote.presented_at is None
    assert quote.confirmation_expires_at is None
    assert cart_store.get_cart(CHAT_ID).state == "draft"


def test_prepare_is_idempotent_for_same_cart_version(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _seed_cart(database)
    quote_store = QuoteStore(database)

    first = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)
    second = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)

    assert second == first
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cart_quotes").fetchone()[0] == 1


def test_stale_expected_version_writes_nothing(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _seed_cart(database)
    quote_store = QuoteStore(database)

    with pytest.raises(QuotePreparationError, match="version changed"):
        quote_store.prepare_quote(CHAT_ID, expected_cart_version=0)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cart_quotes").fetchone()[0] == 0


def test_edit_invalidates_prepared_quote_but_preserves_snapshot(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store = _seed_cart(database)
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)

    edited = cart_store.apply_actions(
        CHAT_ID,
        [
            CartAction(
                type=ActionType.ADD,
                product_id="tata_salt_1kg",
                quantity=1,
            )
        ],
    ).snapshot
    historical = quote_store.get_quote(prepared.quote_id)

    assert edited.version == 2
    assert edited.state == "draft"
    assert historical.status == "invalidated"
    assert historical.invalidated_at is not None
    assert historical.payable_total_paise == 16200
    assert [line.product_id for line in historical.lines] == [
        "amul_taaza_1l",
        "potato_1kg",
    ]


def test_empty_saved_cart_cannot_prepare_quote(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store = CartStore(database)
    cart_store.apply_actions(
        CHAT_ID,
        [
            CartAction(
                type=ActionType.ADD,
                product_id="tata_salt_1kg",
                quantity=1,
            )
        ],
    )
    cart_store.apply_actions(
        CHAT_ID,
        [CartAction(type=ActionType.REMOVE, product_id="tata_salt_1kg")],
    )

    with pytest.raises(QuotePreparationError, match="empty"):
        QuoteStore(database).prepare_quote(CHAT_ID, expected_cart_version=2)


def test_voice_delivery_activation_starts_exact_60_second_window(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store = _seed_cart(database)
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)
    moment = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)

    presented = quote_store.mark_presented(
        prepared.quote_id,
        CHAT_ID,
        expected_cart_version=1,
        presented_update_id=77,
        presented_voice_message_id=900,
        spoken_script="exact persisted script",
        presented_at=moment,
    )

    assert presented.status == "presented"
    assert presented.presented_at == "2026-07-20T12:00:00+00:00"
    assert presented.confirmation_expires_at == "2026-07-20T12:01:00+00:00"
    assert presented.presented_update_id == 77
    assert presented.presented_voice_message_id == 900
    assert presented.spoken_script == "exact persisted script"
    assert cart_store.get_cart(CHAT_ID).state == "quoted"
    assert QuoteStore(database).get_quote(prepared.quote_id) == presented


def test_duplicate_activation_does_not_extend_expiry(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _seed_cart(database)
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)
    first_moment = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)
    first = quote_store.mark_presented(
        prepared.quote_id,
        CHAT_ID,
        expected_cart_version=1,
        presented_update_id=77,
        presented_voice_message_id=900,
        spoken_script="same script",
        presented_at=first_moment,
    )

    replay = quote_store.mark_presented(
        prepared.quote_id,
        CHAT_ID,
        expected_cart_version=1,
        presented_update_id=77,
        presented_voice_message_id=900,
        spoken_script="same script",
        presented_at=datetime(2026, 7, 20, 13, 0, 0, tzinfo=timezone.utc),
    )

    assert replay == first
    assert replay.confirmation_expires_at == "2026-07-20T12:01:00+00:00"


def test_wrong_source_update_cannot_activate_quote(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _seed_cart(database)
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)

    with pytest.raises(Exception, match="does not match the cart edit"):
        quote_store.mark_presented(
            prepared.quote_id,
            CHAT_ID,
            expected_cart_version=1,
            presented_update_id=78,
            presented_voice_message_id=900,
            spoken_script="script",
        )

    assert quote_store.get_quote(prepared.quote_id).status == "prepared"
    assert CartStore(database).get_cart(CHAT_ID).state == "draft"
