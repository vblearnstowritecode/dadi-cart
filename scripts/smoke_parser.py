"""Small live GPT-5.6 check for the Step 1 parser."""

import json

from dotenv import load_dotenv

from dadi_cart.models import ActionType, ParseResult
from dadi_cart.parser import CartParser


def _has_action(
    result: ParseResult,
    action_type: ActionType,
    product_id: str | None = None,
    quantity: int | None = None,
) -> bool:
    return any(
        action.type is action_type
        and (product_id is None or action.product_id == product_id)
        and (quantity is None or action.quantity == quantity)
        for action in result.actions
    )


def main() -> None:
    load_dotenv()
    parser = CartParser()
    cases = (
        (
            "Doodh aur do kilo aloo bhej do",
            lambda result: (
                not result.needs_clarification
                and _has_action(result, ActionType.ADD, "amul_taaza_1l", 1)
                and _has_action(result, ActionType.ADD, "potato_1kg", 2)
            ),
        ),
        (
            "Do Amul doodh, ek litre wale",
            lambda result: result.needs_clarification,
        ),
        (
            "Chaar nahi yaar, do",
            lambda result: result.needs_clarification,
        ),
        (
            "Namak mat bhejna",
            lambda result: (
                not result.needs_clarification
                and _has_action(result, ActionType.REMOVE, "tata_salt_1kg")
            ),
        ),
        (
            "TV band kar do, bahut awaaz aa rahi hai",
            lambda result: result.needs_clarification,
        ),
    )

    failed = 0
    for transcript, expectation in cases:
        try:
            result = parser.parse(transcript)
            passed = expectation(result)
            print(f"{'PASS' if passed else 'FAIL'}: {transcript}")
            print(
                json.dumps(
                    result.model_dump(mode="json"),
                    ensure_ascii=True,
                    indent=2,
                )
            )
        except Exception as exc:  # Keep the smoke run going so every case is visible.
            passed = False
            print(f"FAIL: {transcript}")
            print(f"{type(exc).__name__}: {exc}")
        failed += int(not passed)

    if failed:
        raise SystemExit(f"{failed} live smoke case(s) failed")
    print("All live GPT-5.6 smoke cases passed.")


if __name__ == "__main__":
    main()
