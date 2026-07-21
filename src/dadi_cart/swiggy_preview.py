"""Temporary live Swiggy preview with mandatory cart cleanup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from dadi_cart.swiggy import (
    SwiggyCartRequestItem,
    SwiggyCartSnapshot,
    SwiggyInstamartClient,
    SwiggyMcpError,
)


class SwiggyPreviewError(RuntimeError):
    """Raised when a safe temporary live preview cannot be completed."""

    def __init__(self, message: str, *, cleanup_uncertain: bool = False) -> None:
        super().__init__(message)
        self.cleanup_uncertain = cleanup_uncertain


@dataclass(frozen=True)
class SwiggyLivePreview:
    product_id: str
    display_name: str
    pack_size: str
    quantity: int
    unit_price_paise: int
    line_total_paise: int
    bill_lines: tuple[tuple[str, int], ...]
    payable_total_paise: int
    cod_display_name: str
    cart_cleared: bool


ClientFactory = Callable[[], SwiggyInstamartClient]


class SwiggyLivePreviewService:
    """Build, inspect, and always clear one approved live Swiggy cart."""

    _SUPPORTED_PRODUCT_ID = "amul_taaza_1l"

    def __init__(
        self,
        *,
        address_label: str,
        auth_dir: Path | str | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        normalized_label = " ".join(address_label.split())
        if not normalized_label or len(normalized_label) > 100:
            raise ValueError("address_label is invalid")
        self._address_label = normalized_label
        self._client_factory = client_factory or (
            lambda: SwiggyInstamartClient(auth_dir=auth_dir)
        )

    def prepare_and_clear(
        self, product_id: str, quantity: int
    ) -> SwiggyLivePreview:
        if product_id != self._SUPPORTED_PRODUCT_ID or quantity != 1:
            raise SwiggyPreviewError(
                "Only one approved Amul Taaza 1 L pack is enabled for live preview"
            )

        preview: SwiggyLivePreview | None = None
        try:
            with self._client_factory() as client:
                addresses = [
                    address
                    for address in client.get_addresses()
                    if address.label == self._address_label
                ]
                if len(addresses) != 1:
                    raise SwiggyPreviewError(
                        "Saved Swiggy address label did not resolve uniquely"
                    )
                address = addresses[0]
                initial_cart = client.get_cart()
                if not initial_cart.is_empty or initial_cart.item_count != 0:
                    raise SwiggyPreviewError(
                        "Swiggy cart is not empty; live preview was not started"
                    )

                variant = client.resolve_usual(address.address_id, product_id)
                try:
                    cart = client.replace_cart(
                        address.address_id,
                        (
                            SwiggyCartRequestItem(
                                spin_id=variant.spin_id,
                                sku_id=variant.sku_id,
                                quantity=quantity,
                            ),
                        ),
                    )
                    self._validate_exact_cart(cart, quantity)
                    payment_options = client.get_payment_options(
                        address_id=address.address_id,
                        cart_total_paise=cart.total_paise,
                    )
                    if not payment_options.cod_available:
                        raise SwiggyPreviewError(
                            "Cash on Delivery is unavailable for the current Swiggy cart"
                        )

                    item = cart.items[0]
                    preview = SwiggyLivePreview(
                        product_id=product_id,
                        display_name=item.name,
                        pack_size=variant.pack_size or "1 litre",
                        quantity=item.quantity,
                        unit_price_paise=item.unit_price_paise,
                        line_total_paise=item.line_total_paise,
                        bill_lines=tuple(
                            (line.label, line.amount_paise) for line in cart.fees
                        ),
                        payable_total_paise=cart.total_paise,
                        cod_display_name=(
                            payment_options.cod_display_name or "Cash on Delivery"
                        ),
                        cart_cleared=False,
                    )
                finally:
                    try:
                        cleared = client.clear_cart()
                    except SwiggyMcpError as exc:
                        raise SwiggyPreviewError(
                            "Swiggy cart cleanup could not be verified",
                            cleanup_uncertain=True,
                        ) from exc
                    if not cleared.is_empty or cleared.item_count != 0:
                        raise SwiggyPreviewError(
                            "Swiggy cart cleanup could not be verified",
                            cleanup_uncertain=True,
                        )
        except SwiggyPreviewError:
            raise
        except SwiggyMcpError as exc:
            raise SwiggyPreviewError("Swiggy live preview failed safely") from exc

        if preview is None:
            raise SwiggyPreviewError("Swiggy live preview produced no result")
        return replace(preview, cart_cleared=True)

    @staticmethod
    def _validate_exact_cart(cart: SwiggyCartSnapshot, quantity: int) -> None:
        if cart.is_empty or cart.item_count != quantity or len(cart.items) != 1:
            raise SwiggyPreviewError("Swiggy cart did not match the requested item")
        item = cart.items[0]
        normalized_name = " ".join(item.name.lower().split())
        if "amul taaza toned milk" not in normalized_name:
            raise SwiggyPreviewError("Swiggy cart contained an unexpected item")
        if item.quantity != quantity:
            raise SwiggyPreviewError("Swiggy cart contained an unexpected quantity")
        if item.line_total_paise != item.unit_price_paise * item.quantity:
            raise SwiggyPreviewError("Swiggy cart item arithmetic was inconsistent")


def _format_rupees(paise: int) -> str:
    rupees, remainder = divmod(abs(paise), 100)
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{rupees}" if remainder == 0 else f"{sign}₹{rupees}.{remainder:02d}"


def render_live_swiggy_preview(preview: SwiggyLivePreview) -> str:
    """Render a temporary live preview that cannot be mistaken for an order."""

    if not preview.cart_cleared:
        raise ValueError("Only a cleared temporary cart may be rendered")
    lines = [
        "LIVE SWIGGY PREVIEW — अभी कोई ऑर्डर नहीं हुआ",
        (
            f"1. {preview.display_name}, {preview.pack_size} — "
            f"{preview.quantity} × {_format_rupees(preview.unit_price_paise)} "
            f"= {_format_rupees(preview.line_total_paise)}"
        ),
        "",
    ]
    lines.extend(
        f"{label}: {_format_rupees(amount_paise)}"
        for label, amount_paise in preview.bill_lines
    )
    lines.extend(
        (
            f"देय कुल: {_format_rupees(preview.payable_total_paise)}",
            f"भुगतान: {preview.cod_display_name} उपलब्ध है",
            "",
            "यह अस्थायी Swiggy cart जाँच के बाद साफ कर दिया गया है।",
            "अभी पुष्टि स्वीकार नहीं होगी और checkout जुड़ा नहीं है।",
        )
    )
    return "\n".join(lines)
