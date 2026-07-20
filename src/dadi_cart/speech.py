"""OpenAI speech-to-text adapter."""

from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from openai import OpenAI


_TRANSCRIPTION_PROMPT = (
    "This is a short Hindi or Hinglish grocery voice note. Preserve the spoken "
    "language and accurately transcribe product names, quantities, units, "
    "negations, and corrections. Likely terms include doodh, aloo, namak, tel, "
    "biscuit, Amul Taaza, Tata Salt, Fortune, and Parle-G."
)


class TranscriptionError(RuntimeError):
    """Raised when STT returns no usable transcript."""


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    elapsed_seconds: float


class SpeechTranscriber:
    def __init__(
        self,
        client: OpenAI | None = None,
        *,
        api_key: str | None = None,
        model: str = "gpt-4o-transcribe",
    ) -> None:
        self._client = client or OpenAI(api_key=api_key)
        self._model = model

    def transcribe(self, audio_path: Path) -> TranscriptionResult:
        started = perf_counter()
        with audio_path.open("rb") as audio_file:
            response = self._client.audio.transcriptions.create(
                model=self._model,
                file=audio_file,
                response_format="text",
                prompt=_TRANSCRIPTION_PROMPT,
            )

        text = response if isinstance(response, str) else response.text
        text = text.strip()
        if not text:
            raise TranscriptionError("speech-to-text returned an empty transcript")
        return TranscriptionResult(
            text=text,
            elapsed_seconds=perf_counter() - started,
        )
