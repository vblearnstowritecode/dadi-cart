from pathlib import Path
from types import SimpleNamespace

from dadi_cart.speech import SpeechTranscriber


class FakeTranscriptions:
    def __init__(self) -> None:
        self.arguments: dict[str, object] = {}

    def create(self, **kwargs: object) -> object:
        self.arguments = kwargs
        return SimpleNamespace(text="दूध और दो किलो आलू")


def test_transcriber_uses_expected_model_and_prompt(tmp_path: Path) -> None:
    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"fake wav")
    transcriptions = FakeTranscriptions()
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=transcriptions))

    result = SpeechTranscriber(client=client).transcribe(audio_path)

    assert result.text == "दूध और दो किलो आलू"
    assert transcriptions.arguments["model"] == "gpt-4o-transcribe"
    assert transcriptions.arguments["response_format"] == "text"
    assert "Hindi or Hinglish" in str(transcriptions.arguments["prompt"])
