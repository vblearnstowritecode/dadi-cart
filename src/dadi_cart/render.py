"""Deterministic user-facing text for parsed cart actions."""

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.cart_store import CartSnapshot
from dadi_cart.models import ActionType, ParseResult
from dadi_cart.quote import QuoteSnapshot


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
            "एआई आवाज़ में यही कोट नीचे भेजा जाएगा। पुष्टि अभी काम नहीं करती।",
        )
    )
    return "\n".join(lines)
