import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from dadi_cart.catalog_discovery import (
    CatalogDiscoveryChoice,
    CatalogDiscoveryError,
    CatalogDiscoveryResult,
)
from dadi_cart.catalog_session import CatalogExactAddition, CatalogSessionStore
from dadi_cart.speech import TranscriptionResult
from dadi_cart.telegram_bot import (
    ACKNOWLEDGEMENT_HI,
    _fixed_catalog_removals,
    _memory_entries_for_actions,
    _mixed_memory_edit_plan,
    handle_start,
    handle_voice,
)
from dadi_cart.cart_store import (
    CartCancelResult,
    CartEditResult,
    CartLine,
    CartSnapshot,
)
from dadi_cart.models import ActionType, CartAction, ListQueryType, ParseResult
from dadi_cart.mum_memory import MumMemory, MumMemoryEntry, MumMemoryFileStore
from dadi_cart.live_checkout import (
    LiveCheckoutOutcome,
    LiveCheckoutResult,
    LiveCheckoutStore,
    LiveConsentOutcome,
    LiveQuoteItem,
    LiveQuoteSnapshot,
    SwiggyLiveCheckoutService,
)
from dadi_cart.preferences import PreferenceStore
from dadi_cart.order import MockOrderLine, MockOrderResult, MockOrderSnapshot
from dadi_cart.quote import (
    ConfirmationOutcome,
    ConfirmationResult,
    QuoteLine,
    QuoteSnapshot,
)
from dadi_cart.tts import SpeechSynthesisResult
from dadi_cart.swiggy_preview import (
    SwiggyLivePreview,
    SwiggyLivePreviewItem,
    SwiggyPreviewError,
)


def test_mixed_memory_plan_maps_parle_removal_and_bread_addition() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")
    transcript = "एक पारले जी कम कर दो और एक ब्रेड जोड़ दो"
    result = ParseResult(
        actions=[
            CartAction(
                type=ActionType.REMOVE,
                product_id="parle_g_800g",
                quantity=1,
            ),
            CartAction(
                type=ActionType.DISCOVER,
                search_query="ब्रेड",
                quantity=1,
            ),
        ],
        needs_clarification=False,
    )

    plan = _mixed_memory_edit_plan(result, memory.match_all(transcript))

    assert plan is not None
    removals, additions = plan
    assert [(entry.memory_id, quantity) for entry, quantity in removals] == [
        ("biscuits", 1)
    ]
    assert [entry.memory_id for entry in additions] == ["bread"]


def test_fixed_remove_without_quantity_targets_whole_canonical_line() -> None:
    result = ParseResult(
        actions=[CartAction(type=ActionType.REMOVE, product_id="parle_g_800g")],
        needs_clarification=False,
    )

    removals = _fixed_catalog_removals(result)

    assert removals is not None
    assert removals[0].product == "Parle-G"
    assert removals[0].preferred_pack == "800 g"
    assert removals[0].quantity is None


def test_fixed_add_action_restores_memory_entry_missed_by_lexical_matching() -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")
    by_id = {entry.memory_id: entry for entry in memory.entries}
    result = ParseResult(
        actions=[
            CartAction(
                type=ActionType.DISCOVER,
                search_query="India Gate basmati rice 2 kg",
                quantity=2,
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="amul_taaza_1l",
                quantity=1,
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="parle_g_800g",
                quantity=2,
            ),
        ],
        needs_clarification=False,
    )

    entries = _memory_entries_for_actions(
        result,
        (by_id["rice"], by_id["milk"]),
        memory,
    )

    assert entries is not None
    assert [entry.memory_id for entry in entries] == ["rice", "milk", "biscuits"]


class FakeMessage:
    def __init__(
        self,
        events: list[str],
        *,
        fail_on_reply_number: int | None = None,
        fail_on_voice: bool = False,
    ) -> None:
        self.events = events
        self.voice = SimpleNamespace(file_id="voice-file", duration=5, file_size=100)
        self.replies: list[str] = []
        self.reply_attempts = 0
        self.fail_on_reply_number = fail_on_reply_number
        self.fail_on_voice = fail_on_voice
        self.voice_replies = 0
        self.voice_captions: list[str] = []
        self.sent_voice_path: Path | None = None
        self.message_id = 901
        self.date = datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc)

    async def reply_text(self, text: str) -> object:
        assert "MUM_MEMORY.md" not in text
        self.reply_attempts += 1
        if self.reply_attempts == self.fail_on_reply_number:
            self.events.append("reply_failed")
            raise RuntimeError("test Telegram delivery failure")
        self.replies.append(text)
        self.events.append(f"reply:{text}")
        return SimpleNamespace(message_id=1000 + self.reply_attempts)

    async def reply_voice(self, voice, caption: str) -> object:
        assert "AI-generated" not in caption
        assert "MUM_MEMORY.md" not in caption
        self.events.append("voice")
        if self.fail_on_voice:
            raise RuntimeError("test Telegram voice delivery failure")
        self.voice_replies += 1
        self.voice_captions.append(caption)
        self.sent_voice_path = Path(voice.name)
        assert voice.read(4) == b"OggS"
        return SimpleNamespace(message_id=900)


class FakeTelegramFile:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def download_to_drive(self, custom_path: Path) -> None:
        self.events.append("download")
        Path(custom_path).write_bytes(b"fake ogg")


class FakeBot:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.get_file_calls = 0

    async def get_file(self, file_id: str) -> FakeTelegramFile:
        self.get_file_calls += 1
        self.events.append("get_file")
        return FakeTelegramFile(self.events)


class FakeTranscriber:
    def __init__(
        self,
        events: list[str],
        *,
        fail: bool = False,
        transcript: str = "दूध और दो किलो आलू",
    ) -> None:
        self.events = events
        self.fail = fail
        self.transcript = transcript
        self.seen_path: Path | None = None

    def transcribe(self, audio_path: Path) -> TranscriptionResult:
        self.seen_path = audio_path
        self.events.append("transcribe")
        if self.fail:
            raise RuntimeError("test STT failure")
        return TranscriptionResult(self.transcript, 0.25)


