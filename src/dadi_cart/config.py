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


def _optional_bool(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} must be true or false")


@dataclass(frozen=True)
class Settings:
    openai_api_key: str = field(repr=False)
    telegram_bot_token: str = field(repr=False)
    telegram_guardian_bot_token: str = field(repr=False)
    telegram_allowed_chat_id: int
    swiggy_live_preview_enabled: bool = False
    swiggy_address_label: str | None = None
    swiggy_mcp_auth_dir: str | None = field(default=None, repr=False)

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

        preview_enabled = _optional_bool("DADI_CART_SWIGGY_LIVE_PREVIEW")
        address_label = os.environ.get("DADI_CART_SWIGGY_ADDRESS_LABEL", "").strip()
        if preview_enabled and not address_label:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_ADDRESS_LABEL is required when live preview is enabled"
            )
        auth_dir = os.environ.get("DADI_CART_SWIGGY_MCP_AUTH_DIR", "").strip()

        return cls(
            openai_api_key=_required("OPENAI_API_KEY"),
            telegram_bot_token=_required("TELEGRAM_BOT_TOKEN"),
            telegram_guardian_bot_token=_required("TELEGRAM_GUARDIAN_BOT_TOKEN"),
            telegram_allowed_chat_id=chat_id,
            swiggy_live_preview_enabled=preview_enabled,
            swiggy_address_label=address_label or None,
            swiggy_mcp_auth_dir=auth_dir or None,
        )
