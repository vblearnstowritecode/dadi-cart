from datetime import datetime, timedelta, timezone

import pytest

from dadi_cart.catalog_discovery import CatalogDiscoveryChoice, CatalogDiscoveryResult
from dadi_cart.catalog_session import (
    CatalogDraftRemoval,
    CatalogExactAddition,
    CatalogSessionError,
    CatalogSessionStore,
    parse_catalog_choice_ordinal,
)


NOW = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)


def _result(prefix: str = "bread") -> CatalogDiscoveryResult:
    return CatalogDiscoveryResult(
        queries=("brown bread",),
        choices=(
            CatalogDiscoveryChoice(
                f"{prefix}-spin-1",
                f"{prefix}-sku-1",
                "English Oven Whole Wheat Bread",
                "400 g",
                "Rs 54",
                5400,
                True,
            ),
            CatalogDiscoveryChoice(
                f"{prefix}-spin-2",
                f"{prefix}-sku-2",
                "Protein Chef Brown Bread",
                "270 g",
                "Rs 59",
                5900,
                True,
            ),
        ),
    )


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        ("order the first option", 1),
        ("पहला वाला चाहिए", 1),
        ("option 1", 1),
        ("second option please", 2),
        ("दूसरी वाली", 2),
        ("नंबर दो", 2),
        ("एक ब्रेड", None),
        ("1 bread", None),
        ("not the first option", None),
        ("first नहीं second", None),
        ("first or second", None),
    ],
)
def test_choice_ordinal_is_bounded(words: str, expected: int | None) -> None:
    assert parse_catalog_choice_ordinal(words) == expected


def test_present_select_replay_and_restart_preserve_exact_choice(tmp_path) -> None:
    database = tmp_path / "cart.db"
    store = CatalogSessionStore(database)
    store.present_choices(
        12345,
        _result(),
        presented_update_id=10,
        presented_message_id=20,
        presented_at=NOW,
    )

    restarted = CatalogSessionStore(database)
    assert "English Oven Whole Wheat Bread" in restarted.context_summary(12345)
    selected = restarted.select_choice(
        12345,
        1,
        request_key="telegram:12345:11:catalog-choice",
        selected_at=NOW + timedelta(seconds=10),
    )

    assert selected.choice.spin_id == "bread-spin-1"
    assert selected.draft[0].name == "English Oven Whole Wheat Bread"
    assert selected.draft[0].quantity == 1
    restarted.present_choices(
        12345,
        _result(),
        presented_update_id=10,
        presented_message_id=20,
        presented_at=NOW,
    )
    replay = restarted.select_choice(
        12345,
        1,
        request_key="telegram:12345:11:catalog-choice",
        selected_at=NOW + timedelta(seconds=20),
    )
    assert replay.replayed is True
    assert replay.draft[0].quantity == 1
    assert "Current pending draft" in restarted.context_summary(12345)
    assert "Last numbered options shown" not in restarted.context_summary(12345)