class FakeCartParser:
    def __init__(
        self,
        events: list[str],
        *,
        clarify: bool = False,
        confirmation_amount_paise: int | None = None,
        session_action: ActionType | None = None,
        single_milk: bool = False,
        three_items: bool = False,
        discover_queries: tuple[str, ...] | None = None,
    ) -> None:
        self.events = events
        self.clarify = clarify
        self.confirmation_amount_paise = confirmation_amount_paise
        self.session_action = session_action
        self.single_milk = single_milk
        self.three_items = three_items
        self.discover_queries = discover_queries
        self.transcript: str | None = None
        self.session_context: str | None = None

    def parse(
        self, transcript: str, *, session_context: str | None = None
    ) -> ParseResult:
        self.transcript = transcript
        self.session_context = session_context
        self.events.append("parse")
        if self.clarify:
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.CLARIFY,
                        product_id="amul_taaza_1l",
                        reason="ambiguous pack size",
                    )
                ],
                needs_clarification=True,
                clarification_question_hi="एक लीटर के दो पैकेट चाहिए?",
            )
        if self.confirmation_amount_paise is not None:
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.CONFIRM,
                        confirmation_amount_paise=self.confirmation_amount_paise,
                    )
                ],
                needs_clarification=False,
            )
        if self.discover_queries is not None:
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.DISCOVER,
                        search_query=self.discover_queries[0],
                        alternate_search_queries=list(self.discover_queries[1:]),
                    )
                ],
                needs_clarification=False,
            )
        if self.session_action is not None:
            action = CartAction(type=self.session_action)
            if self.session_action is ActionType.QUERY_LIST:
                action = CartAction(
                    type=ActionType.QUERY_LIST,
                    list_query_type=ListQueryType.COUNT,
                )
            return ParseResult(
                actions=[action],
                needs_clarification=False,
            )
        if self.three_items:
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.ADD,
                        product_id="amul_taaza_1l",
                        quantity=1,
                    ),
                    CartAction(
                        type=ActionType.ADD,
                        product_id="potato_1kg",
                        quantity=1,
                    ),
                    CartAction(
                        type=ActionType.ADD,
                        product_id="tata_salt_1kg",
                        quantity=1,
                    ),
                ],
                needs_clarification=False,
            )
        if self.single_milk:
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.ADD,
                        product_id="amul_taaza_1l",
                        quantity=1,
                    )
                ],
                needs_clarification=False,
            )
        return ParseResult(
            actions=[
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
            needs_clarification=False,
        )


class FakeCartStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls = 0
        self.cancel_calls = 0
        self.repeat_calls = 0
        self.request_key: str | None = None

    def apply_actions(
        self, chat_id: int, actions: list[CartAction], *, request_key: str | None = None
    ) -> CartEditResult:
        self.calls += 1
        self.request_key = request_key
        self.events.append("save")
        return CartEditResult(
            snapshot=CartSnapshot(
                version=1,
                state="draft",
                lines=(
                    CartLine(1, "amul_taaza_1l", 1),
                    CartLine(2, "potato_1kg", 2),
                ),
            )
        )

    def cancel_current(self, chat_id: int, *, request_key: str | None = None) -> CartCancelResult:
        self.cancel_calls += 1
        self.request_key = request_key
        self.events.append("cancel")
        return CartCancelResult(
            snapshot=CartSnapshot(
                version=2,
                state="cancelled",
                lines=(CartLine(1, "amul_taaza_1l", 1),),
            ),
            previous_state="mock_ordered",
            mock_order_id=1,
        )

    def repeat_last_order(
        self, chat_id: int, *, request_key: str | None = None
    ) -> CartEditResult:
        self.repeat_calls += 1
        self.request_key = request_key
        self.events.append("repeat_last")
        return CartEditResult(
            snapshot=CartSnapshot(
                version=1,
                state="draft",
                lines=(
                    CartLine(1, "amul_taaza_1l", 1),
                    CartLine(2, "potato_1kg", 2),
                ),
            )
        )


class FakeQuoteStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls = 0
        self.expected_cart_version: int | None = None
        self.presentation_calls = 0
        self.invalidation_calls = 0
        self.confirmation_calls = 0
        self.bare_affirmation_calls = 0
        self.unclear_amount_calls = 0

    def prepare_quote(
        self, chat_id: int, *, expected_cart_version: int
    ) -> QuoteSnapshot:
        self.calls += 1
        self.expected_cart_version = expected_cart_version
        self.events.append("quote")
        return QuoteSnapshot(
            quote_id=1,
            cart_version=1,
            status="prepared",
            prepared_at="2026-07-20T00:00:00Z",
            lines=(
                QuoteLine(1, "amul_taaza_1l", "Amul Taaza milk", "1 litre", 1, 5700, 5700),
                QuoteLine(2, "potato_1kg", "Potatoes", "1 kilogram", 2, 4000, 8000),
            ),
            subtotal_paise=13700,
            delivery_fee_paise=2000,
            handling_fee_paise=500,
            cod_fee_paise=0,
            surge_fee_paise=0,
            payable_total_paise=16200,
            payment_method="MOCK_COD",
        )

    def mark_presented(self, quote_id: int, chat_id: int, **kwargs) -> QuoteSnapshot:
        self.presentation_calls += 1
        self.events.append("present")
        assert kwargs["presented_update_id"] == 77
        assert kwargs["presented_voice_message_id"] == 900
        assert "कुल देय राशि एक सौ बासठ रुपये" in kwargs["spoken_script"]
        return self.prepare_quote(chat_id, expected_cart_version=1)

    def invalidate_current_quote(self, chat_id: int) -> bool:
        self.invalidation_calls += 1
        self.events.append("invalidate")
        return True

    def confirm_current_quote(self, chat_id: int, amount_paise: int, **kwargs) -> ConfirmationResult:
        self.confirmation_calls += 1
        self.events.append("confirm")
        assert amount_paise == 16200
        assert kwargs["confirmation_update_id"] == 78
        assert kwargs["confirmation_message_id"] == 901
        assert kwargs["received_at"] == datetime(
            2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc
        )
        return ConfirmationResult(
            outcome=ConfirmationOutcome.ACCEPTED,
            spoken_amount_paise=amount_paise,
            quote_id=1,
            cart_version=1,
        )

    def record_bare_affirmation(self, chat_id: int, **kwargs) -> ConfirmationResult:
        self.bare_affirmation_calls += 1
        self.events.append("bare_affirmation")
        assert kwargs["confirmation_update_id"] == 78
        assert kwargs["confirmation_message_id"] == 901
        return ConfirmationResult(
            outcome=ConfirmationOutcome.BARE_AFFIRMATION,
            spoken_amount_paise=None,
            quote_id=1,
            cart_version=1,
        )

    def record_unclear_amount(self, chat_id: int, **kwargs) -> ConfirmationResult:
        self.unclear_amount_calls += 1
        self.events.append("unclear_amount")
        assert kwargs["confirmation_update_id"] == 78
        assert kwargs["confirmation_message_id"] == 901
        return ConfirmationResult(
            outcome=ConfirmationOutcome.UNCLEAR_AMOUNT,
            spoken_amount_paise=None,
            quote_id=1,
            cart_version=1,
        )


class FakeSpeechSynthesizer:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls = 0
        self.script: str | None = None
        self.output_path: Path | None = None

    def synthesize(self, script: str, output_path: Path) -> SpeechSynthesisResult:
        self.calls += 1
        self.script = script
        self.output_path = output_path
        self.events.append("tts")
        output_path.write_bytes(b"OggSfake-opus")
        return SpeechSynthesisResult(elapsed_seconds=0.4)


class FakeSwiggyPreviewService:
    def __init__(
        self,
        events: list[str],
        *,
        error: SwiggyPreviewError | None = None,
    ) -> None:
        self.events = events
        self.error = error
        self.calls = 0

    def prepare_and_clear(
        self, product_id: str, quantity: int
    ) -> SwiggyLivePreview:
        return self.prepare_many_and_clear(((product_id, quantity),))

    def prepare_many_and_clear(
        self, requests: tuple[tuple[str, int], ...]
    ) -> SwiggyLivePreview:
        self.calls += 1
        self.events.append("swiggy_preview")
        assert requests == (("amul_taaza_1l", 1),)
        if self.error is not None:
            raise self.error
        return SwiggyLivePreview(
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
            bill_lines=(
                ("Item Total", 7700),
                ("Handling Fee", 1200),
                ("Delivery Partner Fee", 3000),
            ),
            payable_total_paise=14_800,
            cod_display_name="Pay on delivery",
            cart_cleared=True,
        )


class FakeCatalogDiscoveryService:
    def __init__(
        self,
        *,
        error: bool = False,
        results: tuple[CatalogDiscoveryResult, ...] = (),
    ) -> None:
        self.error = error
        self.results = results
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.required_packs: list[str | None] = []

    def discover(
        self,
        query: str,
        alternates: tuple[str, ...],
        *,
        required_pack: str | None = None,
    ):
        self.calls.append((query, alternates))
        self.required_packs.append(required_pack)
        if self.error:
            raise CatalogDiscoveryError("safe test failure")
        if self.results:
            return self.results[len(self.calls) - 1]
        return CatalogDiscoveryResult(
            queries=(query, *alternates),
            choices=(
                CatalogDiscoveryChoice(
                    "spin-secret",
                    "sku-secret",
                    "Britannia Brown Bread",
                    "400 g",
                    "Rs 50",
                    5000,
                    True,
                ),
                CatalogDiscoveryChoice(
                    "spin-oos",
                    "sku-oos",
                    "English Oven Brown Bread",
                    "400 g",
                    "Rs 55",
                    5500,
                    False,
                ),
            ),
        )


class FakeMockOrderStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.create_calls = 0
        self.receipt_calls = 0
        self.guardian_calls = 0
        self.guardian_cancel_calls = 0
        self.order = MockOrderSnapshot(
            order_id=1,
            quote_id=1,
            cart_version=1,
            status="mock_ordered",
            lines=(
                MockOrderLine(
                    "amul_taaza_1l", "Amul Taaza milk", "1 litre", 1, 5700, 5700
                ),
                MockOrderLine(
                    "potato_1kg", "Potatoes", "1 kilogram", 2, 4000, 8000
                ),
            ),
            subtotal_paise=13700,
            delivery_fee_paise=2000,
            handling_fee_paise=500,
            cod_fee_paise=0,
            surge_fee_paise=0,
            payable_total_paise=16200,
            payment_method="MOCK_COD",
            confirmed_update_id=78,
            confirmed_amount_paise=16200,
            created_at="2026-07-20T12:00:10+00:00",
        )

    def create_from_confirmed_quote(self, chat_id: int, quote_id: int) -> MockOrderResult:
        self.create_calls += 1
        self.events.append("mock_order")
        assert chat_id == 12345
        assert quote_id == 1
        return MockOrderResult(order=self.order)

    def mark_user_receipt_delivered(
        self, order_id: int, chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        self.receipt_calls += 1
        self.events.append("receipt_recorded")
        assert (order_id, chat_id, message_id) == (1, 12345, 1002)
        self.order = replace(
            self.order,
            user_receipt_delivered_at="2026-07-20T12:00:11+00:00",
            user_receipt_message_id=message_id,
        )
        return self.order

    def mark_guardian_fyi_delivered(
        self, order_id: int, chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        self.guardian_calls += 1
        self.events.append("guardian_recorded")
        assert (order_id, chat_id, message_id) == (1, 12345, 2001)
        self.order = replace(
            self.order,
            guardian_fyi_delivered_at="2026-07-20T12:00:12+00:00",
            guardian_fyi_message_id=message_id,
        )
        return self.order

    def get_order(self, order_id: int) -> MockOrderSnapshot:
        assert order_id == 1
        self.order = replace(
            self.order,
            status="mock_cancelled",
            cancelled_at="2026-07-20T12:01:00+00:00",
        )
        return self.order

    def mark_guardian_cancel_delivered(
        self, order_id: int, chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        self.guardian_cancel_calls += 1
        self.events.append("guardian_cancel_recorded")
        assert (order_id, chat_id, message_id) == (1, 12345, 2001)
        self.order = replace(
            self.order,
            guardian_cancel_delivered_at="2026-07-20T12:01:01+00:00",
            guardian_cancel_message_id=message_id,
        )
        return self.order


class FakeGuardianNotifier:
    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.calls = 0
        self.text: str | None = None
        self.approval_quote_id: int | None = None

    async def send(self, text: str) -> int:
        self.calls += 1
        self.text = text
        self.events.append("guardian_send")
        if self.fail:
            raise RuntimeError("test guardian delivery failure")
        return 2001

    async def send_approval(self, text: str, quote_id: int) -> int:
        self.calls += 1
        self.text = text
        self.approval_quote_id = quote_id
        self.events.append("guardian_approval_send")
        if self.fail:
            raise RuntimeError("test guardian approval delivery failure")
        return 2001


def _objects(
    chat_id: int,
    *,
    fail: bool = False,
    clarify: bool = False,
    transcript: str = "दूध और दो किलो आलू",
    confirmation_amount_paise: int | None = None,
    session_action: ActionType | None = None,
    update_id: int = 77,
    fail_on_reply_number: int | None = None,
    fail_on_voice: bool = False,
    fail_guardian: bool = False,
    single_milk: bool = False,
    three_items: bool = False,
    discover_queries: tuple[str, ...] | None = None,
    swiggy_preview_service: FakeSwiggyPreviewService | None = None,
    catalog_discovery_service: FakeCatalogDiscoveryService | None = None,
    catalog_session_store: CatalogSessionStore | None = None,
    mum_memory: MumMemory | None = None,
    live_checkout_store: LiveCheckoutStore | None = None,
    swiggy_checkout_service: SwiggyLiveCheckoutService | None = None,
    guardian_dry_run_enabled: bool = False,
) -> tuple[
    object,
    object,
    FakeBot,
    FakeMessage,
    FakeTranscriber,
    FakeCartParser,
    FakeCartStore,
    FakeQuoteStore,
    FakeSpeechSynthesizer,
]:
    events: list[str] = []
    message = FakeMessage(
        events,
        fail_on_reply_number=fail_on_reply_number,
        fail_on_voice=fail_on_voice,
    )
    bot = FakeBot(events)
    transcriber = FakeTranscriber(events, fail=fail, transcript=transcript)
    cart_parser = FakeCartParser(
        events,
        clarify=clarify,
        confirmation_amount_paise=confirmation_amount_paise,
        session_action=session_action,
        single_milk=single_milk,
        three_items=three_items,
        discover_queries=discover_queries,
    )
    cart_store = FakeCartStore(events)
    quote_store = FakeQuoteStore(events)
    synthesizer = FakeSpeechSynthesizer(events)
    order_store = FakeMockOrderStore(events)
    guardian_notifier = FakeGuardianNotifier(events, fail=fail_guardian)
    update = SimpleNamespace(
        update_id=update_id,
        effective_chat=SimpleNamespace(id=chat_id, type="private"),
        effective_user=SimpleNamespace(id=chat_id),
        effective_message=message,
    )
    context = SimpleNamespace(
        bot=bot,
        bot_data={
            "allowed_chat_id": 12345,
            "transcriber": transcriber,
            "cart_parser": cart_parser,
            "cart_store": cart_store,
            "quote_store": quote_store,
            "order_store": order_store,
            "guardian_notifier": guardian_notifier,
            "speech_synthesizer": synthesizer,
            "swiggy_preview_service": swiggy_preview_service,
            "catalog_discovery_service": catalog_discovery_service,
            "catalog_session_store": catalog_session_store,
            "mum_memory": mum_memory,
            "live_checkout_store": live_checkout_store,
            "swiggy_checkout_service": swiggy_checkout_service,
            "swiggy_address_label": "Naya Ghar",
            "swiggy_checkout_enabled": False,
            "guardian_dry_run_enabled": guardian_dry_run_enabled,
        },
    )
    return (
        update,
        context,
        bot,
        message,
        transcriber,
        cart_parser,
        cart_store,
        quote_store,
        synthesizer,
    )


def test_unauthorized_chat_is_ignored_before_download() -> None:
    update, context, bot, message, _, _, _, _, _ = _objects(99999)
    asyncio.run(handle_voice(update, context))
    assert bot.get_file_calls == 0
    assert message.replies == []


def test_start_closes_existing_pending_list_before_new_demo(tmp_path: Path) -> None:
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    session_store.add_exact_choice(
        12345,
        CatalogDiscoveryChoice(
            "old-spin", "old-sku", "Old Atta", "5 kg", "Rs 300", 30_000, True
        ),
        query_text="atta",
        request_key="seed-old-session",
        source_update_id=1,
        source_message_id=2,
        selected_at=datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc),
    )
    objects = _objects(12345, catalog_session_store=session_store, update_id=2401)

    asyncio.run(handle_start(objects[0], objects[1]))

    assert session_store.get_draft(12345) == ()
    assert objects[6].cancel_calls == 1
    assert "नई shopping list खाली है" in objects[3].replies[-1]


def test_allowed_voice_is_acknowledged_before_download_and_transcribed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, transcriber, cart_parser, cart_store, quote_store, synthesizer = _objects(12345)

    def fake_convert(source: Path, destination: Path) -> None:
        message.events.append("convert")
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert message.replies[0] == ACKNOWLEDGEMENT_HI
    assert message.events.index(f"reply:{ACKNOWLEDGEMENT_HI}") < message.events.index(
        "get_file"
    )
    assert "दूध और दो किलो आलू" in message.replies[-1]
    assert "Amul Taaza milk, 1 litre — 1 × ₹57 = ₹57" in message.replies[-1]
    assert "Potatoes, 1 kilogram — 2 × ₹40 = ₹80" in message.replies[-1]
    assert "डेमो टेक्स्ट कोट" in message.replies[-1]
    assert "देय कुल: ₹162" in message.replies[-1]
    assert cart_parser.transcript == "दूध और दो किलो आलू"
    assert message.events.index("transcribe") < message.events.index("parse")
    assert message.events.index("parse") < message.events.index("save")
    assert message.events.index("save") < message.events.index("quote")
    assert cart_store.request_key == "telegram:12345:77"
    assert quote_store.expected_cart_version == 1
    assert synthesizer.calls == 1
    assert message.voice_replies == 1
    assert quote_store.presentation_calls == 1
    assert message.events.index("quote") < message.events.index("tts")
    assert message.events.index("tts") < message.events.index("voice")
    assert message.events.index("voice") < message.events.index("present")
    assert synthesizer.output_path is not None
    assert not synthesizer.output_path.exists()
    assert transcriber.seen_path is not None
    assert not transcriber.seen_path.exists()


def test_temporary_audio_is_deleted_after_stt_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, transcriber, _, _, _, _ = _objects(12345, fail=True)

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert transcriber.seen_path is not None
    assert not transcriber.seen_path.exists()
    assert message.replies[-1] == "आवाज़ समझ नहीं पाई। कृपया फिर से बोलिए।"


def test_ambiguous_parse_returns_only_clarification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, cart_store, quote_store, synthesizer = _objects(12345, clarify=True)

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert "एक लीटर के दो पैकेट चाहिए?" in message.replies[-1]
    assert "जोड़ें" not in message.replies[-1]
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert quote_store.invalidation_calls == 1
    assert synthesizer.calls == 0


def test_exact_total_creates_one_mock_order_and_guardian_fyi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        transcript="एक सौ बासठ रुपये",
        confirmation_amount_paise=16200,
        update_id=78,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert quote_store.confirmation_calls == 1
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert quote_store.presentation_calls == 0
    assert synthesizer.calls == 0
    assert message.voice_replies == 0
    order_store = context.bot_data["order_store"]
    guardian = context.bot_data["guardian_notifier"]
    assert order_store.create_calls == 1
    assert order_store.receipt_calls == 1
    assert order_store.guardian_calls == 1
    assert guardian.calls == 1
    assert "MOCK ORDER — कोई असली खरीद नहीं हुई" in message.replies[-1]
    assert "डेमो ऑर्डर DC-0001" in message.replies[-1]
    assert "[GUARDIAN FYI - DEMO]" in guardian.text
    assert "NO REAL PURCHASE WAS MADE" in guardian.text


def test_guardian_delivery_failure_keeps_one_saved_mock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, _, _, _ = _objects(
        12345,
        transcript="एक सौ बासठ रुपये",
        confirmation_amount_paise=16200,
        update_id=78,
        fail_guardian=True,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    order_store = context.bot_data["order_store"]
    guardian = context.bot_data["guardian_notifier"]
    assert order_store.create_calls == 1
    assert order_store.receipt_calls == 1
    assert order_store.guardian_calls == 0
    assert guardian.calls == 1
    assert "MOCK ORDER सेव है" in message.replies[-1]
    assert "कोई असली खरीद नहीं हुई" in message.replies[-1]


def test_cancel_action_closes_session_without_new_quote_or_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, cart_store, quote_store, synthesizer = _objects(
        12345,
        transcript="रद्द कर दो",
        session_action=ActionType.CANCEL,
        update_id=79,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_store.cancel_calls == 1
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert context.bot_data["order_store"].create_calls == 0
    assert context.bot_data["order_store"].guardian_cancel_calls == 1
    assert context.bot_data["guardian_notifier"].calls == 1
    assert "[GUARDIAN UPDATE - DEMO]" in context.bot_data["guardian_notifier"].text
    assert synthesizer.calls == 0
    assert message.voice_replies == 0
    assert "कार्ट रद्द हो गया" in message.replies[-1]
    assert "DC-0001 अब MOCK CANCELLED" in message.replies[-1]
    assert "कोई असली ऑर्डर" in message.replies[-1]


def test_repeat_last_action_creates_editable_draft_and_new_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, cart_store, quote_store, synthesizer = _objects(
        12345,
        transcript="पिछली बार वाला फिर से",
        session_action=ActionType.REPEAT_LAST,
        update_id=77,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_store.repeat_calls == 1
    assert cart_store.calls == 0
    assert quote_store.calls >= 1
    assert synthesizer.calls == 1
    assert quote_store.presentation_calls == 1
    assert message.voice_replies == 1
    assert "देय कुल: ₹162" in message.replies[-1]


def test_bare_yes_is_rejected_without_invalidating_live_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        clarify=True,
        transcript="हाँ",
        update_id=78,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert quote_store.bare_affirmation_calls == 1
    assert quote_store.invalidation_calls == 0
    assert cart_store.calls == 0
    assert synthesizer.calls == 0
    assert "सिर्फ हाँ काफी नहीं है" in message.replies[-1]


def test_unclear_amount_preserves_live_quote_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        clarify=True,
        transcript="तीन सौ अठहत्तर रुपये",
        update_id=78,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert quote_store.unclear_amount_calls == 1
    assert quote_store.invalidation_calls == 0
    assert cart_store.calls == 0
    assert synthesizer.calls == 0
    assert "राशि साफ़ नहीं सुन पाई" in message.replies[-1]
    assert "मौजूदा कोट अभी सक्रिय है" in message.replies[-1]


def test_group_chat_is_rejected_even_when_chat_id_matches() -> None:
    update, context, bot, message, _, _, _, _, _ = _objects(12345)
    update.effective_chat.type = "group"

    asyncio.run(handle_voice(update, context))

    assert bot.get_file_calls == 0
    assert message.replies == []


def test_post_commit_reply_failure_does_not_tell_user_to_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, cart_store, quote_store, synthesizer = _objects(
        12345, fail_on_reply_number=2
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_store.calls == 1
    assert quote_store.calls == 1
    assert synthesizer.calls == 1
    assert quote_store.presentation_calls == 0
    assert "बदलाव सेव है" in message.replies[-1]
    assert "दोबारा मत भेजिए" in message.replies[-1]
    assert "फिर से बोलिए" not in message.replies[-1]


def test_voice_delivery_failure_never_presents_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update, context, _, message, _, _, _, quote_store, synthesizer = _objects(
        12345, fail_on_voice=True
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert synthesizer.calls == 1
    assert quote_store.presentation_calls == 0
    assert "कोट सक्रिय नहीं हुआ" in message.replies[-1]
    assert synthesizer.output_path is not None
    assert not synthesizer.output_path.exists()


def test_exact_one_milk_request_uses_live_swiggy_preview_without_mock_quote(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service_events: list[str] = []
    service = FakeSwiggyPreviewService(service_events)
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        single_milk=True,
        transcript="एक लीटर अमूल ताज़ा दूध भेज दो",
        swiggy_preview_service=service,
        live_checkout_store=live_store,
        guardian_dry_run_enabled=True,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert service.calls == 1
    assert service_events == ["swiggy_preview"]
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert quote_store.presentation_calls == 0
    assert synthesizer.calls == 1
    assert message.voice_replies == 1
    assert synthesizer.script is not None
    assert "लाइव स्विगी कार्ट का प्रीव्यू" in synthesizer.script
    assert "गार्डियन बॉट को approval" not in synthesizer.script
    assert "LIVE SWIGGY PREVIEW" in message.replies[-1]
    assert "₹148" in message.replies[-1]
    assert "Pay on delivery" in message.replies[-1]
    assert "COD से ऑर्डर करो" in message.replies[-1]
    assert "checkout switch बंद है" in message.replies[-1]
    live_quote = live_store.get_open_quote(12345, at=message.date)
    assert live_quote is not None
    assert live_quote.payable_total_paise == 14_800
    assert live_quote.presented_message_id == 1002


def test_arbitrary_item_uses_read_only_catalogue_choices_with_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = FakeCatalogDiscoveryService()
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        transcript="ब्राउन ब्रेड चाहिए",
        discover_queries=("brown bread", "whole wheat bread"),
        catalog_discovery_service=discovery,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert discovery.calls == [("brown bread", ("whole wheat bread",))]
    assert cart_store.calls == 0
    assert context.bot_data["order_store"].create_calls == 0
    assert quote_store.invalidation_calls == 1
    assert synthesizer.calls == 1
    assert message.voice_replies == 1
    assert "Britannia Brown Bread" in message.replies[-1]
    assert "English Oven Brown Bread" in message.replies[-1]
    assert "उपलब्ध" in message.replies[-1]
    assert "अभी stock में नहीं" in message.replies[-1]
    assert "spin-secret" not in message.replies[-1]
    assert "sku-secret" not in message.replies[-1]
    assert "कोई order नहीं हुआ" in message.replies[-1]
    assert synthesizer.script is not None
    assert "पचास रुपये" in synthesizer.script


def test_gpt_intent_then_memory_narrows_live_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                memory_id="bread",
                aliases=("ब्रेड", "bread"),
                product="brown bread",
                preferred_brand="Britannia",
                preferred_pack="400 g",
                usual_quantity=1,
                source="demo_seed",
            ),
        )
    )
    discovery = FakeCatalogDiscoveryService()
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    (
        update,
        context,
        _,
        message,
        _,
        cart_parser,
        cart_store,
        _,
        synthesizer,
    ) = _objects(
        12345,
        transcript="ब्रेड चाहिए",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        discover_queries=("brown bread",),
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_parser.transcript == "ब्रेड चाहिए"
    assert discovery.calls == [("Britannia brown bread 400 g", ())]
    assert cart_store.calls == 0
    assert "आपकी पसंद:" in message.replies[-1]
    assert "Britannia · 400 g" in message.replies[-1]
    assert "MUM_MEMORY.md" not in message.replies[-1]
    assert "demo seed" not in message.replies[-1]
    assert "Swiggy पर आपकी पसंद मिली" in message.replies[-1]
    assert "shopping list में जोड़ दिया" in message.replies[-1]
    assert "कौन-सा चाहिए" not in message.replies[-1]
    assert synthesizer.script is not None
    assert "exact item मिल गया" in synthesizer.script
    summary = session_store.context_summary(12345)
    assert summary is not None
    assert "Britannia Brown Bread" in summary
    assert "Current pending draft" in summary


def test_unavailable_memory_match_falls_back_to_generic_available_choices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                memory_id="bread",
                aliases=("ब्रेड", "bread"),
                product="brown bread",
                preferred_brand="Britannia",
                preferred_pack="400 g",
                usual_quantity=1,
                source="demo_seed",
            ),
        )
    )
    preferred_unavailable = CatalogDiscoveryResult(
        queries=("Britannia brown bread 400 g",),
        choices=(
            CatalogDiscoveryChoice(
                "preferred-spin",
                "preferred-sku",
                "Britannia Brown Bread",
                "400 g",
                "Rs 55",
                5500,
                False,
            ),
        ),
    )
    generic_available = CatalogDiscoveryResult(
        queries=("brown bread 400 g",),
        choices=(
            CatalogDiscoveryChoice(
                "fallback-spin",
                "fallback-sku",
                "English Oven Brown Bread",
                "400 g",
                "Rs 54",
                5400,
                True,
            ),
            CatalogDiscoveryChoice(
                "fallback-spin-2",
                "fallback-sku-2",
                "Protein Chef Brown Bread",
                "270 g",
                "Rs 59",
                5900,
                True,
            ),
            CatalogDiscoveryChoice(
                "fallback-spin-3",
                "fallback-sku-3",
                "Amul Brown Bread",
                "400 g",
                "Rs 60",
                6000,
                True,
            ),
        ),
    )
    discovery = FakeCatalogDiscoveryService(
        results=(preferred_unavailable, generic_available)
    )
    (
        update,
        context,
        _,
        message,
        _,
        cart_parser,
        cart_store,
        _,
        synthesizer,
    ) = _objects(
        12345,
        transcript="ब्रेड चाहिए",
        catalog_discovery_service=discovery,
        mum_memory=memory,
        discover_queries=("brown bread",),
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_parser.transcript == "ब्रेड चाहिए"
    assert discovery.calls == [
        ("Britannia brown bread 400 g", ()),
        ("brown bread 400 g", ()),
    ]
    assert cart_store.calls == 0
    assert "याद किया हुआ exact विकल्प उपलब्ध नहीं मिला" in message.replies[-1]
    assert "English Oven Brown Bread" in message.replies[-1]
    assert "Protein Chef Brown Bread" not in message.replies[-1]
    assert "Amul Brown Bread" in message.replies[-1]
    assert "कोई विकल्प चुना या cart में जोड़ा नहीं गया" in message.replies[-1]
    assert "Britannia Brown Bread · 400 g · Rs 55" not in message.replies[-1]
    assert synthesizer.script is not None
    assert "exact ब्रांड और पैक उपलब्ध नहीं मिला" in synthesizer.script
    assert "आपके चुनने तक cart में कुछ नहीं जोड़ा जाएगा" in synthesizer.script


def test_memory_butter_rejects_combos_and_keeps_500g_for_brand_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                memory_id="butter",
                aliases=("butter", "मक्खन"),
                product="butter",
                preferred_brand="Amul",
                preferred_pack="500 g",
                usual_quantity=1,
                source="demo_seed",
            ),
        )
    )
    misleading_exact_results = CatalogDiscoveryResult(
        queries=("Amul butter 500 g",),
        choices=(
            CatalogDiscoveryChoice(
                "combo-spin",
                "combo-sku",
                "Amul Pasteurised Butter + Milk Bread",
                "1 Combo",
                "Rs 127",
                12_700,
                True,
            ),
            CatalogDiscoveryChoice(
                "bread-spin",
                "bread-sku",
                "Amul Butter Whole Wheat Bread",
                "400 g",
                "Rs 60",
                6_000,
                True,
            ),
            CatalogDiscoveryChoice(
                "chiplet-spin",
                "chiplet-sku",
                "Amul Butter Chiplets",
                "320 g",
                "Rs 200",
                20_000,
                True,
            ),
        ),
    )
    pack_preserving_fallback = CatalogDiscoveryResult(
        queries=("butter 500 g",),
        choices=(
            CatalogDiscoveryChoice(
                "mother-dairy-spin",
                "mother-dairy-sku",
                "Mother Dairy Salted Butter",
                "500 g",
                "Rs 310",
                31_000,
                True,
            ),
            CatalogDiscoveryChoice(
                "multi-spin",
                "multi-sku",
                "Mother Dairy Salted Butter",
                "500 g x 2",
                "Rs 620",
                62_000,
                True,
            ),
            CatalogDiscoveryChoice(
                "wrong-pack-spin",
                "wrong-pack-sku",
                "Milky Mist Cooking Butter",
                "200 g",
                "Rs 154",
                15_400,
                True,
            ),
        ),
    )
    discovery = FakeCatalogDiscoveryService(
        results=(misleading_exact_results, pack_preserving_fallback)
    )
    objects = _objects(
        12345,
        transcript="Amul butter चाहिए",
        catalog_discovery_service=discovery,
        mum_memory=memory,
        discover_queries=("butter",),
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    message = objects[3]
    cart_parser = objects[5]
    cart_store = objects[6]
    assert cart_parser.transcript == "Amul butter चाहिए"
    assert discovery.calls == [
        ("Amul butter 500 g", ()),
        ("butter 500 g", ()),
    ]
    assert discovery.required_packs == ["500 g", "500 g"]
    assert cart_store.calls == 0
    assert "Mother Dairy Salted Butter · 500 g" in message.replies[-1]
    assert "Combo" not in message.replies[-1]
    assert "Whole Wheat Bread" not in message.replies[-1]
    assert "Chiplets" not in message.replies[-1]
    assert "500 g x 2" not in message.replies[-1]
    assert "200 g" not in message.replies[-1]


def test_exact_memory_butter_is_auto_selected_without_numbered_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                memory_id="butter",
                aliases=("butter", "मक्खन"),
                product="butter",
                preferred_brand="Amul",
                preferred_pack="500 g",
                usual_quantity=1,
                source="demo_seed",
            ),
        )
    )
    exact = CatalogDiscoveryResult(
        queries=("Amul butter 500 g",),
        choices=(
            CatalogDiscoveryChoice(
                "amul-spin",
                "amul-sku",
                "Amul Butter Unsalted Box",
                "500 g",
                "Rs 320",
                32_000,
                True,
            ),
            CatalogDiscoveryChoice(
                "other-spin",
                "other-sku",
                "Mother Dairy Salted Butter",
                "500 g",
                "Rs 310",
                31_000,
                True,
            ),
        ),
    )
    discovery = FakeCatalogDiscoveryService(results=(exact,))
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="Amul butter चाहिए",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=811,
        discover_queries=("butter",),
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    message = objects[3]
    assert discovery.calls == [("Amul butter 500 g", ())]
    assert "Amul Butter Unsalted Box · 500 g · Rs 320" in message.replies[-1]
    assert "Mother Dairy" not in message.replies[-1]
    assert "shopping list में जोड़ दिया" in message.replies[-1]
    assert "कौन-सा चाहिए" not in message.replies[-1]
    summary = session_store.context_summary(12345)
    assert summary is not None
    assert "Amul Butter Unsalted Box" in summary
    assert "quantity 1" in summary


