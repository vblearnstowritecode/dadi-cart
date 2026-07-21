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
    swiggy_catalog_discovery_enabled: bool = False
    swiggy_live_checkout_enabled: bool = False
    guardian_approval_dry_run_enabled: bool = False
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
        catalog_discovery_enabled = _optional_bool(
            "DADI_CART_SWIGGY_CATALOG_DISCOVERY"
        )
        checkout_enabled = _optional_bool("DADI_CART_SWIGGY_LIVE_CHECKOUT")
        guardian_dry_run = _optional_bool("DADI_CART_GUARDIAN_APPROVAL_DRY_RUN")
        address_label = os.environ.get("DADI_CART_SWIGGY_ADDRESS_LABEL", "").strip()
        if preview_enabled and not address_label:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_ADDRESS_LABEL is required when live preview is enabled"
            )
        if catalog_discovery_enabled and not preview_enabled:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_LIVE_PREVIEW must be enabled before catalogue discovery"
            )
        auth_dir = os.environ.get("DADI_CART_SWIGGY_MCP_AUTH_DIR", "").strip()
        if catalog_discovery_enabled and not auth_dir:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_MCP_AUTH_DIR is required when catalogue discovery is enabled"
            )
        if checkout_enabled and not preview_enabled:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_LIVE_PREVIEW must be enabled before live checkout"
            )
        if checkout_enabled and not auth_dir:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_MCP_AUTH_DIR is required when live checkout is enabled"
            )
        if guardian_dry_run and not preview_enabled:
            raise ConfigurationError(
                "DADI_CART_SWIGGY_LIVE_PREVIEW must be enabled before Guardian dry run"
            )
        if guardian_dry_run and checkout_enabled:
            raise ConfigurationError(
                "DADI_CART_GUARDIAN_APPROVAL_DRY_RUN requires live checkout to stay disabled"
            )

        mum_token = _required("TELEGRAM_BOT_TOKEN")
        guardian_token = _required("TELEGRAM_GUARDIAN_BOT_TOKEN")
        if mum_token == guardian_token:
            raise ConfigurationError("Mum and Guardian Telegram bot tokens must differ")

        return cls(
            openai_api_key=_required("OPENAI_API_KEY"),
            telegram_bot_token=mum_token,
            telegram_guardian_bot_token=guardian_token,
            telegram_allowed_chat_id=chat_id,
            swiggy_live_preview_enabled=preview_enabled,
            swiggy_catalog_discovery_enabled=catalog_discovery_enabled,
            swiggy_live_checkout_enabled=checkout_enabled,
            guardian_approval_dry_run_enabled=guardian_dry_run,
            swiggy_address_label=address_label or None,
            swiggy_mcp_auth_dir=auth_dir or None,
        )
