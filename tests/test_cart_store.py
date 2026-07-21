import sqlite3

import pytest

from dadi_cart.cart_store import CartEditRejected, CartStore
from dadi_cart.models import ActionType, CartAction


CHAT_ID = 12345


def _action(
    action_type: ActionType,
    product_id: str,
    quantity: int | None = None,
    replacement_product_id: str | None = None,
) -> CartAction:
    return CartAction(
        type=action_type,
        product_id=product_id,
        quantity=quantity,
        replacement_product_id=replacement_product_id,
    )


def test_first_multi_add_is_one_version_and_survives_reopen(tmp_path) -> None:
    database = tmp_path / "cart.db"
    store = CartStore(database)

    result = store.apply_actions(
        CHAT_ID,
        [
            _action(ActionType.ADD, "amul_taaza_1l", 1),
            _action(ActionType.ADD, "potato_1kg", 2),
        ],
        request_key="telegram:1",
    )

    assert result.snapshot.version == 1
    assert [(line.product_id, line.quantity) for line in result.snapshot.lines] == [
        ("amul_taaza_1l", 1),
        ("potato_1kg", 2),
    ]
    assert CartStore(database).get_cart(CHAT_ID) == result.snapshot


def test_duplicate_add_fails_closed_without_version_change(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "amul_taaza_1l", 1)])
    before = store.get_cart(CHAT_ID)

    with pytest.raises(CartEditRejected, match="ambiguous"):
        store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "amul_taaza_1l", 2)])

    assert store.get_cart(CHAT_ID) == before


def test_partial_and_full_remove_increment_once_each(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "potato_1kg", 3)])
    original_line_id = store.get_cart(CHAT_ID).lines[0].line_id

    partial = store.apply_actions(
        CHAT_ID, [_action(ActionType.REMOVE, "potato_1kg", 1)]
    ).snapshot
    assert partial.version == 2
    assert partial.lines[0].quantity == 2
    assert partial.lines[0].line_id == original_line_id

    empty = store.apply_actions(
        CHAT_ID, [_action(ActionType.REMOVE, "potato_1kg")]
    ).snapshot
    assert empty.version == 3
    assert empty.lines == ()


def test_excess_remove_rolls_back(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "potato_1kg", 2)])
    before = store.get_cart(CHAT_ID)

    with pytest.raises(CartEditRejected, match="exceeds"):
        store.apply_actions(CHAT_ID, [_action(ActionType.REMOVE, "potato_1kg", 3)])

    assert store.get_cart(CHAT_ID) == before


def test_replace_preserves_line_id_and_uses_explicit_quantity(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    added = store.apply_actions(
        CHAT_ID, [_action(ActionType.ADD, "tata_salt_1kg", 1)]
    ).snapshot

    replaced = store.apply_actions(
        CHAT_ID,
        [
            _action(
                ActionType.REPLACE,
                "tata_salt_1kg",
                2,
                "parle_g_800g",
            )
        ],
    ).snapshot

    assert replaced.version == 2
    assert replaced.lines[0].line_id == added.lines[0].line_id
    assert (replaced.lines[0].product_id, replaced.lines[0].quantity) == (
        "parle_g_800g",
        2,
    )


def test_replacement_collision_rolls_back_entire_utterance(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(
        CHAT_ID,
        [
            _action(ActionType.ADD, "amul_taaza_1l", 1),
            _action(ActionType.ADD, "potato_1kg", 1),
        ],
    )
    before = store.get_cart(CHAT_ID)

    with pytest.raises(CartEditRejected, match="already exists"):
        store.apply_actions(
            CHAT_ID,
            [
                _action(ActionType.ADD, "tata_salt_1kg", 1),
                _action(
                    ActionType.REPLACE,
                    "amul_taaza_1l",
                    replacement_product_id="potato_1kg",
                ),
            ],
        )

    assert store.get_cart(CHAT_ID) == before


def test_later_invalid_action_rolls_back_earlier_valid_action(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "amul_taaza_1l", 1)])
    before = store.get_cart(CHAT_ID)

    with pytest.raises(CartEditRejected, match="absent"):
        store.apply_actions(
            CHAT_ID,
            [
                _action(ActionType.ADD, "potato_1kg", 1),
                _action(ActionType.REMOVE, "tata_salt_1kg"),
            ],
        )

    assert store.get_cart(CHAT_ID) == before


def test_replayed_telegram_update_is_not_applied_twice(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    action = _action(ActionType.ADD, "amul_taaza_1l", 1)

    first = store.apply_actions(CHAT_ID, [action], request_key="telegram:77")
    replay = store.apply_actions(CHAT_ID, [action], request_key="telegram:77")

    assert replay.replayed is True
    assert replay.snapshot == first.snapshot
    assert replay.snapshot.version == 1


def test_failed_edit_does_not_create_cart_or_event(tmp_path) -> None:
    database = tmp_path / "cart.db"
    store = CartStore(database)

    with pytest.raises(CartEditRejected):
        store.apply_actions(CHAT_ID, [_action(ActionType.REMOVE, "tata_salt_1kg")])

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM carts").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM cart_events").fetchone()[0] == 0


def test_all_five_catalog_lines_fit_in_one_cart(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    products = (
        "amul_taaza_1l",
        "potato_1kg",
        "tata_salt_1kg",
        "fortune_sunflower_oil_1l",
        "parle_g_800g",
    )

    snapshot = store.apply_actions(
        CHAT_ID, [_action(ActionType.ADD, product, 1) for product in products]
    ).snapshot

    assert snapshot.version == 1
    assert len(snapshot.lines) == 5


def test_cancel_closes_session_and_next_add_starts_empty_cart(tmp_path) -> None:
    database = tmp_path / "cart.db"
    store = CartStore(database)
    store.apply_actions(
        CHAT_ID,
        [
            _action(ActionType.ADD, "amul_taaza_1l", 1),
            _action(ActionType.ADD, "potato_1kg", 2),
        ],
        request_key="telegram:77",
    )

    cancelled = store.cancel_current(CHAT_ID, request_key="telegram:78")
    fresh = store.apply_actions(
        CHAT_ID,
        [_action(ActionType.ADD, "tata_salt_1kg", 1)],
        request_key="telegram:79",
    ).snapshot

    assert cancelled.snapshot.version == 2
    assert cancelled.snapshot.state == "cancelled"
    assert [line.product_id for line in cancelled.snapshot.lines] == [
        "amul_taaza_1l",
        "potato_1kg",
    ]
    assert fresh.version == 3
    assert fresh.state == "draft"
    assert [(line.product_id, line.quantity) for line in fresh.lines] == [
        ("tata_salt_1kg", 1)
    ]
    with sqlite3.connect(database) as connection:
        event_types = [
            row[0]
            for row in connection.execute(
                "SELECT event_type FROM cart_events ORDER BY version"
            )
        ]
        assert event_types == ["cart_edited", "cart_cancelled", "cart_edited"]


def test_cancel_update_replay_does_not_increment_version_twice(tmp_path) -> None:
    store = CartStore(tmp_path / "cart.db")
    store.apply_actions(CHAT_ID, [_action(ActionType.ADD, "amul_taaza_1l", 1)])

    first = store.cancel_current(CHAT_ID, request_key="telegram:78")
    replay = store.cancel_current(CHAT_ID, request_key="telegram:78")

    assert first.snapshot.version == 2
    assert replay.replayed is True
    assert replay.snapshot == first.snapshot