def test_explicit_pack_replacement_beats_memory_and_updates_list_and_preference(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(
        """# Memory

| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |
|---|---|---|---|---|---|---|
| atta | आटा; atta; wheat flour | whole wheat atta | Aashirvaad | 5 kg | 1 | demo_seed |
""",
        encoding="utf-8",
    )
    memory = MumMemory.load(memory_file)
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    session_store.add_exact_choice(
        12345,
        CatalogDiscoveryChoice(
            "atta-5-spin", "atta-5-sku", "Aashirvaad Organic Whole Wheat Atta",
            "5 kg", "Rs 321", 32_100, True,
        ),
        query_text="Aashirvaad atta 5 kg",
        request_key="seed-atta-5",
        source_update_id=1,
        source_message_id=2,
        selected_at=datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc),
        quantity=2,
    )
    discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("Aashirvaad Organic Whole Wheat Atta 1 kg",),
                choices=(
                    CatalogDiscoveryChoice(
                        "atta-1-spin", "atta-1-sku",
                        "Aashirvaad Organic Whole Wheat Atta", "1 kg",
                        "Rs 72", 7_200, True,
                    ),
                ),
            ),
        )
    )
    objects = _objects(
        12345,
        transcript="आशीर्वाद आटा 5 किलो के जगह 1 किलो कर दो",
        discover_queries=("Aashirvaad Organic Whole Wheat Atta 1 kg",),
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2301,
    )
    objects[1].bot_data["mum_memory_file_store"] = MumMemoryFileStore(memory_file)

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert discovery.required_packs == ["1 kg"]
    assert [(item.pack_size, item.quantity) for item in session_store.get_draft(12345)] == [
        ("1 kg", 1)
    ]
    updated_atta = objects[1].bot_data["mum_memory"].match("आटा")
    assert updated_atta is not None
    assert updated_atta.preferred_pack == "1 kg"
    assert updated_atta.source == "explicit_correction"
    assert objects[6].calls == 0
    assert "आगे से यही pack आपकी पसंद रहेगा" in objects[3].replies[-1]


