import json
import subprocess

import pytest

from dadi_cart.zepto import (
    INSPECTOR_PACKAGE,
    MCP_REMOTE_PACKAGE,
    ZEPTO_MCP_URL,
    ZeptoCatalogClient,
    ZeptoCatalogError,
)


def _product(**overrides: object) -> dict[str, object]:
    product: dict[str, object] = {
        "id": "product-1",
        "productVariantId": "variant-1",
        "storeProductId": "store-product-1",
        "name": "Amul Taaza Homogenised Toned Milk",
        "packSize": "1 pack (1 L)",
        "price": 7700,
        "mrp": 7900,
        "availableQuantity": 10,
        "description": "untrusted field that must not enter the model",
    }
    product.update(overrides)
    return product


def _response(products: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "content": [{"type": "text", "text": "ignored when structured"}],
            "structuredContent": {
                "query": "Amul Taaza Milk 1L",
                "products": products,
                "totalCount": len(products),
            },
        }
    )


def test_search_uses_fixed_read_only_tool_and_validates_output() -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=_response([_product()]), stderr="")

    result = ZeptoCatalogClient(runner=runner, npx_command="npx-test").search_products(
        "  Amul   Taaza Milk 1L  "
    )

    assert result.query == "Amul Taaza Milk 1L"
    assert result.products[0].price_paise == 7700
    assert result.products[0].pack_size == "1 pack (1 L)"
    assert not hasattr(result.products[0], "description")

    command, kwargs = calls[0]
    assert command[:3] == ["npx-test", "-y", INSPECTOR_PACKAGE]
    assert MCP_REMOTE_PACKAGE in command
    assert ZEPTO_MCP_URL in command
    assert command[command.index("--tool-name") + 1] == "search_products"
    assert "query=Amul Taaza Milk 1L" in command
    assert kwargs["check"] is False
    assert kwargs["capture_output"] is True
    assert "shell" not in kwargs


def test_invalid_products_are_discarded_but_valid_products_survive() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=_response([_product(id=""), _product(id="valid-product")]),
            stderr="",
        )

    result = ZeptoCatalogClient(runner=runner).search_products("milk")
    assert [product.product_id for product in result.products] == ["valid-product"]


def test_all_invalid_products_fail_closed() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=_response([_product(price=None), _product(packSize=None)]),
            stderr="",
        )

    with pytest.raises(ZeptoCatalogError, match="none passed validation"):
        ZeptoCatalogClient(runner=runner).search_products("milk")


def test_plain_text_json_fallback_is_supported() -> None:
    payload = {
        "query": "milk",
        "products": [_product()],
        "totalCount": 1,
    }

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        stdout = json.dumps(
            {"content": [{"type": "text", "text": json.dumps(payload)}]}
        )
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    result = ZeptoCatalogClient(runner=runner).search_products("milk")
    assert len(result.products) == 1


def test_server_error_is_reduced_to_safe_known_message() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        stdout = json.dumps(
            {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Error: Store not selected. Internal ID secret-123",
                    }
                ],
            }
        )
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    with pytest.raises(ZeptoCatalogError, match="Zepto store is not selected") as caught:
        ZeptoCatalogClient(runner=runner).search_products("milk")
    assert "secret-123" not in str(caught.value)


def test_subprocess_failure_does_not_echo_stderr() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 1, stdout="", stderr="sensitive OAuth callback and token"
        )

    with pytest.raises(ZeptoCatalogError, match="exited unsuccessfully") as caught:
        ZeptoCatalogClient(runner=runner).search_products("milk")
    assert "token" not in str(caught.value)


def test_subprocess_timeout_fails_safely_without_echoing_output() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            command, 60, output="partial account data", stderr="sensitive token"
        )

    with pytest.raises(ZeptoCatalogError, match="could not run") as caught:
        ZeptoCatalogClient(runner=runner).search_products("milk")
    assert "account data" not in str(caught.value)
    assert "token" not in str(caught.value)


@pytest.mark.parametrize("query", ["", "   ", "milk\norder", "x" * 121])
def test_unsafe_queries_are_rejected_before_subprocess(query: str) -> None:
    called = False

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    with pytest.raises((TypeError, ValueError)):
        ZeptoCatalogClient(runner=runner).search_products(query)
    assert called is False


def test_page_number_is_bounded() -> None:
    client = ZeptoCatalogClient()
    with pytest.raises(ValueError, match="page_number"):
        client.search_products("milk", page_number=21)


def test_approved_usual_resolves_exact_name_pack_and_stock() -> None:
    products = [
        _product(id="500ml", packSize="1 pack (500 ml)", price=3000),
        _product(id="1l", packSize="1 pack (1 L)", price=7700),
        _product(id="200ml", packSize="1 pack (200 ml)", price=1700),
        _product(id="honey", name="Anveshan Raw Honey", packSize="1 pc (1 L)"),
    ]

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 0, stdout=_response(products), stderr=""
        )

    product = ZeptoCatalogClient(runner=runner).resolve_usual("amul_taaza_1l")
    assert product.product_id == "1l"
    assert product.price_paise == 7700


def test_usual_resolution_fails_when_exact_pack_is_out_of_stock() -> None:
    products = [_product(packSize="1 pack (1 L)", availableQuantity=0)]

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 0, stdout=_response(products), stderr=""
        )

    with pytest.raises(ZeptoCatalogError, match="exactly one in-stock"):
        ZeptoCatalogClient(runner=runner).resolve_usual("amul_taaza_1l")


def test_usual_resolution_fails_on_multiple_exact_matches() -> None:
    products = [
        _product(id="first", packSize="1 pack (1 L)"),
        _product(id="second", packSize="1000 ml"),
    ]

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 0, stdout=_response(products), stderr=""
        )

    with pytest.raises(ZeptoCatalogError, match="exactly one in-stock"):
        ZeptoCatalogClient(runner=runner).resolve_usual("amul_taaza_1l")


def test_unapproved_usual_never_reaches_zepto() -> None:
    called = False

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    with pytest.raises(ZeptoCatalogError, match="no approved live Zepto mapping"):
        ZeptoCatalogClient(runner=runner).resolve_usual("potato_1kg")
    assert called is False
