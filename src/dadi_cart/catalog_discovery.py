"""Read-only, bounded Swiggy catalogue discovery for one spoken product."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
from collections.abc import Callable

from dadi_cart.swiggy import SwiggyCatalogClient, SwiggyMcpError


class CatalogDiscoveryError(RuntimeError):
    """Raised when live catalogue choices cannot be obtained safely."""


@dataclass(frozen=True)
class CatalogDiscoveryChoice:
    spin_id: str
    sku_id: str
    name: str
    pack_size: str | None
    price_display: str | None
    price_paise: int | None
    in_stock: bool | None


@dataclass(frozen=True)
class CatalogDiscoveryResult:
    queries: tuple[str, ...]
    choices: tuple[CatalogDiscoveryChoice, ...]


def narrow_memory_discovery(
    result: CatalogDiscoveryResult,
    *,
    product: str,
    preferred_brand: str | None,
    preferred_pack: str | None,
    available_only: bool = True,
    limit: int = 2,
) -> CatalogDiscoveryResult:
    """Require a memory candidate to match product, brand, and exact single pack."""

    if not 1 <= limit <= 3:
        raise ValueError("memory discovery limit must be between one and three")
    product_tokens = set(_meaningful_tokens(product))
    brand_tokens = set(_meaningful_tokens(preferred_brand or ""))
    expected_pack = _canonical_pack(preferred_pack)
    if preferred_pack is not None and expected_pack is None:
        return CatalogDiscoveryResult(queries=result.queries, choices=())
    choices: list[CatalogDiscoveryChoice] = []
    for choice in result.choices:
        name_tokens = set(_word_tokens(choice.name))
        if product_tokens and not product_tokens.issubset(name_tokens):
            continue
        if brand_tokens and not brand_tokens.issubset(name_tokens):
            continue
        if expected_pack is not None and _canonical_pack(choice.pack_size) != expected_pack:
            continue
        if _looks_like_combo(choice.name, choice.pack_size):
            continue
        if available_only and choice.in_stock is not True:
            continue
        choices.append(choice)
        if len(choices) == limit:
            break
    return CatalogDiscoveryResult(queries=result.queries, choices=tuple(choices))


ClientFactory = Callable[[], SwiggyCatalogClient]


class SwiggyCatalogDiscoveryService:
    """Search one arbitrary item without exposing any cart or checkout method."""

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
            lambda: SwiggyCatalogClient(auth_dir=auth_dir)
        )

    def discover(
        self,
        query: str,
        alternate_queries: tuple[str, ...] = (),
        *,
        required_pack: str | None = None,
    ) -> CatalogDiscoveryResult:
        queries = (query, *alternate_queries)
        if not 1 <= len(queries) <= 3:
            raise ValueError("catalogue discovery requires one to three queries")
        required_pack_key = _canonical_pack(required_pack)
        if required_pack is not None and required_pack_key is None:
            raise CatalogDiscoveryError("Remembered pack format is not supported safely")
        try:
            with self._client_factory() as client:
                addresses = tuple(
                    address
                    for address in client.get_addresses()
                    if address.label == self._address_label
                )
                if len(addresses) != 1:
                    raise CatalogDiscoveryError(
                        "Saved Swiggy address label did not resolve uniquely"
                    )
                variants = []
                successful_queries: list[str] = []
                for candidate_query in queries:
                    try:
                        result = client.search_products(
                            addresses[0].address_id, candidate_query
                        )
                    except SwiggyMcpError:
                        continue
                    successful_queries.append(result.query)
                    variants.extend(result.variants)
                if not successful_queries:
                    raise CatalogDiscoveryError("Live Swiggy search failed safely")
        except CatalogDiscoveryError:
            raise
        except (SwiggyMcpError, ValueError) as exc:
            raise CatalogDiscoveryError("Live Swiggy search failed safely") from exc

        choices: list[CatalogDiscoveryChoice] = []
        seen: set[tuple[str, str]] = set()
        ranked = sorted(
            enumerate(variants),
            key=lambda pair: (
                0 if pair[1].in_stock is True else 1 if pair[1].in_stock is None else 2,
                pair[0],
            ),
        )
        for _, variant in ranked:
            if required_pack is not None and (
                _canonical_pack(variant.pack_size) != required_pack_key
                or _looks_like_combo(variant.name, variant.pack_size)
            ):
                continue
            if not _matches_any_query(
                variant.name, variant.pack_size, tuple(successful_queries)
            ):
                continue
            display_key = (
                " ".join(variant.name.casefold().split()),
                " ".join((variant.pack_size or "").casefold().split()),
            )
            if display_key in seen:
                continue
            seen.add(display_key)
            choices.append(
                CatalogDiscoveryChoice(
                    spin_id=variant.spin_id,
                    sku_id=variant.sku_id,
                    name=variant.name,
                    pack_size=variant.pack_size,
                    price_display=variant.price_display,
                    price_paise=_price_to_paise(variant.price_display),
                    in_stock=variant.in_stock,
                )
            )
            if len(choices) == 3:
                break
        if not choices:
            raise CatalogDiscoveryError("Swiggy returned no usable catalogue choices")
        return CatalogDiscoveryResult(
            queries=tuple(successful_queries), choices=tuple(choices)
        )


def render_catalog_discovery(result: CatalogDiscoveryResult) -> str:
    lines = [
        "Swiggy पर ये विकल्प मिले:",
        f"मैंने खोजा: {', '.join(result.queries)}",
    ]
    for index, choice in enumerate(result.choices, start=1):
        pack = choice.pack_size or "pack size नहीं मिला"
        price = choice.price_display or "price नहीं मिला"
        availability = (
            "उपलब्ध"
            if choice.in_stock is True
            else "अभी stock में नहीं"
            if choice.in_stock is False
            else "availability साफ़ नहीं"
        )
        lines.append(
            f"{index}. {choice.name} · {pack} · {price} · {availability}"
        )
    lines.extend(
        (
            "",
            "कौन-सा चाहिए? बस उसका नंबर, brand या pack बोलिए।",
            "अभी यह केवल आपकी shopping list है; कोई order नहीं हुआ।",
        )
    )
    return "\n".join(lines)


def _price_to_paise(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.search(r"(?:rs\.?|₹)?\s*([0-9]+(?:\.[0-9]{1,2})?)", value, re.I)
    if match is None:
        return None
    try:
        amount = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if amount < 0 or amount > Decimal("100000"):
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


_QUERY_NOISE = frozenset(
    {
        "g",
        "gm",
        "grams",
        "kg",
        "ml",
        "l",
        "ltr",
        "litre",
        "liter",
        "pack",
        "packet",
        "piece",
        "pieces",
    }
)


def _matches_any_query(
    name: str, pack_size: str | None, queries: tuple[str, ...]
) -> bool:
    display_tokens = set(_word_tokens(f"{name} {pack_size or ''}"))
    display_compact = "".join(_word_tokens(f"{name} {pack_size or ''}"))
    for query in queries:
        query_tokens = tuple(
            token
            for token in _word_tokens(query)
            if not token.isdigit() and token not in _QUERY_NOISE and len(token) >= 3
        )
        if not query_tokens:
            continue
        if all(token in display_tokens for token in query_tokens):
            return True
        query_compact = "".join(query_tokens)
        if len(query_compact) >= 4 and query_compact in display_compact:
            return True
    return False


def _meaningful_tokens(value: str) -> tuple[str, ...]:
    return tuple(
        token
        for token in _word_tokens(value)
        if not token.isdigit() and token not in _QUERY_NOISE and len(token) >= 3
    )


def _canonical_pack(value: str | None) -> tuple[str, Decimal, Decimal] | None:
    if value is None:
        return None
    normalized = " ".join(value.casefold().replace("×", "x").split())
    count_match = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)\s*(?:pieces?|pcs?)",
        normalized,
    )
    if count_match is not None:
        return ("count", Decimal(count_match.group(1)), Decimal(1))
    multi_match = re.fullmatch(
        r"([0-9]+)\s*x\s*([0-9]+(?:\.[0-9]+)?)\s*"
        r"(g|gm|gram|grams|kg|ml|l|ltr|litre|liter)",
        normalized,
    )
    reverse_multi_match = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)\s*"
        r"(g|gm|gram|grams|kg|ml|l|ltr|litre|liter)\s*x\s*([0-9]+)",
        normalized,
    )
    if multi_match is not None:
        count = Decimal(multi_match.group(1))
        amount = Decimal(multi_match.group(2))
        unit = multi_match.group(3)
        kind, base_amount, _ = _base_pack(unit, amount)
        return (kind, base_amount, count)
    if reverse_multi_match is not None:
        amount = Decimal(reverse_multi_match.group(1))
        unit = reverse_multi_match.group(2)
        count = Decimal(reverse_multi_match.group(3))
        kind, base_amount, _ = _base_pack(unit, amount)
        return (kind, base_amount, count)
    single_match = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)\s*(g|gm|gram|grams|kg|ml|l|ltr|litre|liter)",
        normalized,
    )
    if single_match is None:
        return None
    return _base_pack(single_match.group(2), Decimal(single_match.group(1)))


def _base_pack(unit: str, amount: Decimal) -> tuple[str, Decimal, Decimal]:
    if unit in {"g", "gm", "gram", "grams"}:
        return ("mass_g", amount, Decimal(1))
    if unit == "kg":
        return ("mass_g", amount * Decimal(1000), Decimal(1))
    if unit == "ml":
        return ("volume_ml", amount, Decimal(1))
    return ("volume_ml", amount * Decimal(1000), Decimal(1))


def _looks_like_combo(name: str, pack_size: str | None) -> bool:
    normalized = f" {name.casefold()} {pack_size or ''} "
    return (
        "+" in normalized
        or re.search(r"\b(combo|bundle|assorted|with)\b", normalized) is not None
    )


def _word_tokens(value: str) -> tuple[str, ...]:
    return tuple(
        _stem_token(token)
        for token in re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE)
    )


def _stem_token(token: str) -> str:
    if token.endswith("ies") and len(token) > 4:
        return f"{token[:-3]}y"
    if token.endswith("s") and len(token) > 3:
        return token[:-1]
    return token
