"""Environment-backed configuration with no secret values in repr output."""

from dataclasses import dataclass, field
import os


class ConfigurationError(ValueError):
    """Raised when required runtime configuration is missing or invalid."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} is required")
    return value


@dataclass(frozen=True)
class Settings:
    openai_api_key: str = field(repr=False)
    telegram_bot_token: str = field(repr=False)
    telegram_guardian_bot_token: str = field(repr=False)
    telegram_allowed_chat_id: int

    @classmethod
    def from_env(cls) -> "Settings":
        raw_chat_id = _required("TELEGRAM_ALLOWED_CHAT_ID")
        try:
            chat_id = int(raw_chat_id)
        except ValueError as exc:
            raise ConfigurationError(
                "TELEGRAM_ALLOWED_CHAT_ID must be an integer"
            ) from exc
        if chat_id <= 0:
            raise ConfigurationError("TELEGRAM_ALLOWED_CHAT_ID must be positive")

        return cls(
            openai_api_key=_required("OPENAI_API_KEY"),
            telegram_bot_token=_required("TELEGRAM_BOT_TOKEN"),
            telegram_guardian_bot_token=_required("TELEGRAM_GUARDIAN_BOT_TOKEN"),
            telegram_allowed_chat_id=chat_id,
        )
