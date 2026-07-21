"""Deterministic quote script plus OpenAI text-to-speech adapter."""

from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

from openai import OpenAI

from dadi_cart.quote import QuoteSnapshot

if TYPE_CHECKING:
    from dadi_cart.catalog_discovery import CatalogDiscoveryResult
    from dadi_cart.swiggy_preview import SwiggyLivePreview


_SPOKEN_PRODUCTS = {
    "amul_taaza_1l": "अमूल ताज़ा दूध, एक लीटर",
    "potato_1kg": "आलू, एक किलो",
    "tata_salt_1kg": "टाटा नमक, एक किलो",
    "fortune_sunflower_oil_1l": "फॉर्च्यून सनफ्लावर तेल, एक लीटर",
    "parle_g_800g": "पारले जी बिस्कुट, आठ सौ ग्राम",
}

_HINDI_UNDER_100 = (
    "शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ", "नौ",
    "दस", "ग्यारह", "बारह", "तेरह", "चौदह", "पंद्रह", "सोलह", "सत्रह", "अठारह", "उन्नीस",
    "बीस", "इक्कीस", "बाईस", "तेईस", "चौबीस", "पच्चीस", "छब्बीस", "सत्ताईस", "अट्ठाईस", "उनतीस",
    "तीस", "इकतीस", "बत्तीस", "तैंतीस", "चौंतीस", "पैंतीस", "छत्तीस", "सैंतीस", "अड़तीस", "उनतालीस",
    "चालीस", "इकतालीस", "बयालीस", "तैंतालीस", "चवालीस", "पैंतालीस", "छियालीस", "सैंतालीस", "अड़तालीस", "उनचास",
    "पचास", "इक्यावन", "बावन", "तिरपन", "चौवन", "पचपन", "छप्पन", "सत्तावन", "अट्ठावन", "उनसठ",
    "साठ", "इकसठ", "बासठ", "तिरसठ", "चौंसठ", "पैंसठ", "छियासठ", "सड़सठ", "अड़सठ", "उनहत्तर",
    "सत्तर", "इकहत्तर", "बहत्तर", "तिहत्तर", "चौहत्तर", "पचहत्तर", "छिहत्तर", "सतहत्तर", "अठहत्तर", "उन्नासी",
    "अस्सी", "इक्यासी", "बयासी", "तिरासी", "चौरासी", "पचासी", "छियासी", "सतासी", "अट्ठासी", "नवासी",
    "नब्बे", "इक्यानवे", "बानवे", "तिरानवे", "चौरानवे", "पंचानवे", "छियानवे", "सत्तानवे", "अट्ठानवे", "निन्यानवे",
)

_LIVE_SPOKEN_PRODUCTS = {
    "amul_taaza_1l": "अमूल ताज़ा दूध, एक लीटर",
    "potato_1kg": "आलू, एक किलो",
    "tata_salt_1kg": "टाटा नमक, एक किलो",
    "fortune_sunflower_oil_1l": "फॉर्च्यून सनफ्लावर तेल, आठ सौ सत्तर ग्राम",
    "parle_g_800g": "पारले जी बिस्कुट, आठ सौ ग्राम",
}


class SpeechSynthesisError(RuntimeError):
    """Raised when TTS does not create usable Opus audio."""


@dataclass(frozen=True)
class SpeechSynthesisResult:
    elapsed_seconds: float


def _hindi_number(value: int) -> str:
    if value < 0 or value >= 100_000:
        raise ValueError("spoken amount must be between zero and 99,999")
    if value < 100:
        return _HINDI_UNDER_100[value]
    if value < 1_000:
        hundreds, remainder = divmod(value, 100)
        prefix = f"{_HINDI_UNDER_100[hundreds]} सौ"
        return prefix if remainder == 0 else f"{prefix} {_HINDI_UNDER_100[remainder]}"
    thousands, remainder = divmod(value, 1_000)
    prefix = f"{_hindi_number(thousands)} हजार"
    return prefix if remainder == 0 else f"{prefix} {_hindi_number(remainder)}"


def _spoken_digits(value: int) -> str:
    return ", ".join(_HINDI_UNDER_100[int(digit)] for digit in str(value))


