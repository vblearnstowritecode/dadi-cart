"""Deterministic user-facing text for parsed cart actions."""

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.cart_store import CartCancelResult, CartSnapshot
from dadi_cart.models import ActionType, ParseResult
from dadi_cart.order import MockOrderSnapshot
from dadi_cart.quote import ConfirmationOutcome, ConfirmationResult, QuoteSnapshot


def _product_description(product_id: str) -> str:
    item = CATALOG_BY_ID[product_id]
    return f"{item.name}, {item.pack_size}"


def render_cart_interpretation(result: ParseResult) -> str:
    """Render only validated ParseResult objects; never execute an action here."""

    if result.needs_clarification:
        return f"एक बात साफ़ करनी है:\n{result.clarification_question_hi}"

    lines = ["मैंने समझा:"]
    for index, action in enumerate(result.actions, start=1):
        if action.type is ActionType.ADD:
            description = _product_description(action.product_id)
            line = f"{index}. जोड़ें: {description} × {action.quantity}"
        elif action.type is ActionType.REMOVE:
            description = _product_description(action.product_id)
            quantity = f" × {action.quantity}" if action.quantity is not None else ""
            line = f"{index}. हटाएँ: {description}{quantity}"
        elif action.type is ActionType.REPLACE:
            old_description = _product_description(action.product_id)
            new_description = _product_description(action.replacement_product_id)
            quantity = f" × {action.quantity}" if action.quantity is not None else ""
            line = (
                f"{index}. बदलें: {old_description} → "
                f"{new_description}{quantity}"
            )
        elif action.type is ActionType.CONFIRM:
            amount_rupees = action.confirmation_amount_paise / 100
            line = f"{index}. पुष्टि सुनी: ₹{amount_rupees:.2f}"
        elif action.type is ActionType.CANCEL:
            line = f"{index}. ऑर्डर रोकना है"
        elif action.type is ActionType.REPEAT_LAST:
            line = f"{index}. पिछला डेमो ऑर्डर नए कार्ट में दोहराना है"
        else:
            raise ValueError("clarify actions require needs_clarification=true")
        lines.append(line)

    lines.extend(("", "अभी कार्ट सेव नहीं हुआ है।"))
    return "\n".join(lines)


def render_saved_cart(snapshot: CartSnapshot, *, replayed: bool = False) -> str:
    """Render the persisted snapshot, never the model's proposed actions."""

    if replayed:
        lines = [
            "यह संदेश पहले ही लागू हो चुका था—दोबारा नहीं जोड़ा।",
            f"मौजूदा कार्ट · संस्करण {snapshot.version}",
        ]
    else:
        lines = [f"कार्ट सेव हो गया · संस्करण {snapshot.version}"]
    if not snapshot.lines:
        lines.append("कार्ट अभी खाली है।")
    else:
        for index, line in enumerate(snapshot.lines, start=1):
            description = _product_description(line.product_id)
            lines.append(f"{index}. {description} × {line.quantity}")
    lines.extend(("", "अभी कीमत और ऑर्डर की पुष्टि नहीं हुई है।"))
    return "\n".join(lines)


def render_cancel_result(result: CartCancelResult) -> str:
    """Render a persisted cancellation without implying an external cancellation."""

    if result.replayed:
        return (
            f"कार्ट पहले ही रद्द है · संस्करण {result.snapshot.version}\n"
            "कोई असली ऑर्डर या भुगतान नहीं हुआ।"
        )
    lines = [f"कार्ट रद्द हो गया · संस्करण {result.snapshot.version}"]
    if result.mock_order_id is not None:
        lines.append(f"डेमो ऑर्डर DC-{result.mock_order_id:04d} अब MOCK CANCELLED है।")
    lines.extend(
        (
            "पुराना कार्ट और इतिहास ऑडिट के लिए सुरक्षित हैं।",
            "अगला सामान्य सामान अनुरोध नया खाली कार्ट शुरू करेगा।",
            "कोई असली ऑर्डर, भुगतान या बाहरी cancellation नहीं हुआ।",
        )
    )
    return "\n".join(lines)