def test_one_voice_note_adds_multiple_exact_memory_items_to_pending_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                "rice",
                ("चावल", "rice"),
                "basmati rice",
                "India Gate",
                "5 kg",
                1,
                "demo_seed",
            ),
            MumMemoryEntry(
                "milk",
                ("दूध", "milk"),
                "toned milk",
                "Amul Taaza",
                "1 ltr",
                1,
                "demo_seed",
            ),
        )
    )
    discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("India Gate basmati rice 5 kg",),
                choices=(
                    CatalogDiscoveryChoice(
                        "rice-spin",
                        "rice-sku",
                        "India Gate Basmati Rice",
                        "5 kg",
                        "Rs 700",
                        70_000,
                        True,
                    ),
                ),
            ),
            CatalogDiscoveryResult(
                queries=("Amul Taaza toned milk 1 ltr",),
                choices=(
                    CatalogDiscoveryChoice(
                        "milk-spin",
                        "milk-sku",
                        "Amul Taaza Toned Milk",
                        "1 ltr",
                        "Rs 77",
                        7_700,
                        True,
                    ),
                ),
            ),
        )
    )
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="पाँच किलो चावल और एक लीटर दूध चाहिए",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=901,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    message = objects[3]
    cart_parser = objects[5]
    cart_store = objects[6]
    assert cart_parser.transcript == "पाँच किलो चावल और एक लीटर दूध चाहिए"
    assert cart_store.calls == 0
    assert discovery.calls == [
        ("India Gate basmati rice 5 kg", ()),
        ("Amul Taaza toned milk 1 ltr", ()),
    ]
    assert "India Gate Basmati Rice" in message.replies[-1]
    assert "Amul Taaza Toned Milk" in message.replies[-1]
    assert message.voice_replies == 1
    summary = session_store.context_summary(12345)
    assert summary is not None
    assert "India Gate Basmati Rice" in summary
    assert "Amul Taaza Toned Milk" in summary
    assert "Last numbered options shown" not in summary


