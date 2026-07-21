import pytest

from dadi_cart.config import ConfigurationError, Settings


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-telegram")
    monkeypatch.setenv("TELEGRAM_GUARDIAN_BOT_TOKEN", "test-guardian")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "12345")


def test_settings_load_required_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    settings = Settings.from_env()
    assert settings.telegram_allowed_chat_id == 12345
    assert "test-openai" not in repr(settings)
    assert "test-telegram" not in repr(settings)
    assert "test-guardian" not in repr(settings)


def test_settings_reject_invalid_chat_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "not-a-number")
    with pytest.raises(ConfigurationError, match="must be an integer"):
        Settings.from_env()


def test_settings_require_telegram_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(ConfigurationError, match="TELEGRAM_BOT_TOKEN"):
        Settings.from_env()


def test_settings_require_guardian_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    monkeypatch.delenv("TELEGRAM_GUARDIAN_BOT_TOKEN")
    with pytest.raises(ConfigurationError, match="TELEGRAM_GUARDIAN_BOT_TOKEN"):
        Settings.from_env()
