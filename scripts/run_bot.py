"""Run Dadi-Cart locally with Telegram long polling."""

import logging
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update

from dadi_cart.config import Settings
from dadi_cart.telegram_bot import build_application


class SecretRedactionFilter(logging.Filter):
    def __init__(self, *secrets: str) -> None:
        super().__init__()
        self._secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = message
        for secret in self._secrets:
            redacted = redacted.replace(secret, "[REDACTED]")
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(*secrets: str) -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=logging.INFO,
    )
    redaction_filter = SecretRedactionFilter(*secrets)
    for handler in logging.getLogger().handlers:
        handler.addFilter(redaction_filter)

    # Routine HTTP request logs contain the Telegram token in request URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    load_dotenv(dotenv_path=project_root / ".env")
    settings = Settings.from_env()

    configure_logging(
        settings.telegram_bot_token,
        settings.telegram_guardian_bot_token,
    )
    application = build_application(
        settings, database_path=project_root / ".runtime" / "dadi_cart.db"
    )
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
