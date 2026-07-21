"""The deliberately tiny v0 catalog."""

from dataclasses import asdict, dataclass
import json


@dataclass(frozen=True)
class CatalogItem:
    product_id: str
    name: str
    pack_size: str
    price_paise: int
    aliases: tuple[str, ...]


CATALOG = (
    CatalogItem(
        product_id="amul_taaza_1l",
        name="Amul Taaza milk",
        pack_size="1 litre",
        price_paise=5700,
        aliases=("doodh", "दूध", "milk", "amul doodh", "amul taaza"),
    ),
    CatalogItem(
        product_id="potato_1kg",
        name="Potatoes",
        pack_size="1 kilogram",
        price_paise=4000,
        aliases=("aloo", "आलू", "potato", "potatoes"),
    ),
    CatalogItem(
        product_id="tata_salt_1kg",
        name="Tata Salt",
        pack_size="1 kilogram",
        price_paise=2800,
        aliases=("namak", "नमक", "salt", "tata salt"),
    ),
    CatalogItem(
        product_id="fortune_sunflower_oil_1l",
        name="Fortune REF sunflower oil",
        pack_size="870 grams",
        price_paise=15500,
        aliases=("tel", "तेल", "oil", "fortune oil", "sunflower oil"),
    ),
    CatalogItem(
        product_id="parle_g_800g",
        name="Parle-G biscuits",
        pack_size="800 grams",
        price_paise=9000,
        aliases=(
            "biscuit",
            "biscuits",
            "बिस्कुट",
            "parle g",
            "parle-g",
            "parleji",
            "पारले जी",
            "पारलेजी",
        ),
    ),
)

CATALOG_BY_ID = {item.product_id: item for item in CATALOG}


def catalog_for_prompt() -> str:
    """Return catalog data without exposing executable instructions."""

    rows = [asdict(item) for item in CATALOG]
    return json.dumps(rows, ensure_ascii=False, indent=2)
