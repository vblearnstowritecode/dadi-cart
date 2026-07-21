import pytest

from dadi_cart.precheck import (
    forced_clarification,
    is_bare_affirmation,
    is_confirmation_like_utterance,
)


@pytest.mark.parametrize(
    "transcript",
    [
        "Haan theek, nahi rehne do",
        "Chaar nahi yaar, do",
        "Do packet, mera matlab ek packet",
        "Actually teen chahiye",
    ],
)
def test_precheck_forces_corrections_to_clarify(transcript: str) -> None:
    result = forced_clarification(transcript)
    assert result is not None
    assert result.needs_clarification is True


def test_precheck_leaves_plain_exclusion_for_semantic_parser() -> None:
    assert forced_clarification("Namak mat bhejna") is None


@pytest.mark.parametrize("transcript", ["haan", "हाँ जी", "theek hai", "yes"])
def test_short_yes_is_bare_affirmation(transcript: str) -> None:
    assert is_bare_affirmation(transcript) is True


@pytest.mark.parametrize(
    "transcript",
    ["haan 162", "हाँ, 162 रुपये", "haan nahi", "theek, aloo bhejo"],
)
def test_amount_negation_or_edit_is_not_bare_affirmation(transcript: str) -> None:
    assert is_bare_affirmation(transcript) is False


@pytest.mark.parametrize(
    "transcript",
    ["तीन सौ अठहत्तर रुपये", "378", "teen sau athattar", "₹378"],
)
def test_amount_like_retry_is_recognized_without_parsing_value(transcript: str) -> None:
    assert is_confirmation_like_utterance(transcript) is True


@pytest.mark.parametrize(
    "transcript",
    ["हाँ", "दो किलो आलू", "तीन पैकेट बिस्कुट", "अमूल दूध हटा दो"],
)
def test_bare_yes_or_cart_edit_is_not_amount_like(transcript: str) -> None:
    assert is_confirmation_like_utterance(transcript) is False
