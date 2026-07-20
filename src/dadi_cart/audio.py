"""Audio conversion kept separate from Telegram and OpenAI code."""

from pathlib import Path
import subprocess


class AudioConversionError(RuntimeError):
    """Raised when a Telegram voice note cannot be converted safely."""


def convert_telegram_voice_to_wav(
    source: Path,
    destination: Path,
    *,
    ffmpeg_command: str = "ffmpeg",
) -> None:
    """Convert Telegram OGG/Opus audio to mono 16 kHz WAV for STT."""

    if not source.is_file():
        raise AudioConversionError("source audio file does not exist")

    command = [
        ffmpeg_command,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-ac",
        "1",
        "-ar",
        "16000",
        str(destination),
    ]
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioConversionError("ffmpeg could not convert the voice note") from exc

    if completed.returncode != 0 or not destination.is_file():
        raise AudioConversionError("ffmpeg produced no WAV file")
