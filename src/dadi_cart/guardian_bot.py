"""Interactive guardian approval bot for high-value live COD carts."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re

from telegram import Bot, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

from dadi_cart.catalog_session import CatalogSessionStore
from dadi_cart.config import Settings
from dadi_cart.live_checkout import (
    LiveCheckoutOutcome,
    LiveCheckoutStore,
    SwiggyLiveCheckoutService,
    render_live_checkout_result,
)
from dadi_cart.preferences import PreferenceStore, render_review


logger = logging.getLogger(__name__)
_CALLBACK = re.compile(r"^ga:(?P<quote_id>[1-9][0-9]*):(?P<decision>[ad])$")


def _is_guardian_allowed(update: Update, allowed_chat_id: int) -> bool:
    query = update.callback_query
    message = query.message if query is not None else None
    user = query.from_user if query is not None else None
    chat = message.chat if message is not None else None
    return (
        query is not None
        and message is not None
        and user is not None
        and chat is not None
        and chat.type == ChatType.PRIVATE
        and chat.id == allowed_chat_id
        and user.id == allowed_chat_id
    )


async def handle_guardian_decision(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    allowed_chat_id = context.bot_data["allowed_chat_id"]
    query = update.callback_query
    if query is None or not _is_guardian_allowed(update, allowed_chat_id):
        if query is not None:
            await query.answer("Not authorized", show_alert=True)
        return
    match = _CALLBACK.fullmatch(query.data or "")
    if match is None or query.message is None:
        await query.answer("Invalid request", show_alert=True)
        return

    quote_id = int(match.group("quote_id"))
    approve = match.group("decision") == "a"
    update_id = getattr(update, "update_id", None)
    message_id = getattr(query.message, "message_id", None)
    if update_id is None or message_id is None:
        await query.answer("Missing approval metadata", show_alert=True)
        return

    await query.answer("Checking the exact cart…" if approve else "Declining…")
    original_text = getattr(query.message, "text", None) or "Guardian request"

    checkout_service: SwiggyLiveCheckoutService = context.bot_data[
        "swiggy_checkout_service"
    ]
    decided_at = datetime.now(timezone.utc)
    try:
        result = await asyncio.to_thread(
            checkout_service.guardian_decide,
            quote_id,
            allowed_chat_id,
            approve=approve,
            decision_update_id=update_id,
            decision_message_id=message_id,
            received_at=decided_at,
        )
    except Exception:
        logger.exception("Guardian decision failed before a safe result was returned")
        await query.edit_message_text(
            original_text
            + "\n\nDecision could not be applied. No automatic retry was made; check Swiggy Orders before trying again."
        )
        return

    if result.outcome in {LiveCheckoutOutcome.ORDERED, LiveCheckoutOutcome.RECONCILED}:
        catalog_session_store: CatalogSessionStore | None = context.bot_data.get(
            "catalog_session_store"
        )
        if catalog_session_store is not None:
            await asyncio.to_thread(
                catalog_session_store.close_session,
                allowed_chat_id,
                reason="order_confirmed",
                closed_at=decided_at,
            )

    rendered = render_live_checkout_result(result)
    await query.edit_message_text(original_text + "\n\n" + rendered)

    if result.outcome is LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED:
        return

    mum_token: str = context.bot_data["mum_bot_token"]
    async with Bot(token=mum_token) as mum_bot:
        await mum_bot.send_message(
            chat_id=allowed_chat_id,
            text="Guardian update:\n\n" + rendered,
        )
        if (
            result.outcome
            in {LiveCheckoutOutcome.ORDERED, LiveCheckoutOutcome.RECONCILED}
            and result.quote is not None
        ):
            preference_store: PreferenceStore = context.bot_data[
                "preference_store"
            ]
            try:
                review = await asyncio.to_thread(
                    preference_store.prepare_review,
                    allowed_chat_id,
                    result.quote,
                )
                if review.delivered_at is None:
                    review_message = await mum_bot.send_message(
                        chat_id=allowed_chat_id,
                        text=render_review(review),
                    )
                    await asyncio.to_thread(
                        preference_store.mark_review_delivered,
                        review.review_id,
                        int(review_message.message_id),
                    )
            except Exception:
                logger.exception("Order persisted but guardian-path memory review failed")


def build_guardian_application(
    settings: Settings,
    *,
    live_checkout_store: LiveCheckoutStore,
    swiggy_checkout_service: SwiggyLiveCheckoutService,
    preference_store: PreferenceStore,
    catalog_session_store: CatalogSessionStore | None = None,
) -> Application:
    application = (
        Application.builder().token(settings.telegram_guardian_bot_token).build()
    )
    application.bot_data["allowed_chat_id"] = settings.telegram_allowed_chat_id
    application.bot_data["mum_bot_token"] = settings.telegram_bot_token
    application.bot_data["live_checkout_store"] = live_checkout_store
    application.bot_data["swiggy_checkout_service"] = swiggy_checkout_service
    application.bot_data["preference_store"] = preference_store
    application.bot_data["catalog_session_store"] = catalog_session_store
    application.add_handler(
        CallbackQueryHandler(handle_guardian_decision, pattern=_CALLBACK)
    )
    return application
