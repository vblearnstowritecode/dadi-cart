from pathlib import Path
from types import SimpleNamespace

import pytest

from dadi_cart.quote import QuoteLine, QuoteSnapshot
from dadi_cart.swiggy_preview import SwiggyLivePreview, SwiggyLivePreviewItem
from dadi_cart.tts import (
    SpeechSynthesisError,
    SpeechSynthesizer,
    build_hindi_live_preview_script,
    build_hindi_quote_script,
)


def _quote() -> QuoteSnapshot:
    return QuoteSnapshot(
        quote_id=4,
        cart_version=2,
        status="prepared",
        prepared_at="2026-07-20T00:00:00Z",
        lines=(
            QuoteLine(1, "amul_taaza_1l", "ignored live name", "ignored", 1, 5700, 5700),
            QuoteLine(2, "potato_1kg", "ignored live name", "ignored", 2, 4000, 8000),
        ),
        subtotal_paise=13700,
        delivery_fee_paise=2000,
        handling_fee_paise=500,
        cod_fee_paise=0,
        surge_fee_paise=0,
        payable_total_paise=16200,
        payment_method="MOCK_COD",
    )


class FakeStreamingResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None

    def stream_to_file(self, path: Path) -> None:
        path.write_bytes(self.payload)


class FakeSpeechCreate:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.arguments: dict[str, object] = {}

    def create(self, **kwargs):
        self.arguments = kwargs
        return FakeStreamingResponse(self.payload)


def _client(fake_create: FakeSpeechCreate):
    return SimpleNamespace(
        audio=SimpleNamespace(
            speech=SimpleNamespace(
                with_streaming_response=SimpleNamespace(create=fake_create.create)
            )
        )
    )


def test_spoken_script_uses_persisted_quote_amounts_and_disclosures() -> None:
    script = build_hindi_quote_script(_quote())

    assert "ए आई द्वारा बनाई गई आवाज़" in script
    assert "कोई असली ऑर्डर नहीं हुआ" in script
    assert "अमूल ताज़ा दूध, एक लीटर के 1 पैकेट" in script
    assert "आलू, एक किलो के 2 पैकेट" in script
    assert "सामान का कुल एक सौ सैंतीस रुपये" in script
    assert "मॉक डिलीवरी शुल्क बीस रुपये" in script
    assert "मॉक हैंडलिंग शुल्क पाँच रुपये" in script
    assert script.count("कुल देय राशि एक सौ बासठ रुपये") == 2
    assert "पाँच मिनट के अंदर" in script
    assert "सिर्फ हाँ कहना काफी नहीं है" in script


def test_live_preview_speaks_594_in_words_and_repeats_each_digit() -> None:
    preview = SwiggyLivePreview(
        items=(
            SwiggyLivePreviewItem(
                "fortune_sunflower_oil_1l",
                "spin-4",
                "sku-4",
                "Fortune REF Sunflower Oil",
                "870 g",
                3,
                19_400,
                58_200,
            ),
        ),
        bill_lines=(("Handling Fee", 1_200),),
        payable_total_paise=59_400,
        cod_display_name="Pay on delivery",
        cart_cleared=True,
    )

    script = build_hindi_live_preview_script(
        preview,
        address_label="Naya Ghar",
        checkout_enabled=False,
        guardian_dry_run_enabled=True,
    )

    first_digits = script.index("पाँच, नौ, चार")
    first_complete = script.index("पाँच सौ चौरानवे रुपये")
    assert first_digits < first_complete
    assert script.count("पाँच, नौ, चार") == 3
    assert script.count("पाँच सौ चौरानवे रुपये") == 3
    assert "तीन पैकेट" in script
    assert "594" not in script
    assert "534" not in script
    assert "गार्डियन बॉट को approval के लिए भेजे जाएंगे" in script
    assert "गार्डियन की मंज़ूरी के बिना आगे नहीं बढ़ेगा" in script
    assert "कैश ऑन डिलीवरी से ऑर्डर करो, बोलिए" in script
    assert "मॉक confirmation और गार्डियन approval का ड्राई रन" in script


def test_synthesizer_requests_gpt_tts_opus_and_writes_ogg(tmp_path) -> None:
    fake_create = FakeSpeechCreate(b"OggSvalid-opus")
    output = tmp_path / "quote.ogg"

    SpeechSynthesizer(client=_client(fake_create)).synthesize("नमस्ते", output)

    assert output.read_bytes() == b"OggSvalid-opus"
    assert fake_create.arguments["model"] == "gpt-4o-mini-tts"
    assert fake_create.arguments["voice"] == "marin"
    assert fake_create.arguments["response_format"] == "opus"
    assert fake_create.arguments["input"] == "नमस्ते"
    assert "exactly as written" in str(fake_create.arguments["instructions"])


@pytest.mark.parametrize("payload", [b"", b"not-an-ogg"])
def test_synthesizer_rejects_empty_or_invalid_audio(tmp_path, payload: bytes) -> None:
    fake_create = FakeSpeechCreate(payload)

    with pytest.raises(SpeechSynthesisError):
        SpeechSynthesizer(client=_client(fake_create)).synthesize(
            "नमस्ते", tmp_path / "quote.ogg"
        )
