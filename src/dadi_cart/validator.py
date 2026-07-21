"""Deterministic validation for model-produced cart actions."""

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.models import ActionType, CartAction, ParseResult


class UnsafeParseError(ValueError):
    """Raised when a model output is structurally unsafe to execute."""


def _require_known_product(product_id: str | None, field_name: str) -> None:
    if product_id is None:
        raise UnsafeParseError(f"{field_name} is required")
    if product_id not in CATALOG_BY_ID:
        raise UnsafeParseError(f"unknown product: {product_id}")


def _require_safe_quantity(quantity: int | None, *, optional: bool = False) -> None:
    if quantity is None and optional:
        return
    if quantity is None or not 1 <= quantity <= 5:
        raise UnsafeParseError("quantity must be between 1 and 5")


def _reject_product_payload(action: CartAction) -> None:
    if any(
        value is not None
        for value in (
            action.product_id,
            action.replacement_product_id,
            action.quantity,
        )
    ):
        raise UnsafeParseError(f"{action.type.value} cannot contain product fields")


def _validate_action(action: CartAction) -> None:
    if action.type is ActionType.ADD:
        _require_known_product(action.product_id, "product_id")
        _require_safe_quantity(action.quantity)
        if action.replacement_product_id is not None or action.confirmation_amount_paise is not None:
            raise UnsafeParseError("add contains unrelated fields")

    elif action.type is ActionType.REMOVE:
        _require_known_product(action.product_id, "product_id")
        _require_safe_quantity(action.quantity, optional=True)
        if action.replacement_product_id is not None or action.confirmation_amount_paise is not None:
            raise UnsafeParseError("remove contains unrelated fields")

    elif action.type is ActionType.REPLACE:
        _require_known_product(action.product_id, "product_id")
        _require_known_product(action.replacement_product_id, "replacement_product_id")
        if action.product_id == action.replacement_product_id:
            raise UnsafeParseError("replacement must change the product")
        _require_safe_quantity(action.quantity, optional=True)
        if action.confirmation_amount_paise is not None:
            raise UnsafeParseError("replace contains confirmation data")

    elif action.type is ActionType.CONFIRM:
        _reject_product_payload(action)
        if action.confirmation_amount_paise is None or action.confirmation_amount_paise <= 0:
            raise UnsafeParseError("confirmation requires a positive payable total")

    elif action.type is ActionType.CANCEL:
        _reject_product_payload(action)
        if action.confirmation_amount_paise is not None:
            raise UnsafeParseError("cancel cannot contain confirmation data")

    elif action.type is ActionType.REPEAT_LAST:
        _reject_product_payload(action)
        if action.confirmation_amount_paise is not None:
            raise UnsafeParseError("repeat_last cannot contain confirmation data")

    elif action.type is ActionType.CLARIFY:
        if action.product_id is not None:
            _require_known_product(action.product_id, "product_id")
        if action.replacement_product_id is not None:
            _require_known_product(
                action.replacement_product_id, "replacement_product_id"
            )
        _require_safe_quantity(action.quantity, optional=True)
        if action.confirmation_amount_paise is not None:
            raise UnsafeParseError("clarify cannot contain confirmation data")
        if not action.reason:
            raise UnsafeParseError("clarify requires a reason")


def validate_parse_result(result: ParseResult) -> ParseResult:
    """Return a safe result or raise instead of guessing."""

    for action in result.actions:
        _validate_action(action)

    action_types = {action.type for action in result.actions}
    if result.needs_clarification:
        if action_types != {ActionType.CLARIFY}:
            raise UnsafeParseError("clarification cannot include executable actions")
        if not result.clarification_question_hi:
            raise UnsafeParseError("clarification requires a Hindi question")
    else:
        if ActionType.CLARIFY in action_types:
            raise UnsafeParseError("clarify action must set needs_clarification")
        if result.clarification_question_hi is not None:
            raise UnsafeParseError("safe result cannot contain a clarification question")

    terminal_types = action_types & {
        ActionType.CONFIRM,
        ActionType.CANCEL,
        ActionType.REPEAT_LAST,
    }
    if terminal_types and len(result.actions) != 1:
        raise UnsafeParseError(
            "confirm, cancel, or repeat_last must be the only action"
        )

    touched_products: set[str] = set()
    for action in result.actions:
        if action.product_id is None:
            continue
        if action.product_id in touched_products:
            raise UnsafeParseError("one utterance cannot modify a product twice")
        touched_products.add(action.product_id)

    return result
