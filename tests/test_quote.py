import pytest

from dadi_cart.cart_store import CartLine, CartSnapshot
from dadi_cart.quote import QuoteCalculationError, calculate_quote


def test_calculates_exact_current_cart_total_in_integer_paise() -> None:
    cart = CartSnapshot(
        version=1,
        state="draft",
        lines=(
            CartLine(1, "amul_taaza_1l", 1),
            CartLine(2, "potato_1kg", 2),
        ),
    )

    quote = calculate_quote(cart)

    assert [line.line_total_paise for line in quote.lines] == [5700, 8000]
    assert quote.subtotal_paise == 13700
    assert quote.delivery_fee_paise == 2000
    assert quote.handling_fee_paise == 500
    assert quote.cod_fee_paise == 0
    assert quote.surge_fee_paise == 0
    assert quote.payable_total_paise == 16200
    assert quote.payment_method == "MOCK_COD"


def test_empty_cart_cannot_be_quoted() -> None:
    cart = CartSnapshot(version=0, state="draft", lines=())

    with pytest.raises(QuoteCalculationError, match="empty"):
        calculate_quote(cart)
