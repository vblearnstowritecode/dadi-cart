"""Pure integer-paise quote calculation for the fixed v0 catalog."""

from dataclasses import dataclass
from enum import Enum

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.cart_store import CartSnapshot


DELIVERY_FEE_PAISE = 2_000
HANDLING_FEE_PAISE = 500
COD_FEE_PAISE = 0
SURGE_FEE_PAISE = 0
PAYMENT_METHOD = "MOCK_COD"


class QuoteCalculationError(ValueError):
    """Raised when a cart cannot safely produce a deterministic quote."""


@dataclass(frozen=True)
class QuoteLine:
    cart_line_id: int
    product_id: str
    display_name: str
    pack_size: str
    quantity: int
    unit_price_paise: int
    line_total_paise: int


@dataclass(frozen=True)
class QuoteDraft:
    cart_version: int
    lines: tuple[QuoteLine, ...]
    subtotal_paise: int
    delivery_fee_paise: int
    handling_fee_paise: int
    cod_fee_paise: int
    surge_fee_paise: int
    payable_total_paise: int
    payment_method: str


@dataclass(frozen=True)
class QuoteSnapshot(QuoteDraft):
    quote_id: int
    status: str
    prepared_at: str
    text_delivered_at: str | None = None
    presented_at: str | None = None
    presented_update_id: int | None = None
    presented_voice_message_id: int | None = None
    spoken_script: str | None = None
    confirmation_expires_at: str | None = None
    confirmed_at: str | None = None
    confirmed_update_id: int | None = None
    confirmed_amount_paise: int | None = None
    invalidated_at: str | None = None


class ConfirmationOutcome(str, Enum):
    ACCEPTED = "accepted"
    BARE_AFFIRMATION = "bare_affirmation"
    UNCLEAR_AMOUNT = "unclear_amount"
    WRONG_TOTAL = "wrong_total"
    EXPIRED = "expired"
    TOO_EARLY = "too_early"
    NO_ACTIVE_QUOTE = "no_active_quote"
    ALREADY_CONFIRMED = "already_confirmed"


@dataclass(frozen=True)
class ConfirmationResult:
    outcome: ConfirmationOutcome
    spoken_amount_paise: int | None
    quote_id: int | None
    cart_version: int | None

    @property
    def accepted(self) -> bool:
        return self.outcome is ConfirmationOutcome.ACCEPTED


def calculate_quote(snapshot: CartSnapshot) -> QuoteDraft:
    """Calculate one complete quote without floats, models, or external calls."""

    if not snapshot.lines:
        raise QuoteCalculationError("cannot quote an empty cart")

    lines: list[QuoteLine] = []
    for cart_line in snapshot.lines:
        item = CATALOG_BY_ID.get(cart_line.product_id)
        if item is None:
            raise QuoteCalculationError(f"unknown product: {cart_line.product_id}")
        if not 1 <= cart_line.quantity <= 5:
            raise QuoteCalculationError("quantity must be between 1 and 5")
        if item.price_paise <= 0:
            raise QuoteCalculationError("unit price must be positive")
        line_total = item.price_paise * cart_line.quantity
        lines.append(
            QuoteLine(
                cart_line_id=cart_line.line_id,
                product_id=cart_line.product_id,
                display_name=item.name,
                pack_size=item.pack_size,
                quantity=cart_line.quantity,
                unit_price_paise=item.price_paise,
                line_total_paise=line_total,
            )
        )

    subtotal = sum(line.line_total_paise for line in lines)
    payable_total = (
        subtotal
        + DELIVERY_FEE_PAISE
        + HANDLING_FEE_PAISE
        + COD_FEE_PAISE
        + SURGE_FEE_PAISE
    )
    if payable_total <= 0:
        raise QuoteCalculationError("payable total must be positive")

    return QuoteDraft(
        cart_version=snapshot.version,
        lines=tuple(lines),
        subtotal_paise=subtotal,
        delivery_fee_paise=DELIVERY_FEE_PAISE,
        handling_fee_paise=HANDLING_FEE_PAISE,
        cod_fee_paise=COD_FEE_PAISE,
        surge_fee_paise=SURGE_FEE_PAISE,
        payable_total_paise=payable_total,
        payment_method=PAYMENT_METHOD,
    )
