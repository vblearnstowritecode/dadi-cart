"""Telegram voice-in slice for Dadi-Cart v0."""

import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from dadi_cart.audio import convert_telegram_voice_to_wav
from dadi_cart.cart_store import CartEditRejected, CartStore
from dadi_cart.config import Settings
from dadi_cart.parser import CartParser
from dadi_cart.quote_store import QuotePreparationError, QuoteStore
from dadi_cart.render import (
    render_cart_interpretation,
    render_prepared_quote,
    render_saved_cart,
)
from dadi_cart.speech import SpeechTranscriber
from dadi_cart.tts import SpeechSynthesizer, build_hindi_quote_script


logger = logging.getLogger(__name__)

ACKNOWLEDGEMENT_HI = "सुन लिया, लिख रही हूँ…"
MAX_VOICE_DURATION_SECONDS = 60
MAX_VOICE_FILE_BYTES = 10 * 1024 * 1024


def _is_allowed(update: Update, allowed_chat_id: int) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    return (
        chat is not None
        and user is not None
        and chat.type == ChatType.PRIVATE
        and chat.id == allowed_chat_id
        and user.id == allowed_chat_id
    )


async def handle_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    allowed_chat_id = context.bot_data["allowed_chat_id"]
    if not _is_allowed(update, allowed_chat_id):
        return
    message = update.effective_message
    if message is not None:
        await message.reply_text("दादी-कार्ट तैयार है। एक छोटा वॉइस नोट भेजिए।")


