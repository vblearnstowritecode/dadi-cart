"""Outbound-only Telegram notifier for the simulated guardian screen."""

from telegram import Bot


class GuardianNotifier:
    def __init__(self, token: str, chat_id: int) -> None:
        if not token.strip():
            raise ValueError("guardian bot token is required")
        if chat_id <= 0:
            raise ValueError("guardian chat ID must be positive")
        self._token = token
        self._chat_id = chat_id

    async def send(self, text: str) -> int:
        if not text.strip():
            raise ValueError("guardian FYI text is required")
        async with Bot(token=self._token) as bot:
            message = await bot.send_message(chat_id=self._chat_id, text=text)
        return int(message.message_id)