def test_explicit_two_kg_rice_in_memory_batch_does_not_use_remembered_five_kg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                "rice", ("चावल", "rice"), "basmati rice", "India Gate",
                "5 kg", 1, "demo_seed",
            ),
            MumMemoryEntry(
                "milk", ("दूध", "milk"), "toned milk", "Amul Taaza",
                "1 ltr", 1, "demo_seed",
            ),
        )
    )
    discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("basmati rice 2 kg",),
                choices=(
                    CatalogDiscoveryChoice(
                        "rice-2-spin", "rice-2-sku", "India Gate Basmati Rice",
                        "2 kg", "Rs 280", 28_000, True,
                    ),
                ),
            ),
            CatalogDiscoveryResult(
                queries=("Amul Taaza toned milk 1 ltr",),
                choices=(
                    CatalogDiscoveryChoice(
                        "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
                        "1 ltr", "Rs 69", 6_900, True,
                    ),
                ),
            ),
        )
    )
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="दो किलो चावल और एक लीटर दूध भेजो",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2402,
    )

    class ExplicitPackParser:
        def parse(self, transcript: str, *, session_context: str | None = None):
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.DISCOVER,
                        search_query="India Gate basmati rice 2 kg",
                        alternate_search_queries=["basmati rice 2 kg"],
                        quantity=1,
                    ),
                    CartAction(
                        type=ActionType.ADD,
                        product_id="amul_taaza_1l",
                        quantity=1,
                    ),
                ],
                needs_clarification=False,
            )

    objects[1].bot_data["cart_parser"] = ExplicitPackParser()

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert discovery.calls[0] == (
        "India Gate basmati rice 2 kg",
        ("basmati rice 2 kg",),
    )
    assert discovery.required_packs == ["2 kg", "1 ltr"]
    assert [(item.pack_size, item.quantity) for item in session_store.get_draft(12345)] == [
        ("2 kg", 1),
        ("1 ltr", 1),
    ]


def test_multi_item_totals_fall_back_to_unit_packs_and_commit_atomically(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                "milk", ("दूध", "milk"), "toned milk", "Amul Taaza",
                "1 ltr", 1, "demo_seed",
            ),
            MumMemoryEntry(
                "biscuits", ("पारले जी", "पारलेजी", "parle g"), "glucose biscuits",
                "Parle-G", "800 g", 1, "demo_seed",
            ),
            MumMemoryEntry(
                "rice", ("चावल", "rice"), "basmati rice", "India Gate",
                "5 kg", 1, "demo_seed",
            ),
        )
    )
    empty_milk = CatalogDiscoveryResult(queries=("milk 2 kg",), choices=())
    milk_one_litre = CatalogDiscoveryResult(
        queries=("milk 1 ltr",),
        choices=(
            CatalogDiscoveryChoice(
                "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
                "1 ltr", "Rs 69", 6_900, True,
            ),
        ),
    )
    parle = CatalogDiscoveryResult(
        queries=("Parle-G 800 g",),
        choices=(
            CatalogDiscoveryChoice(
                "parle-spin", "parle-sku", "Parle-G Original Glucose Biscuits",
                "800 g", "Rs 89", 8_900, True,
            ),
        ),
    )
    empty_rice = CatalogDiscoveryResult(queries=("rice 3 kg",), choices=())
    rice_one_kg = CatalogDiscoveryResult(
        queries=("rice 1 kg",),
        choices=(
            CatalogDiscoveryChoice(
                "rice-spin", "rice-sku", "India Gate Basmati Rice",
                "1 kg", "Rs 145", 14_500, True,
            ),
        ),
    )
    discovery = FakeCatalogDiscoveryService(
        results=(
            empty_milk,
            empty_milk,
            milk_one_litre,
            parle,
            empty_rice,
            empty_rice,
            rice_one_kg,
        )
    )
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="दो किलो दूध, दो पारलेजी बिस्किट और तीन किलो चावल ऑर्डर करना प्लीज",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2502,
    )

    class UnitPackParser:
        def parse(self, transcript: str, *, session_context: str | None = None):
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.DISCOVER,
                        search_query="toned milk 2 kg",
                        quantity=1,
                    ),
                    CartAction(
                        type=ActionType.ADD,
                        product_id="parle_g_800g",
                        quantity=2,
                    ),
                    CartAction(
                        type=ActionType.DISCOVER,
                        search_query="India Gate basmati rice 3 kg",
                        quantity=1,
                    ),
                ],
                needs_clarification=False,
            )

    objects[1].bot_data["cart_parser"] = UnitPackParser()

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert [(item.name, item.pack_size, item.quantity) for item in session_store.get_draft(12345)] == [
        ("Amul Taaza Toned Milk", "1 ltr", 2),
        ("Parle-G Original Glucose Biscuits", "800 g", 2),
        ("India Gate Basmati Rice", "1 kg", 3),
    ]
    assert "quantity 2" in objects[3].replies[-1]
    assert "quantity 3" in objects[3].replies[-1]
    assert "exact match नहीं मिला" not in objects[3].replies[-1]


