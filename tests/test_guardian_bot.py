import asyncio
from datetime import datetime
from types import SimpleNamespace

from dadi_cart.config import Settings
from dadi_cart.guardian_bot import (
    _is_guardian_allowed,
    build_guardian_application,
    handle_guardian_decision,
)
from dadi_cart.live_checkout import (
    LiveCheckoutOutcome,
    LiveCheckoutResult,
    LiveCheckoutStore,
    LiveConsentOutcome,
    SwiggyLiveCheckoutService,
)
from dadi_cart.preferences import PreferenceStore


class FakeQuery:
    def __init__(self, *, user_id: int = 12345, chat_id: int = 12345) -> None:
        self.data = "ga:7:a"
        self.from_user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(
            message_id=2001,
            text="Approval request",
            chat=SimpleNamespace(id=chat_id, type="private"),
        )
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[str] = []

    async def answer(self, text: str, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str) -> None:
        self.edits.append(text)


class FakeCheckoutService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def guardian_decide(self, quote_id: int, owner_chat_id: int, **kwargs):
        self.calls.append(
            {"quote_id": quote_id, "owner_chat_id": owner_chat_id, **kwargs}
        )
        return LiveCheckoutResult(
            LiveCheckoutOutcome.CHECKOUT_DISABLED,
            None,
            LiveConsentOutcome.ACCEPTED,
        )


class FakeCatalogSessionStore:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def close_session(self, owner_chat_id: int, **kwargs) -> bool:
        self.calls.append({"owner_chat_id": owner_chat_id, **kwargs})
        return True


class FakeMumBot:
    sent: list[tuple[int, str]] = []

    def __init__(self, token: str) -> None:
        assert token == "mum-token"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def send_message(self, *, chat_id: int, text: str):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=3001)


def _update(query: FakeQuery, *, update_id: int = 88):
    return SimpleNamespace(callback_query=query, update_id=update_id)


def test_guardian_callback_requires_exact_private_chat_and_user() -> None:
    assert _is_guardian_allowed(_update(FakeQuery()), 12345)
    assert not _is_guardian_allowed(_update(FakeQuery(user_id=99)), 12345)
    assert not _is_guardian_allowed(_update(FakeQuery(chat_id=99)), 12345)


def test_valid_guardian_callback_is_quote_bound_and_notifies_mum(
    monkeypatch,
) -> None:
    query = FakeQuery()
    service = FakeCheckoutService()
    FakeMumBot.sent = []
    monkeypatch.setattr("dadi_cart.guardian_bot.Bot", FakeMumBot)
    context = SimpleNamespace(
        bot_data={
            "allowed_chat_id": 12345,
            "mum_bot_token": "mum-token",
            "swiggy_checkout_service": service,
            "preference_store": object(),
        }
    )

    asyncio.run(handle_guardian_decision(_update(query), context))

    assert len(service.calls) == 1
    assert service.calls[0]["quote_id"] == 7
    assert service.calls[0]["owner_chat_id"] == 12345
    assert service.calls[0]["approve"] is True
    assert service.calls[0]["decision_update_id"] == 88
    assert service.calls[0]["decision_message_id"] == 2001
    assert isinstance(service.calls[0]["received_at"], datetime)
    assert service.calls[0]["received_at"].tzinfo is not None
    assert "checkout switch बंद है" in query.edits[-1]
    assert FakeMumBot.sent and FakeMumBot.sent[0][0] == 12345


def test_unauthorized_guardian_callback_never_reaches_service() -> None:
    query = FakeQuery(user_id=99)
    service = FakeCheckoutService()
    context = SimpleNamespace(
        bot_data={
            "allowed_chat_id": 12345,
            "swiggy_checkout_service": service,
        }
    )

    asyncio.run(handle_guardian_decision(_update(query), context))

    assert service.calls == []
    assert query.answers == [("Not authorized", True)]


def test_guardian_confirmed_order_closes_mum_shopping_session(monkeypatch) -> None:
    class OrderedCheckoutService(FakeCheckoutService):
        def guardian_decide(self, quote_id: int, owner_chat_id: int, **kwargs):
            self.calls.append(
                {"quote_id": quote_id, "owner_chat_id": owner_chat_id, **kwargs}
            )
            return LiveCheckoutResult(
                LiveCheckoutOutcome.ORDERED,
                None,
                LiveConsentOutcome.ACCEPTED,
                order_ids=("order-1",),
                provider_message="Order placed",
            )

    query = FakeQuery()
    service = OrderedCheckoutService()
    session_store = FakeCatalogSessionStore()
    FakeMumBot.sent = []
    monkeypatch.setattr("dadi_cart.guardian_bot.Bot", FakeMumBot)
    context = SimpleNamespace(
        bot_data={
            "allowed_chat_id": 12345,
            "mum_bot_token": "mum-token",
            "swiggy_checkout_service": service,
            "preference_store": object(),
            "catalog_session_store": session_store,
        }
    )

    asyncio.run(handle_guardian_decision(_update(query), context))

    assert len(session_store.calls) == 1
    assert session_store.calls[0]["owner_chat_id"] == 12345
    assert session_store.calls[0]["reason"] == "order_confirmed"


def test_guardian_application_uses_separate_token_and_callback_handler(tmp_path) -> None:
    settings = Settings(
        openai_api_key="openai-test",
        telegram_bot_token="123456:mum-token",
        telegram_guardian_bot_token="654321:guardian-token",
        telegram_allowed_chat_id=12345,
    )
    store = LiveCheckoutStore(tmp_path / "cart.db")
    service = SwiggyLiveCheckoutService(
        store, address_label="Naya Ghar", checkout_enabled=False
    )
    preferences = PreferenceStore(tmp_path / "cart.db")

    application = build_guardian_application(
        settings,
        live_checkout_store=store,
        swiggy_checkout_service=service,
        preference_store=preferences,
    )

    assert application.bot.token == "654321:guardian-token"
    assert application.bot_data["swiggy_checkout_service"] is service
    assert len(application.handlers[0]) == 1
