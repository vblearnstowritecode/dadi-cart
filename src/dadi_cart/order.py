"""Immutable mock-order records created only from confirmed quote snapshots."""

from dataclasses import dataclass


@dataclass(frozen=True)
class MockOrderLine:
    product_id: str
    display_name: str
    pack_size: str
    quantity: int
    unit_price_paise: int
    line_total_paise: int


@dataclass(frozen=True)
class MockOrderSnapshot:
    order_id: int
    quote_id: int
    cart_version: int
    status: str
    lines: tuple[MockOrderLine, ...]
    subtotal_paise: int
    delivery_fee_paise: int
    handling_fee_paise: int
    cod_fee_paise: int
    surge_fee_paise: int
    payable_total_paise: int
    payment_method: str
    confirmed_update_id: int
    confirmed_amount_paise: int
    created_at: str
    cancelled_at: str | None = None
    user_receipt_delivered_at: str | None = None
    user_receipt_message_id: int | None = None
    guardian_fyi_delivered_at: str | None = None
    guardian_fyi_message_id: int | None = None
    guardian_cancel_delivered_at: str | None = None
    guardian_cancel_message_id: int | None = None

    @property
    def display_id(self) -> str:
        return f"DC-{self.order_id:04d}"


@dataclass(frozen=True)
class MockOrderResult:
    order: MockOrderSnapshot
    replayed: bool = False
