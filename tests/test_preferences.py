from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from dadi_cart.live_checkout import LiveQuoteItem, LiveQuoteSnapshot
from dadi_cart.preferences import (
    PreferenceCommandType,
    PreferenceError,
    PreferenceStore,
    parse_preference_command,
    render_review,
)


NOW = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)


def _ordered_quote(*, quote_id: int = 1) -> LiveQuoteSnapshot:
    rows = (
        ("amul_taaza_1l", "Amul Taaza Toned Milk", "1 ltr", 7700),
        ("potato_1kg", "Potato (Batate)", "1 kg", 2500),
        (
            "tata_salt_1kg",
            "Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
            "1 kg",
            2900,
        ),
        (
            "fortune_sunflower_oil_1l",
            "Fortune REF Sunflower Oil",
            "870 g",
            19_400,
        ),
        (
            "parle_g_800g",
            "Parle Parle-G Original Glucose Biscuits",
            "800 g",
            8900,
        ),
    )
    return LiveQuoteSnapshot(
        quote_id=quote_id,
        owner_chat_id=12345,
        status="ordered",
        items=tuple(
            LiveQuoteItem(
                product_id=product_id,
                spin_id=f"spin-{index}",
                sku_id=f"sku-{index}",
                display_name=name,
                pack_size=pack,
                quantity=1,
                unit_price_paise=price,
                line_total_paise=price,
            )
            for index, (product_id, name, pack, price) in enumerate(rows, start=1)
        ),
        bill_lines=(("Item Total", 41_400), ("Handling Fee", 1200)),
        payable_total_paise=42_600,
        cod_display_name="Pay on delivery",
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        external_order_ids=("order-1",),
        provider_message="Order placed",
    )


@pytest.mark.parametrize(
    ("transcript", "expected"),
    [
        ("मेरा usual cart बनाओ", PreferenceCommandType.LOAD_USUAL),
        ("इस order को usual cart बनाओ", PreferenceCommandType.SAVE_USUAL),
        ("usual cart भूल जाओ", PreferenceCommandType.FORGET_USUAL),
        ("क्या याद है", PreferenceCommandType.LIST_MEMORY),
        ("दूध और नमक याद रखो", PreferenceCommandType.LEARN),
        ("तेल भूल जाओ", PreferenceCommandType.FORGET),
        ("दूध याद रखो और तेल भूलो", PreferenceCommandType.CLARIFY),
    ],
)
def test_memory_commands_are_narrow_and_explicit(transcript, expected) -> None:
    command = parse_preference_command(transcript)
    assert command is not None and command.type is expected


def test_bare_yes_and_ordinary_order_never_change_memory() -> None:
    assert parse_preference_command("हाँ") is None
    assert parse_preference_command("एक दूध भेज दो") is None


@pytest.mark.parametrize(
    "transcript",
    [
        "दूध याद मत रखो",
        "usual cart भूलना नहीं",
        "क्या मेरे usual cart में दूध है",
        "Did you forget my usual cart?",
        "usual cart bhool gaye kya?",
        "should we update usual cart?",
        "usual cart should not update",
    ],
)
def test_negated_or_non_actionable_memory_phrases_fail_to_clarification(
    transcript,
) -> None:
    command = parse_preference_command(transcript)
    assert command is not None and command.type is PreferenceCommandType.CLARIFY


def test_usual_cart_saves_only_logical_lines_and_versions_idempotently(tmp_path) -> None:
    store = PreferenceStore(tmp_path / "cart.db")
    quote = _ordered_quote()

    first = store.save_usual(12345, quote, request_key="update-1")
    replay = store.save_usual(12345, quote, request_key="update-1")
    updated = store.save_usual(
        12345,
        replace(quote, quote_id=2, items=quote.items[:3]),
        request_key="update-2",
    )

    assert first.version == 1
    assert replay.version == 1
    assert [(line.product_id, line.quantity) for line in first.lines] == [
        (item.product_id, item.quantity) for item in quote.items
    ]
    assert updated.version == 2
    assert len(updated.lines) == 3


def test_usual_requires_a_successful_live_order_and_soft_forget(tmp_path) -> None:
    store = PreferenceStore(tmp_path / "cart.db")
    with pytest.raises(PreferenceError, match="successful"):
        store.save_usual(
            12345,
            replace(_ordered_quote(), status="presented"),
            request_key="bad",
        )

    store.save_usual(12345, _ordered_quote(), request_key="save")
    assert store.forget_usual(12345, request_key="forget") is True
    assert store.get_usual(12345) is None
    assert store.forget_usual(12345, request_key="forget") is True


def test_review_learns_only_ordered_options_and_forgets_only_existing_memory(
    tmp_path,
) -> None:
    store = PreferenceStore(tmp_path / "cart.db")
    review = store.prepare_review(12345, _ordered_quote())
    assert len(review.learn_options) == 5
    assert review.forget_options == ()
    assert "सिर्फ ‘हाँ’" in render_review(review)

    with pytest.raises(PreferenceError, match="no completed-order"):
        store.apply_review_selection(
            12345,
            learn_product_ids=("amul_taaza_1l",),
            request_key="hidden-review",
        )
    store.mark_review_delivered(review.review_id, 901)

    active = store.apply_review_selection(
        12345,
        learn_product_ids=("amul_taaza_1l", "tata_salt_1kg"),
        request_key="learn-1",
    )
    assert [memory.product_id for memory in active] == [
        "amul_taaza_1l",
        "tata_salt_1kg",
    ]
    replayed = store.apply_review_selection(
        12345,
        learn_product_ids=("amul_taaza_1l", "tata_salt_1kg"),
        request_key="learn-1",
    )
    assert replayed == active

    corrected = store.apply_review_selection(
        12345,
        forget_product_ids=("amul_taaza_1l",),
        request_key="forget-immediate-correction",
    )
    assert [memory.product_id for memory in corrected] == ["tata_salt_1kg"]

    next_review = store.prepare_review(12345, _ordered_quote(quote_id=2))
    assert [memory.product_id for memory in next_review.forget_options] == [
        "tata_salt_1kg",
    ]
    store.mark_review_delivered(next_review.review_id, 902)
    remaining = store.apply_review_selection(
        12345,
        forget_product_ids=("tata_salt_1kg",),
        request_key="forget-1",
    )
    assert remaining == ()


def test_review_rejects_items_outside_the_latest_order_or_memory_list(tmp_path) -> None:
    store = PreferenceStore(tmp_path / "cart.db")
    review = store.prepare_review(
        12345, replace(_ordered_quote(), items=_ordered_quote().items[:1])
    )
    store.mark_review_delivered(review.review_id, 901)
    with pytest.raises(PreferenceError, match="latest order"):
        store.apply_review_selection(
            12345,
            learn_product_ids=("parle_g_800g",),
            request_key="unsafe-learn",
        )
    with pytest.raises(PreferenceError, match="review list"):
        store.apply_review_selection(
            12345,
            forget_product_ids=("amul_taaza_1l",),
            request_key="unsafe-forget",
        )
