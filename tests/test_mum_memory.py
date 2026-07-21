from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dadi_cart.live_checkout import LiveQuoteItem, LiveQuoteSnapshot
from dadi_cart.mum_memory import MumMemory, MumMemoryError, MumMemoryFileStore


def test_seeded_memory_has_tens_of_disclosed_preferences() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")

    assert len(memory.entries) >= 30
    assert all(entry.source == "demo_seed" for entry in memory.entries)
    assert memory.match("तेल चाहिए").search_query == "Fortune sunflower oil 870 g"
    assert (
        memory.match("सरसों का तेल चाहिए").search_query
        == "Fortune Kachi Ghani mustard oil 1 ltr"
    )
    assert memory.match("भिंडी चाहिए") is None
    assert memory.match("butter चाहिए").search_query == "Amul butter 500 g"
    assert memory.match("butter चाहिए").fallback_search_query == "butter 500 g"


def test_memory_matches_whole_alias_tokens_not_substrings() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")

    assert memory.match("toilet cleaner चाहिए").memory_id == "toilet_cleaner"
    assert memory.match("repeat the last thing") is None
    assert memory.match("पारले जी कम कर दो").memory_id == "biscuits"
    assert memory.match("parleji कम कर दो").memory_id == "biscuits"


def test_memory_matches_joined_hindi_parle_name() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")

    matches = memory.match_all("दो पारलेजी बिस्किट")

    assert [entry.memory_id for entry in matches] == ["biscuits"]


def test_memory_matches_multiple_products_in_spoken_order_without_overlap() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")

    matches = memory.match_all("पाँच किलो चावल, एक लीटर दूध और butter चाहिए")
    assert [entry.memory_id for entry in matches] == ["rice", "milk", "butter"]
    oils = memory.match_all("सरसों का तेल और sunflower oil चाहिए")
    assert [entry.memory_id for entry in oils] == ["mustard_oil", "sunflower_oil"]
    broad_dal_and_lemon = memory.match_all("दो किलो दाल और दो नींबू चाहिए")
    assert [entry.memory_id for entry in broad_dal_and_lemon] == ["lemon"]
    toor_and_lemon = memory.match_all("दो किलो तूर दाल और दो नींबू चाहिए")
    assert [entry.memory_id for entry in toor_and_lemon] == ["toor_dal", "lemon"]


def test_malformed_or_duplicate_memory_fails_closed(tmp_path: Path) -> None:
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(
        """| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |
|---|---|---|---|---|---|---|
| bread | bread | brown bread | Brand A | 400 g | 1 | demo_seed |
| bread2 | bread | white bread | Brand B | 400 g | 1 | demo_seed |
""",
        encoding="utf-8",
    )

    with pytest.raises(MumMemoryError, match="duplicated"):
        MumMemory.load(memory_file)


def test_explicit_correction_updates_pack_and_source_atomically(tmp_path: Path) -> None:
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(
        """# Memory

| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |
|---|---|---|---|---|---|---|
| atta | आटा; atta | whole wheat atta | Aashirvaad | 5 kg | 1 | demo_seed |
""",
        encoding="utf-8",
    )

    updated = MumMemoryFileStore(memory_file).apply_explicit_correction(
        "atta",
        preferred_brand="Aashirvaad",
        preferred_pack="1 kg",
        usual_quantity=1,
    )

    atta = updated.match("आटा")
    assert atta is not None
    assert atta.preferred_pack == "1 kg"
    assert atta.source == "explicit_correction"


def test_explicit_successful_order_review_updates_markdown_atomically(
    tmp_path: Path,
) -> None:
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(
        """# Memory

| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |
|---|---|---|---|---|---|---|
| milk | दूध; milk | toned milk | Amul Taaza | 1 ltr | 1 | demo_seed |
| potato | आलू; potato | potato | - | 1 kg | 1 | demo_seed |
""",
        encoding="utf-8",
    )
    now = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)
    quote = LiveQuoteSnapshot(
        quote_id=9,
        owner_chat_id=12345,
        status="ordered",
        items=(
            LiveQuoteItem(
                "amul_taaza_1l",
                "milk-spin",
                "milk-sku",
                "Amul Taaza Toned Milk",
                "1 ltr",
                2,
                7_700,
                15_400,
            ),
            LiveQuoteItem(
                "potato_1kg",
                "potato-spin",
                "potato-sku",
                "Potatoes",
                "1 kg",
                1,
                4_000,
                4_000,
            ),
        ),
        bill_lines=(("Item Total", 19_400),),
        payable_total_paise=19_400,
        cod_display_name="Cash",
        address_label="Naya Ghar",
        presented_update_id=1,
        presented_message_id=2,
        presented_at=now,
        expires_at=now + timedelta(minutes=5),
        external_order_ids=("order-9",),
    )

    updated = MumMemoryFileStore(memory_file).apply_order_review(
        quote,
        learn_product_ids=("amul_taaza_1l",),
        forget_product_ids=("potato_1kg",),
    )

    milk = updated.match("दूध चाहिए")
    assert milk is not None
    assert milk.preferred_pack == "1 ltr"
    assert milk.usual_quantity == 2
    assert milk.source == "confirmed_order"
    assert updated.match("आलू चाहिए") is None
    assert not tuple(tmp_path.glob(".MUM_MEMORY.md.*.tmp"))

    relearned = MumMemoryFileStore(memory_file).apply_order_review(
        quote,
        learn_product_ids=("potato_1kg",),
    )
    potato = relearned.match("आलू चाहिए")
    assert potato is not None
    assert potato.preferred_pack == "1 kg"
    assert potato.source == "confirmed_order"


def test_markdown_memory_rejects_non_ordered_quote(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[1] / "MUM_MEMORY.md"
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    now = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)
    quote = LiveQuoteSnapshot(
        quote_id=10,
        owner_chat_id=12345,
        status="prepared",
        items=(
            LiveQuoteItem(
                "amul_taaza_1l",
                "spin",
                "sku",
                "Milk",
                "1 ltr",
                1,
                7_700,
                7_700,
            ),
        ),
        bill_lines=(("Item Total", 7_700),),
        payable_total_paise=7_700,
        cod_display_name="Cash",
        address_label="Naya Ghar",
        presented_update_id=1,
        presented_message_id=2,
        presented_at=now,
        expires_at=now + timedelta(minutes=5),
    )

    with pytest.raises(MumMemoryError, match="successful real order"):
        MumMemoryFileStore(memory_file).apply_order_review(
            quote, learn_product_ids=("amul_taaza_1l",)
        )