def test_single_fixed_add_preserves_current_session_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    now = datetime(2026, 7, 22, 2, 45, tzinfo=timezone.utc)
    session_store.apply_exact_edits(
        12345,
        additions=(
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    "rice-spin", "rice-sku", "India Gate Basmati Rice - Classic",
                    "1 kg", "Rs 260", 26_000, True,
                ),
                "basmati rice 1 kg",
                2,
            ),
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
                    "1 ltr", "Rs 69", 6_900, True,
                ),
                "toned milk 1 ltr",
                1,
            ),
        ),
        removals=(),
        request_key="seed-current-session",
        edited_at=now,
    )
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")
    discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("Parle-G glucose biscuits 800 g",),
                choices=(
                    CatalogDiscoveryChoice(
                        "parle-spin", "parle-sku",
                        "Parle Parle-G Original Glucose Biscuits",
                        "800 g", "Rs 89", 8_900, True,
                    ),
                ),
            ),
        )
    )
    preview = FakeSwiggyPreviewService([])
    objects = _objects(
        12345,
        transcript="पारलेजी ऐड करना प्लीज लिस्ट में",
        swiggy_preview_service=preview,
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2503,
    )

    class FixedParleParser:
        def parse(self, transcript: str, *, session_context: str | None = None):
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.ADD,
                        product_id="parle_g_800g",
                        quantity=1,
                    )
                ],
                needs_clarification=False,
            )

    objects[1].bot_data["cart_parser"] = FixedParleParser()

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert [(item.name, item.quantity) for item in session_store.get_draft(12345)] == [
        ("India Gate Basmati Rice - Classic", 2),
        ("Amul Taaza Toned Milk", 1),
        ("Parle Parle-G Original Glucose Biscuits", 1),
    ]
    assert "List में अब 3 अलग items और 4 packs हैं" in objects[3].replies[-1]
    assert preview.calls == 0


def test_explicit_toor_dal_and_lemon_one_note_uses_spoken_quantities(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory(
        (
            MumMemoryEntry(
                "toor_dal",
                ("दाल", "dal", "तूर दाल"),
                "toor dal",
                "Tata Sampann",
                "1 kg",
                1,
                "demo_seed",
            ),
            MumMemoryEntry(
                "lemon",
                ("नींबू", "nimbu", "lemon"),
                "lemon",
                None,
                "2 pieces",
                1,
                "demo_seed",
            ),
        )
    )
    dal_result = CatalogDiscoveryResult(
        queries=("dal",),
        choices=(
            CatalogDiscoveryChoice(
                "dal-spin",
                "dal-sku",
                "Supreme Harvest Toor Dal",
                "1 kg",
                "Rs 183",
                18_300,
                True,
            ),
        ),
    )
    lemon_result = CatalogDiscoveryResult(
        queries=("lemon",),
        choices=(
            CatalogDiscoveryChoice(
                "lemon-spin",
                "lemon-sku",
                "Lemon (Nimbu)",
                "2 Pieces",
                "Rs 13",
                1_300,
                True,
            ),
        ),
    )
    discovery = FakeCatalogDiscoveryService(
        results=(dal_result, dal_result, lemon_result)
    )
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="दो किलो तूर दाल और दो नींबू चाहिए",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=905,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert discovery.calls == [
        ("Tata Sampann toor dal 1 kg", ()),
        ("toor dal 1 kg", ()),
        ("lemon 2 pieces", ()),
    ]
    draft = session_store.get_draft(12345)
    assert [(item.name, item.quantity) for item in draft] == [
        ("Supreme Harvest Toor Dal", 2),
        ("Lemon (Nimbu)", 1),
    ]
    assert objects[5].transcript == "दो किलो तूर दाल और दो नींबू चाहिए"
    assert objects[3].voice_replies == 1


def test_broad_dal_with_lemon_waits_for_gpt_clarification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")
    discovery = FakeCatalogDiscoveryService()
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    objects = _objects(
        12345,
        transcript="दो किलो दाल और दो नींबू चाहिए",
        clarify=True,
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=907,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert objects[5].transcript == "दो किलो दाल और दो नींबू चाहिए"
    assert discovery.calls == []
    assert session_store.get_draft(12345) == ()
    assert "एक लीटर के दो पैकेट चाहिए?" in objects[3].replies[-1]
    assert objects[3].voice_replies == 1
    pending = session_store.get_pending_clarification(12345)
    assert pending is not None
    assert pending.original_transcript == "दो किलो दाल और दो नींबू चाहिए"

    resolved_discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("Tata Sampann toor dal 1 kg",),
                choices=(
                    CatalogDiscoveryChoice(
                        "dal-spin",
                        "dal-sku",
                        "Tata Sampann Toor Dal",
                        "1 kg",
                        "Rs 190",
                        19_000,
                        True,
                    ),
                ),
            ),
            CatalogDiscoveryResult(
                queries=("lemon 2 pieces",),
                choices=(
                    CatalogDiscoveryChoice(
                        "lemon-spin",
                        "lemon-sku",
                        "Lemon (Nimbu)",
                        "2 Pieces",
                        "Rs 13",
                        1_300,
                        True,
                    ),
                ),
            ),
        )
    )
    follow_up = _objects(
        12345,
        transcript="तूर दाल",
        catalog_discovery_service=resolved_discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=908,
    )
    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(follow_up[0], follow_up[1]))

    assert [(item.name, item.quantity) for item in session_store.get_draft(12345)] == [
        ("Tata Sampann Toor Dal", 2),
        ("Lemon (Nimbu)", 1),
    ]
    assert session_store.get_pending_clarification(12345) is None


def test_affirmed_milk_clarification_uses_structured_two_pack_quantities(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory = MumMemory.load(Path(__file__).resolve().parents[1] / "MUM_MEMORY.md")
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    original = _objects(
        12345,
        transcript="दो पारले जी दो किलो दूध",
        clarify=True,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2201,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(original[0], original[1]))
    assert session_store.get_pending_clarification(12345) is not None

    discovery = FakeCatalogDiscoveryService(
        results=(
            CatalogDiscoveryResult(
                queries=("Parle-G glucose biscuits 800 g",),
                choices=(
                    CatalogDiscoveryChoice(
                        "parle-spin", "parle-sku",
                        "Parle Parle-G Original Glucose Biscuits", "800 g",
                        "Rs 89", 8_900, True,
                    ),
                ),
            ),
            CatalogDiscoveryResult(
                queries=("Amul Taaza toned milk 1 ltr",),
                choices=(
                    CatalogDiscoveryChoice(
                        "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
                        "1 ltr", "Rs 69", 6_900, True,
                    ),
                ),
            ),
        )
    )
    follow_up = _objects(
        12345,
        transcript="हाँ.",
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        mum_memory=memory,
        update_id=2202,
    )

    class StructuredClarificationParser:
        def parse(self, transcript: str, *, session_context: str | None = None):
            assert transcript == "हाँ."
            assert session_context is not None
            assert "दो पारले जी दो किलो दूध" in session_context
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.ADD,
                        product_id="parle_g_800g",
                        quantity=2,
                    ),
                    CartAction(
                        type=ActionType.ADD,
                        product_id="amul_taaza_1l",
                        quantity=2,
                    ),
                ],
                needs_clarification=False,
            )

    follow_up[1].bot_data["cart_parser"] = StructuredClarificationParser()
    asyncio.run(handle_voice(follow_up[0], follow_up[1]))

    assert [(item.name, item.quantity) for item in session_store.get_draft(12345)] == [
        ("Parle Parle-G Original Glucose Biscuits", 2),
        ("Amul Taaza Toned Milk", 2),
    ]
    assert session_store.get_pending_clarification(12345) is None
    assert "quantity 2" in follow_up[3].replies[-1]


def test_voice_question_reports_pending_list_count_without_gpt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    first, second = (
        CatalogDiscoveryChoice(
            "bread-spin", "bread-sku", "Brown Bread", "400 g", "Rs 54", 5400, True
        ),
        CatalogDiscoveryChoice(
            "milk-spin", "milk-sku", "Toned Milk", "1 ltr", "Rs 77", 7700, True
        ),
    )
    session_store.add_exact_choice(
        12345,
        first,
        query_text="bread",
        request_key="status:1",
        source_update_id=1,
        source_message_id=2,
        selected_at=datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc),
        quantity=2,
    )
    session_store.add_exact_choice(
        12345,
        second,
        query_text="milk",
        request_key="status:2",
        source_update_id=1,
        source_message_id=2,
        selected_at=datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc),
    )
    objects = _objects(
        12345,
        transcript="How many items are in my list right now?",
        catalog_session_store=session_store,
        session_action=ActionType.QUERY_LIST,
        update_id=906,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert objects[5].transcript == "How many items are in my list right now?"
    assert "2 अलग items और कुल 3 packs" in objects[3].replies[-1]
    assert objects[3].voice_replies == 1


@pytest.mark.parametrize("transcript", ["done", "ऑर्डर प्लेस कर दीजिए।"])
def test_done_or_place_order_builds_current_session_total_without_gpt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    transcript: str,
) -> None:
    database = tmp_path / "cart.db"
    session_store = CatalogSessionStore(database)
    now = datetime(2026, 7, 22, 2, 58, tzinfo=timezone.utc)
    session_store.apply_exact_edits(
        12345,
        additions=(
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    "bread-spin", "bread-sku", "Brown Bread",
                    "400 g", "Rs 54", 5_400, True,
                ),
                "brown bread 400 g",
                2,
            ),
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
                    "1 ltr", "Rs 77", 7_700, True,
                ),
                "toned milk 1 ltr",
                1,
            ),
        ),
        removals=(),
        request_key="seed-finalize",
        edited_at=now,
    )

    class CurrentSessionPreview:
        def __init__(self) -> None:
            self.requests = None

        def prepare_exact_many_and_clear(self, requests):
            self.requests = requests
            return SwiggyLivePreview(
                items=tuple(
                    SwiggyLivePreviewItem(
                        product_id=item.product_id,
                        spin_id=item.spin_id,
                        sku_id=item.sku_id,
                        display_name=item.display_name,
                        pack_size=item.pack_size,
                        quantity=item.quantity,
                        unit_price_paise=(5_400 if "bread" in item.spin_id else 7_700),
                        line_total_paise=(
                            (5_400 if "bread" in item.spin_id else 7_700)
                            * item.quantity
                        ),
                    )
                    for item in requests
                ),
                bill_lines=(("Item Total", 18_500), ("Handling Fee", 1_200)),
                payable_total_paise=19_700,
                cod_display_name="Pay on delivery",
                cart_cleared=True,
            )

    preview = CurrentSessionPreview()
    live_store = LiveCheckoutStore(database)
    objects = _objects(
        12345,
        transcript=transcript,
        swiggy_preview_service=preview,
        catalog_session_store=session_store,
        live_checkout_store=live_store,
        update_id=2510,
    )
    objects[3].date = now

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert objects[5].transcript is None
    assert preview.requests is not None
    assert [(item.display_name, item.quantity) for item in preview.requests] == [
        ("Brown Bread", 2),
        ("Amul Taaza Toned Milk", 1),
    ]
    assert "सामान का कुल: Rs 185" in objects[3].replies[-1]
    assert "देय कुल" in objects[3].replies[-1]
    assert objects[3].voice_replies == 1
    assert live_store.get_open_quote(12345) is not None


