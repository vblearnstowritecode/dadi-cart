import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dadi_cart.cart_store import CartStore
from dadi_cart.models import ActionType, CartAction
from dadi_cart.quote import ConfirmationOutcome
from dadi_cart.quote_store import (
    QuotePreparationError,
    QuotePresentationError,
    QuoteStore,
)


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


def test_voice_delivery_activation_starts_exact_300_second_window(tmp_path) -> None:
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
    assert presented.confirmation_expires_at == "2026-07-20T12:05:00+00:00"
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
    assert replay.confirmation_expires_at == "2026-07-20T12:05:00+00:00"


def test_wrong_source_update_cannot_activate_quote(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _seed_cart(database)
    quote_store = QuoteStore(database)
    prepared = quote_store.prepare_quote(CHAT_ID, expected_cart_version=1)

    with pytest.raises(QuotePresentationError, match="does not match the cart edit"):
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


def _present_quote(database):
    cart_store = _seed_cart(database)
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


def test_exact_current_total_confirms_cart_without_creating_order(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)

    result = quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )

    confirmed = quote_store.get_quote(presented.quote_id)
    cart = cart_store.get_cart(CHAT_ID)
    assert result.outcome is ConfirmationOutcome.ACCEPTED
    assert result.accepted is True
    assert cart.state == "confirmed"
    assert cart.version == 1
    assert confirmed.status == "confirmed"
    assert confirmed.confirmed_at == "2026-07-20T12:00:10+00:00"
    assert confirmed.confirmed_update_id == 78
    assert confirmed.confirmed_amount_paise == 16200
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM confirmation_attempts"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'orders'"
        ).fetchone()[0] == 0


def test_wrong_total_preserves_live_quote_for_exact_retry(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)

    wrong = quote_store.confirm_current_quote(
        CHAT_ID,
        16199,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )
    exact = quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=79,
        confirmation_message_id=902,
        received_at=datetime(2026, 7, 20, 12, 0, 20, tzinfo=timezone.utc),
    )

    assert wrong.outcome is ConfirmationOutcome.WRONG_TOTAL
    assert exact.outcome is ConfirmationOutcome.ACCEPTED
    assert cart_store.get_cart(CHAT_ID).state == "confirmed"
    assert quote_store.get_quote(presented.quote_id).status == "confirmed"
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM confirmation_attempts"
        ).fetchone()[0] == 2


def test_bare_affirmation_is_logged_without_consuming_quote(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)

    result = quote_store.record_bare_affirmation(
        CHAT_ID,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )

    current = quote_store.get_quote(presented.quote_id)
    assert result.outcome is ConfirmationOutcome.BARE_AFFIRMATION
    assert cart_store.get_cart(CHAT_ID).state == "quoted"
    assert current.status == "presented"
    assert current.confirmation_expires_at == presented.confirmation_expires_at
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT spoken_amount_paise, outcome FROM confirmation_attempts"
        ).fetchone()
        assert row == (None, "bare_affirmation")


def test_unclear_amount_is_logged_without_invalidating_or_extending_quote(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)

    result = quote_store.record_unclear_amount(
        CHAT_ID,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )

    current = quote_store.get_quote(presented.quote_id)
    assert result.outcome is ConfirmationOutcome.UNCLEAR_AMOUNT
    assert cart_store.get_cart(CHAT_ID).state == "quoted"
    assert current.status == "presented"
    assert current.confirmation_expires_at == presented.confirmation_expires_at
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT spoken_amount_paise, outcome FROM confirmation_attempts"
        ).fetchone()
        assert row == (None, "unclear_amount")


@pytest.mark.parametrize(
    ("update_id", "message_id", "second", "expected"),
    [
        (78, 901, 2, ConfirmationOutcome.TOO_EARLY),
        (77, 901, 10, ConfirmationOutcome.TOO_EARLY),
        (78, 900, 10, ConfirmationOutcome.TOO_EARLY),
        (78, 901, 300, ConfirmationOutcome.EXPIRED),
    ],
)
def test_confirmation_gate_fails_closed(
    tmp_path, update_id, message_id, second, expected
) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)

    result = quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=update_id,
        confirmation_message_id=message_id,
        received_at=(
            datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)
            + timedelta(seconds=second)
        ),
    )

    assert result.outcome is expected
    if expected is ConfirmationOutcome.EXPIRED:
        assert cart_store.get_cart(CHAT_ID).state == "draft"
        assert quote_store.get_quote(presented.quote_id).status == "expired"
    else:
        assert cart_store.get_cart(CHAT_ID).state == "quoted"
        assert quote_store.get_quote(presented.quote_id).status == "presented"


def test_confirmation_update_replay_is_idempotent(tmp_path) -> None:
    database = tmp_path / "cart.db"
    _, quote_store, _ = _present_quote(database)
    received_at = datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc)

    first = quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=received_at,
    )
    replay = quote_store.confirm_current_quote(
        CHAT_ID,
        99900,
        confirmation_update_id=78,
        confirmation_message_id=999,
        received_at=received_at,
    )

    assert replay == first
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM confirmation_attempts"
        ).fetchone()[0] == 1


def test_edit_after_confirmation_starts_fresh_session_and_keeps_audit(tmp_path) -> None:
    database = tmp_path / "cart.db"
    cart_store, quote_store, presented = _present_quote(database)
    quote_store.confirm_current_quote(
        CHAT_ID,
        16200,
        confirmation_update_id=78,
        confirmation_message_id=901,
        received_at=datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc),
    )

    edited = cart_store.apply_actions(
        CHAT_ID,
        [CartAction(type=ActionType.ADD, product_id="tata_salt_1kg", quantity=1)],
        request_key="telegram:12345:79",
    ).snapshot

    assert edited.version == 2
    assert edited.state == "draft"
    assert [(line.product_id, line.quantity) for line in edited.lines] == [
        ("tata_salt_1kg", 1)
    ]
    assert quote_store.get_quote(presented.quote_id).status == "confirmed"
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM confirmation_attempts"
        ).fetchone()[0] == 1
