import pytest

from dadi_cart.models import ActionType, CartAction, ListQueryType, ParseResult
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


def test_one_arbitrary_product_can_be_a_bounded_discovery() -> None:
    result = _result(
        CartAction(
            type=ActionType.DISCOVER,
            search_query="Britannia brown bread 400 g",
            alternate_search_queries=["brown bread", "whole wheat bread"],
        )
    )

    validated = validate_parse_result(result)
    assert validated.actions[0].search_query == "Britannia brown bread 400 g"
    assert validated.actions[0].alternate_search_queries == [
        "brown bread",
        "whole wheat bread",
    ]


def test_accepts_multiple_unambiguous_discoveries() -> None:
    result = _result(
        CartAction(type=ActionType.DISCOVER, search_query="toor dal 2 kg"),
        CartAction(type=ActionType.DISCOVER, search_query="lemon 2 pieces"),
    )

    assert validate_parse_result(result) is result


@pytest.mark.parametrize(
    "query_type",
    [ListQueryType.COUNT, ListQueryType.CONTENTS, ListQueryType.SUMMARY],
)
def test_accepts_general_list_queries(query_type: ListQueryType) -> None:
    result = _result(
        CartAction(type=ActionType.QUERY_LIST, list_query_type=query_type)
    )

    assert validate_parse_result(result) is result


def test_accepts_harmless_spoken_text_on_general_list_query() -> None:
    result = _result(
        CartAction(
            type=ActionType.QUERY_LIST,
            list_query_type=ListQueryType.CONTENTS,
            list_query_text="पूरी लिस्ट में क्या-क्या आइटम्स हैं",
        )
    )
    assert validate_parse_result(result) is result


def test_accepts_explanatory_reason_on_list_query() -> None:
    result = _result(
        CartAction(
            type=ActionType.QUERY_LIST,
            list_query_type=ListQueryType.CONTENTS,
            reason="User asked what is in the pending list",
        )
    )
    assert validate_parse_result(result) is result


def test_item_list_query_requires_bounded_item_text() -> None:
    result = _result(
        CartAction(
            type=ActionType.QUERY_LIST,
            list_query_type=ListQueryType.ITEM_QUANTITY,
            list_query_text="dal",
        )
    )
    assert validate_parse_result(result) is result

    with pytest.raises(UnsafeParseError, match="requires list_query_text"):
        validate_parse_result(
            _result(
                CartAction(
                    type=ActionType.QUERY_LIST,
                    list_query_type=ListQueryType.ITEM_PRESENCE,
                )
            )
        )


@pytest.mark.parametrize(
    "action",
    [
        CartAction(type=ActionType.DISCOVER),
        CartAction(
            type=ActionType.DISCOVER,
            search_query="bread",
            product_id="amul_taaza_1l",
        ),
        CartAction(
            type=ActionType.ADD,
            product_id="amul_taaza_1l",
            quantity=1,
            search_query="bread",
        ),
        CartAction(
            type=ActionType.DISCOVER,
            search_query="bread",
            alternate_search_queries=["BREAD"],
        ),
    ],
)
def test_discovery_payload_cannot_cross_into_cart_actions(action: CartAction) -> None:
    with pytest.raises(UnsafeParseError):
        validate_parse_result(_result(action))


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


def test_accepts_remove_combined_with_catalogue_discovery() -> None:
    result = _result(
        CartAction(type=ActionType.REMOVE, product_id="parle_g_800g", quantity=1),
        CartAction(type=ActionType.DISCOVER, search_query="brown bread 400 g"),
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
