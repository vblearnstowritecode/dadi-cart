"""Small deterministic guards applied before any model call."""

import re

from dadi_cart.models import ActionType, CartAction, ParseResult


_AFFIRMATIONS = ("haan", "han", "हाँ", "theek", "ठीक", "yes")
_NEGATIONS = ("nahi", "nahin", "नहीं", "mat", "मत", "ruk", "रुक", "no")
_CORRECTION_MARKERS = ("mera matlab", "मेरा मतलब", "actually")
_QUANTITIES = (
    "zero|one|two|three|four|five|ek|do|teen|chaar|char|paanch|"
    "एक|दो|तीन|चार|पांच|पाँच|[0-9]+"
)
_QUANTITY_CORRECTION = re.compile(
    rf"\b(?:{_QUANTITIES})\b.*\b(?:nahi|nahin|नहीं)\b.*\b(?:{_QUANTITIES})\b",
    flags=re.IGNORECASE,
)
_CART_INTENT_MARKERS = (
    "doodh",
    "दूध",
    "amul",
    "अमूल",
    "aloo",
    "आलू",
    "potato",
    "namak",
    "नमक",
    "salt",
    "tel",
    "तेल",
    "oil",
    "biscuit",
    "बिस्कुट",
    "parle",
    "पारले",
    "packet",
    "पैकेट",
    "jod",
    "जोड़",
    "hata",
    "हटा",
    "badal",
    "बदल",
)
_AMOUNT_MARKERS = (
    "₹",
    "rupee",
    "rupaye",
    "rupya",
    "रुपये",
    "रुपया",
    "sau",
    "hundred",
    "hazaar",
    "hazar",
    "सौ",
    "हज़ार",
    "हजार",
)

_LIVE_MILK_MARKERS = ("amul", "अमूल")
_MILK_WORDS = ("doodh", "दूध", "milk")
_ONE_LITRE_MARKERS = (
    "ek litre",
    "ek liter",
    "one litre",
    "one liter",
    "1 litre",
    "1 liter",
    "1 लीटर",
    "एक लीटर",
)
_ORDER_REQUEST_MARKERS = ("bhej", "भेज", "manga", "मंगा", "order", "ऑर्डर", "आर्डर")
_CONFLICTING_LIVE_QUANTITIES = ("two", "do ", "2 ", "दो ", "तीन", "three", "3 ")
_NON_MILK_CATALOG_MARKERS = (
    "aloo",
    "आलू",
    "potato",
    "namak",
    "नमक",
    "salt",
    "तेल",
    "oil",
    "बिस्कुट",
    "biscuit",
)


def recognized_demo_three_item_request(transcript: str) -> ParseResult | None:
    """Recognize the exact milk + potato + salt demo basket without dropping lines."""

    normalized = " ".join(transcript.casefold().split())
    if any(token in normalized for token in _NEGATIONS + _CORRECTION_MARKERS):
        return None
    required_groups = (
        _LIVE_MILK_MARKERS,
        _MILK_WORDS,
        _ONE_LITRE_MARKERS,
        ("aloo", "आलू", "potato"),
        ("ek kilo aloo", "one kilo potato", "1 kg potato", "एक किलो आलू"),
        ("tata salt", "टाटा नमक", "टाटा साल्ट"),
        ("ek kilo tata", "one kilo tata", "1 kg tata", "एक किलो टाटा"),
        _ORDER_REQUEST_MARKERS,
    )
    if not all(any(marker in normalized for marker in group) for group in required_groups):
        return None
    return ParseResult(
        actions=[
            CartAction(
                type=ActionType.ADD,
                product_id="amul_taaza_1l",
                quantity=1,
                reason="Exact bounded three-item live-demo request",
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="potato_1kg",
                quantity=1,
                reason="Exact bounded three-item live-demo request",
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="tata_salt_1kg",
                quantity=1,
                reason="Exact bounded three-item live-demo request",
            ),
        ],
        needs_clarification=False,
        clarification_question_hi=None,
    )


def recognized_demo_milk_request(transcript: str) -> ParseResult | None:
    """Reliably recognize only the exact one-item live-demo request.

    This is intentionally narrower than the semantic parser: it cannot infer a brand,
    pack, correction, or quantity and therefore cannot broaden checkout authority.
    """

    normalized = " ".join(transcript.casefold().split())
    if any(token in normalized for token in _NEGATIONS + _CORRECTION_MARKERS):
        return None
    if any(token in normalized for token in _NON_MILK_CATALOG_MARKERS):
        return None
    if any(token in normalized for token in _CONFLICTING_LIVE_QUANTITIES):
        return None
    if not all(
        (
            any(marker in normalized for marker in _LIVE_MILK_MARKERS),
            any(marker in normalized for marker in _MILK_WORDS),
            any(marker in normalized for marker in _ONE_LITRE_MARKERS),
            any(marker in normalized for marker in _ORDER_REQUEST_MARKERS),
        )
    ):
        return None
    return ParseResult(
        actions=[
            CartAction(
                type=ActionType.ADD,
                product_id="amul_taaza_1l",
                quantity=1,
                reason="Exact bounded live-demo request",
            )
        ],
        needs_clarification=False,
        clarification_question_hi=None,
    )


def is_bare_affirmation(transcript: str) -> bool:
    """Return true only for a short yes/okay with no transaction-specific amount."""

    normalized = re.sub(r"[^\w\s\u0900-\u097f]", " ", transcript.casefold())
    words = normalized.split()
    allowed_words = {
        "haan",
        "han",
        "हाँ",
        "ha",
        "yes",
        "theek",
        "ठीक",
        "hai",
        "है",
        "ji",
        "जी",
    }
    return bool(words) and len(words) <= 3 and all(word in allowed_words for word in words)


def is_confirmation_like_utterance(transcript: str) -> bool:
    """Recognize an amount-like retry without interpreting or accepting its value."""

    normalized = " ".join(transcript.casefold().split())
    if any(marker in normalized for marker in _CART_INTENT_MARKERS):
        return False
    return bool(re.search(r"\d+", normalized)) or any(
        marker in normalized for marker in _AMOUNT_MARKERS
    )


def forced_clarification(transcript: str) -> ParseResult | None:
    """Fail closed on contradictions that are safe to detect lexically."""

    normalized = " ".join(transcript.casefold().split())
    has_affirmation = any(token in normalized for token in _AFFIRMATIONS)
    has_negation = any(token in normalized for token in _NEGATIONS)

    reason: str | None = None
    if any(marker in normalized for marker in _CORRECTION_MARKERS):
        reason = "The user used a correction marker."
    elif has_affirmation and has_negation:
        reason = "The utterance mixes affirmation and negation."
    elif _QUANTITY_CORRECTION.search(normalized):
        reason = "The utterance appears to correct one quantity to another."

    if reason is None:
        return None

    return ParseResult(
        actions=[CartAction(type=ActionType.CLARIFY, reason=reason)],
        needs_clarification=True,
        clarification_question_hi="कृपया सही सामान और मात्रा फिर से साफ़-साफ़ बताइए।",
    )