def _rupees(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    if remainder:
        return f"{_hindi_number(rupees)} रुपये और {_hindi_number(remainder)} पैसे"
    return f"{_hindi_number(rupees)} रुपये"


def build_hindi_live_preview_script(
    preview: "SwiggyLivePreview",
    *,
    address_label: str | None,
    checkout_enabled: bool,
    guardian_dry_run_enabled: bool = False,
) -> str:
    """Build a deterministic live-preview read-back with a redundant exact total."""

    if not preview.cart_cleared:
        raise ValueError("only a cleared live preview may be read back")
    parts = [
        "यह ए आई द्वारा बनाई गई आवाज़ है।",
        "यह लाइव स्विगी कार्ट का प्रीव्यू है। अभी कोई ऑर्डर नहीं हुआ।",
        "आपके कार्ट में यह सामान है।",
    ]
    for index, item in enumerate(preview.items, start=1):
        product = _LIVE_SPOKEN_PRODUCTS.get(item.product_id, item.display_name)
        parts.append(
            f"नंबर {_hindi_number(index)}। {product} के {_hindi_number(item.quantity)} पैकेट। "
            f"कुल {_rupees(item.line_total_paise)}।"
        )
    for label, amount_paise in preview.bill_lines:
        parts.append(f"{label}, {_rupees(amount_paise)}।")
    if address_label:
        parts.append(f"डिलीवरी का सेव किया हुआ पता, {address_label}।")
    parts.append(f"भुगतान का तरीका, {preview.cod_display_name}।")
    total_rupees = preview.payable_total_paise // 100
    total_words = _rupees(preview.payable_total_paise)
    parts.extend(
        (
            f"अंकों को अलग अलग बोलते हुए, {_spoken_digits(total_rupees)}।",
            f"यानी कुल देय राशि {total_words}।",
            f"मैं फिर कह रही हूँ। {_spoken_digits(total_rupees)}। यानी {total_words}।",
        )
    )
    if checkout_enabled or guardian_dry_run_enabled:
        if preview.payable_total_paise > 50_000:
            parts.append(
                "कुल राशि पाँच सौ रुपये से अधिक है। आपकी पुष्टि के बाद exact cart और total "
                "गार्डियन बॉट को approval के लिए भेजे जाएंगे। गार्डियन की मंज़ूरी के बिना आगे नहीं बढ़ेगा।"
            )
        else:
            parts.append(
                "कुल राशि पाँच सौ रुपये या कम है। आपकी पुष्टि के बाद गार्डियन को जानकारी भेजी जाएगी।"
            )
        parts.append(
            f"पुष्टि के लिए, पाँच मिनट के अंदर {_spoken_digits(total_rupees)}, यानी {total_words}, "
            "और कैश ऑन डिलीवरी से ऑर्डर करो, बोलिए।"
        )
        if guardian_dry_run_enabled:
            parts.append(
                "यह मॉक confirmation और गार्डियन approval का ड्राई रन है। लाइव चेकआउट बंद है "
                "और कोई असली ऑर्डर नहीं हो सकता।"
            )
    else:
        parts.append(
            "लाइव चेकआउट बंद है। confirmation या गार्डियन approval शुरू नहीं होगा, "
            "और कोई असली ऑर्डर नहीं हो सकता।"
        )
    return " ".join(parts)


def build_hindi_demo_checkout_script(preview: "SwiggyLivePreview") -> str:
    """Read a clearly labelled dry-run total when the live store is unavailable."""

    if not preview.cart_cleared:
        raise ValueError("only a cleared demo preview may be read back")
    total_rupees = preview.payable_total_paise // 100
    parts = [
        "स्विगी स्टोर अभी बंद या उपलब्ध नहीं है। यह केवल डेमो चेकआउट प्रीव्यू है। कोई असली ऑर्डर नहीं होगा।",
        "आपकी अभी की shopping list में यह सामान है।",
    ]
    for index, item in enumerate(preview.items, start=1):
        parts.append(
            f"नंबर {_hindi_number(index)}। {item.display_name} के {_hindi_number(item.quantity)} पैकेट। "
            f"कुल {_rupees(item.line_total_paise)}।"
        )
    parts.extend(
        (
            f"सामान का कुल {_rupees(preview.payable_total_paise)}।",
            f"अंकों को अलग अलग बोलते हुए, {_spoken_digits(total_rupees)}।",
            (
                "यह रकम पाँच सौ रुपये से अधिक है। सही रकम की पुष्टि के बाद डेमो गार्जियन approval माँगा जाएगा।"
                if preview.payable_total_paise > 50_000
                else "यह रकम पाँच सौ रुपये या कम है। पुष्टि के बाद गार्जियन को केवल जानकारी दी जाएगी।"
            ),
            f"पुष्टि के लिए {_spoken_digits(total_rupees)}, यानी {_rupees(preview.payable_total_paise)}, और कैश ऑन डिलीवरी से ऑर्डर करो, बोलिए।",
            "यह mock confirmation है। Swiggy checkout नहीं होगा।",
        )
    )
    return " ".join(parts)


def build_hindi_catalog_discovery_script(
    result: "CatalogDiscoveryResult",
) -> str:
    """Read back bounded live choices without implying that a cart was changed."""

    parts = [
        "यह ए आई द्वारा बनाई गई आवाज़ है।",
        f"स्विगी पर {result.queries[0]} के लिए यह विकल्प मिले हैं।",
    ]
    for index, choice in enumerate(result.choices, start=1):
        pack = choice.pack_size or "पैक का आकार नहीं मिला"
        availability = (
            "उपलब्ध है"
            if choice.in_stock is True
            else "अभी स्टॉक में नहीं है"
            if choice.in_stock is False
            else "उपलब्धता साफ नहीं है"
        )
        price = (
            _rupees(choice.price_paise)
            if choice.price_paise is not None
            else "कीमत नहीं मिली"
        )
        parts.append(
            f"विकल्प {_hindi_number(index)}। {choice.name}। {pack}। कीमत {price}। {availability}।"
        )
    parts.extend(
        (
            "अगले चरण में नंबर, ब्रांड या पैक बोलकर विकल्प चुन सकेंगी।",
            "अभी कोई कार्ट, चेकआउट, भुगतान या ऑर्डर नहीं किया गया।",
        )
    )
    return " ".join(parts)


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