def test_done_uses_disclosed_guardian_demo_when_live_store_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = tmp_path / "cart.db"
    session_store = CatalogSessionStore(database)
    now = datetime.now(timezone.utc)
    session_store.apply_exact_edits(
        12345,
        additions=(
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    "atta-spin", "atta-sku", "Whole Wheat Atta",
                    "1 kg", "Rs 300", 30_000, True,
                ),
                "atta 1 kg",
                2,
            ),
        ),
        removals=(),
        request_key="seed-demo-finalize",
        edited_at=now,
    )

    class ClosedStorePreview:
        def prepare_exact_many_and_clear(self, requests):
            raise SwiggyPreviewError("store unavailable", cleanup_uncertain=False)

    live_store = LiveCheckoutStore(database)
    objects = _objects(
        12345,
        transcript="done",
        swiggy_preview_service=ClosedStorePreview(),
        catalog_session_store=session_store,
        live_checkout_store=live_store,
        guardian_dry_run_enabled=True,
        update_id=2511,
    )
    objects[3].date = now

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    reply = objects[3].replies[-1]
    assert "DEMO CHECKOUT PREVIEW" in reply
    assert "सामान का कुल: Rs 600" in reply
    assert "Guardian approval" in reply
    assert "कोई असली Swiggy order नहीं होगा" in reply
    quote = live_store.get_open_quote(12345)
    assert quote is not None
    assert quote.payable_total_paise == 60_000


def test_general_list_question_with_extra_model_text_still_reads_sqlite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    session_store.add_exact_choice(
        12345,
        CatalogDiscoveryChoice(
            "milk-spin", "milk-sku", "Amul Taaza Toned Milk",
            "1 ltr", "Rs 69", 6_900, True,
        ),
        query_text="milk",
        request_key="seed-list-question",
        source_update_id=1,
        source_message_id=2,
        selected_at=datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc),
    )
    objects = _objects(
        12345,
        transcript="पूरी लिस्ट में क्या-क्या आइटम्स हैं?",
        catalog_session_store=session_store,
        update_id=2501,
    )

    class TolerantListParser:
        def parse(self, transcript: str, *, session_context: str | None = None):
            return ParseResult(
                actions=[
                    CartAction(
                        type=ActionType.QUERY_LIST,
                        list_query_type=ListQueryType.CONTENTS,
                        list_query_text="पूरी लिस्ट में क्या-क्या आइटम्स हैं",
                    )
                ],
                needs_clarification=False,
            )

    objects[1].bot_data["cart_parser"] = TolerantListParser()

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    assert "Amul Taaza Toned Milk" in objects[3].replies[-1]
    assert "सामान का कुल: Rs 69" in objects[3].replies[-1]
    assert objects[3].voice_replies == 1


def test_explicit_post_order_answer_updates_markdown_memory_and_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    memory_file = tmp_path / "MUM_MEMORY.md"
    memory_file.write_text(
        """# Memory

| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |
|---|---|---|---|---|---|---|
| milk | दूध; doodh; milk | toned milk | Amul Taaza | 500 ml | 1 | demo_seed |
""",
        encoding="utf-8",
    )
    now = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)
    quote = LiveQuoteSnapshot(
        quote_id=91,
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
        ),
        bill_lines=(("Item Total", 15_400),),
        payable_total_paise=15_400,
        cod_display_name="Cash",
        address_label="Naya Ghar",
        presented_update_id=1,
        presented_message_id=2,
        presented_at=now,
        expires_at=now + timedelta(minutes=5),
        external_order_ids=("order-91",),
    )
    preference_store = PreferenceStore(tmp_path / "preferences.db")
    review = preference_store.prepare_review(12345, quote)
    preference_store.mark_review_delivered(review.review_id, 9001)
    objects = _objects(
        12345,
        transcript="दूध याद रखो",
        mum_memory=MumMemory.load(memory_file),
        update_id=902,
    )
    context = objects[1]
    context.bot_data["preference_store"] = preference_store
    context.bot_data["mum_memory_file_store"] = MumMemoryFileStore(memory_file)
    context.bot_data["live_checkout_store"] = SimpleNamespace(
        get_quote=lambda quote_id: quote if quote_id == quote.quote_id else None
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], context))

    updated = MumMemory.load(memory_file).match("दूध चाहिए")
    assert updated is not None
    assert updated.preferred_pack == "1 ltr"
    assert updated.usual_quantity == 2
    assert updated.source == "confirmed_order"
    assert context.bot_data["mum_memory"].match("दूध चाहिए") == updated
    assert "अगली बार इसी पसंद" in objects[3].replies[-1]
    assert "MUM_MEMORY.md" not in objects[3].replies[-1]


def test_two_voice_turns_persist_choices_and_select_first_without_gpt_or_swiggy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = tmp_path / "cart.db"
    session_store = CatalogSessionStore(database)
    discovery = FakeCatalogDiscoveryService()
    first = _objects(
        12345,
        transcript="brown bread चाहिए",
        discover_queries=("brown bread",),
        catalog_discovery_service=discovery,
        catalog_session_store=session_store,
        update_id=701,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(first[0], first[1]))

    restarted_store = CatalogSessionStore(database)
    assert "Last numbered options shown" in restarted_store.context_summary(12345)
    second = _objects(
        12345,
        transcript="order the first option",
        catalog_session_store=restarted_store,
        update_id=702,
    )
    asyncio.run(handle_voice(second[0], second[1]))

    _, _, _, message, _, cart_parser, cart_store, _, synthesizer = second
    assert cart_parser.transcript is None
    assert cart_store.calls == 0
    assert "English Oven" not in message.replies[-1]
    assert "Britannia Brown Bread" in message.replies[-1]
    assert "अभी Swiggy cart नहीं बदला" in message.replies[-1]
    assert "अगली चीज़ बोलिए" in message.replies[-1]
    assert message.voice_replies == 1
    assert synthesizer.script is not None
    summary = restarted_store.context_summary(12345)
    assert summary is not None
    assert "Current pending draft" in summary
    assert "Britannia Brown Bread" in summary


def test_active_shopping_session_is_passed_to_parser_with_current_intent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_store = CatalogSessionStore(tmp_path / "cart.db")
    session_store.present_choices(
        12345,
        CatalogDiscoveryResult(
            queries=("brown bread",),
            choices=(
                CatalogDiscoveryChoice(
                    "spin-1",
                    "sku-1",
                    "English Oven Whole Wheat Bread",
                    "400 g",
                    "Rs 54",
                    5400,
                    True,
                ),
            ),
        ),
        presented_update_id=1,
        presented_message_id=2,
        presented_at=datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
    )
    objects = _objects(
        12345,
        transcript="corn flakes चाहिए",
        discover_queries=("corn flakes",),
        catalog_discovery_service=FakeCatalogDiscoveryService(),
        catalog_session_store=session_store,
        update_id=703,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(objects[0], objects[1]))

    cart_parser = objects[5]
    assert cart_parser.transcript == "corn flakes चाहिए"
    assert cart_parser.session_context is not None
    assert "English Oven Whole Wheat Bread" in cart_parser.session_context


