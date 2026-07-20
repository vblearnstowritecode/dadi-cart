from pathlib import Path
import subprocess

import pytest

from dadi_cart.audio import AudioConversionError, convert_telegram_voice_to_wav


def test_conversion_uses_fixed_safe_ffmpeg_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "input.ogg"
    destination = tmp_path / "output.wav"
    source.write_bytes(b"fake ogg")
    captured: list[str] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        captured.extend(command)
        destination.write_bytes(b"fake wav")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    convert_telegram_voice_to_wav(source, destination)

    assert captured[0] == "ffmpeg"
    assert captured[captured.index("-ac") + 1] == "1"
    assert captured[captured.index("-ar") + 1] == "16000"
    assert destination.is_file()


def test_conversion_rejects_missing_source(tmp_path: Path) -> None:
    with pytest.raises(AudioConversionError, match="does not exist"):
        convert_telegram_voice_to_wav(
            tmp_path / "missing.ogg", tmp_path / "output.wav"
        )
