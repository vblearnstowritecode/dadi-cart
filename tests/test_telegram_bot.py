import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from dadi_cart.speech import TranscriptionResult
from dadi_cart.telegram_bot import ACKNOWLEDGEMENT_HI, handle_voice
from dadi_cart.cart_store import CartEditResult, CartLine, CartSnapshot
from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.quote import QuoteLine, QuoteSnapshot
from dadi_cart.tts import SpeechSynthesisResult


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

    async def reply_text(self, text: str) -> None:
        self.reply_attempts += 1
        if self.reply_attempts == self.fail_on_reply_number:
            self.events.append("reply_failed")
            raise RuntimeError("test Telegram delivery failure")
        self.replies.append(text)
        self.events.append(f"reply:{text}")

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
    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.seen_path: Path | None = None

    def transcribe(self, audio_path: Path) -> TranscriptionResult:
        self.seen_path = audio_path
        self.events.append("transcribe")
        if self.fail:
            raise RuntimeError("test STT failure")
        return TranscriptionResult("दूध और दो किलो आलू", 0.25)


class FakeCartParser:
    def __init__(self, events: list[str], *, clarify: bool = False) -> None:
        self.events = events
        self.clarify = clarify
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


class FakeQuoteStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls = 0
        self.expected_cart_version: int | None = None
        self.presentation_calls = 0
        self.invalidation_calls = 0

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


def _objects(
    chat_id: int,
    *,
    fail: bool = False,
    clarify: bool = False,
    fail_on_reply_number: int | None = None,
    fail_on_voice: bool = False,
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
    transcriber = FakeTranscriber(events, fail=fail)
    cart_parser = FakeCartParser(events, clarify=clarify)
    cart_store = FakeCartStore(events)
    quote_store = FakeQuoteStore(events)
    synthesizer = FakeSpeechSynthesizer(events)
    update = SimpleNamespace(
        update_id=77,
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
            "speech_synthesizer": synthesizer,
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
