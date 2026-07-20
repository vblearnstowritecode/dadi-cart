from dadi_cart.catalog import CATALOG, CATALOG_BY_ID


def test_v0_catalog_has_exactly_five_valid_items() -> None:
    assert len(CATALOG) == 5
    assert len(CATALOG_BY_ID) == 5
    assert all(item.price_paise > 0 for item in CATALOG)
    assert all(item.aliases for item in CATALOG)
