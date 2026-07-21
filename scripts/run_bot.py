"""Run Mum and Guardian Telegram bots with one poller per token."""

import asyncio
import logging
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update

from dadi_cart.config import Settings
from dadi_cart.guardian_bot import build_guardian_application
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


async def _run_both(application, guardian_application=None) -> None:
    applications = [application]
    if guardian_application is not None:
        applications.append(guardian_application)
    try:
        for app in applications:
            await app.initialize()
        for index, app in enumerate(applications):
            if app.updater is None:
                raise RuntimeError("Telegram updater is unavailable")
            await app.updater.start_polling(
                allowed_updates=(
                    Update.ALL_TYPES if index == 0 else [Update.CALLBACK_QUERY]
                ),
                drop_pending_updates=False,
            )
        for app in applications:
            await app.start()
        await asyncio.Event().wait()
    finally:
        for app in reversed(applications):
            if app.updater is not None and app.updater.running:
                await app.updater.stop()
        for app in reversed(applications):
            if app.running:
                await app.stop()
        for app in reversed(applications):
            await app.shutdown()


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
    guardian_application = None
    live_store = application.bot_data.get("live_checkout_store")
    checkout_service = application.bot_data.get("swiggy_checkout_service")
    preference_store = application.bot_data.get("preference_store")
    if live_store is not None and checkout_service is not None:
        guardian_application = build_guardian_application(
            settings,
            live_checkout_store=live_store,
            swiggy_checkout_service=checkout_service,
            preference_store=preference_store,
            catalog_session_store=application.bot_data.get(
                "catalog_session_store"
            ),
        )
    try:
        asyncio.run(_run_both(application, guardian_application))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