def _format_rupees(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    return f"₹{rupees}" if remainder == 0 else f"₹{rupees}.{remainder:02d}"


def render_prepared_quote(quote: QuoteSnapshot, *, replayed: bool = False) -> str:
    """Render only the persisted immutable quote snapshot."""

    lines = ["डेमो टेक्स्ट कोट — कोई असली ऑर्डर नहीं हुआ"]
    if replayed:
        lines.append("यह संदेश पहले लागू हो चुका था; कार्ट दोबारा नहीं बदला।")
    lines.append(f"कार्ट संस्करण {quote.cart_version}")
    for index, line in enumerate(quote.lines, start=1):
        lines.append(
            f"{index}. {line.display_name}, {line.pack_size} — "
            f"{line.quantity} × {_format_rupees(line.unit_price_paise)} "
            f"= {_format_rupees(line.line_total_paise)}"
        )
    lines.extend(
        (
            "",
            f"सामान का कुल: {_format_rupees(quote.subtotal_paise)}",
            f"डिलीवरी (मॉक): {_format_rupees(quote.delivery_fee_paise)}",
            f"हैंडलिंग (मॉक): {_format_rupees(quote.handling_fee_paise)}",
            f"COD शुल्क (मॉक): {_format_rupees(quote.cod_fee_paise)}",
            f"सर्ज शुल्क (मॉक): {_format_rupees(quote.surge_fee_paise)}",
            f"देय कुल: {_format_rupees(quote.payable_total_paise)}",
            "भुगतान: मॉक Cash on Delivery",
            "",
            "एआई आवाज़ में यही कोट नीचे भेजा जाएगा। पुष्टि के लिए उसमें बताई कुल राशि बोलिए।",
        )
    )
    return "\n".join(lines)


def render_confirmation_result(result: ConfirmationResult) -> str:
    """Render a deterministic consent outcome without creating an order."""

    if result.outcome is ConfirmationOutcome.ACCEPTED:
        amount = _format_rupees(result.spoken_amount_paise or 0)
        return (
            "डेमो कार्ट की पुष्टि स्वीकार हुई।\n"
            f"कार्ट संस्करण {result.cart_version} · कुल {amount}\n"
            "अभी कोई असली या मॉक ऑर्डर नहीं बनाया गया है।"
        )
    if result.outcome is ConfirmationOutcome.BARE_AFFIRMATION:
        return "सिर्फ हाँ काफी नहीं है। कृपया पढ़कर सुनाई गई कुल राशि बोलिए।"
    if result.outcome is ConfirmationOutcome.UNCLEAR_AMOUNT:
        return (
            "राशि साफ़ नहीं सुन पाई। मौजूदा कोट अभी सक्रिय है; "
            "कृपया कुल राशि फिर से बोलिए।"
        )
    if result.outcome is ConfirmationOutcome.WRONG_TOTAL:
        return "पुष्टि नहीं हुई। बोली गई राशि मौजूदा कोट से मेल नहीं खाती।"
    if result.outcome is ConfirmationOutcome.EXPIRED:
        return "पुष्टि का समय समाप्त हो गया। नया कार्ट कोट सुनना होगा।"
    if result.outcome is ConfirmationOutcome.TOO_EARLY:
        return "पुष्टि स्वीकार नहीं हुई। पहले पूरा कार्ट कोट सुनिए, फिर कुल राशि बोलिए।"
    if result.outcome is ConfirmationOutcome.ALREADY_CONFIRMED:
        return "यह डेमो कार्ट पहले ही पुष्टि हो चुका है। कोई ऑर्डर नहीं बनाया गया।"
    return "अभी पुष्टि के लिए कोई सक्रिय कार्ट कोट नहीं है।"


def render_mock_order_receipt(
    order: MockOrderSnapshot, *, replayed: bool = False
) -> str:
    """Render an immutable mock-order receipt with unavoidable demo disclosure."""

    lines = [
        "MOCK ORDER — कोई असली खरीद नहीं हुई",
        f"डेमो ऑर्डर {order.display_id}",
        f"कार्ट संस्करण {order.cart_version}",
    ]
    if replayed:
        lines.append("यह वही डेमो ऑर्डर है; दूसरा ऑर्डर नहीं बनाया गया।")
    for index, line in enumerate(order.lines, start=1):
        lines.append(
            f"{index}. {line.display_name}, {line.pack_size} — "
            f"{line.quantity} × {_format_rupees(line.unit_price_paise)} "
            f"= {_format_rupees(line.line_total_paise)}"
        )
    lines.extend(
        (
            f"सामान का कुल: {_format_rupees(order.subtotal_paise)}",
            f"डिलीवरी (मॉक): {_format_rupees(order.delivery_fee_paise)}",
            f"हैंडलिंग (मॉक): {_format_rupees(order.handling_fee_paise)}",
            f"COD शुल्क (मॉक): {_format_rupees(order.cod_fee_paise)}",
            f"सर्ज शुल्क (मॉक): {_format_rupees(order.surge_fee_paise)}",
            f"कुल: {_format_rupees(order.payable_total_paise)}",
            "भुगतान: Mock Cash on Delivery",
            "स्थिति: MOCK ORDERED",
            "Zepto, भुगतान या डिलीवरी को कुछ नहीं भेजा गया।",
        )
    )
    return "\n".join(lines)


def render_guardian_fyi(order: MockOrderSnapshot) -> str:
    """Render the second-bot FYI; this is a demo notification, not approval."""

    return "\n".join(
        (
            "[GUARDIAN FYI - DEMO]",
            "Dadi confirmed a mock grocery order.",
            f"Mock order: {order.display_id}",
            f"Cart version: {order.cart_version}",
            f"Items: {sum(line.quantity for line in order.lines)} packs",
            f"Total: {_format_rupees(order.payable_total_paise)}",
            "Payment: Mock Cash on Delivery",
            "NO REAL PURCHASE WAS MADE.",
            "Both roles are simulated on one Telegram account for this demo.",
        )
    )


def render_guardian_cancel_fyi(order: MockOrderSnapshot) -> str:
    """Render a matching second-bot update for a cancelled mock order."""

    return "\n".join(
        (
            "[GUARDIAN UPDATE - DEMO]",
            f"Mock order {order.display_id} was cancelled.",
            f"Total: {_format_rupees(order.payable_total_paise)}",
            "Status: MOCK CANCELLED",
            "NO REAL ORDER OR EXTERNAL CANCELLATION OCCURRED.",
        )
    )
