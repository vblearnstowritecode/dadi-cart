import pytest

from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.validator import UnsafeParseError, validate_parse_result


def _result(*actions: CartAction) -> ParseResult:
    return ParseResult(
        actions=list(actions),
        needs_clarification=False,
        clarification_question_hi=None,
    )


def test_accepts_two_known_additions() -> None:
    result = _result(
        CartAction(type=ActionType.ADD, product_id="amul_taaza_1l", quantity=1),
        CartAction(type=ActionType.ADD, product_id="potato_1kg", quantity=2),
    )
    assert validate_parse_result(result) is result


def test_rejects_unknown_product() -> None:
    result = _result(
        CartAction(type=ActionType.ADD, product_id="invented_product", quantity=1)
    )
    with pytest.raises(UnsafeParseError, match="unknown product"):
        validate_parse_result(result)


@pytest.mark.parametrize("quantity", [0, 6, None])
def test_rejects_unsafe_add_quantity(quantity: int | None) -> None:
    result = _result(
        CartAction(type=ActionType.ADD, product_id="potato_1kg", quantity=quantity)
    )
    with pytest.raises(UnsafeParseError, match="quantity"):
        validate_parse_result(result)


def test_rejects_executable_action_during_clarification() -> None:
    result = ParseResult(
        actions=[
            CartAction(type=ActionType.CLARIFY, reason="ambiguous quantity"),
            CartAction(type=ActionType.ADD, product_id="potato_1kg", quantity=2),
        ],
        needs_clarification=True,
        clarification_question_hi="कितने पैकेट चाहिए?",
    )
    with pytest.raises(UnsafeParseError, match="clarification cannot include"):
        validate_parse_result(result)


def test_allows_clarification_to_reference_a_known_product() -> None:
    result = ParseResult(
        actions=[
            CartAction(
                type=ActionType.CLARIFY,
                product_id="amul_taaza_1l",
                quantity=2,
                reason="pack size is ambiguous",
            )
        ],
        needs_clarification=True,
        clarification_question_hi="एक लीटर के दो पैकेट चाहिए?",
    )
    assert validate_parse_result(result) is result


def test_rejects_bare_confirmation() -> None:
    result = _result(CartAction(type=ActionType.CONFIRM))
    with pytest.raises(UnsafeParseError, match="positive payable total"):
        validate_parse_result(result)


def test_accepts_total_specific_confirmation() -> None:
    result = _result(
        CartAction(type=ActionType.CONFIRM, confirmation_amount_paise=22000)
    )
    assert validate_parse_result(result) is result


def test_rejects_confirm_mixed_with_cart_action() -> None:
    result = _result(
        CartAction(type=ActionType.CONFIRM, confirmation_amount_paise=22000),
        CartAction(type=ActionType.ADD, product_id="potato_1kg", quantity=1),
    )
    with pytest.raises(UnsafeParseError, match="only action"):
        validate_parse_result(result)


def test_accepts_remove_without_quantity() -> None:
    result = _result(
        CartAction(type=ActionType.REMOVE, product_id="tata_salt_1kg")
    )
    assert validate_parse_result(result) is result


@pytest.mark.parametrize("action_type", [ActionType.CANCEL, ActionType.REPEAT_LAST])
def test_accepts_payload_free_session_action(action_type: ActionType) -> None:
    result = _result(CartAction(type=action_type))
    assert validate_parse_result(result) is result


@pytest.mark.parametrize("action_type", [ActionType.CANCEL, ActionType.REPEAT_LAST])
def test_rejects_session_action_with_product_payload(action_type: ActionType) -> None:
    result = _result(
        CartAction(type=action_type, product_id="potato_1kg", quantity=1)
    )
    with pytest.raises(UnsafeParseError, match="cannot contain product fields"):
        validate_parse_result(result)
