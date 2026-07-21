from pathlib import Path
from types import SimpleNamespace

import pytest

from dadi_cart.quote import QuoteLine, QuoteSnapshot
from dadi_cart.tts import (
    SpeechSynthesisError,
    SpeechSynthesizer,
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
    assert "सामान का कुल 137 रुपये" in script
    assert "मॉक डिलीवरी शुल्क 20 रुपये" in script
    assert "मॉक हैंडलिंग शुल्क 5 रुपये" in script
    assert script.count("कुल देय राशि 162 रुपये") == 2
    assert "पाँच मिनट के अंदर" in script
    assert "सिर्फ हाँ कहना काफी नहीं है" in script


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
