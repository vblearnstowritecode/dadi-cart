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
