import pytest
from types import SimpleNamespace

from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.parser import CartParser
from dadi_cart.precheck import (
    forced_clarification,
    is_bare_affirmation,
    is_confirmation_like_utterance,
    recognized_demo_milk_request,
    recognized_demo_three_item_request,
)


def test_semantic_parser_can_emit_one_brand_neutral_catalogue_discovery() -> None:
    expected = ParseResult(
        actions=[
            CartAction(
                type=ActionType.DISCOVER,
                search_query="bhindi",
                alternate_search_queries=["okra", "ladies finger"],
            )
        ],
        needs_clarification=False,
    )

    class FakeResponses:
        def parse(self, **kwargs):
            assert kwargs["reasoning"] == {"effort": "low"}
            assert kwargs["text_format"] is ParseResult
            assert "Never add an unspoken" in kwargs["instructions"]
            return SimpleNamespace(output_parsed=expected)

    result = CartParser(client=SimpleNamespace(responses=FakeResponses())).parse(
        "भिंडी चाहिए"
    )

    assert result.actions[0].search_query == "bhindi"
    assert result.actions[0].alternate_search_queries == ["okra", "ladies finger"]


def test_semantic_parser_receives_bounded_session_context_with_current_intent() -> None:
    expected = ParseResult(
        actions=[CartAction(type=ActionType.CANCEL)],
        needs_clarification=False,
    )

    class FakeResponses:
        def parse(self, **kwargs):
            assert "SESSION CONTEXT" in kwargs["input"]
            assert "Draft: English Oven Brown Bread 400 g" in kwargs["input"]
            assert "CURRENT UTTERANCE" in kwargs["input"]
            assert kwargs["input"].endswith("रहने दो")
            assert "never repeat an earlier action" in kwargs["instructions"]
            return SimpleNamespace(output_parsed=expected)

    result = CartParser(client=SimpleNamespace(responses=FakeResponses())).parse(
        "रहने दो",
        session_context="Draft: English Oven Brown Bread 400 g",
    )

    assert result.actions[0].type is ActionType.CANCEL


def test_semantic_parser_rejects_unbounded_session_context() -> None:
    with pytest.raises(ValueError, match="session_context is too long"):
        CartParser(client=SimpleNamespace()).parse(
            "दूध चाहिए",
            session_context="x" * 4_001,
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


@pytest.mark.parametrize(
    "transcript",
    [
        "एक लीटर अमूल ताज़ा दूध भेज दो",
        "1 लीटर Amul doodh bhej do",
        "Order one litre Amul milk",
    ],
)
def test_exact_live_demo_milk_request_is_recognized_deterministically(
    transcript: str,
) -> None:
    result = recognized_demo_milk_request(transcript)
    assert result is not None
    assert result.needs_clarification is False
    assert result.actions[0].product_id == "amul_taaza_1l"
    assert result.actions[0].quantity == 1


@pytest.mark.parametrize(
    "transcript",
    [
        "दो लीटर अमूल दूध भेज दो",
        "एक लीटर अमूल दूध मत भेजना",
        "एक लीटर दूध भेज दो",
        "एक लीटर अमूल दूध",
    ],
)
def test_live_demo_precheck_refuses_to_infer_or_override_ambiguity(
    transcript: str,
) -> None:
    assert recognized_demo_milk_request(transcript) is None


def test_exact_live_demo_request_bypasses_variable_model_parsing() -> None:
    class NeverResponses:
        def parse(self, **kwargs):
            raise AssertionError("bounded live request must not call semantic parser")

    class NeverClient:
        responses = NeverResponses()

    result = CartParser(client=NeverClient()).parse(
        "एक लीटर अमूल ताज़ा दूध भेज दो"
    )
    assert result.actions[0].product_id == "amul_taaza_1l"
    assert result.actions[0].quantity == 1


def test_three_item_demo_request_is_never_reduced_to_milk_only() -> None:
    transcript = (
        "एक लीटर अमूल दूध, एक किलो आलू और एक किलो टाटा नमक भेज दो"
    )
    assert recognized_demo_milk_request(transcript) is None
    result = recognized_demo_three_item_request(transcript)
    assert result is not None
    assert [action.product_id for action in result.actions] == [
        "amul_taaza_1l",
        "potato_1kg",
        "tata_salt_1kg",
    ]

    class NeverResponses:
        def parse(self, **kwargs):
            raise AssertionError("exact three-item demo must not call semantic parser")

    class NeverClient:
        responses = NeverResponses()

    parsed = CartParser(client=NeverClient()).parse(transcript)
    assert len(parsed.actions) == 3
