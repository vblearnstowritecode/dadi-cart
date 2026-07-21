"""Temporary live Swiggy preview with mandatory cart cleanup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
import re

from dadi_cart.swiggy import (
    SwiggyCartRequestItem,
    SwiggyCartSnapshot,
    SwiggyInstamartClient,
    SwiggyMcpError,
    SwiggyProductVariant,
    SWIGGY_USUALS,
)


class SwiggyPreviewError(RuntimeError):
    """Raised when a safe temporary live preview cannot be completed."""

    def __init__(self, message: str, *, cleanup_uncertain: bool = False) -> None:
        super().__init__(message)
        self.cleanup_uncertain = cleanup_uncertain


@dataclass(frozen=True)
class SwiggyLivePreviewItem:
    product_id: str
    spin_id: str
    sku_id: str
    display_name: str
    pack_size: str
    quantity: int
    unit_price_paise: int
    line_total_paise: int


@dataclass(frozen=True)
class SwiggyLivePreview:
    items: tuple[SwiggyLivePreviewItem, ...]
    bill_lines: tuple[tuple[str, int], ...]
    payable_total_paise: int
    cod_display_name: str
    cart_cleared: bool


@dataclass(frozen=True)
class SwiggyExactPreviewRequest:
    """One exact SKU already selected during the current catalogue session."""

    product_id: str
    spin_id: str
    sku_id: str
    display_name: str
    pack_size: str
    quantity: int


ClientFactory = Callable[[], SwiggyInstamartClient]


class SwiggyLivePreviewService:
    """Build, inspect, and always clear up to five approved live Swiggy usuals."""

    _SUPPORTED_PRODUCT_IDS = frozenset(
        {
            "amul_taaza_1l",
            "potato_1kg",
            "tata_salt_1kg",
            "fortune_sunflower_oil_1l",
            "parle_g_800g",
        }
    )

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
        return self.prepare_many_and_clear(((product_id, quantity),))

    def prepare_many_and_clear(
        self, requests: tuple[tuple[str, int], ...]
    ) -> SwiggyLivePreview:
        product_ids = [product_id for product_id, _ in requests]
        quantities_valid = all(
            not isinstance(quantity, bool)
            and isinstance(quantity, int)
            and 1 <= quantity <= 5
            for _, quantity in requests
        )
        if (
            not 1 <= len(requests) <= 5
            or len(set(product_ids)) != len(product_ids)
            or not quantities_valid
            or sum(quantity for _, quantity in requests) > 5
            or any(product_id not in self._SUPPORTED_PRODUCT_IDS for product_id in product_ids)
        ):
            raise SwiggyPreviewError(
                "Only unique approved five-item menu usuals are enabled for live preview"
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

                variants = tuple(
                    client.resolve_usual(address.address_id, product_id)
                    for product_id, _ in requests
                )
                if len({(variant.spin_id, variant.sku_id) for variant in variants}) != len(
                    variants
                ):
                    raise SwiggyPreviewError(
                        "Approved usuals resolved to duplicate Swiggy SKUs"
                    )
                try:
                    cart = client.replace_cart(
                        address.address_id,
                        tuple(
                            SwiggyCartRequestItem(
                                spin_id=variant.spin_id,
                                sku_id=variant.sku_id,
                                quantity=quantity,
                            )
                            for variant, (_, quantity) in zip(variants, requests)
                        ),
                    )
                    preview_items = self._validated_preview_items(
                        cart, requests, variants
                    )
                    payment_options = client.get_payment_options(
                        address_id=address.address_id,
                        cart_total_paise=cart.total_paise,
                    )
                    if not payment_options.cod_available:
                        raise SwiggyPreviewError(
                            "Cash on Delivery is unavailable for the current Swiggy cart"
                        )
                    if not any(
                        code.casefold() in {"cash", "cod", "cash on delivery"}
                        for code in payment_options.enabled_codes
                    ):
                        raise SwiggyPreviewError(
                            "Cash on Delivery has no enabled Cash payment code"
                        )

                    preview = SwiggyLivePreview(
                        items=preview_items,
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

    def prepare_exact_many_and_clear(
        self, requests: tuple[SwiggyExactPreviewRequest, ...]
    ) -> SwiggyLivePreview:
        """Preview exact current-session SKUs, then always clear the provider cart."""

        if (
            not 1 <= len(requests) <= 5
            or len({(item.spin_id, item.sku_id) for item in requests}) != len(requests)
            or len({item.product_id for item in requests}) != len(requests)
            or any(
                not 1 <= item.quantity <= 5
                or not item.product_id.strip()
                or not item.display_name.strip()
                or not item.pack_size.strip()
                for item in requests
            )
            or sum(item.quantity for item in requests) > 20
        ):
            raise SwiggyPreviewError("Current-session exact preview request is invalid")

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
                try:
                    cart = client.replace_cart(
                        address.address_id,
                        tuple(
                            SwiggyCartRequestItem(
                                spin_id=item.spin_id,
                                sku_id=item.sku_id,
                                quantity=item.quantity,
                            )
                            for item in requests
                        ),
                    )
                    preview_items = self._validated_exact_preview_items(cart, requests)
                    payment_options = client.get_payment_options(
                        address_id=address.address_id,
                        cart_total_paise=cart.total_paise,
                    )
                    cash_enabled = any(
                        code.casefold() in {"cash", "cod", "cash on delivery"}
                        for code in payment_options.enabled_codes
                    )
                    if not payment_options.cod_available or not cash_enabled:
                        raise SwiggyPreviewError(
                            "Cash on Delivery is unavailable for the current Swiggy cart"
                        )
                    preview = SwiggyLivePreview(
                        items=preview_items,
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
    def _validated_exact_preview_items(
        cart: SwiggyCartSnapshot,
        requests: tuple[SwiggyExactPreviewRequest, ...],
    ) -> tuple[SwiggyLivePreviewItem, ...]:
        if (
            cart.is_empty
            or cart.item_count != sum(item.quantity for item in requests)
            or len(cart.items) != len(requests)
        ):
            raise SwiggyPreviewError("Swiggy cart did not match the current list")
        preview_items: list[SwiggyLivePreviewItem] = []
        used_indexes: set[int] = set()
        for request in requests:
            expected = _normalize_words(request.display_name)
            matches = [
                (index, item)
                for index, item in enumerate(cart.items)
                if index not in used_indexes
                and _matches_expected_name(expected, _normalize_words(item.name))
                and item.quantity == request.quantity
            ]
            if len(matches) != 1:
                raise SwiggyPreviewError(
                    "Swiggy cart contained an unexpected current-session item"
                )
            index, item = matches[0]
            used_indexes.add(index)
            if item.line_total_paise != item.unit_price_paise * item.quantity:
                raise SwiggyPreviewError("Swiggy cart item arithmetic was inconsistent")
            preview_items.append(
                SwiggyLivePreviewItem(
                    product_id=request.product_id,
                    spin_id=request.spin_id,
                    sku_id=request.sku_id,
                    display_name=item.name,
                    pack_size=item.pack_size or request.pack_size,
                    quantity=item.quantity,
                    unit_price_paise=item.unit_price_paise,
                    line_total_paise=item.line_total_paise,
                )
            )
        return tuple(preview_items)

    @staticmethod
    def _validated_preview_items(
        cart: SwiggyCartSnapshot,
        requests: tuple[tuple[str, int], ...],
        variants: tuple[SwiggyProductVariant, ...],
    ) -> tuple[SwiggyLivePreviewItem, ...]:
        expected_quantity = sum(quantity for _, quantity in requests)
        if (
            cart.is_empty
            or cart.item_count != expected_quantity
            or len(cart.items) != len(requests)
            or len(variants) != len(requests)
        ):
            raise SwiggyPreviewError("Swiggy cart did not match the requested items")
        preview_items: list[SwiggyLivePreviewItem] = []
        used_indexes: set[int] = set()
        for (product_id, quantity), variant in zip(requests, variants):
            usual = SWIGGY_USUALS[product_id]
            matches = [
                (index, item)
                for index, item in enumerate(cart.items)
                if index not in used_indexes
                and _matches_expected_name(
                    usual.exact_normalized_name, _normalize_words(item.name)
                )
            ]
            if len(matches) != 1:
                raise SwiggyPreviewError("Swiggy cart contained an unexpected item")
            index, item = matches[0]
            used_indexes.add(index)
            if item.quantity != quantity:
                raise SwiggyPreviewError(
                    "Swiggy cart contained an unexpected quantity"
                )
            if item.line_total_paise != item.unit_price_paise * item.quantity:
                raise SwiggyPreviewError(
                    "Swiggy cart item arithmetic was inconsistent"
                )
            preview_items.append(
                SwiggyLivePreviewItem(
                    product_id=product_id,
                    spin_id=variant.spin_id,
                    sku_id=variant.sku_id,
                    display_name=item.name,
                    pack_size=variant.pack_size or "usual pack",
                    quantity=item.quantity,
                    unit_price_paise=item.unit_price_paise,
                    line_total_paise=item.line_total_paise,
                )
            )
        return tuple(preview_items)


def _format_rupees(paise: int) -> str:
    rupees, remainder = divmod(abs(paise), 100)
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{rupees}" if remainder == 0 else f"{sign}₹{rupees}.{remainder:02d}"


def render_live_swiggy_preview(
    preview: SwiggyLivePreview,
    *,
    address_label: str | None = None,
    checkout_enabled: bool = False,
) -> str:
    """Render a temporary live preview that cannot be mistaken for an order."""

    if not preview.cart_cleared:
        raise ValueError("Only a cleared temporary cart may be rendered")
    lines = [
        "LIVE SWIGGY PREVIEW — अभी कोई ऑर्डर नहीं हुआ",
    ]
    lines.extend(
        (
            f"{index}. {item.display_name}, {item.pack_size} — "
            f"{item.quantity} × {_format_rupees(item.unit_price_paise)} "
            f"= {_format_rupees(item.line_total_paise)}"
        )
        for index, item in enumerate(preview.items, start=1)
    )
    lines.append("")
    lines.extend(
        f"{label}: {_format_rupees(amount_paise)}"
        for label, amount_paise in preview.bill_lines
    )
    lines.extend(
        (
            f"देय कुल: {_format_rupees(preview.payable_total_paise)}",
            f"भुगतान: {preview.cod_display_name} उपलब्ध है",
            *(
                (f"डिलीवरी: saved Swiggy address ‘{address_label}’",)
                if address_label
                else ()
            ),
            "",
            "यह अस्थायी Swiggy cart जाँच के बाद साफ कर दिया गया है।",
            (
                "पाँच मिनट में पुष्टि के लिए कुल राशि के साथ साफ़ कहिए: "
                f"‘{_format_rupees(preview.payable_total_paise)}, COD से ऑर्डर करो’।"
            ),
            (
                "यह स्पष्ट पुष्टि live COD checkout शुरू कर सकती है।"
                if checkout_enabled
                else "अभी live checkout switch बंद है—पुष्टि सेव होगी, असली ऑर्डर नहीं होगा।"
            ),
        )
    )
    return "\n".join(lines)


def _normalize_words(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _matches_expected_name(expected: str, actual: str) -> bool:
    if actual == expected:
        return True
    if not actual.startswith(expected + " "):
        return False
    suffix = actual[len(expected) :].strip()
    return suffix in {
        "1 l",
        "1 ltr",
        "1000 ml",
        "1 kg",
        "1000 g",
        "1000 gm",
        "1000 grams",
        "870 g",
        "870 gm",
        "870 grams",
        "800 g",
        "800 gm",
        "800 grams",
    }
