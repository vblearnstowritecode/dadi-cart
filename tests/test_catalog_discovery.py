from dadi_cart.catalog_discovery import (
    CatalogDiscoveryError,
    SwiggyCatalogDiscoveryService,
    narrow_memory_discovery,
    render_catalog_discovery,
)
from dadi_cart.swiggy import (
    SwiggyAddress,
    SwiggyMcpError,
    SwiggyProductVariant,
    SwiggySearchResult,
)
from dadi_cart.tts import build_hindi_catalog_discovery_script

import pytest


class FakeCatalogClient:
    def __init__(self, *, addresses=None, variants=None, fail=False) -> None:
        self.addresses = addresses or (SwiggyAddress(address_id="addr-1", label="Naya Ghar"),)
        self.variants = variants or ()
        self.fail = fail
        self.events: list[str] = []

    def __enter__(self):
        self.events.append("enter")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.events.append("exit")

    def get_addresses(self):
        self.events.append("get_addresses")
        return self.addresses

    def search_products(self, address_id: str, query: str):
        self.events.append(f"search:{address_id}:{query}")
        if self.fail:
            raise SwiggyMcpError("safe test failure")
        return SwiggySearchResult(query=query, variants=self.variants)


def _variant(name, pack, price, stock, suffix):
    return SwiggyProductVariant(
        spin_id=f"spin-{suffix}",
        sku_id=f"sku-{suffix}",
        name=name,
        pack_size=pack,
        price_display=price,
        in_stock=stock,
    )


def test_discovery_returns_three_sanitized_choices_without_cart_calls() -> None:
    client = FakeCatalogClient(
        variants=(
            _variant("Unrelated Cake", "250 g", "Rs 20", True, "irrelevant"),
            _variant("Brown Bread Z", "400 g", "Rs 55", False, "z"),
            _variant("Brown Bread A", "400 g", "Rs 45", True, "a"),
            _variant("Brown Bread A", "400 g", "Rs 45", True, "duplicate"),
            _variant("Brown Bread B", None, None, None, "b"),
            _variant("Brown Bread C", "600 g", "Rs 75", True, "c"),
        )
    )
    service = SwiggyCatalogDiscoveryService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    result = service.discover("brown bread")

    assert client.events == [
        "enter",
        "get_addresses",
        "search:addr-1:brown bread",
        "exit",
    ]
    assert [choice.name for choice in result.choices] == [
        "Brown Bread A",
        "Brown Bread C",
        "Brown Bread B",
    ]
    assert result.choices[0].price_paise == 4500
    assert result.choices[2].in_stock is None
    rendered = render_catalog_discovery(result)
    assert "उपलब्ध" in rendered
    assert "availability साफ़ नहीं" in rendered
    assert "spin-" not in rendered and "sku-" not in rendered and "addr-" not in rendered
    assert "कोई order नहीं हुआ" in rendered
    spoken = build_hindi_catalog_discovery_script(result)
    assert "पैंतालीस रुपये" in spoken
    assert "अभी कोई कार्ट, चेकआउट, भुगतान या ऑर्डर नहीं" in spoken


def test_provider_keyword_noise_is_rejected_instead_of_shown() -> None:
    client = FakeCatalogClient(
        variants=(
            _variant("Vari Brinjal", "250 g", "Rs 19", True, "1"),
            _variant("French Beans", "250 g", "Rs 55", True, "2"),
        )
    )
    service = SwiggyCatalogDiscoveryService(
        address_label="Naya Ghar", client_factory=lambda: client
    )

    with pytest.raises(CatalogDiscoveryError, match="no usable"):
        service.discover("bhindi", ("okra", "ladyfinger"))


def test_memory_narrowing_requires_brand_product_and_exact_single_pack() -> None:
    broad = SwiggyCatalogDiscoveryService(
        address_label="Naya Ghar",
        client_factory=lambda: FakeCatalogClient(
            variants=(
                _variant(
                    "Amul Pasteurised Butter + Milk Bread",
                    "1 Combo",
                    "Rs 127",
                    True,
                    "combo",
                ),
                _variant(
                    "Amul Butter Whole Wheat Bread",
                    "400 g",
                    "Rs 60",
                    True,
                    "bread",
                ),
                _variant(
                    "Amul Butter Chiplets",
                    "320 g",
                    "Rs 200",
                    True,
                    "chiplets",
                ),
                _variant(
                    "Amul Pasteurised Butter",
                    "500 g",
                    "Rs 285",
                    False,
                    "exact-oos",
                ),
            )
        ),
    ).discover("Amul butter 500 g")

    narrowed = narrow_memory_discovery(
        broad,
        product="butter",
        preferred_brand="Amul",
        preferred_pack="500 g",
    )

    assert narrowed.choices == ()