def test_new_choices_supersede_ordinal_but_preserve_draft(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    store.present_choices(
        12345,
        _result("old"),
        presented_update_id=1,
        presented_message_id=2,
        presented_at=NOW,
    )
    store.select_choice(
        12345,
        1,
        request_key="select-old",
        selected_at=NOW,
    )
    store.present_choices(
        12345,
        _result("new"),
        presented_update_id=3,
        presented_message_id=4,
        presented_at=NOW,
    )
    selected = store.select_choice(
        12345,
        2,
        request_key="select-new",
        selected_at=NOW,
    )

    assert selected.choice.spin_id == "new-spin-2"
    assert len(selected.draft) == 2


def test_exact_choices_can_be_batch_added_and_replayed_without_options(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    first, second = _result().choices

    one = store.add_exact_choice(
        12345,
        first,
        query_text="brown bread 400 g",
        request_key="batch:1",
        source_update_id=10,
        source_message_id=20,
        selected_at=NOW,
        quantity=2,
    )
    two = store.add_exact_choice(
        12345,
        second,
        query_text="protein bread 270 g",
        request_key="batch:2",
        source_update_id=10,
        source_message_id=20,
        selected_at=NOW,
    )
    replay = store.add_exact_choice(
        12345,
        first,
        query_text="brown bread 400 g",
        request_key="batch:1",
        source_update_id=10,
        source_message_id=20,
        selected_at=NOW,
    )

    assert len(one.draft) == 1
    assert one.draft[0].quantity == 2
    assert len(two.draft) == 2
    assert replay.replayed is True
    assert len(replay.draft) == 2
    summary = store.context_summary(12345)
    assert summary is not None
    assert "Last numbered options shown" not in summary


def test_mixed_remove_and_add_is_atomic_and_replay_safe(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    bread = _result().choices[0]
    parle = CatalogDiscoveryChoice(
        "parle-spin", "parle-sku", "Parle-G Original Gluco Biscuits", "800 g",
        "Rs 90", 9000, True,
    )
    store.add_exact_choice(
        12345, parle, query_text="Parle-G 800 g", request_key="seed-parle",
        source_update_id=1, source_message_id=2, selected_at=NOW, quantity=2,
    )

    edited = store.apply_exact_edits(
        12345,
        additions=(CatalogExactAddition(bread, "brown bread 400 g", 1),),
        removals=(CatalogDraftRemoval("Parle-G", "800 g", 1),),
        request_key="mixed:1",
        edited_at=NOW + timedelta(seconds=1),
    )
    replay = store.apply_exact_edits(
        12345,
        additions=(CatalogExactAddition(bread, "brown bread 400 g", 1),),
        removals=(CatalogDraftRemoval("Parle-G", "800 g", 1),),
        request_key="mixed:1",
        edited_at=NOW + timedelta(seconds=2),
    )

    assert [(item.name, item.quantity) for item in edited.draft] == [
        ("Parle-G Original Gluco Biscuits", 1),
        ("English Oven Whole Wheat Bread", 1),
    ]
    assert replay.replayed is True
    assert replay.draft == edited.draft


def test_mixed_edit_rolls_back_add_when_removal_is_absent(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    bread = _result().choices[0]
    store.add_exact_choice(
        12345, bread, query_text="brown bread", request_key="seed-bread",
        source_update_id=1, source_message_id=2, selected_at=NOW,
    )
    before = store.get_draft(12345)

    with pytest.raises(CatalogSessionError, match="not uniquely present"):
        store.apply_exact_edits(
            12345,
            additions=(CatalogExactAddition(_result("new").choices[0], "bread", 1),),
            removals=(CatalogDraftRemoval("Parle-G", "800 g", 1),),
            request_key="mixed:absent",
            edited_at=NOW + timedelta(seconds=1),
        )

    assert store.get_draft(12345) == before


def test_additions_only_batch_creates_session_and_remove_only_updates_same_list(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    bread = _result().choices[0]
    added = store.apply_exact_edits(
        12345,
        additions=(CatalogExactAddition(bread, "brown bread", 2),),
        removals=(),
        request_key="canonical:add",
        edited_at=NOW,
    )
    removed = store.apply_exact_edits(
        12345,
        additions=(),
        removals=(CatalogDraftRemoval("English Oven", "400 g", 1),),
        request_key="canonical:remove",
        edited_at=NOW + timedelta(seconds=1),
    )

    assert added.draft[0].quantity == 2
    assert removed.draft[0].quantity == 1
    assert store.get_draft(12345) == removed.draft


def test_unquantified_remove_deletes_the_whole_matching_line(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    bread = _result().choices[0]
    store.apply_exact_edits(
        12345,
        additions=(CatalogExactAddition(bread, "brown bread", 2),),
        removals=(),
        request_key="canonical:add-all",
        edited_at=NOW,
    )

    removed = store.apply_exact_edits(
        12345,
        additions=(),
        removals=(CatalogDraftRemoval("English Oven", "400 g", None),),
        request_key="canonical:remove-all",
        edited_at=NOW + timedelta(seconds=1),
    )

    assert removed.draft == ()


def test_pending_list_can_hold_more_than_five_total_packs(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    first, second = _result().choices

    store.add_exact_choice(
        12345,
        first,
        query_text="brown bread",
        request_key="many:1",
        source_update_id=10,
        source_message_id=20,
        selected_at=NOW,
        quantity=5,
    )
    selection = store.add_exact_choice(
        12345,
        second,
        query_text="protein bread",
        request_key="many:2",
        source_update_id=10,
        source_message_id=20,
        selected_at=NOW,
        quantity=2,
    )

    assert sum(item.quantity for item in selection.draft) == 7
    assert len(store.get_draft(12345)) == 2


def test_pending_clarification_survives_restart_and_can_be_cleared(tmp_path) -> None:
    database = tmp_path / "cart.db"
    store = CatalogSessionStore(database)
    saved = store.save_pending_clarification(
        12345,
        original_transcript="दो किलो दाल और दो नींबू चाहिए",
        question_hi="कौन-सी दाल चाहिए?",
        source_update_id=10,
        created_at=NOW,
    )

    restarted = CatalogSessionStore(database)
    assert restarted.get_pending_clarification(12345) == saved
    summary = restarted.context_summary(12345)
    assert summary is not None
    assert "Pending clarification" in summary
    assert "दो किलो दाल" in summary
    assert restarted.clear_pending_clarification(12345) is True
    assert restarted.get_pending_clarification(12345) is None


def test_unavailable_or_missing_active_choice_fails_closed(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    unavailable = CatalogDiscoveryResult(
        queries=("bread",),
        choices=(
            CatalogDiscoveryChoice(
                "spin", "sku", "Brown Bread", "400 g", "Rs 55", 5500, False
            ),
        ),
    )
    store.present_choices(
        12345,
        unavailable,
        presented_update_id=1,
        presented_message_id=2,
        presented_at=NOW,
    )
    with pytest.raises(CatalogSessionError, match="not confirmed"):
        store.select_choice(
            12345, 1, request_key="oos", selected_at=NOW
        )
    with pytest.raises(CatalogSessionError, match="no open"):
        CatalogSessionStore(tmp_path / "other.db").select_choice(
            12345, 1, request_key="none", selected_at=NOW
        )


def test_confirmed_order_closes_context_and_next_search_starts_fresh(tmp_path) -> None:
    store = CatalogSessionStore(tmp_path / "cart.db")
    store.present_choices(
        12345,
        _result("old"),
        presented_update_id=1,
        presented_message_id=2,
        presented_at=NOW,
    )
    store.select_choice(12345, 1, request_key="old", selected_at=NOW)

    assert store.close_session(
        12345, reason="order_confirmed", closed_at=NOW
    )
    assert store.context_summary(12345) is None

    store.present_choices(
        12345,
        _result("fresh"),
        presented_update_id=3,
        presented_message_id=4,
        presented_at=NOW,
    )
    summary = store.context_summary(12345)
    assert summary is not None
    assert "Current pending draft is empty" in summary
    assert "old-spin" not in summary