async def handle_voice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    allowed_chat_id = context.bot_data["allowed_chat_id"]
    if not _is_allowed(update, allowed_chat_id):
        return

    message = update.effective_message
    if message is None or message.voice is None:
        return
    voice = message.voice

    if voice.duration > MAX_VOICE_DURATION_SECONDS:
        await message.reply_text("वॉइस नोट एक मिनट से छोटा रखिए।")
        return
    if voice.file_size is not None and voice.file_size > MAX_VOICE_FILE_BYTES:
        await message.reply_text("वॉइस नोट बहुत बड़ा है। छोटा वॉइस नोट भेजिए।")
        return

    started = perf_counter()
    await message.reply_text(ACKNOWLEDGEMENT_HI)
    acknowledgement_seconds = perf_counter() - started
    durable_edit = False
    voice_delivered = False
    quote_presented = False
    tts_seconds = 0.0

    try:
        with TemporaryDirectory(prefix="dadi-cart-voice-") as temporary_directory:
            temp_dir = Path(temporary_directory)
            source_path = temp_dir / "telegram_voice.ogg"
            wav_path = temp_dir / "telegram_voice.wav"
            quote_audio_path = temp_dir / "quote_readback.ogg"
            quote_to_present = None
            quote_script = None

            download_started = perf_counter()
            telegram_file = await context.bot.get_file(voice.file_id)
            await telegram_file.download_to_drive(custom_path=source_path)
            download_seconds = perf_counter() - download_started

            conversion_started = perf_counter()
            await asyncio.to_thread(
                convert_telegram_voice_to_wav,
                source_path,
                wav_path,
            )
            conversion_seconds = perf_counter() - conversion_started

            transcriber: SpeechTranscriber = context.bot_data["transcriber"]
            transcription = await asyncio.to_thread(transcriber.transcribe, wav_path)

            parse_started = perf_counter()
            cart_parser: CartParser = context.bot_data["cart_parser"]
            parse_result = await asyncio.to_thread(
                cart_parser.parse, transcription.text
            )
            parse_seconds = perf_counter() - parse_started
            if parse_result.needs_clarification:
                quote_store: QuoteStore = context.bot_data["quote_store"]
                await asyncio.to_thread(
                    quote_store.invalidate_current_quote, allowed_chat_id
                )
                interpretation = render_cart_interpretation(parse_result)
            else:
                cart_store: CartStore = context.bot_data["cart_store"]
                update_id = getattr(update, "update_id", None)
                request_key = (
                    f"telegram:{allowed_chat_id}:{update_id}"
                    if update_id is not None
                    else None
                )
                try:
                    edit_result = await asyncio.to_thread(
                        cart_store.apply_actions,
                        allowed_chat_id,
                        parse_result.actions,
                        request_key=request_key,
                    )
                    durable_edit = True
                    if edit_result.snapshot.lines:
                        quote_store: QuoteStore = context.bot_data["quote_store"]
                        try:
                            quote = await asyncio.to_thread(
                                quote_store.prepare_quote,
                                allowed_chat_id,
                                expected_cart_version=edit_result.snapshot.version,
                            )
                            interpretation = render_prepared_quote(
                                quote, replayed=edit_result.replayed
                            )
                            if quote.status == "prepared":
                                quote_script = build_hindi_quote_script(quote)
                                speech_synthesizer: SpeechSynthesizer = context.bot_data[
                                    "speech_synthesizer"
                                ]
                                synthesis = await asyncio.to_thread(
                                    speech_synthesizer.synthesize,
                                    quote_script,
                                    quote_audio_path,
                                )
                                tts_seconds = synthesis.elapsed_seconds
                                quote_to_present = quote
                        except QuotePreparationError as exc:
                            logger.warning("Quote preparation rejected: %s", exc)
                            interpretation = (
                                render_saved_cart(
                                    edit_result.snapshot,
                                    replayed=edit_result.replayed,
                                )
                                + "\n\nकोट सुरक्षित रूप से नहीं बन पाया।"
                            )
                    else:
                        interpretation = render_saved_cart(
                            edit_result.snapshot, replayed=edit_result.replayed
                        )
                except CartEditRejected as exc:
                    interpretation = f"कार्ट नहीं बदला:\n{exc.user_message_hi}"

            processing_seconds = perf_counter() - started
            await message.reply_text(
                "मैंने सुना:\n"
                f"{transcription.text}\n\n"
                f"{interpretation}\n\n"
                "समय: "
                f"ack {acknowledgement_seconds:.2f}s · "
                f"download {download_seconds:.2f}s · "
                f"convert {conversion_seconds:.2f}s · "
                f"STT {transcription.elapsed_seconds:.2f}s · "
                f"parse {parse_seconds:.2f}s · "
                f"TTS {tts_seconds:.2f}s · "
                f"processing {processing_seconds:.2f}s"
            )

            if quote_to_present is not None and quote_script is not None:
                with quote_audio_path.open("rb") as audio_file:
                    voice_message = await message.reply_voice(
                        voice=audio_file,
                        caption=(
                            "यह AI-generated डेमो आवाज़ है। कोई असली ऑर्डर नहीं हुआ। "
                            "पुष्टि अभी काम नहीं करती।"
                        ),
                    )
                voice_delivered = True
                voice_message_id = getattr(voice_message, "message_id", None)
                update_id = getattr(update, "update_id", None)
                if voice_message_id is None or update_id is None:
                    raise RuntimeError("Telegram delivery identifiers are missing")
                quote_store = context.bot_data["quote_store"]
                await asyncio.to_thread(
                    quote_store.mark_presented,
                    quote_to_present.quote_id,
                    allowed_chat_id,
                    expected_cart_version=quote_to_present.cart_version,
                    presented_update_id=update_id,
                    presented_voice_message_id=voice_message_id,
                    spoken_script=quote_script,
                )
                quote_presented = True

            total_seconds = perf_counter() - started
            logger.info(
                "Voice note processed: ack=%.2fs download=%.2fs convert=%.2fs "
                "stt=%.2fs parse=%.2fs tts=%.2fs total=%.2fs clarification=%s "
                "quote_presented=%s",
                acknowledgement_seconds,
                download_seconds,
                conversion_seconds,
                transcription.elapsed_seconds,
                parse_seconds,
                tts_seconds,
                total_seconds,
                parse_result.needs_clarification,
                quote_to_present is not None,
            )
    except Exception:
        if durable_edit:
            logger.exception("Post-commit Telegram response failed")
            try:
                await message.reply_text(
                    "कार्ट का बदलाव सेव है, लेकिन आवाज़ वाला कोट सक्रिय नहीं हुआ। "
                    "वही सामान दोबारा मत भेजिए और अभी पुष्टि मत कीजिए।"
                )
            except Exception:
                logger.exception("Post-commit safety warning also failed")
        else:
            logger.exception("Voice-note processing failed before cart commit")
            await message.reply_text("आवाज़ समझ नहीं पाई। कृपया फिर से बोलिए।")


def build_application(
    settings: Settings,
    *,
    transcriber: SpeechTranscriber | None = None,
    cart_parser: CartParser | None = None,
    cart_store: CartStore | None = None,
    quote_store: QuoteStore | None = None,
    speech_synthesizer: SpeechSynthesizer | None = None,
    database_path: str | Path | None = None,
) -> Application:
    application = Application.builder().token(settings.telegram_bot_token).build()
    application.bot_data["allowed_chat_id"] = settings.telegram_allowed_chat_id
    application.bot_data["transcriber"] = transcriber or SpeechTranscriber(
        api_key=settings.openai_api_key
    )
    application.bot_data["cart_parser"] = cart_parser or CartParser(
        api_key=settings.openai_api_key
    )
    default_database_path = (
        Path(__file__).resolve().parents[2] / ".runtime" / "dadi_cart.db"
    )
    application.bot_data["cart_store"] = cart_store or CartStore(
        database_path or default_database_path
    )
    application.bot_data["quote_store"] = quote_store or QuoteStore(
        database_path or default_database_path
    )
    application.bot_data["speech_synthesizer"] = (
        speech_synthesizer or SpeechSynthesizer(api_key=settings.openai_api_key)
    )
    application.add_handler(CommandHandler("start", handle_start))
    application.add_handler(MessageHandler(filters.VOICE, handle_voice))
    return application