def test_memory_fallback_keeps_pack_and_rejects_multipacks_and_combos() -> None:
    result = narrow_memory_discovery(
        SwiggyCatalogDiscoveryService(
            address_label="Naya Ghar",
            client_factory=lambda: FakeCatalogClient(
                variants=(
                    _variant(
                        "Mother Dairy Salted Butter",
                        "500 g",
                        "Rs 310",
                        True,
                        "single",
                    ),
                    _variant(
                        "Mother Dairy Salted Butter",
                        "500 g x 2",
                        "Rs 620",
                        True,
                        "multi",
                    ),
                    _variant(
                        "Milky Mist Cooking Butter",
                        "200 g",
                        "Rs 154",
                        True,
                        "wrong-pack",
                    ),
                    _variant(
                        "Butter + Bread Combo",
                        "500 g",
                        "Rs 150",
                        True,
                        "combo",
                    ),
                )
            ),
        ).discover("butter 500 g"),
        product="butter",
        preferred_brand=None,
        preferred_pack="500 g",
    )

    assert [(choice.name, choice.pack_size) for choice in result.choices] == [
        ("Mother Dairy Salted Butter", "500 g")
    ]


def test_required_pack_is_applied_before_three_choice_cap() -> None:
    client = FakeCatalogClient(
        variants=(
            _variant("Milky Mist Cooking Butter", "200 g x 3", "Rs 462", True, "1"),
            _variant("Milky Mist Cooking Butter", "200 g", "Rs 154", True, "2"),
            _variant("Milky Mist Cooking Butter", "200 g x 2", "Rs 308", True, "3"),
            _variant("Mother Dairy Salted Butter", "500 g", "Rs 310", True, "4"),
        )
    )

    result = SwiggyCatalogDiscoveryService(
        address_label="Naya Ghar", client_factory=lambda: client
    ).discover("butter 500 g", required_pack="500 g")

    assert [(choice.name, choice.pack_size) for choice in result.choices] == [
        ("Mother Dairy Salted Butter", "500 g")
    ]


def test_discovery_requires_one_exact_saved_address_and_usable_results() -> None:
    duplicate = FakeCatalogClient(
        addresses=(
            SwiggyAddress(address_id="addr-1", label="Naya Ghar"),
            SwiggyAddress(address_id="addr-2", label="Naya Ghar"),
        )
    )
    with pytest.raises(CatalogDiscoveryError, match="uniquely"):
        SwiggyCatalogDiscoveryService(
            address_label="Naya Ghar", client_factory=lambda: duplicate
        ).discover("bread")

    empty = FakeCatalogClient(variants=())
    with pytest.raises(CatalogDiscoveryError, match="no usable"):
        SwiggyCatalogDiscoveryService(
            address_label="Naya Ghar", client_factory=lambda: empty
        ).discover("bread")


def test_discovery_translates_mcp_failure_without_leaking_details() -> None:
    client = FakeCatalogClient(fail=True)
    with pytest.raises(CatalogDiscoveryError, match="failed safely"):
        SwiggyCatalogDiscoveryService(
            address_label="Naya Ghar", client_factory=lambda: client
        ).discover("bread")


def test_brand_neutral_alternates_are_searched_and_deduplicated() -> None:
    class QueryClient(FakeCatalogClient):
        def search_products(self, address_id: str, query: str):
            self.events.append(f"search:{address_id}:{query}")
            by_query = {
                "bhindi": (_variant("Fresh Bhindi", "250 g", "Rs 25", True, "1"),),
                "okra": (_variant("Fresh Bhindi", "250 g", "Rs 25", True, "2"),),
                "ladies finger": (
                    _variant("Ladies Finger", "500 g", "Rs 42", True, "3"),
                ),
            }
            return SwiggySearchResult(query=query, variants=by_query[query])

    client = QueryClient()
    result = SwiggyCatalogDiscoveryService(
        address_label="Naya Ghar", client_factory=lambda: client
    ).discover("bhindi", ("okra", "ladies finger"))

    assert result.queries == ("bhindi", "okra", "ladies finger")
    assert [choice.name for choice in result.choices] == [
        "Fresh Bhindi",
        "Ladies Finger",
    ]
    assert [event for event in client.events if event.startswith("search:")] == [
        "search:addr-1:bhindi",
        "search:addr-1:okra",
        "search:addr-1:ladies finger",
    ]
