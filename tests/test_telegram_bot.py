import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from dadi_cart.speech import TranscriptionResult
from dadi_cart.telegram_bot import ACKNOWLEDGEMENT_HI, handle_voice
from dadi_cart.cart_store import (
    CartCancelResult,
    CartEditResult,
    CartLine,
    CartSnapshot,
)
from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.order import MockOrderLine, MockOrderResult, MockOrderSnapshot
from dadi_cart.quote import (
    ConfirmationOutcome,
    ConfirmationResult,
    QuoteLine,
    QuoteSnapshot,
)
from dadi_cart.tts import SpeechSynthesisResult
from dadi_cart.swiggy_preview import SwiggyLivePreview, SwiggyPreviewError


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
        self.sent_voice_path: Path | None = None
        self.message_id = 901
        self.date = datetime(2026, 7, 20, 12, 0, 10, tzinfo=timezone.utc)

    async def reply_text(self, text: str) -> object:
        self.reply_attempts += 1
        if self.reply_attempts == self.fail_on_reply_number:
            self.events.append("reply_failed")
            raise RuntimeError("test Telegram delivery failure")
        self.replies.append(text)
        self.events.append(f"reply:{text}")
        return SimpleNamespace(message_id=1000 + self.reply_attempts)

    async def reply_voice(self, voice, caption: str) -> object:
        self.events.append("voice")
        if self.fail_on_voice:
            raise RuntimeError("test Telegram voice delivery failure")
        self.voice_replies += 1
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
    ) -> None:
        self.events = events
        self.clarify = clarify
        self.confirmation_amount_paise = confirmation_amount_paise
        self.session_action = session_action
        self.single_milk = single_milk
        self.transcript: str | None = None

    def parse(self, transcript: str) -> ParseResult:
        self.transcript = transcript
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
        if self.session_action is not None:
            return ParseResult(
                actions=[CartAction(type=self.session_action)],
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
        assert "कुल देय राशि 162 रुपये" in kwargs["spoken_script"]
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
        self.calls += 1
        self.events.append("swiggy_preview")
        assert (product_id, quantity) == ("amul_taaza_1l", 1)
        if self.error is not None:
            raise self.error
        return SwiggyLivePreview(
            product_id=product_id,
            display_name="Amul Taaza Toned Milk 1 ltr",
            pack_size="1 ltr",
            quantity=1,
            unit_price_paise=7700,
            line_total_paise=7700,
            bill_lines=(
                ("Item Total", 7700),
                ("Handling Fee", 1200),
                ("Delivery Partner Fee", 3000),
            ),
            payable_total_paise=14_800,
            cod_display_name="Pay on delivery",
            cart_cleared=True,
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

    async def send(self, text: str) -> int:
        self.calls += 1
        self.text = text
        self.events.append("guardian_send")
        if self.fail:
            raise RuntimeError("test guardian delivery failure")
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
    swiggy_preview_service: FakeSwiggyPreviewService | None = None,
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
) -> None:
    service_events: list[str] = []
    service = FakeSwiggyPreviewService(service_events)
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
    assert synthesizer.calls == 0
    assert message.voice_replies == 0
    assert "LIVE SWIGGY PREVIEW" in message.replies[-1]
    assert "₹148" in message.replies[-1]
    assert "Pay on delivery" in message.replies[-1]
    assert "checkout जुड़ा नहीं है" in message.replies[-1]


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
