import asyncio
import logging

from telegram import Update

from scripts.run_bot import SecretRedactionFilter, _run_both


def test_bot_token_is_redacted_from_log_message() -> None:
    token = "123456:secret-token"
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"request https://api.telegram.org/bot{token}/getMe",
        args=(),
        exc_info=None,
    )

    assert SecretRedactionFilter(token).filter(record) is True
    assert token not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()


class FakeUpdater:
    def __init__(self, events: list[str], name: str) -> None:
        self.events = events
        self.name = name
        self.running = False
        self.allowed_updates = None

    async def start_polling(self, **kwargs) -> None:
        self.events.append(f"{self.name}:poll")
        self.allowed_updates = kwargs["allowed_updates"]
        self.running = True

    async def stop(self) -> None:
        self.events.append(f"{self.name}:unpoll")
        self.running = False


class FakeApplication:
    def __init__(self, events: list[str], name: str) -> None:
        self.events = events
        self.name = name
        self.running = False
        self.updater = FakeUpdater(events, name)

    async def initialize(self) -> None:
        self.events.append(f"{self.name}:init")

    async def start(self) -> None:
        self.events.append(f"{self.name}:start")
        self.running = True

    async def stop(self) -> None:
        self.events.append(f"{self.name}:stop")
        self.running = False

    async def shutdown(self) -> None:
        self.events.append(f"{self.name}:shutdown")


def test_mum_and_guardian_tokens_each_get_one_poller_and_clean_shutdown() -> None:
    events: list[str] = []
    mum = FakeApplication(events, "mum")
    guardian = FakeApplication(events, "guardian")

    async def exercise() -> None:
        task = asyncio.create_task(_run_both(mum, guardian))
        while not (mum.running and guardian.running):
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(exercise())

    assert events.count("mum:poll") == 1
    assert events.count("guardian:poll") == 1
    assert events.count("mum:unpoll") == 1
    assert events.count("guardian:unpoll") == 1
    assert mum.updater.allowed_updates == Update.ALL_TYPES
    assert guardian.updater.allowed_updates == [Update.CALLBACK_QUERY]
    assert events[-2:] == ["guardian:shutdown", "mum:shutdown"]
