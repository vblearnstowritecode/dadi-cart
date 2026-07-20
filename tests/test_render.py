from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.cart_store import CartLine, CartSnapshot
from dadi_cart.render import render_cart_interpretation, render_saved_cart
from dadi_cart.quote import QuoteLine, QuoteSnapshot
from dadi_cart.render import render_prepared_quote


def test_renders_two_additions_without_claiming_the_cart_was_saved() -> None:
    result = ParseResult(
        actions=[
            CartAction(
                type=ActionType.ADD,
                product_id="amul_taaza_1l",
                quantity=1,
            ),
            CartAction(
                type=ActionType.ADD,
                product_id="potato_1kg",
                quantity=2,
            ),
        ],
        needs_clarification=False,
    )

    rendered = render_cart_interpretation(result)

    assert "Amul Taaza milk, 1 litre × 1" in rendered
    assert "Potatoes, 1 kilogram × 2" in rendered
    assert "अभी कार्ट सेव नहीं हुआ है" in rendered


def test_renders_only_the_clarification_question_when_unsafe() -> None:
    result = ParseResult(
        actions=[
            CartAction(
                type=ActionType.CLARIFY,
                product_id="amul_taaza_1l",
                reason="pack size is ambiguous",
            )
        ],
        needs_clarification=True,
        clarification_question_hi="एक लीटर के दो पैकेट चाहिए?",
    )

    rendered = render_cart_interpretation(result)

    assert rendered == "एक बात साफ़ करनी है:\nएक लीटर के दो पैकेट चाहिए?"
    assert "जोड़ें" not in rendered


def test_renders_negative_request_as_removal() -> None:
    result = ParseResult(
        actions=[
            CartAction(type=ActionType.REMOVE, product_id="tata_salt_1kg")
        ],
        needs_clarification=False,
    )

    assert "हटाएँ: Tata Salt" in render_cart_interpretation(result)


def test_renders_only_the_persisted_cart_as_saved() -> None:
    snapshot = CartSnapshot(
        version=3,
        state="draft",
        lines=(CartLine(9, "parle_g_800g", 2),),
    )

    rendered = render_saved_cart(snapshot)

    assert "कार्ट सेव हो गया · संस्करण 3" in rendered
    assert "Parle-G biscuits, 800 grams × 2" in rendered
    assert "कीमत और ऑर्डर की पुष्टि नहीं हुई" in rendered


def test_replayed_update_is_labeled_without_claiming_a_second_save() -> None:
    snapshot = CartSnapshot(version=4, state="draft", lines=())

    rendered = render_saved_cart(snapshot, replayed=True)

    assert "पहले ही लागू हो चुका था" in rendered
    assert "दोबारा नहीं जोड़ा" in rendered
    assert "मौजूदा कार्ट · संस्करण 4" in rendered
    assert "कार्ट सेव हो गया" not in rendered


def test_prepared_quote_render_is_exact_and_not_consent_ready() -> None:
    quote = QuoteSnapshot(
        quote_id=7,
        cart_version=1,
        status="prepared",
        prepared_at="2026-07-20T00:00:00Z",
        lines=(
            QuoteLine(1, "amul_taaza_1l", "Amul Taaza milk", "1 litre", 1, 5700, 5700),
            QuoteLine(2, "potato_1kg", "Potatoes", "1 kilogram", 2, 4000, 8000),
        ),
        subtotal_paise=13700,
        delivery_fee_paise=2000,
        handling_fee_paise=500,
        cod_fee_paise=0,
        surge_fee_paise=0,
        payable_total_paise=16200,
        payment_method="MOCK_COD",
    )

    rendered = render_prepared_quote(quote)

    assert "Amul Taaza milk, 1 litre — 1 × ₹57 = ₹57" in rendered
    assert "Potatoes, 1 kilogram — 2 × ₹40 = ₹80" in rendered
    assert "सामान का कुल: ₹137" in rendered
    assert "डिलीवरी (मॉक): ₹20" in rendered
    assert "हैंडलिंग (मॉक): ₹5" in rendered
    assert "COD शुल्क (मॉक): ₹0" in rendered
    assert "सर्ज शुल्क (मॉक): ₹0" in rendered
    assert "देय कुल: ₹162" in rendered
    assert "कोई असली ऑर्डर नहीं हुआ" in rendered
    assert "एआई आवाज़ में यही कोट" in rendered
    assert "पुष्टि अभी काम नहीं करती" in rendered