def test_catalogue_search_failure_never_falls_through_to_cart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = FakeCatalogDiscoveryService(error=True)
    update, context, _, message, _, _, cart_store, quote_store, synthesizer = _objects(
        12345,
        transcript="कुछ नया cereal चाहिए",
        discover_queries=("breakfast cereal",),
        catalog_discovery_service=discovery,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert discovery.calls == [("breakfast cereal", ())]
    assert cart_store.calls == 0
    assert quote_store.invalidation_calls == 1
    assert synthesizer.calls == 0
    assert message.voice_replies == 0
    assert "सही विकल्प नहीं मिला" in message.replies[-1]
    assert "कोई order नहीं हुआ" in message.replies[-1]


def test_three_item_request_reaches_one_live_preview_without_v0_cart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeThreeItemPreviewService:
        def __init__(self) -> None:
            self.requests = None

        def prepare_many_and_clear(self, requests):
            self.requests = requests
            return SwiggyLivePreview(
                items=(
                    SwiggyLivePreviewItem(
                        "amul_taaza_1l", "spin-1", "sku-1",
                        "Amul Taaza Toned Milk", "1 ltr", 1, 7700, 7700,
                    ),
                    SwiggyLivePreviewItem(
                        "potato_1kg", "spin-2", "sku-2",
                        "Potato (Batate)", "1 kg", 1, 2500, 2500,
                    ),
                    SwiggyLivePreviewItem(
                        "tata_salt_1kg", "spin-3", "sku-3",
                        "Tata Salt, Iodised Namak, Vacuum Evaporated Salt",
                        "1 kg", 1, 2900, 2900,
                    ),
                ),
                bill_lines=(("Item Total", 13_100), ("Handling Fee", 1200)),
                payable_total_paise=14_300,
                cod_display_name="Pay on delivery",
                cart_cleared=True,
            )

    service = FakeThreeItemPreviewService()
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    catalog_store = CatalogSessionStore(tmp_path / "catalog.db")
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        three_items=True,
        transcript="एक लीटर अमूल दूध, एक किलो आलू और एक किलो टाटा नमक भेज दो",
        swiggy_preview_service=service,  # type: ignore[arg-type]
        live_checkout_store=live_store,
        catalog_session_store=catalog_store,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert service.requests == (
        ("amul_taaza_1l", 1),
        ("potato_1kg", 1),
        ("tata_salt_1kg", 1),
    )
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert synthesizer.calls == 1
    assert message.voice_replies == 1
    assert "1. Amul" in message.replies[-1]
    assert "2. Potato" in message.replies[-1]
    assert "3. Tata Salt" in message.replies[-1]
    quote = live_store.get_open_quote(12345, at=message.date)
    assert quote is not None and len(quote.items) == 3
    draft = catalog_store.get_draft(12345)
    assert [(item.name, item.quantity) for item in draft] == [
        ("Amul Taaza Toned Milk", 1),
        ("Potato (Batate)", 1),
        ("Tata Salt, Iodised Namak, Vacuum Evaporated Salt", 1),
    ]

    query_objects = _objects(
        12345,
        transcript="मेरी list में अभी कितने सामान हैं?",
        session_action=ActionType.QUERY_LIST,
        catalog_session_store=catalog_store,
        update_id=2100,
    )
    asyncio.run(handle_voice(query_objects[0], query_objects[1]))
    assert "3 अलग items और कुल 3 packs" in query_objects[3].replies[-1]


def test_usual_cart_voice_command_reprices_live_and_never_uses_v0_parser(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    preference_store = PreferenceStore(tmp_path / "usual.db")
    ordered_quote = LiveQuoteSnapshot(
        quote_id=44,
        owner_chat_id=12345,
        status="ordered",
        items=(
            LiveQuoteItem(
                product_id="amul_taaza_1l",
                spin_id="old-spin",
                sku_id="old-sku",
                display_name="Old milk snapshot",
                pack_size="1 ltr",
                quantity=1,
                unit_price_paise=7000,
                line_total_paise=7000,
            ),
        ),
        bill_lines=(("Old fee", 1000),),
        payable_total_paise=8000,
        cod_display_name="Cash",
        address_label="Naya Ghar",
        presented_update_id=1,
        presented_message_id=2,
        presented_at=datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc),
        expires_at=datetime(2026, 7, 20, 11, 5, tzinfo=timezone.utc),
        external_order_ids=("order-44",),
    )
    preference_store.save_usual(
        12345, ordered_quote, request_key="seed-usual"
    )
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    service_events: list[str] = []
    service = FakeSwiggyPreviewService(service_events)
    (
        update,
        context,
        _,
        message,
        _,
        cart_parser,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        transcript="मेरा usual cart बनाओ",
        swiggy_preview_service=service,
        live_checkout_store=live_store,
    )
    context.bot_data["preference_store"] = preference_store

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert service.calls == 1
    assert service_events == ["swiggy_preview"]
    assert cart_parser.transcript is None
    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert synthesizer.calls == 0
    assert "आपका usual cart" in message.replies[-1]
    assert "₹148" in message.replies[-1]
    refreshed = live_store.get_open_quote(12345, at=message.date)
    assert refreshed is not None
    assert refreshed.payable_total_paise == 14_800
    assert refreshed.items[0].sku_id == "sku-1"


def test_exact_live_total_and_cod_routes_to_guarded_checkout_not_v0(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    live_store.present_preview(
        12345,
        FakeSwiggyPreviewService([]).prepare_and_clear("amul_taaza_1l", 1),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc),
    )
    checkout_service = SwiggyLiveCheckoutService(
        live_store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        client_factory=lambda: (_ for _ in ()).throw(
            AssertionError("disabled checkout cannot construct a client")
        ),
    )
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        update_id=78,
        transcript="148 रुपये, COD से ऑर्डर करो",
        confirmation_amount_paise=14_800,
        live_checkout_store=live_store,
        swiggy_checkout_service=checkout_service,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert quote_store.confirmation_calls == 0
    assert context.bot_data["order_store"].create_calls == 0
    assert cart_store.calls == 0
    assert synthesizer.calls == 0
    assert "checkout switch बंद है" in message.replies[-1]
    assert "कोई असली ऑर्डर नहीं किया गया" in message.replies[-1]


def test_persisted_live_order_sends_guardian_fyi_without_v0_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    quote = live_store.present_preview(
        12345,
        FakeSwiggyPreviewService([]).prepare_and_clear("amul_taaza_1l", 1),
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc),
    )

    class FakeLiveCheckoutService:
        def confirm(self, *args, **kwargs):
            return LiveCheckoutResult(
                LiveCheckoutOutcome.ORDERED,
                replace(
                    quote,
                    status="ordered",
                    external_order_ids=("order-live-1",),
                ),
                LiveConsentOutcome.ACCEPTED,
                order_ids=("order-live-1",),
                provider_message="Instamart order placed successfully",
            )

    (
        update,
        context,
        _,
        message,
        _,
        _,
        _,
        quote_store,
        _,
    ) = _objects(
        12345,
        update_id=78,
        transcript="148 रुपये, COD से ऑर्डर करो",
        confirmation_amount_paise=14_800,
        live_checkout_store=live_store,
        swiggy_checkout_service=FakeLiveCheckoutService(),  # type: ignore[arg-type]
    )
    preference_store = PreferenceStore(tmp_path / "live.db")
    context.bot_data["preference_store"] = preference_store
    catalog_session_store = CatalogSessionStore(tmp_path / "live.db")
    catalog_session_store.present_choices(
        12345,
        CatalogDiscoveryResult(
            queries=("brown bread",),
            choices=(
                CatalogDiscoveryChoice(
                    "bread-spin",
                    "bread-sku",
                    "Brown Bread",
                    "400 g",
                    "Rs 54",
                    5400,
                    True,
                ),
            ),
        ),
        presented_update_id=1,
        presented_message_id=2,
        presented_at=datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc),
    )
    context.bot_data["catalog_session_store"] = catalog_session_store

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    guardian = context.bot_data["guardian_notifier"]
    assert quote_store.confirmation_calls == 0
    assert context.bot_data["order_store"].create_calls == 0
    assert guardian.calls == 1
    assert "LIVE ORDER FYI" in guardian.text
    assert "order-live-1" in guardian.text
    assert any("Instamart order placed successfully" in reply for reply in message.replies)
    assert "अब आपकी पसंद अपडेट" in message.replies[-1]
    assert "सिर्फ ‘हाँ’ कहने से आपकी पसंद नहीं बदलेगी" in message.replies[-1]
    review = preference_store.get_pending_review(12345)
    assert review is not None and review.delivered_at is not None
    assert catalog_session_store.context_summary(12345) is None


def test_above_five_hundred_sends_guardian_approval_and_never_v0_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    moment = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)
    high_preview = SwiggyLivePreview(
        items=(
            SwiggyLivePreviewItem(
                "fortune_sunflower_oil_1l",
                "spin-4",
                "sku-4",
                "Fortune REF Sunflower Oil",
                "870 g",
                3,
                19_400,
                58_200,
            ),
        ),
        bill_lines=(("Item Total", 58_200), ("Handling Fee", 1800)),
        payable_total_paise=60_000,
        cod_display_name="Pay on delivery",
        cart_cleared=True,
    )
    live_store = LiveCheckoutStore(tmp_path / "live.db")
    quote = live_store.present_preview(
        12345,
        high_preview,
        address_label="Naya Ghar",
        presented_update_id=77,
        presented_message_id=900,
        presented_at=moment,
    )
    service = SwiggyLiveCheckoutService(
        live_store,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
        client_factory=lambda: (_ for _ in ()).throw(
            AssertionError("guardian-pending dry run cannot construct MCP client")
        ),
    )
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        update_id=78,
        transcript="600 रुपये, COD से ऑर्डर करो",
        confirmation_amount_paise=60_000,
        live_checkout_store=live_store,
        swiggy_checkout_service=service,
    )
    message.date = moment + timedelta(seconds=4)

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    guardian = context.bot_data["guardian_notifier"]
    approval = live_store.get_guardian_approval(quote.quote_id)
    assert quote_store.confirmation_calls == 0
    assert context.bot_data["order_store"].create_calls == 0
    assert cart_store.calls == 0
    assert synthesizer.calls == 0
    assert guardian.calls == 1
    assert guardian.approval_quote_id == quote.quote_id
    assert "DRY-RUN APPROVAL" in guardian.text
    assert "₹600" in guardian.text
    assert approval is not None and approval.request_message_id == 2001
    assert "कोई order नहीं हुआ" in message.replies[-1]


def test_live_swiggy_cleanup_uncertainty_tells_user_to_check_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeSwiggyPreviewService(
        [],
        error=SwiggyPreviewError(
            "cleanup could not be verified", cleanup_uncertain=True
        ),
    )
    (
        update,
        context,
        _,
        message,
        _,
        _,
        cart_store,
        quote_store,
        synthesizer,
    ) = _objects(
        12345,
        single_milk=True,
        swiggy_preview_service=service,
    )

    def fake_convert(source: Path, destination: Path) -> None:
        destination.write_bytes(b"fake wav")

    monkeypatch.setattr(
        "dadi_cart.telegram_bot.convert_telegram_voice_to_wav", fake_convert
    )
    asyncio.run(handle_voice(update, context))

    assert cart_store.calls == 0
    assert quote_store.calls == 0
    assert synthesizer.calls == 0
    assert "Swiggy app में cart देखें" in message.replies[-1]
    assert "कोई checkout या order नहीं किया गया" in message.replies[-1]
