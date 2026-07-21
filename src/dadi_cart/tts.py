"""Deterministic quote script plus OpenAI text-to-speech adapter."""

from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from openai import OpenAI

from dadi_cart.quote import QuoteSnapshot


_SPOKEN_PRODUCTS = {
    "amul_taaza_1l": "अमूल ताज़ा दूध, एक लीटर",
    "potato_1kg": "आलू, एक किलो",
    "tata_salt_1kg": "टाटा नमक, एक किलो",
    "fortune_sunflower_oil_1l": "फॉर्च्यून सनफ्लावर तेल, एक लीटर",
    "parle_g_800g": "पारले जी बिस्कुट, आठ सौ ग्राम",
}


class SpeechSynthesisError(RuntimeError):
    """Raised when TTS does not create usable Opus audio."""


@dataclass(frozen=True)
class SpeechSynthesisResult:
    elapsed_seconds: float


def _rupees(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    if remainder:
        return f"{rupees} रुपये और {remainder} पैसे"
    return f"{rupees} रुपये"


def build_hindi_quote_script(quote: QuoteSnapshot) -> str:
    """Create the exact text that TTS may speak; no model writes the amounts."""

    if quote.status != "prepared":
        raise ValueError("only a prepared quote can receive its first read-back")
    parts = [
        "यह ए आई द्वारा बनाई गई आवाज़ है।",
        "यह केवल डेमो कोट है। कोई असली ऑर्डर नहीं हुआ।",
        "आपके कार्ट में यह सामान है।",
    ]
    for index, line in enumerate(quote.lines, start=1):
        spoken_product = _SPOKEN_PRODUCTS[line.product_id]
        parts.append(
            f"नंबर {index}। {spoken_product} के {line.quantity} पैकेट। "
            f"कुल {_rupees(line.line_total_paise)}।"
        )
    parts.extend(
        (
            f"सामान का कुल {_rupees(quote.subtotal_paise)}।",
            f"मॉक डिलीवरी शुल्क {_rupees(quote.delivery_fee_paise)}।",
            f"मॉक हैंडलिंग शुल्क {_rupees(quote.handling_fee_paise)}।",
            f"मॉक कैश ऑन डिलीवरी शुल्क {_rupees(quote.cod_fee_paise)}।",
            f"मॉक सर्ज शुल्क {_rupees(quote.surge_fee_paise)}।",
            "भुगतान का तरीका, मॉक कैश ऑन डिलीवरी।",
            f"कुल देय राशि {_rupees(quote.payable_total_paise)}।",
            f"मैं फिर कह रही हूँ। कुल देय राशि {_rupees(quote.payable_total_paise)}।",
            f"पुष्टि करने के लिए, पाँच मिनट के अंदर कुल देय राशि, "
            f"{_rupees(quote.payable_total_paise)}, बोलिए। सिर्फ हाँ कहना काफी नहीं है।",
        )
    )
    return " ".join(parts)


class SpeechSynthesizer:
    def __init__(
        self,
        client: OpenAI | None = None,
        *,
        api_key: str | None = None,
        model: str = "gpt-4o-mini-tts",
        voice: str = "marin",
    ) -> None:
        self._client = client or OpenAI(api_key=api_key)
        self._model = model
        self._voice = voice

    def synthesize(self, script: str, output_path: Path) -> SpeechSynthesisResult:
        if not script.strip():
            raise ValueError("speech script cannot be empty")
        started = perf_counter()
        with self._client.audio.speech.with_streaming_response.create(
            model=self._model,
            voice=self._voice,
            input=script,
            instructions=(
                "Speak in clear, natural Hindi at a calm, slightly slow pace. "
                "Read every item, number, fee, and total exactly as written."
            ),
            response_format="opus",
        ) as response:
            response.stream_to_file(output_path)
        if not output_path.exists() or output_path.stat().st_size == 0:
            raise SpeechSynthesisError("text-to-speech returned no audio")
        with output_path.open("rb") as audio_file:
            if audio_file.read(4) != b"OggS":
                raise SpeechSynthesisError("text-to-speech returned invalid Opus audio")
        return SpeechSynthesisResult(elapsed_seconds=perf_counter() - started)
