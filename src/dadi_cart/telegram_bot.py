"""Telegram voice-in slice for Dadi-Cart v0."""

import asyncio
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from dadi_cart.audio import convert_telegram_voice_to_wav
from dadi_cart.catalog_discovery import (
    CatalogDiscoveryChoice,
    CatalogDiscoveryError,
    SwiggyCatalogDiscoveryService,
    narrow_memory_discovery,
    render_catalog_discovery,
)
from dadi_cart.catalog_session import (
    CatalogDraftRemoval,
    CatalogEditResult,
    CatalogExactAddition,
    CatalogSelection,
    CatalogSessionError,
    CatalogSessionStore,
    parse_catalog_choice_ordinal,
)
from dadi_cart.cart_store import CartEditRejected, CartStore
from dadi_cart.config import Settings
from dadi_cart.guardian import GuardianNotifier
from dadi_cart.live_checkout import (
    LiveCheckoutError,
    LiveCheckoutOutcome,
    LiveCheckoutStore,
    SwiggyLiveCheckoutService,
    render_guardian_approval_request,
    render_guardian_live_checkout_fyi,
    render_live_checkout_result,
)
from dadi_cart.parser import CartParser
from dadi_cart.models import ActionType, CartAction, ListQueryType, ParseResult
from dadi_cart.mum_memory import (
    MumMemory,
    MumMemoryEntry,
    MumMemoryError,
    MumMemoryFileStore,
    memory_entry_for_catalog_product,
    memory_id_for_catalog_product,
    render_memory_match,
    render_preference_match,
)
from dadi_cart.order_store import MockOrderStore
from dadi_cart.preferences import (
    PreferenceCommand,
    PreferenceCommandType,
    PreferenceError,
    PreferenceStore,
    parse_preference_command,
    render_memories,
    render_review,
    render_usual,
)
from dadi_cart.precheck import is_bare_affirmation, is_confirmation_like_utterance
from dadi_cart.quote import ConfirmationOutcome
from dadi_cart.quote_store import QuotePreparationError, QuoteStore
from dadi_cart.render import (
    render_cart_interpretation,
    render_cancel_result,
    render_confirmation_result,
    render_guardian_cancel_fyi,
    render_guardian_fyi,
    render_mock_order_receipt,
    render_prepared_quote,
    render_saved_cart,
)
from dadi_cart.speech import SpeechTranscriber
from dadi_cart.swiggy_preview import (
    SwiggyExactPreviewRequest,
    SwiggyLivePreview,
    SwiggyLivePreviewItem,
    SwiggyLivePreviewService,
    SwiggyPreviewError,
    render_live_swiggy_preview,
)
from dadi_cart.tts import (
    SpeechSynthesizer,
    build_hindi_catalog_discovery_script,
    build_hindi_demo_checkout_script,
    build_hindi_live_preview_script,
    build_hindi_quote_script,
)


logger = logging.getLogger(__name__)

ACKNOWLEDGEMENT_HI = "सुन लिया, लिख रही हूँ…"
MAX_VOICE_DURATION_SECONDS = 60
MAX_VOICE_FILE_BYTES = 10 * 1024 * 1024


def _format_paise(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    return f"Rs {rupees}" if remainder == 0 else f"Rs {rupees}.{remainder:02d}"


def _draft_subtotal_line(draft: tuple[object, ...]) -> str:
    if any(getattr(item, "price_paise", None) is None for item in draft):
        return "सामान का कुल अभी नहीं निकाला जा सका क्योंकि एक कीमत उपलब्ध नहीं है।"
    subtotal = sum(
        int(getattr(item, "price_paise")) * int(getattr(item, "quantity"))
        for item in draft
    )
    return f"सामान का कुल: {_format_paise(subtotal)}"


def _is_current_session_finalize_intent(value: str) -> bool:
    normalized = " ".join(value.casefold().strip().rstrip(".!?।").split())
    return normalized in {
        "done",
        "डन",
        "place order",
        "place the order",
        "order please",
        "please place order",
        "ऑर्डर प्लेस कर दीजिए",
        "ऑर्डर प्लेस कर दो",
        "ऑर्डर कर दीजिए",
        "ऑर्डर कर दो",
    }


def _is_allowed(update: Update, allowed_chat_id: int) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    return (
        chat is not None
        and user is not None
        and chat.type == ChatType.PRIVATE
        and chat.id == allowed_chat_id
        and user.id == allowed_chat_id
    )


def _live_swiggy_preview_requests(
    parse_result: ParseResult, service: object | None
) -> tuple[tuple[str, int], ...] | None:
    if service is None or parse_result.needs_clarification:
        return None
    if not 1 <= len(parse_result.actions) <= 5:
        return None
    supported = {
        "amul_taaza_1l",
        "potato_1kg",
        "tata_salt_1kg",
        "fortune_sunflower_oil_1l",
        "parle_g_800g",
    }
    requests: list[tuple[str, int]] = []
    for action in parse_result.actions:
        if (
            action.type is not ActionType.ADD
            or action.product_id not in supported
            or action.quantity is None
        ):
            return None
        requests.append((action.product_id, action.quantity))
    if len({product_id for product_id, _ in requests}) != len(requests):
        return None
    return tuple(requests)


def _catalog_discovery_queries(parse_result: ParseResult) -> tuple[str, ...] | None:
    if parse_result.needs_clarification or len(parse_result.actions) != 1:
        return None
    action = parse_result.actions[0]
    if action.type is not ActionType.DISCOVER:
        return None
    if action.search_query is None:
        return None
    return (action.search_query, *action.alternate_search_queries)


_SPOKEN_NUMBERS = {
    "one": 1,
    "एक": 1,
    "two": 2,
    "दो": 2,
    "three": 3,
    "तीन": 3,
    "four": 4,
    "चार": 4,
    "five": 5,
    "पांच": 5,
    "पाँच": 5,
}


def _memory_request_quantity(transcript: str, entry: MumMemoryEntry) -> int:
    """Convert a nearby spoken total into remembered-pack count."""

    normalized = " ".join(transcript.casefold().split())
    clauses = re.split(r"\s*(?:,|और|\band\b|फिर|\bthen\b)\s*", normalized)
    clause = next(
        (
            part
            for part in clauses
            if any(" ".join(alias.casefold().split()) in part for alias in entry.aliases)
        ),
        normalized,
    )
    number_pattern = "|".join(
        (r"\d+(?:\.\d+)?", *(re.escape(value) for value in _SPOKEN_NUMBERS))
    )
    unit_pattern = (
        r"kg|kilograms?|kilo|किलो|g|grams?|ग्राम|ltr|litres?|liters?|l|लीटर|"
        r"ml|millilitres?|milliliters?|मिलीलीटर|pieces?|pcs?|पीस"
    )
    matches = tuple(
        re.finditer(
            rf"(?<!\w)(?P<number>{number_pattern})(?!\w)(?:\s*(?P<unit>{unit_pattern}))?",
            clause,
            flags=re.IGNORECASE,
        )
    )
    if not matches:
        return entry.usual_quantity
    match = matches[-1]
    raw_number = match.group("number")
    try:
        requested = float(raw_number)
    except ValueError:
        requested = float(_SPOKEN_NUMBERS[raw_number.casefold()])
    unit = match.group("unit")
    pack = _pack_amount(entry.preferred_pack)
    if unit is not None and pack is not None:
        spoken = _normalized_amount(requested, unit)
        if spoken is not None and spoken[0] == pack[0]:
            ratio = spoken[1] / pack[1]
            if ratio.is_integer() and 1 <= ratio <= 5:
                return int(ratio)
    if unit is None and pack is not None and pack[0] == "pieces":
        ratio = requested / pack[1]
        if ratio.is_integer() and 1 <= ratio <= 5:
            return int(ratio)
    if unit is None and requested.is_integer() and 1 <= requested <= 5:
        return int(requested)
    return entry.usual_quantity


def _memory_batch_quantities(
    parse_result: ParseResult,
    entries: tuple[MumMemoryEntry, ...],
    intent_text: str,
) -> tuple[int, ...]:
    """Prefer structured GPT quantities; use transcript parsing only as fallback."""

    aligned_actions = _memory_batch_actions(parse_result, entries)
    return tuple(
        action.quantity
        if action is not None and action.quantity is not None
        else _memory_request_quantity(intent_text, entry)
        for entry, action in zip(entries, aligned_actions)
    )


def _memory_batch_actions(
    parse_result: ParseResult,
    entries: tuple[MumMemoryEntry, ...],
) -> tuple[CartAction | None, ...]:
    """Align structured actions to remembered entries without guessing fixed IDs."""

    entry_ids = {entry.memory_id for entry in entries}
    actions_by_id: dict[str, CartAction] = {}
    discovery_actions: list[CartAction] = []
    for action in parse_result.actions:
        if action.type is ActionType.ADD:
            memory_id = memory_id_for_catalog_product(action.product_id or "")
            if (
                memory_id in entry_ids
                and memory_id not in actions_by_id
            ):
                actions_by_id[memory_id] = action
        elif action.type is ActionType.DISCOVER:
            discovery_actions.append(action)

    remaining_entries = [
        entry for entry in entries if entry.memory_id not in actions_by_id
    ]
    if len(discovery_actions) == len(remaining_entries):
        for entry, action in zip(remaining_entries, discovery_actions):
            actions_by_id[entry.memory_id] = action

    return tuple(
        actions_by_id.get(entry.memory_id)
        for entry in entries
    )


def _memory_entries_for_actions(
    parse_result: ParseResult,
    matched_entries: tuple[MumMemoryEntry, ...],
    memory: MumMemory | None,
) -> tuple[MumMemoryEntry, ...] | None:
    """Represent every add/discover action, including fixed IDs missed lexically."""

    def complete_lexical_fallback() -> tuple[MumMemoryEntry, ...] | None:
        if (
            len(matched_entries) == len(parse_result.actions)
            and len({entry.memory_id for entry in matched_entries})
            == len(matched_entries)
        ):
            return matched_entries
        return None

    if (
        memory is None
        or parse_result.needs_clarification
        or not 1 <= len(parse_result.actions) <= 5
        or any(
            action.type not in {ActionType.ADD, ActionType.DISCOVER}
            for action in parse_result.actions
        )
    ):
        return None

    complete_matches = complete_lexical_fallback()
    if complete_matches is not None:
        return complete_matches

    entries_by_id = {entry.memory_id: entry for entry in memory.entries}
    fixed_entries: dict[int, MumMemoryEntry] = {}
    reserved_ids: set[str] = set()
    for index, action in enumerate(parse_result.actions):
        if action.type is not ActionType.ADD:
            continue
        memory_id = memory_id_for_catalog_product(action.product_id or "")
        entry = entries_by_id.get(memory_id or "")
        if entry is None or entry.memory_id in reserved_ids:
            return complete_lexical_fallback()
        fixed_entries[index] = entry
        reserved_ids.add(entry.memory_id)

    remaining_matches = [
        entry for entry in matched_entries if entry.memory_id not in reserved_ids
    ]
    represented: list[MumMemoryEntry] = []
    used_ids = set(reserved_ids)
    for index, action in enumerate(parse_result.actions):
        if action.type is ActionType.ADD:
            represented.append(fixed_entries[index])
            continue
        while remaining_matches and remaining_matches[0].memory_id in used_ids:
            remaining_matches.pop(0)
        if not remaining_matches:
            return complete_lexical_fallback()
        entry = remaining_matches.pop(0)
        represented.append(entry)
        used_ids.add(entry.memory_id)

    return tuple(represented)


def _explicit_pack_from_query(value: str) -> str | None:
    matches = tuple(
        re.finditer(
            r"(?<!\w)(\d+(?:\.\d+)?)\s*"
            r"(kg|kilograms?|kilo|किलो|g|grams?|ग्राम|ltr|litres?|liters?|l|लीटर|"
            r"ml|millilitres?|milliliters?|मिलीलीटर)(?!\w)",
            value,
            flags=re.IGNORECASE,
        )
    )
    if not matches:
        return None
    match = matches[-1]
    amount = float(match.group(1))
    normalized = _normalized_amount(amount, match.group(2))
    if normalized is None:
        return None
    kind, base_amount = normalized
    if kind == "mass_g":
        return (
            f"{base_amount / 1000:g} kg"
            if base_amount >= 1000 and (base_amount / 1000).is_integer()
            else f"{base_amount:g} g"
        )
    if kind == "volume_ml":
        return (
            f"{base_amount / 1000:g} ltr"
            if base_amount >= 1000 and (base_amount / 1000).is_integer()
            else f"{base_amount:g} ml"
        )
    return None


def _unit_pack_decomposition(
    entry: MumMemoryEntry,
    requested_pack: str | None,
) -> tuple[str, int] | None:
    """Turn an unavailable total into up to five 1 kg/1 litre packs."""

    if requested_pack is None:
        return None
    amount = _pack_amount(requested_pack)
    if amount is None:
        return None
    kind, total = amount
    if entry.memory_id == "milk" and kind == "mass_g":
        kind = "volume_ml"
    if kind not in {"mass_g", "volume_ml"}:
        return None
    packs = total / 1000
    if not packs.is_integer() or not 1 <= packs <= 5:
        return None
    return ("1 kg" if kind == "mass_g" else "1 ltr", int(packs))


def _explicit_memory_replacement(
    transcript: str,
    parse_result: ParseResult,
    entry: MumMemoryEntry | None,
) -> tuple[MumMemoryEntry, CartAction, str] | None:
    """Recognize an explicit pack replacement that must outrank remembered defaults."""

    if (
        entry is None
        or entry.preferred_pack is None
        or parse_result.needs_clarification
        or len(parse_result.actions) != 1
        or parse_result.actions[0].type is not ActionType.DISCOVER
        or not re.search(
            r"(?:के\s+जगह|की\s+जगह|के\s+बदले|की\s+बदले|replace|instead\s+of|change\s+to)",
            transcript,
            flags=re.IGNORECASE,
        )
    ):
        return None
    action = parse_result.actions[0]
    new_pack = _explicit_pack_from_query(action.search_query or "")
    if new_pack is None:
        return None
    if _pack_amount(new_pack) == _pack_amount(entry.preferred_pack):
        return None
    return entry, action, new_pack


def _mixed_memory_edit_plan(
    parse_result: ParseResult,
    entries: tuple[MumMemoryEntry, ...],
) -> tuple[
    tuple[tuple[MumMemoryEntry, int | None], ...],
    tuple[MumMemoryEntry, ...],
] | None:
    """Map a clear remove-plus-add request onto remembered catalogue preferences."""

    if parse_result.needs_clarification:
        return None
    action_types = {action.type for action in parse_result.actions}
    if (
        ActionType.REMOVE not in action_types
        or not action_types & {ActionType.ADD, ActionType.DISCOVER}
        or not action_types <= {ActionType.ADD, ActionType.DISCOVER, ActionType.REMOVE}
    ):
        return None
    entries_by_id = {entry.memory_id: entry for entry in entries}
    removals: list[tuple[MumMemoryEntry, int | None]] = []
    removed_ids: set[str] = set()
    fixed_add_ids: set[str] = set()
    for action in parse_result.actions:
        if action.type is ActionType.REMOVE:
            memory_id = memory_id_for_catalog_product(action.product_id or "")
            entry = entries_by_id.get(memory_id or "")
            if entry is None or memory_id in removed_ids:
                return None
            removals.append((entry, action.quantity))
            removed_ids.add(memory_id)
        elif action.type is ActionType.ADD:
            memory_id = memory_id_for_catalog_product(action.product_id or "")
            if memory_id is None:
                return None
            fixed_add_ids.add(memory_id)
    additions = tuple(entry for entry in entries if entry.memory_id not in removed_ids)
    expected_additions = sum(
        action.type in {ActionType.ADD, ActionType.DISCOVER}
        for action in parse_result.actions
    )
    if len(additions) != expected_additions:
        return None
    if not fixed_add_ids <= {entry.memory_id for entry in additions}:
        return None
    return tuple(removals), additions


def _fixed_catalog_removals(
    parse_result: ParseResult,
) -> tuple[CatalogDraftRemoval, ...] | None:
    """Translate a remove-only fixed-menu request into canonical-list removals."""

    if (
        parse_result.needs_clarification
        or not parse_result.actions
        or any(action.type is not ActionType.REMOVE for action in parse_result.actions)
    ):
        return None
    removals: list[CatalogDraftRemoval] = []
    for action in parse_result.actions:
        entry = memory_entry_for_catalog_product(action.product_id or "")
        if entry is None:
            return None
        removals.append(
            CatalogDraftRemoval(
                entry.preferred_brand or entry.product,
                entry.preferred_pack,
                action.quantity,
            )
        )
    return tuple(removals)


def _preview_exact_additions(
    preview,
) -> tuple[CatalogExactAddition, ...]:
    """Convert provider-verified preview lines into canonical-list additions."""

    additions: list[CatalogExactAddition] = []
    for item in preview.items:
        rupees, paise = divmod(item.unit_price_paise, 100)
        price = f"₹{rupees}" if paise == 0 else f"₹{rupees}.{paise:02d}"
        additions.append(
            CatalogExactAddition(
                CatalogDiscoveryChoice(
                    item.spin_id,
                    item.sku_id,
                    item.display_name,
                    item.pack_size,
                    price,
                    item.unit_price_paise,
                    True,
                ),
                item.product_id,
                item.quantity,
            )
        )
    return tuple(additions)


def _merge_pending_clarification(
    original: str,
    answer: str,
    answer_matches: tuple[MumMemoryEntry, ...],
) -> str:
    """Resolve a broad dal placeholder without losing the original other items."""

    merged = " ".join(original.split())
    for entry in answer_matches:
        if "dal" not in entry.product.casefold():
            continue
        spoken_alias = next(
            (
                alias
                for alias in sorted(entry.aliases, key=len, reverse=True)
                if " ".join(alias.casefold().split())
                in " ".join(answer.casefold().split())
            ),
            entry.product,
        )
        replaced = re.sub(r"(?<!\S)दाल(?!\S)", spoken_alias, merged, count=1)
        if replaced == merged:
            replaced = re.sub(
                r"(?<!\S)dal(?!\S)", spoken_alias, merged, count=1, flags=re.I
            )
        if replaced != merged:
            return replaced
    return f"{merged} और {' '.join(answer.split())}"


def _pack_amount(pack: str | None) -> tuple[str, float] | None:
    if pack is None:
        return None
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(kg|g|ltr|litre|liter|l|ml|pieces?|pcs?)\s*",
        pack.casefold(),
    )
    if match is None:
        return None
    return _normalized_amount(float(match.group(1)), match.group(2))


def _normalized_amount(value: float, unit: str) -> tuple[str, float] | None:
    normalized = unit.casefold()
    if normalized in {"kg", "kilogram", "kilograms", "kilo", "किलो"}:
        return "mass_g", value * 1000
    if normalized in {"g", "gram", "grams", "ग्राम"}:
        return "mass_g", value
    if normalized in {"ltr", "litre", "litres", "liter", "liters", "l", "लीटर"}:
        return "volume_ml", value * 1000
    if normalized in {
        "ml",
        "millilitre",
        "millilitres",
        "milliliter",
        "milliliters",
        "मिलीलीटर",
    }:
        return "volume_ml", value
    if normalized in {"piece", "pieces", "pc", "pcs", "पीस"}:
        return "pieces", value
    return None


async def _handle_catalog_status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    audio_path: Path,
    query: CartAction,
) -> None:
    message = update.effective_message
    if message is None:
        return
    store: CatalogSessionStore | None = context.bot_data.get("catalog_session_store")
    draft = (
        await asyncio.to_thread(store.get_draft, context.bot_data["allowed_chat_id"])
        if store is not None
        else ()
    )
    total_packs = sum(item.quantity for item in draft)
    query_type = query.list_query_type or ListQueryType.SUMMARY
    lines: list[str] = []
    if query_type in {
        ListQueryType.ITEM_PRESENCE,
        ListQueryType.ITEM_QUANTITY,
    }:
        query_text = query.list_query_text or ""
        memory: MumMemory | None = context.bot_data.get("mum_memory")
        memory_entry = memory.match(query_text) if memory is not None else None
        terms = [query_text.casefold()]
        if memory_entry is not None:
            terms.extend(
                value.casefold()
                for value in (memory_entry.product, memory_entry.preferred_brand)
                if value
            )
        matching = tuple(
            item
            for item in draft
            if any(term and term in item.name.casefold() for term in terms)
        )
        if query_type is ListQueryType.ITEM_PRESENCE:
            lines.append(
                f"{'हाँ' if matching else 'नहीं'}, {query_text} pending list में "
                f"{'है' if matching else 'नहीं है'}।"
            )
        else:
            quantity = sum(item.quantity for item in matching)
            lines.append(f"{query_text} के {quantity} packs pending list में हैं।")
    else:
        lines.append(
            f"Pending list में {len(draft)} अलग items और कुल {total_packs} packs हैं।"
        )
    if query_type in {ListQueryType.CONTENTS, ListQueryType.SUMMARY}:
        lines.extend(
            f"{index}. {item.name} · {item.pack_size or 'pack unknown'} · "
            + (
                f"{_format_paise(item.price_paise)} x {item.quantity} = "
                f"{_format_paise(item.price_paise * item.quantity)}"
                if item.price_paise is not None
                else f"quantity {item.quantity} · price unknown"
            )
            for index, item in enumerate(draft, start=1)
        )
        lines.append(_draft_subtotal_line(draft))
    lines.append("यह अभी आपकी shopping list है; Swiggy order नहीं हुआ।")
    script = " ".join(lines).replace("·", ",")
    synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(synthesizer.synthesize, script, audio_path)
    await message.reply_text(f"मैंने सुना:\n{transcript}\n\n" + "\n".join(lines))
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption="आपकी pending shopping list.",
        )


async def _handle_catalog_finalize(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    audio_path: Path,
) -> None:
    """Turn only the current open session into a live, cleared Swiggy preview."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    session_store: CatalogSessionStore | None = context.bot_data.get(
        "catalog_session_store"
    )
    preview_service: SwiggyLivePreviewService | None = context.bot_data.get(
        "swiggy_preview_service"
    )
    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    draft = (
        await asyncio.to_thread(session_store.get_draft, owner_chat_id)
        if session_store is not None
        else ()
    )
    if not draft:
        await message.reply_text("अभी shopping list खाली है। पहले सामान जोड़िए।")
        return
    if preview_service is None or live_store is None:
        await message.reply_text(
            _draft_subtotal_line(draft)
            + "\nLive Swiggy preview अभी उपलब्ध नहीं है; कोई order नहीं हुआ।"
        )
        return

    requests = tuple(
        SwiggyExactPreviewRequest(
            product_id=f"catalog:{index}:{item.spin_id}",
            spin_id=item.spin_id,
            sku_id=item.sku_id,
            display_name=item.name,
            pack_size=item.pack_size or "selected pack",
            quantity=item.quantity,
        )
        for index, item in enumerate(draft, start=1)
    )
    demo_fallback = False
    try:
        preview = await asyncio.to_thread(
            preview_service.prepare_exact_many_and_clear, requests
        )
    except SwiggyPreviewError as exc:
        logger.warning("Current-session Swiggy preview failed safely: %s", exc)
        if (
            exc.cleanup_uncertain
            or not context.bot_data.get("guardian_dry_run_enabled")
            or any(item.price_paise is None for item in draft)
        ):
            await message.reply_text(
                _draft_subtotal_line(draft)
                + "\nLive Swiggy total अभी नहीं बन पाया। कोई checkout या order नहीं हुआ।"
            )
            return
        demo_fallback = True
        demo_items = tuple(
            SwiggyLivePreviewItem(
                product_id=request.product_id,
                spin_id=request.spin_id,
                sku_id=request.sku_id,
                display_name=request.display_name,
                pack_size=request.pack_size,
                quantity=request.quantity,
                unit_price_paise=int(item.price_paise),
                line_total_paise=int(item.price_paise) * item.quantity,
            )
            for request, item in zip(requests, draft)
        )
        demo_total = sum(item.line_total_paise for item in demo_items)
        preview = SwiggyLivePreview(
            items=demo_items,
            bill_lines=(("Item Total - last seen prices", demo_total),),
            payable_total_paise=demo_total,
            cod_display_name="Demo Cash on Delivery",
            cart_cleared=True,
        )

    item_sum = sum(item.line_total_paise for item in preview.items)
    if demo_fallback:
        total = _format_paise(preview.payable_total_paise)
        rendered = "\n".join(
            (
                f"मैंने सुना:\n{transcript}\n",
                "DEMO CHECKOUT PREVIEW — Swiggy store अभी उपलब्ध नहीं है",
                *(
                    f"{index}. {item.display_name}, {item.pack_size} — "
                    f"{item.quantity} x {_format_paise(item.unit_price_paise)} "
                    f"= {_format_paise(item.line_total_paise)}"
                    for index, item in enumerate(preview.items, start=1)
                ),
                "",
                f"सामान का कुल: {total}",
                "ये last-seen item prices हैं; live Swiggy fees उपलब्ध नहीं हैं।",
                (
                    "रकम Rs 500 से अधिक है—confirmation के बाद Guardian approval माँगा जाएगा।"
                    if preview.payable_total_paise > 50_000
                    else "रकम Rs 500 या कम है—confirmation के बाद Guardian को FYI भेजा जाएगा।"
                ),
                f"पाँच मिनट में कहिए: ‘{total}, COD से ऑर्डर करो’।",
                "यह mock checkout है; कोई असली Swiggy order नहीं होगा।",
            )
        )
        script = build_hindi_demo_checkout_script(preview)
    else:
        rendered = (
            f"मैंने सुना:\n{transcript}\n\n"
            f"सामान का कुल: {_format_paise(item_sum)}\n\n"
            + render_live_swiggy_preview(
                preview,
                address_label=context.bot_data.get("swiggy_address_label"),
                checkout_enabled=bool(context.bot_data.get("swiggy_checkout_enabled")),
            )
        )
        script = build_hindi_live_preview_script(
            preview,
            address_label=context.bot_data.get("swiggy_address_label"),
            checkout_enabled=bool(context.bot_data.get("swiggy_checkout_enabled")),
            guardian_dry_run_enabled=bool(context.bot_data.get("guardian_dry_run_enabled")),
        )
    synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(synthesizer.synthesize, script, audio_path)
    response = await message.reply_text(rendered)
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption=(
                "Current shopping list का demo total तैयार है।"
                if demo_fallback
                else "Current shopping list का live Swiggy total तैयार है।"
            ),
        )

    update_id = getattr(update, "update_id", None)
    response_message_id = getattr(response, "message_id", None)
    presented_at = getattr(message, "date", None) or datetime.now(timezone.utc)
    if update_id is None or response_message_id is None:
        raise RuntimeError("Current-session preview delivery metadata is missing")
    await asyncio.to_thread(
        live_store.present_preview,
        owner_chat_id,
        preview,
        address_label=context.bot_data["swiggy_address_label"],
        presented_update_id=update_id,
        presented_message_id=response_message_id,
        presented_at=presented_at,
    )
    if session_store is not None:
        await asyncio.to_thread(session_store.clear_pending_clarification, owner_chat_id)


def _render_catalog_selection(selection: CatalogSelection) -> str:
    choice = selection.choice
    pack = choice.pack_size or "pack size नहीं मिला"
    price = choice.price_display or "price नहीं मिला"
    draft_count = sum(item.quantity for item in selection.draft)
    replay_note = "\nयह उसी Telegram request का सुरक्षित replay है।" if selection.replayed else ""
    return (
        "SHOPPING LIST — विकल्प चुन लिया है\n"
        f"{choice.name} · {pack} · पिछली दिखाई कीमत {price}\n"
        f"Pending draft में अब {draft_count} pack हैं।\n"
        "अभी Swiggy cart नहीं बदला और कोई order नहीं हुआ। "
        "अगली चीज़ बोलिए, या सूची पूरी होने पर ‘done’ कहिए।"
        f"{replay_note}"
    )


def _catalog_selection_script(selection: CatalogSelection) -> str:
    choice = selection.choice
    return (
        f"{choice.name}, {choice.pack_size or 'पैक का आकार नहीं मिला'}, चुन लिया है। "
        "यह pending shopping list में सुरक्षित है। अभी स्विगी cart नहीं बदला और "
        "कोई order नहीं हुआ। अगली चीज़ बोलिए, या सूची पूरी होने पर done कहिए।"
    )


async def _handle_explicit_memory_replacement(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    entry: MumMemoryEntry,
    action: CartAction,
    new_pack: str,
    audio_path: Path,
) -> None:
    """Replace the current remembered pack and then persist that explicit correction."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    update_id = getattr(update, "update_id", None)
    received_at = getattr(message, "date", None)
    discovery: SwiggyCatalogDiscoveryService | None = context.bot_data.get(
        "catalog_discovery_service"
    )
    store: CatalogSessionStore | None = context.bot_data.get("catalog_session_store")
    if update_id is None or received_at is None or discovery is None or store is None:
        await message.reply_text("Pack size नहीं बदला। कृपया फिर से बोलिए।")
        return

    try:
        found = await asyncio.to_thread(
            discovery.discover,
            action.search_query or entry.product,
            tuple(action.alternate_search_queries),
            required_pack=new_pack,
        )
        exact = narrow_memory_discovery(
            found,
            product=entry.product,
            preferred_brand=entry.preferred_brand,
            preferred_pack=new_pack,
            limit=1,
        )
        if not exact.choices:
            await message.reply_text(
                f"{entry.preferred_brand or entry.product} का {new_pack} pack उपलब्ध नहीं मिला। "
                "Shopping list और पसंद नहीं बदली।"
            )
            return
        choice = exact.choices[0]
        quantity = action.quantity or entry.usual_quantity
        result = await asyncio.to_thread(
            store.apply_exact_edits,
            owner_chat_id,
            additions=(CatalogExactAddition(choice, action.search_query or entry.product, quantity),),
            removals=(
                CatalogDraftRemoval(
                    entry.preferred_brand or entry.product,
                    entry.preferred_pack,
                    None,
                ),
            ),
            request_key=f"telegram:{owner_chat_id}:{update_id}:memory-pack-replace",
            edited_at=received_at,
        )
    except CatalogDiscoveryError:
        await message.reply_text(
            f"{new_pack} pack की live availability नहीं मिली। Shopping list और पसंद नहीं बदली।"
        )
        return
    except CatalogSessionError as exc:
        await message.reply_text(exc.user_message_hi)
        return

    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    if live_store is not None:
        await asyncio.to_thread(live_store.cancel_open_quote, owner_chat_id)
    quote_store: QuoteStore | None = context.bot_data.get("quote_store")
    if quote_store is not None:
        await asyncio.to_thread(quote_store.invalidate_current_quote, owner_chat_id)

    memory_updated = False
    memory_store: MumMemoryFileStore | None = context.bot_data.get(
        "mum_memory_file_store"
    )
    if memory_store is not None:
        try:
            updated_memory = await asyncio.to_thread(
                memory_store.apply_explicit_correction,
                entry.memory_id,
                preferred_brand=entry.preferred_brand,
                preferred_pack=new_pack,
                usual_quantity=quantity,
            )
            context.bot_data["mum_memory"] = updated_memory
            memory_updated = True
        except MumMemoryError:
            logger.exception("List replacement succeeded but preference update failed")

    lines = [
        "Shopping list अपडेट हो गई।",
        f"{entry.preferred_pack} की जगह {choice.name} · {new_pack} · quantity {quantity}",
        (
            "आगे से यही pack आपकी पसंद रहेगा।"
            if memory_updated
            else "List बदल गई, लेकिन पसंद सेव नहीं हुई; अभी यही request दोबारा मत भेजिए।"
        ),
        f"List में अब {len(result.draft)} अलग items और {sum(item.quantity for item in result.draft)} packs हैं।",
        "अभी कोई order नहीं हुआ।",
    ]
    script = " ".join(lines).replace("·", ",")
    synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(synthesizer.synthesize, script, audio_path)
    await message.reply_text(
        "मैंने सुना:\n" + transcript + "\n\n" + "\n".join(lines)
    )
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption="Pack size और पसंद अपडेट हो गई।",
        )


async def _handle_fixed_catalog_removals(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    removals: tuple[CatalogDraftRemoval, ...],
    audio_path: Path,
) -> None:
    """Apply a remove-only request to the same canonical pending list."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    update_id = getattr(update, "update_id", None)
    received_at = getattr(message, "date", None)
    store: CatalogSessionStore | None = context.bot_data.get("catalog_session_store")
    if update_id is None or received_at is None or store is None:
        await message.reply_text("Shopping list नहीं बदली। कृपया फिर से बोलिए।")
        return
    try:
        result = await asyncio.to_thread(
            store.apply_exact_edits,
            owner_chat_id,
            additions=(),
            removals=removals,
            request_key=f"telegram:{owner_chat_id}:{update_id}:catalog-remove",
            edited_at=received_at,
        )
    except CatalogSessionError as exc:
        await message.reply_text(exc.user_message_hi)
        return

    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    if live_store is not None:
        await asyncio.to_thread(live_store.cancel_open_quote, owner_chat_id)
    quote_store: QuoteStore | None = context.bot_data.get("quote_store")
    if quote_store is not None:
        await asyncio.to_thread(quote_store.invalidate_current_quote, owner_chat_id)

    lines = ["Shopping list अपडेट हो गई।"]
    lines.extend(
        f"कम किया: {removal.product}"
        + (
            f" × {removal.quantity}"
            if removal.quantity is not None
            else " पूरा"
        )
        for removal in removals
    )
    if result.draft:
        lines.append("अभी list में:")
        lines.extend(
            f"{index}. {item.name} · {item.pack_size or 'pack unknown'} · quantity {item.quantity}"
            for index, item in enumerate(result.draft, start=1)
        )
    else:
        lines.append("अभी list खाली है।")
    lines.append("अभी कोई order नहीं हुआ।")
    script = " ".join(lines).replace("·", ",")
    synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(synthesizer.synthesize, script, audio_path)
    await message.reply_text(
        "मैंने सुना:\n" + transcript + "\n\n" + "\n".join(lines)
    )
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption="Shopping list अपडेट हो गई।",
        )


async def _handle_mixed_memory_edits(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    removals: tuple[tuple[MumMemoryEntry, int | None], ...],
    additions: tuple[MumMemoryEntry, ...],
    audio_path: Path,
    *,
    intent_text: str,
) -> None:
    """Resolve every addition, then commit additions and removals together."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    update_id = getattr(update, "update_id", None)
    received_at = getattr(message, "date", None)
    discovery_service: SwiggyCatalogDiscoveryService | None = context.bot_data.get(
        "catalog_discovery_service"
    )
    session_store: CatalogSessionStore | None = context.bot_data.get(
        "catalog_session_store"
    )
    if (
        update_id is None
        or received_at is None
        or discovery_service is None
        or session_store is None
    ):
        await message.reply_text("यह बदलाव अभी उपलब्ध नहीं है। कोई बदलाव नहीं किया।")
        return

    exact_additions: list[CatalogExactAddition] = []
    try:
        for entry in additions:
            found = await asyncio.to_thread(
                discovery_service.discover,
                entry.search_query,
                (),
                required_pack=entry.preferred_pack,
            )
            exact = narrow_memory_discovery(
                found,
                product=entry.product,
                preferred_brand=entry.preferred_brand,
                preferred_pack=entry.preferred_pack,
                limit=1,
            )
            if not exact.choices:
                found = await asyncio.to_thread(
                    discovery_service.discover,
                    entry.fallback_search_query,
                    (),
                    required_pack=entry.preferred_pack,
                )
                exact = narrow_memory_discovery(
                    found,
                    product=entry.product,
                    preferred_brand=None,
                    preferred_pack=entry.preferred_pack,
                    limit=1,
                )
            if not exact.choices:
                await message.reply_text(
                    f"{entry.product} नहीं मिला। Shopping list में कोई बदलाव नहीं किया।"
                )
                return
            exact_additions.append(
                CatalogExactAddition(
                    exact.choices[0],
                    entry.search_query,
                    _memory_request_quantity(intent_text, entry),
                )
            )
        result: CatalogEditResult = await asyncio.to_thread(
            session_store.apply_exact_edits,
            owner_chat_id,
            additions=tuple(exact_additions),
            removals=tuple(
                CatalogDraftRemoval(
                    entry.preferred_brand or entry.product,
                    entry.preferred_pack,
                    quantity,
                )
                for entry, quantity in removals
            ),
            request_key=f"telegram:{owner_chat_id}:{update_id}:mixed-memory-edit",
            edited_at=received_at,
        )
    except CatalogDiscoveryError:
        await message.reply_text(
            "नई चीज़ की live availability नहीं मिली। Shopping list में कोई बदलाव नहीं किया।"
        )
        return
    except CatalogSessionError as exc:
        await message.reply_text(exc.user_message_hi)
        return

    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    if live_store is not None:
        await asyncio.to_thread(live_store.cancel_open_quote, owner_chat_id)
    quote_store: QuoteStore | None = context.bot_data.get("quote_store")
    if quote_store is not None:
        await asyncio.to_thread(quote_store.invalidate_current_quote, owner_chat_id)

    lines = ["Shopping list अपडेट हो गई।"]
    lines.extend(
        f"कम किया: {entry.preferred_brand or entry.product}"
        + (f" × {quantity}" if quantity is not None else " पूरा")
        for entry, quantity in removals
    )
    lines.extend(
        f"जोड़ा: {addition.choice.name} · {addition.choice.pack_size or 'pack unknown'} "
        f"· quantity {addition.quantity}"
        for addition in exact_additions
    )
    lines.extend(
        (
            f"List में अब {len(result.draft)} अलग items और "
            f"{sum(item.quantity for item in result.draft)} packs हैं।",
            "दोनों बदलाव एक साथ किए गए। अभी कोई order नहीं हुआ।",
        )
    )
    reply = "मैंने सुना:\n" + transcript + "\n\n" + "\n".join(lines)
    script = " ".join(lines).replace("·", ",")
    synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(synthesizer.synthesize, script, audio_path)
    await message.reply_text(reply)
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption="Shopping list अपडेट हो गई।",
        )


async def _handle_memory_batch(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    entries: tuple[MumMemoryEntry, ...],
    audio_path: Path,
    quantities: tuple[int, ...],
    actions: tuple[CartAction | None, ...],
    intent_text: str | None = None,
) -> None:
    """Resolve one to five remembered products without provider cart writes."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    update_id = getattr(update, "update_id", None)
    message_id = getattr(message, "message_id", None)
    received_at = getattr(message, "date", None)
    discovery_service: SwiggyCatalogDiscoveryService | None = context.bot_data.get(
        "catalog_discovery_service"
    )
    session_store: CatalogSessionStore | None = context.bot_data.get(
        "catalog_session_store"
    )
    if (
        update_id is None
        or message_id is None
        or received_at is None
        or discovery_service is None
        or session_store is None
    ):
        await message.reply_text(
            "Multi-item live search अभी उपलब्ध नहीं है। कोई order नहीं हुआ।"
        )
        return
    if (
        not 1 <= len(entries) <= 5
        or len(quantities) != len(entries)
        or len(actions) != len(entries)
    ):
        await message.reply_text(
            "एक voice note में एक से पाँच सामान कहिए। कोई order नहीं हुआ।"
        )
        return

    async def find_exact_choice(
        entry: MumMemoryEntry,
        query: str,
        alternates: tuple[str, ...],
        required_pack: str | None,
        preferred_brand: str | None,
    ) -> CatalogDiscoveryChoice | None:
        try:
            found = await asyncio.to_thread(
                discovery_service.discover,
                query,
                alternates,
                required_pack=required_pack,
            )
        except CatalogDiscoveryError:
            return None
        narrowed = narrow_memory_discovery(
            found,
            product=entry.product,
            preferred_brand=preferred_brand,
            preferred_pack=required_pack,
            limit=1,
        )
        return narrowed.choices[0] if narrowed.choices else None

    resolved: list[CatalogExactAddition] = []
    unresolved: list[MumMemoryEntry] = []
    for entry, initial_quantity, action in zip(entries, quantities, actions):
        requested_pack = (
            _explicit_pack_from_query(action.search_query or "")
            if action is not None and action.type is ActionType.DISCOVER
            else None
        )
        explicit_pack_override = (
            requested_pack is not None
            and entry.preferred_pack is not None
            and _pack_amount(requested_pack) != _pack_amount(entry.preferred_pack)
        )
        query = (
            action.search_query
            if explicit_pack_override and action is not None and action.search_query
            else entry.search_query
        )
        alternates = (
            tuple(action.alternate_search_queries)
            if explicit_pack_override and action is not None
            else ()
        )
        required_pack = requested_pack if explicit_pack_override else entry.preferred_pack
        quantity = initial_quantity
        choice = await find_exact_choice(
            entry,
            query,
            alternates,
            required_pack,
            entry.preferred_brand,
        )
        if choice is None:
            generic_query = (
                f"{entry.product} {required_pack}"
                if explicit_pack_override
                else entry.fallback_search_query
            )
            choice = await find_exact_choice(
                entry,
                generic_query,
                (),
                required_pack,
                None,
            )
        if choice is None and explicit_pack_override:
            decomposition = _unit_pack_decomposition(entry, requested_pack)
            if decomposition is not None:
                unit_pack, decomposed_quantity = decomposition
                unit_query = " ".join(
                    value
                    for value in (
                        entry.preferred_brand,
                        entry.product,
                        unit_pack,
                    )
                    if value
                )
                choice = await find_exact_choice(
                    entry,
                    unit_query,
                    (),
                    unit_pack,
                    entry.preferred_brand,
                )
                if choice is None:
                    choice = await find_exact_choice(
                        entry,
                        f"{entry.product} {unit_pack}",
                        (),
                        unit_pack,
                        None,
                    )
                if choice is not None:
                    query = unit_query
                    quantity = decomposed_quantity
        if choice is None:
            unresolved.append(entry)
            continue
        resolved.append(CatalogExactAddition(choice, query, quantity))

    edit_result: CatalogEditResult | None = None
    if not unresolved:
        try:
            edit_result = await asyncio.to_thread(
                session_store.apply_exact_edits,
                owner_chat_id,
                additions=tuple(resolved),
                removals=(),
                request_key=f"telegram:{owner_chat_id}:{update_id}:memory-batch",
                edited_at=received_at,
            )
        except CatalogSessionError:
            logger.exception("Atomic memory batch was rejected")
            unresolved.extend(entries)
            resolved.clear()

    if edit_result is not None:
        live_store: LiveCheckoutStore | None = context.bot_data.get(
            "live_checkout_store"
        )
        if live_store is not None:
            await asyncio.to_thread(live_store.cancel_open_quote, owner_chat_id)
        quote_store: QuoteStore | None = context.bot_data.get("quote_store")
        if quote_store is not None:
            await asyncio.to_thread(
                quote_store.invalidate_current_quote, owner_chat_id
            )

    lines = ["आपकी shopping list"]
    if edit_result is not None:
        lines.append("ये सामान pending list में जोड़ दिए:")
        lines.extend(
            f"{index}. {addition.choice.name} · "
            f"{addition.choice.pack_size or 'pack unknown'} · "
            f"{addition.choice.price_display or 'price unknown'} · "
            f"quantity {addition.quantity}"
            for index, addition in enumerate(resolved, start=1)
        )
    if unresolved:
        lines.append("इन items का सही pack नहीं मिला; shopping list में कोई बदलाव नहीं किया:")
        lines.extend(f"- {entry.product}" for entry in unresolved)
    elif edit_result is not None:
        lines.append(
            f"List में अब {len(edit_result.draft)} अलग items और "
            f"{sum(item.quantity for item in edit_result.draft)} packs हैं।"
        )
    lines.append("अभी Swiggy cart, checkout, payment या order नहीं हुआ।")
    lines.append("अगली चीज़ बोलिए, या सूची पूरी होने पर ‘done’ कहिए।")
    response_text = "\n".join(lines)
    script_parts = [
        "एक साथ बोले गए सामान जाँच लिए हैं।",
        *(
            f"{addition.choice.name}, "
            f"{addition.choice.pack_size or 'पैक का आकार नहीं मिला'}, "
            f"quantity {addition.quantity}, जोड़ दिया है।"
            for addition in (resolved if edit_result is not None else ())
        ),
    ]
    if unresolved:
        script_parts.append(
            "कुछ सामान का exact match नहीं मिला। उसे अलग voice note में कहिए।"
        )
    script_parts.append(
        "अभी स्विगी cart नहीं बदला और कोई order नहीं हुआ। अगली चीज़ बोलिए, या done कहिए।"
    )
    speech_synthesizer: SpeechSynthesizer = context.bot_data["speech_synthesizer"]
    await asyncio.to_thread(
        speech_synthesizer.synthesize,
        " ".join(script_parts),
        audio_path,
    )
    await message.reply_text(f"मैंने सुना:\n{transcript}\n\n{response_text}")
    with audio_path.open("rb") as audio_file:
        await message.reply_voice(
            voice=audio_file,
            caption=(
                "सामान pending shopping list में जोड़ दिया है।"
                if edit_result is not None
                else "Shopping list नहीं बदली।"
            ),
        )


async def _handle_preference_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    transcript: str,
    command: PreferenceCommand,
) -> None:
    """Handle explicit memory commands without widening the checkout parser."""

    message = update.effective_message
    if message is None:
        return
    owner_chat_id = context.bot_data["allowed_chat_id"]
    update_id = getattr(update, "update_id", None)
    if update_id is None:
        raise RuntimeError("Telegram update ID is missing")
    request_key = f"telegram:{owner_chat_id}:{update_id}:preference"
    preference_store: PreferenceStore = context.bot_data["preference_store"]
    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    memory_file_store: MumMemoryFileStore | None = context.bot_data.get(
        "mum_memory_file_store"
    )

    try:
        if command.type is PreferenceCommandType.CLARIFY:
            await message.reply_text(
                "पसंद नहीं बदली। याद रखने और भूलने की बात अलग-अलग voice notes में कहिए।"
            )
            return
        if command.type is PreferenceCommandType.LOAD_USUAL:
            usual = await asyncio.to_thread(preference_store.get_usual, owner_chat_id)
            if usual is None:
                await message.reply_text(
                    "अभी usual cart सेव नहीं है। सफल order के बाद कहिए: "
                    "‘इस order को usual cart बनाओ’।"
                )
                return
            preview_service: SwiggyLivePreviewService | None = context.bot_data.get(
                "swiggy_preview_service"
            )
            if preview_service is None or live_store is None:
                await message.reply_text("Live Swiggy usual cart अभी उपलब्ध नहीं है।")
                return
            open_quote = await asyncio.to_thread(
                live_store.get_open_quote,
                owner_chat_id,
                at=getattr(message, "date", None),
            )
            if open_quote is not None and open_quote.status in {
                "checkout_started",
                "checkout_unknown",
            }:
                await message.reply_text(
                    "Usual cart नहीं बनाया—पहले वाले checkout का नतीजा अभी साफ़ नहीं है। "
                    "Swiggy app में Orders जाँचिए।"
                )
                return
            preview = await asyncio.to_thread(
                preview_service.prepare_many_and_clear,
                tuple((line.product_id, line.quantity) for line in usual.lines),
            )
            response = await message.reply_text(
                "मैंने सुना:\n"
                f"{transcript}\n\n"
                f"{render_usual(usual, saved=False)}\n\n"
                + render_live_swiggy_preview(
                    preview,
                    address_label=context.bot_data.get("swiggy_address_label"),
                    checkout_enabled=bool(
                        context.bot_data.get("swiggy_checkout_enabled")
                    ),
                )
            )
            response_message_id = getattr(response, "message_id", None)
            message_id = getattr(message, "message_id", None)
            presented_at = getattr(response, "date", None) or getattr(message, "date", None)
            if response_message_id is None or message_id is None or presented_at is None:
                raise RuntimeError("Usual-cart preview delivery metadata is missing")
            try:
                await asyncio.to_thread(
                    live_store.present_preview,
                    owner_chat_id,
                    preview,
                    address_label=context.bot_data["swiggy_address_label"],
                    presented_update_id=update_id,
                    presented_message_id=response_message_id,
                    presented_at=presented_at,
                )
            except LiveCheckoutError:
                await message.reply_text(
                    "ऊपर का preview सक्रिय नहीं हुआ। उस total की पुष्टि मत कीजिए; "
                    "कोई order नहीं किया गया।"
                )
                return
            return

        if command.type is PreferenceCommandType.SAVE_USUAL:
            if live_store is None:
                await message.reply_text("कोई सफल live order नहीं मिला।")
                return
            quote = await asyncio.to_thread(
                live_store.get_latest_ordered_quote, owner_chat_id
            )
            if quote is None:
                await message.reply_text(
                    "Usual cart नहीं बदला—पहले एक सफल live order होना ज़रूरी है।"
                )
                return
            usual = await asyncio.to_thread(
                preference_store.save_usual,
                owner_chat_id,
                quote,
                request_key=request_key,
            )
            await message.reply_text(render_usual(usual, saved=True))
            return

        if command.type is PreferenceCommandType.FORGET_USUAL:
            forgotten = await asyncio.to_thread(
                preference_store.forget_usual,
                owner_chat_id,
                request_key=request_key,
            )
            await message.reply_text(
                "Usual cart भूल गई हूँ। Order history सुरक्षित है।"
                if forgotten
                else "कोई active usual cart नहीं था।"
            )
            return

        if command.type is PreferenceCommandType.LIST_MEMORY:
            memories = await asyncio.to_thread(
                preference_store.list_memories, owner_chat_id
            )
            await message.reply_text(render_memories(memories))
            return

        review = await asyncio.to_thread(
            preference_store.get_pending_review, owner_chat_id
        )
        if review is None:
            await message.reply_text(
                "अभी सीखने के लिए नया order नहीं है। पहले एक सफल live order पूरा कीजिए।"
            )
            return
        if command.type is PreferenceCommandType.LEARN:
            product_ids = (
                tuple(item.product_id for item in review.learn_options)
                if command.all_items
                else command.product_ids
            )
            memories = await asyncio.to_thread(
                preference_store.apply_review_selection,
                owner_chat_id,
                learn_product_ids=product_ids,
                request_key=request_key,
            )
            if live_store is None or memory_file_store is None:
                raise MumMemoryError("Markdown memory store is unavailable")
            quote = await asyncio.to_thread(
                live_store.get_quote, review.source_live_quote_id
            )
            updated_memory = await asyncio.to_thread(
                memory_file_store.apply_order_review,
                quote,
                learn_product_ids=product_ids,
            )
            context.bot_data["mum_memory"] = updated_memory
            await message.reply_text(
                "याद रख लिया। अगली बार इसी पसंद का इस्तेमाल करूँगी।\n\n"
                + render_memories(memories)
            )
            return
        if command.type is PreferenceCommandType.FORGET:
            product_ids = (
                tuple(item.product_id for item in review.forget_options)
                if command.all_items
                else command.product_ids
            )
            memories = await asyncio.to_thread(
                preference_store.apply_review_selection,
                owner_chat_id,
                forget_product_ids=product_ids,
                request_key=request_key,
            )
            if live_store is None or memory_file_store is None:
                raise MumMemoryError("Markdown memory store is unavailable")
            quote = await asyncio.to_thread(
                live_store.get_quote, review.source_live_quote_id
            )
            updated_memory = await asyncio.to_thread(
                memory_file_store.apply_order_review,
                quote,
                forget_product_ids=product_ids,
            )
            context.bot_data["mum_memory"] = updated_memory
            await message.reply_text(
                "यह पसंद भूल गई हूँ। "
                "पुरानी order history सुरक्षित है।\n\n"
                + render_memories(memories)
            )
            return
    except (MumMemoryError, PreferenceError, SwiggyPreviewError) as exc:
        logger.warning("Preference command failed safely: %s", exc)
        await message.reply_text(
            "पसंद या usual cart नहीं बदला। कृपया साफ़-साफ़ item का नाम बोलिए।"
        )


async def handle_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    allowed_chat_id = context.bot_data["allowed_chat_id"]
    if not _is_allowed(update, allowed_chat_id):
        return
    message = update.effective_message
    if message is not None:
        await _clear_pending_state(
            context,
            allowed_chat_id,
            reset_at=getattr(message, "date", None) or datetime.now(timezone.utc),
            request_key=(
                f"telegram:{allowed_chat_id}:start:{getattr(update, 'update_id', 0)}"
            ),
            reason="new_start",
        )
        await message.reply_text(
            "दादी-कार्ट तैयार है। नई shopping list खाली है। एक छोटा वॉइस नोट भेजिए।"
        )


async def _clear_pending_state(
    context: ContextTypes.DEFAULT_TYPE,
    owner_chat_id: int,
    *,
    reset_at: datetime,
    request_key: str,
    reason: str,
) -> None:
    """Close pending local state while preserving historical orders and memory."""

    catalog_store: CatalogSessionStore | None = context.bot_data.get(
        "catalog_session_store"
    )
    if catalog_store is not None:
        await asyncio.to_thread(
            catalog_store.close_session,
            owner_chat_id,
            reason=reason,
            closed_at=reset_at,
        )
    quote_store: QuoteStore | None = context.bot_data.get("quote_store")
    if quote_store is not None:
        await asyncio.to_thread(quote_store.invalidate_current_quote, owner_chat_id)
    live_store: LiveCheckoutStore | None = context.bot_data.get("live_checkout_store")
    if live_store is not None:
        await asyncio.to_thread(live_store.cancel_open_quote, owner_chat_id)
    cart_store: CartStore | None = context.bot_data.get("cart_store")
    if cart_store is not None:
        try:
            await asyncio.to_thread(
                cart_store.cancel_current,
                owner_chat_id,
                request_key=request_key,
            )
        except CartEditRejected:
            pass


async def handle_reset(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Close only pending local state so a demo can start from an empty list."""

    allowed_chat_id = context.bot_data["allowed_chat_id"]
    if not _is_allowed(update, allowed_chat_id):
        return
    message = update.effective_message
    if message is None:
        return
    reset_at = getattr(message, "date", None) or datetime.now(timezone.utc)
    await _clear_pending_state(
        context,
        allowed_chat_id,
        reset_at=reset_at,
        request_key=(
            f"telegram:{allowed_chat_id}:demo-reset:{getattr(update, 'update_id', 0)}"
        ),
        reason="demo_reset",
    )
    await message.reply_text("नई shopping list तैयार है। अभी list खाली है।")


async def handle_voice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    allowed_chat_id = context.bot_data["allowed_chat_id"]
    if not _is_allowed(update, allowed_chat_id):
        return

    message = update.effective_message
    if message is None or message.voice is None:
        return
    voice = message.voice

    if voice.duration > MAX_VOICE_DURATION_SECONDS:
        await message.reply_text("वॉइस नोट एक मिनट से छोटा रखिए।")
        return
    if voice.file_size is not None and voice.file_size > MAX_VOICE_FILE_BYTES:
        await message.reply_text("वॉइस नोट बहुत बड़ा है। छोटा वॉइस नोट भेजिए।")
        return

    started = perf_counter()
    await message.reply_text(ACKNOWLEDGEMENT_HI)
    acknowledgement_seconds = perf_counter() - started
    durable_edit = False
    confirmation_accepted = False
    mock_order_saved = False
    cancellation_saved = False
    voice_delivered = False
    quote_presented = False
    swiggy_live_previewed = False
    live_checkout_persisted = False
    catalog_choices_persisted = False
    catalog_exact_selected = False
    tts_seconds = 0.0

    try:
        with TemporaryDirectory(prefix="dadi-cart-voice-") as temporary_directory:
            temp_dir = Path(temporary_directory)
            source_path = temp_dir / "telegram_voice.ogg"
            wav_path = temp_dir / "telegram_voice.wav"
            quote_audio_path = temp_dir / "quote_readback.ogg"
            quote_to_present = None
            quote_script = None
            live_preview_script = None
            catalog_discovery_script = None
            clarification_script = None
            catalog_discovery_ready = False
            catalog_discovery_to_present = None
            catalog_exact_auto_select = False
            mock_order_result = None
            cancel_result = None
            live_preview_to_present = None
            live_checkout_result = None
            memory_match: MumMemoryEntry | None = None

            download_started = perf_counter()
            telegram_file = await context.bot.get_file(voice.file_id)
            await telegram_file.download_to_drive(custom_path=source_path)
            download_seconds = perf_counter() - download_started

            conversion_started = perf_counter()
            await asyncio.to_thread(
                convert_telegram_voice_to_wav,
                source_path,
                wav_path,
            )
            conversion_seconds = perf_counter() - conversion_started

            transcriber: SpeechTranscriber = context.bot_data["transcriber"]
            transcription = await asyncio.to_thread(transcriber.transcribe, wav_path)

            catalog_session_store: CatalogSessionStore | None = context.bot_data.get(
                "catalog_session_store"
            )
            if _is_current_session_finalize_intent(transcription.text):
                await _handle_catalog_finalize(
                    update,
                    context,
                    transcription.text,
                    quote_audio_path,
                )
                return
            choice_index = parse_catalog_choice_ordinal(transcription.text)
            if choice_index is not None:
                update_id = getattr(update, "update_id", None)
                received_at = getattr(message, "date", None)
                if catalog_session_store is None:
                    await message.reply_text(
                        "अभी कोई active numbered option नहीं है। पहले सामान खोजिए।"
                    )
                    return
                if update_id is None or received_at is None:
                    raise RuntimeError("Catalogue selection metadata is missing")
                try:
                    selection = await asyncio.to_thread(
                        catalog_session_store.select_choice,
                        allowed_chat_id,
                        choice_index,
                        request_key=(
                            f"telegram:{allowed_chat_id}:{update_id}:catalog-choice"
                        ),
                        selected_at=received_at,
                    )
                except CatalogSessionError as exc:
                    await message.reply_text(
                        "Numbered option नहीं चुना गया:\n" f"{exc.user_message_hi}"
                    )
                    return

                selection_script = _catalog_selection_script(selection)
                speech_synthesizer: SpeechSynthesizer = context.bot_data[
                    "speech_synthesizer"
                ]
                synthesis = await asyncio.to_thread(
                    speech_synthesizer.synthesize,
                    selection_script,
                    quote_audio_path,
                )
                await message.reply_text(
                    "मैंने सुना:\n"
                    f"{transcription.text}\n\n"
                    f"{_render_catalog_selection(selection)}"
                )
                with quote_audio_path.open("rb") as audio_file:
                    await message.reply_voice(
                        voice=audio_file,
                        caption="यह विकल्प pending shopping list में जोड़ दिया है।",
                    )
                logger.info(
                    "Catalogue option selected: session=%s option=%s replayed=%s",
                    selection.session_id,
                    choice_index,
                    selection.replayed,
                )
                return

            preference_command = parse_preference_command(transcription.text)
            if preference_command is not None:
                await _handle_preference_command(
                    update, context, transcription.text, preference_command
                )
                return

            mum_memory: MumMemory | None = context.bot_data.get("mum_memory")
            pending_clarification = (
                await asyncio.to_thread(
                    catalog_session_store.get_pending_clarification,
                    allowed_chat_id,
                )
                if catalog_session_store is not None
                else None
            )
            current_memory_matches = (
                mum_memory.match_all(transcription.text)
                if mum_memory is not None
                else ()
            )
            intent_text = transcription.text
            if pending_clarification is not None:
                intent_text = _merge_pending_clarification(
                    pending_clarification.original_transcript,
                    transcription.text,
                    current_memory_matches,
                )
            memory_matches = (
                mum_memory.match_all(intent_text)
                if mum_memory is not None
                else ()
            )
            parse_started = perf_counter()
            session_context = (
                await asyncio.to_thread(
                    catalog_session_store.context_summary, allowed_chat_id
                )
                if catalog_session_store is not None
                else None
            )
            if memory_matches:
                memory_context = "\n".join(
                    f"- {render_memory_match(entry)}" for entry in memory_matches
                )
                session_context = (
                    "Applicable preference memory matches:\n"
                    + memory_context
                    + (f"\n\n{session_context}" if session_context else "")
                )[:4_000]
            cart_parser: CartParser = context.bot_data["cart_parser"]
            parse_result = await asyncio.to_thread(
                cart_parser.parse,
                transcription.text,
                session_context=session_context,
            )
            parse_seconds = perf_counter() - parse_started
            if (
                not parse_result.needs_clarification
                and len(parse_result.actions) == 1
                and parse_result.actions[0].type is ActionType.QUERY_LIST
            ):
                await _handle_catalog_status(
                    update,
                    context,
                    transcription.text,
                    quote_audio_path,
                    parse_result.actions[0],
                )
                return
            explicit_replacement = _explicit_memory_replacement(
                transcription.text,
                parse_result,
                memory_matches[0] if len(memory_matches) == 1 else None,
            )
            if explicit_replacement is not None:
                replacement_entry, replacement_action, replacement_pack = (
                    explicit_replacement
                )
                await _handle_explicit_memory_replacement(
                    update,
                    context,
                    transcription.text,
                    replacement_entry,
                    replacement_action,
                    replacement_pack,
                    quote_audio_path,
                )
                if catalog_session_store is not None:
                    await asyncio.to_thread(
                        catalog_session_store.clear_pending_clarification,
                        allowed_chat_id,
                    )
                return
            mixed_memory_edit = _mixed_memory_edit_plan(parse_result, memory_matches)
            if mixed_memory_edit is not None:
                removals, additions = mixed_memory_edit
                await _handle_mixed_memory_edits(
                    update,
                    context,
                    transcription.text,
                    removals,
                    additions,
                    quote_audio_path,
                    intent_text=intent_text,
                )
                if catalog_session_store is not None:
                    await asyncio.to_thread(
                        catalog_session_store.clear_pending_clarification,
                        allowed_chat_id,
                    )
                return
            fixed_removals = _fixed_catalog_removals(parse_result)
            if fixed_removals is not None:
                await _handle_fixed_catalog_removals(
                    update,
                    context,
                    transcription.text,
                    fixed_removals,
                    quote_audio_path,
                )
                if catalog_session_store is not None:
                    await asyncio.to_thread(
                        catalog_session_store.clear_pending_clarification,
                        allowed_chat_id,
                    )
                return
            batch_entries = _memory_entries_for_actions(
                parse_result, memory_matches, mum_memory
            )
            if batch_entries is not None and (
                len(batch_entries) > 1
                or any(
                    action.type is ActionType.ADD
                    for action in parse_result.actions
                )
            ):
                await _handle_memory_batch(
                    update,
                    context,
                    transcription.text,
                    batch_entries,
                    quote_audio_path,
                    _memory_batch_quantities(
                        parse_result,
                        batch_entries,
                        intent_text,
                    ),
                    _memory_batch_actions(parse_result, batch_entries),
                    intent_text=intent_text,
                )
                if catalog_session_store is not None:
                    await asyncio.to_thread(
                        catalog_session_store.clear_pending_clarification,
                        allowed_chat_id,
                    )
                return
            if (
                len(memory_matches) == 1
                and not parse_result.needs_clarification
                and len(parse_result.actions) == 1
                and parse_result.actions[0].type is ActionType.DISCOVER
            ):
                candidate_memory = memory_matches[0]
                requested_pack = _explicit_pack_from_query(
                    parse_result.actions[0].search_query or ""
                )
                explicit_pack_override = (
                    requested_pack is not None
                    and candidate_memory.preferred_pack is not None
                    and _pack_amount(requested_pack)
                    != _pack_amount(candidate_memory.preferred_pack)
                )
                if not explicit_pack_override:
                    memory_match = candidate_memory
                    parse_result = ParseResult(
                        actions=[
                            CartAction(
                                type=ActionType.DISCOVER,
                                search_query=memory_match.search_query,
                            )
                        ],
                        needs_clarification=False,
                    )
            live_checkout_store: LiveCheckoutStore | None = context.bot_data.get(
                "live_checkout_store"
            )
            live_checkout_service: SwiggyLiveCheckoutService | None = (
                context.bot_data.get("swiggy_checkout_service")
            )
            message_id = getattr(message, "message_id", None)
            received_at = getattr(message, "date", None)
            update_id = getattr(update, "update_id", None)
            open_live_quote = None
            if live_checkout_store is not None and received_at is not None:
                open_live_quote = await asyncio.to_thread(
                    live_checkout_store.get_open_quote,
                    allowed_chat_id,
                    at=received_at,
                )
            if parse_result.needs_clarification:
                if open_live_quote is not None and live_checkout_service is not None:
                    if update_id is None or message_id is None or received_at is None:
                        raise RuntimeError("Telegram confirmation metadata is missing")
                    live_result = await asyncio.to_thread(
                        live_checkout_service.confirm,
                        allowed_chat_id,
                        None,
                        transcription.text,
                        confirmation_update_id=update_id,
                        confirmation_message_id=message_id,
                        received_at=received_at,
                    )
                    live_checkout_result = live_result
                    interpretation = render_live_checkout_result(live_result)
                else:
                    quote_store: QuoteStore = context.bot_data["quote_store"]
                    if is_bare_affirmation(transcription.text):
                        if update_id is None or message_id is None or received_at is None:
                            raise RuntimeError("Telegram confirmation metadata is missing")
                        confirmation_result = await asyncio.to_thread(
                            quote_store.record_bare_affirmation,
                            allowed_chat_id,
                            confirmation_update_id=update_id,
                            confirmation_message_id=message_id,
                            received_at=received_at,
                        )
                        interpretation = render_confirmation_result(confirmation_result)
                    elif is_confirmation_like_utterance(transcription.text):
                        if update_id is None or message_id is None or received_at is None:
                            raise RuntimeError("Telegram confirmation metadata is missing")
                        confirmation_result = await asyncio.to_thread(
                            quote_store.record_unclear_amount,
                            allowed_chat_id,
                            confirmation_update_id=update_id,
                            confirmation_message_id=message_id,
                            received_at=received_at,
                        )
                        interpretation = render_confirmation_result(confirmation_result)
                    else:
                        if (
                            catalog_session_store is not None
                            and update_id is not None
                            and received_at is not None
                            and parse_result.clarification_question_hi is not None
                        ):
                            await asyncio.to_thread(
                                catalog_session_store.save_pending_clarification,
                                allowed_chat_id,
                                original_transcript=(
                                    pending_clarification.original_transcript
                                    if pending_clarification is not None
                                    else transcription.text
                                ),
                                question_hi=parse_result.clarification_question_hi,
                                source_update_id=update_id,
                                created_at=received_at,
                            )
                            clarification_script = (
                                parse_result.clarification_question_hi
                            )
                            speech_synthesizer: SpeechSynthesizer = context.bot_data[
                                "speech_synthesizer"
                            ]
                            synthesis = await asyncio.to_thread(
                                speech_synthesizer.synthesize,
                                clarification_script,
                                quote_audio_path,
                            )
                            tts_seconds = synthesis.elapsed_seconds
                        await asyncio.to_thread(
                            quote_store.invalidate_current_quote, allowed_chat_id
                        )
                        interpretation = render_cart_interpretation(parse_result)
            else:
                cart_store: CartStore = context.bot_data["cart_store"]
                request_key = (
                    f"telegram:{allowed_chat_id}:{update_id}"
                    if update_id is not None
                    else None
                )
                swiggy_preview_service = context.bot_data.get(
                    "swiggy_preview_service"
                )
                live_preview_requests = _live_swiggy_preview_requests(
                    parse_result, swiggy_preview_service
                )
                catalog_queries = _catalog_discovery_queries(parse_result)
                catalog_discovery_service = context.bot_data.get(
                    "catalog_discovery_service"
                )
                if catalog_queries is not None:
                    if catalog_discovery_service is None:
                        interpretation = (
                            "अभी Swiggy पर खोज उपलब्ध नहीं है।\n"
                            "कोई order नहीं हुआ।"
                        )
                    else:
                        if live_checkout_store is not None:
                            await asyncio.to_thread(
                                live_checkout_store.cancel_open_quote,
                                allowed_chat_id,
                            )
                        quote_store = context.bot_data["quote_store"]
                        await asyncio.to_thread(
                            quote_store.invalidate_current_quote,
                            allowed_chat_id,
                        )
                        try:
                            memory_preference_unavailable = False
                            if memory_match is not None:
                                try:
                                    preferred_discovery = await asyncio.to_thread(
                                        catalog_discovery_service.discover,
                                        catalog_queries[0],
                                        (),
                                        required_pack=memory_match.preferred_pack,
                                    )
                                except CatalogDiscoveryError as exc:
                                    logger.info(
                                        "Remembered Swiggy variant was not usable; "
                                        "trying generic product: %s",
                                        exc,
                                    )
                                    preferred_discovery = None

                                narrowed_preference = (
                                    narrow_memory_discovery(
                                        preferred_discovery,
                                        product=memory_match.product,
                                        preferred_brand=memory_match.preferred_brand,
                                        preferred_pack=memory_match.preferred_pack,
                                        limit=1,
                                    )
                                    if preferred_discovery is not None
                                    else None
                                )
                                if (
                                    narrowed_preference is not None
                                    and narrowed_preference.choices
                                ):
                                    discovery = narrowed_preference
                                    catalog_exact_auto_select = True
                                else:
                                    memory_preference_unavailable = True
                                    generic_discovery = await asyncio.to_thread(
                                        catalog_discovery_service.discover,
                                        memory_match.fallback_search_query,
                                        (),
                                        required_pack=memory_match.preferred_pack,
                                    )
                                    discovery = narrow_memory_discovery(
                                        generic_discovery,
                                        product=memory_match.product,
                                        preferred_brand=None,
                                        preferred_pack=memory_match.preferred_pack,
                                    )
                                    if not discovery.choices:
                                        raise CatalogDiscoveryError(
                                            "Generic pack fallback returned no available choices"
                                        )
                            else:
                                discovery = await asyncio.to_thread(
                                    catalog_discovery_service.discover,
                                    catalog_queries[0],
                                    catalog_queries[1:],
                                )
                            if catalog_exact_auto_select and memory_match is not None:
                                exact_choice = discovery.choices[0]
                                interpretation = (
                                    f"{render_preference_match(memory_match)}\n\n"
                                    "Swiggy पर आपकी पसंद मिली\n"
                                    f"{exact_choice.name} · "
                                    f"{exact_choice.pack_size or 'pack size नहीं मिला'} · "
                                    f"{exact_choice.price_display or 'price नहीं मिला'} · उपलब्ध\n"
                                    "यही item आपकी shopping list में जोड़ दिया है।\n"
                                    "अभी कोई order नहीं हुआ।"
                                )
                            else:
                                interpretation = render_catalog_discovery(discovery)
                            if memory_match is not None and not catalog_exact_auto_select:
                                fallback_note = (
                                    "\nयाद किया हुआ exact विकल्प उपलब्ध नहीं मिला, "
                                    "इसलिए उसी product और pack के दूसरे brands दिखा रही हूँ।\n"
                                    "अभी इनमें से कोई विकल्प चुना या cart में जोड़ा नहीं गया।\n"
                                    if memory_preference_unavailable
                                    else "\n"
                                )
                                interpretation = (
                                    f"{render_preference_match(memory_match)}"
                                    f"{fallback_note}\n"
                                    f"{interpretation}"
                                )
                            if catalog_exact_auto_select:
                                exact_choice = discovery.choices[0]
                                catalog_discovery_script = (
                                    "आपकी पसंद वाला exact item मिल गया है। "
                                    f"{exact_choice.name}, "
                                    f"{exact_choice.pack_size or 'पैक का आकार नहीं मिला'}, "
                                    f"{exact_choice.price_display or 'कीमत नहीं मिली'}। "
                                    "इसे pending shopping list में जोड़ दिया है। "
                                    "अभी स्विगी cart नहीं बदला और कोई order नहीं हुआ। "
                                    "अगली चीज़ बोलिए, या सूची पूरी होने पर done कहिए।"
                                )
                            else:
                                catalog_discovery_script = (
                                    build_hindi_catalog_discovery_script(discovery)
                                )
                            if memory_match is not None and not catalog_exact_auto_select:
                                spoken_fallback = (
                                    "याद किया हुआ exact ब्रांड और पैक उपलब्ध नहीं मिला। "
                                    "इसलिए उसी product और pack के दूसरे उपलब्ध brands बता रही हूँ। "
                                    "आपके चुनने तक cart में कुछ नहीं जोड़ा जाएगा। "
                                    if memory_preference_unavailable
                                    else ""
                                )
                                catalog_discovery_script = (
                                    "आपकी पसंद के अनुसार खोज रही हूँ। "
                                    f"{memory_match.product}, "
                                    f"{memory_match.preferred_brand or 'कोई खास ब्रांड नहीं'}, "
                                    f"{memory_match.preferred_pack or 'कोई खास पैक नहीं'}। "
                                    f"{spoken_fallback}"
                                    f"{catalog_discovery_script}"
                                )
                            speech_synthesizer: SpeechSynthesizer = context.bot_data[
                                "speech_synthesizer"
                            ]
                            synthesis = await asyncio.to_thread(
                                speech_synthesizer.synthesize,
                                catalog_discovery_script,
                                quote_audio_path,
                            )
                            tts_seconds = synthesis.elapsed_seconds
                            catalog_discovery_ready = True
                            catalog_discovery_to_present = discovery
                        except CatalogDiscoveryError as exc:
                            logger.warning(
                                "Swiggy catalogue discovery failed safely: %s", exc
                            )
                            interpretation = (
                                "Swiggy पर सही विकल्प नहीं मिला।\n"
                                "कृपया product, brand या size थोड़ा साफ़ बोलिए।\n"
                                "कोई order नहीं हुआ।"
                            )
                            if memory_match is not None:
                                interpretation = (
                                    f"{render_preference_match(memory_match)}\n\n"
                                    "याद किया हुआ exact विकल्प अभी नहीं मिला।\n"
                                    f"{interpretation}"
                                )
                elif any(
                    action.type is ActionType.DISCOVER
                    for action in parse_result.actions
                ):
                    interpretation = (
                        "कुछ सामान के लिए सही brand या type जानना ज़रूरी है। "
                        "मैंने अभी सूची नहीं बदली है। कृपया उनका brand या type बताइए।"
                    )
                elif live_preview_requests is not None:
                    try:
                        live_preview = await asyncio.to_thread(
                            swiggy_preview_service.prepare_many_and_clear,
                            live_preview_requests,
                        )
                        interpretation = render_live_swiggy_preview(
                            live_preview,
                            address_label=context.bot_data.get(
                                "swiggy_address_label"
                            ),
                            checkout_enabled=bool(
                                context.bot_data.get("swiggy_checkout_enabled")
                            ),
                        )
                        live_preview_to_present = live_preview
                        live_preview_script = build_hindi_live_preview_script(
                            live_preview,
                            address_label=context.bot_data.get(
                                "swiggy_address_label"
                            ),
                            checkout_enabled=bool(
                                context.bot_data.get("swiggy_checkout_enabled")
                            ),
                            guardian_dry_run_enabled=bool(
                                context.bot_data.get("guardian_dry_run_enabled")
                            ),
                        )
                        speech_synthesizer: SpeechSynthesizer = context.bot_data[
                            "speech_synthesizer"
                        ]
                        synthesis = await asyncio.to_thread(
                            speech_synthesizer.synthesize,
                            live_preview_script,
                            quote_audio_path,
                        )
                        tts_seconds = synthesis.elapsed_seconds
                        swiggy_live_previewed = True
                    except SwiggyPreviewError as exc:
                        logger.warning("Swiggy live preview failed safely: %s", exc)
                        if exc.cleanup_uncertain:
                            interpretation = (
                                "LIVE SWIGGY PREVIEW नहीं बन पाया।\n"
                                "Swiggy cart खाली है या नहीं, यह जाँचा नहीं जा सका। "
                                "कृपया Swiggy app में cart देखें।\n"
                                "कोई checkout या order नहीं किया गया।"
                            )
                        else:
                            interpretation = (
                                "LIVE SWIGGY PREVIEW अभी नहीं बन पाया।\n"
                                "कोई checkout, order या payment नहीं किया गया।"
                            )
                elif (
                    parse_result.actions[0].type is ActionType.CONFIRM
                    and open_live_quote is not None
                    and live_checkout_service is not None
                ):
                    amount_paise = parse_result.actions[0].confirmation_amount_paise
                    if (
                        update_id is None
                        or message_id is None
                        or received_at is None
                        or amount_paise is None
                    ):
                        raise RuntimeError("Telegram confirmation metadata is missing")
                    live_result = await asyncio.to_thread(
                        live_checkout_service.confirm,
                        allowed_chat_id,
                        amount_paise,
                        transcription.text,
                        confirmation_update_id=update_id,
                        confirmation_message_id=message_id,
                        received_at=received_at,
                    )
                    live_checkout_result = live_result
                    live_checkout_persisted = live_result.outcome in {
                        LiveCheckoutOutcome.CHECKOUT_DISABLED,
                        LiveCheckoutOutcome.ORDERED,
                        LiveCheckoutOutcome.RECONCILED,
                        LiveCheckoutOutcome.UNKNOWN,
                        LiveCheckoutOutcome.ALREADY_STARTED,
                        LiveCheckoutOutcome.GUARDIAN_REQUIRED,
                        LiveCheckoutOutcome.GUARDIAN_DECLINED,
                        LiveCheckoutOutcome.GUARDIAN_EXPIRED,
                        LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED,
                    }
                    durable_edit = live_checkout_persisted
                    if (
                        live_result.outcome
                        in {LiveCheckoutOutcome.ORDERED, LiveCheckoutOutcome.RECONCILED}
                        and catalog_session_store is not None
                    ):
                        await asyncio.to_thread(
                            catalog_session_store.close_session,
                            allowed_chat_id,
                            reason="order_confirmed",
                            closed_at=received_at,
                        )
                    interpretation = render_live_checkout_result(live_result)
                elif parse_result.actions[0].type is ActionType.CONFIRM:
                    amount_paise = parse_result.actions[0].confirmation_amount_paise
                    if (
                        update_id is None
                        or message_id is None
                        or received_at is None
                        or amount_paise is None
                    ):
                        raise RuntimeError("Telegram confirmation metadata is missing")
                    quote_store = context.bot_data["quote_store"]
                    confirmation_result = await asyncio.to_thread(
                        quote_store.confirm_current_quote,
                        allowed_chat_id,
                        amount_paise,
                        confirmation_update_id=update_id,
                        confirmation_message_id=message_id,
                        received_at=received_at,
                    )
                    confirmation_accepted = confirmation_result.accepted
                    durable_edit = confirmation_result.accepted
                    if confirmation_result.quote_id is not None and (
                        confirmation_result.accepted
                        or confirmation_result.outcome
                        is ConfirmationOutcome.ALREADY_CONFIRMED
                    ):
                        order_store: MockOrderStore = context.bot_data["order_store"]
                        mock_order_result = await asyncio.to_thread(
                            order_store.create_from_confirmed_quote,
                            allowed_chat_id,
                            confirmation_result.quote_id,
                        )
                        durable_edit = True
                        mock_order_saved = True
                        interpretation = render_mock_order_receipt(
                            mock_order_result.order,
                            replayed=mock_order_result.replayed,
                        )
                    else:
                        interpretation = render_confirmation_result(confirmation_result)
                elif parse_result.actions[0].type is ActionType.CANCEL:
                    if open_live_quote is not None and live_checkout_store is not None:
                        cancelled = await asyncio.to_thread(
                            live_checkout_store.cancel_open_quote, allowed_chat_id
                        )
                        interpretation = (
                            "Live Swiggy quote रद्द कर दिया गया। कोई असली ऑर्डर या भुगतान नहीं हुआ।"
                            if cancelled
                            else "Live Swiggy checkout अब रद्द नहीं किया जा सकता; Swiggy app जाँचें।"
                        )
                        durable_edit = cancelled
                        cancellation_saved = cancelled
                    else:
                        try:
                            cancel_result = await asyncio.to_thread(
                                cart_store.cancel_current,
                                allowed_chat_id,
                                request_key=request_key,
                            )
                            durable_edit = True
                            cancellation_saved = True
                            interpretation = render_cancel_result(cancel_result)
                        except CartEditRejected as exc:
                            interpretation = f"कार्ट रद्द नहीं हुआ:\n{exc.user_message_hi}"
                else:
                    if open_live_quote is not None and live_checkout_store is not None:
                        await asyncio.to_thread(
                            live_checkout_store.cancel_open_quote, allowed_chat_id
                        )
                    try:
                        if parse_result.actions[0].type is ActionType.REPEAT_LAST:
                            edit_result = await asyncio.to_thread(
                                cart_store.repeat_last_order,
                                allowed_chat_id,
                                request_key=request_key,
                            )
                        else:
                            edit_result = await asyncio.to_thread(
                                cart_store.apply_actions,
                                allowed_chat_id,
                                parse_result.actions,
                                request_key=request_key,
                            )
                        durable_edit = True
                        if edit_result.snapshot.lines:
                            quote_store: QuoteStore = context.bot_data["quote_store"]
                            try:
                                quote = await asyncio.to_thread(
                                    quote_store.prepare_quote,
                                    allowed_chat_id,
                                    expected_cart_version=edit_result.snapshot.version,
                                )
                                interpretation = render_prepared_quote(
                                    quote, replayed=edit_result.replayed
                                )
                                if quote.status == "prepared":
                                    quote_script = build_hindi_quote_script(quote)
                                    speech_synthesizer: SpeechSynthesizer = context.bot_data[
                                        "speech_synthesizer"
                                    ]
                                    synthesis = await asyncio.to_thread(
                                        speech_synthesizer.synthesize,
                                        quote_script,
                                        quote_audio_path,
                                    )
                                    tts_seconds = synthesis.elapsed_seconds
                                    quote_to_present = quote
                            except QuotePreparationError as exc:
                                logger.warning("Quote preparation rejected: %s", exc)
                                interpretation = (
                                    render_saved_cart(
                                        edit_result.snapshot,
                                        replayed=edit_result.replayed,
                                    )
                                    + "\n\nकोट सुरक्षित रूप से नहीं बन पाया।"
                                )
                        else:
                            interpretation = render_saved_cart(
                                edit_result.snapshot, replayed=edit_result.replayed
                            )
                    except CartEditRejected as exc:
                        interpretation = f"कार्ट नहीं बदला:\n{exc.user_message_hi}"

            if (
                cancellation_saved
                and catalog_session_store is not None
                and received_at is not None
            ):
                await asyncio.to_thread(
                    catalog_session_store.close_session,
                    allowed_chat_id,
                    reason="cancelled",
                    closed_at=received_at,
                )

            response_message = await message.reply_text(
                "मैंने सुना:\n"
                f"{transcription.text}\n\n"
                f"{interpretation}"
            )
            if (
                catalog_discovery_to_present is not None
                and catalog_session_store is not None
            ):
                response_message_id = getattr(response_message, "message_id", None)
                update_id = getattr(update, "update_id", None)
                presented_at = getattr(response_message, "date", None) or getattr(
                    message, "date", None
                )
                if (
                    response_message_id is None
                    or update_id is None
                    or presented_at is None
                ):
                    raise RuntimeError("Catalogue presentation metadata is missing")
                try:
                    await asyncio.to_thread(
                        catalog_session_store.present_choices,
                        allowed_chat_id,
                        catalog_discovery_to_present,
                        presented_update_id=update_id,
                        presented_message_id=response_message_id,
                        presented_at=presented_at,
                    )
                    if catalog_exact_auto_select:
                        await asyncio.to_thread(
                            catalog_session_store.select_choice,
                            allowed_chat_id,
                            1,
                            request_key=(
                                f"telegram:{allowed_chat_id}:{update_id}:catalog-exact"
                            ),
                            selected_at=presented_at,
                        )
                        catalog_exact_selected = True
                except Exception:
                    logger.exception("Catalogue result was not persisted safely")
                    if catalog_exact_auto_select:
                        await message.reply_text(
                            "ऊपर मिला exact item pending list में नहीं जुड़ा। "
                            "कोई order नहीं हुआ; कृपया product फिर से बोलिए।"
                        )
                    else:
                        await message.reply_text(
                            "ऊपर के numbered options active नहीं हुए। अभी उनका नंबर मत चुनिए; "
                            "कृपया product फिर से बोलिए।"
                        )
                    return
                catalog_choices_persisted = True

            if live_preview_to_present is not None and live_checkout_store is not None:
                response_message_id = getattr(response_message, "message_id", None)
                presented_at = (
                    getattr(response_message, "date", None) or received_at
                )
                if (
                    response_message_id is None
                    or update_id is None
                    or presented_at is None
                ):
                    raise RuntimeError("Live preview delivery metadata is missing")
                if catalog_session_store is not None:
                    try:
                        await asyncio.to_thread(
                            catalog_session_store.apply_exact_edits,
                            allowed_chat_id,
                            additions=_preview_exact_additions(live_preview_to_present),
                            removals=(),
                            request_key=(
                                f"telegram:{allowed_chat_id}:{update_id}:canonical-preview"
                            ),
                            edited_at=presented_at,
                        )
                        durable_edit = True
                    except (CatalogSessionError, ValueError):
                        logger.exception("Live preview was not saved to the canonical list")
                        await message.reply_text(
                            "ऊपर का preview shopping list में सुरक्षित नहीं हुआ। "
                            "उस total की पुष्टि मत कीजिए; कृपया सामान फिर से बोलिए।"
                        )
                        return
                await asyncio.to_thread(
                    live_checkout_store.present_preview,
                    allowed_chat_id,
                    live_preview_to_present,
                    address_label=context.bot_data["swiggy_address_label"],
                    presented_update_id=update_id,
                    presented_message_id=response_message_id,
                    presented_at=presented_at,
                )
                durable_edit = True

            if (
                live_checkout_result is not None
                and live_checkout_result.outcome
                is LiveCheckoutOutcome.GUARDIAN_REQUIRED
                and live_checkout_result.quote is not None
                and live_checkout_store is not None
            ):
                try:
                    approval = await asyncio.to_thread(
                        live_checkout_store.get_guardian_approval,
                        live_checkout_result.quote.quote_id,
                    )
                    if approval is None:
                        raise RuntimeError("Guardian approval request is missing")
                    if approval.delivered_at is None:
                        guardian_notifier: GuardianNotifier = context.bot_data[
                            "guardian_notifier"
                        ]
                        guardian_message_id = await guardian_notifier.send_approval(
                            render_guardian_approval_request(live_checkout_result),
                            live_checkout_result.quote.quote_id,
                        )
                        await asyncio.to_thread(
                            live_checkout_store.mark_guardian_approval_delivered,
                            live_checkout_result.quote.quote_id,
                            guardian_message_id,
                        )
                except Exception:
                    logger.exception("Guardian approval request delivery failed")
                    try:
                        await message.reply_text(
                            "Guardian approval request नहीं पहुँच पाया। कोई order नहीं हुआ। "
                            "उसी total की पुष्टि फिर से भेजकर delivery retry कर सकती हैं।"
                        )
                    except Exception:
                        logger.exception("Guardian delivery warning also failed")

            if (
                live_checkout_result is not None
                and live_checkout_result.outcome
                in {
                    LiveCheckoutOutcome.ORDERED,
                    LiveCheckoutOutcome.RECONCILED,
                    LiveCheckoutOutcome.UNKNOWN,
                }
                and live_checkout_result.quote is not None
                and live_checkout_store is not None
            ):
                notification_kind = (
                    "guardian_unknown"
                    if live_checkout_result.outcome is LiveCheckoutOutcome.UNKNOWN
                    else "guardian_ordered"
                )
                try:
                    guardian_notifier = context.bot_data["guardian_notifier"]
                    guardian_message_id = await guardian_notifier.send(
                        render_guardian_live_checkout_fyi(live_checkout_result)
                    )
                    await asyncio.to_thread(
                        live_checkout_store.mark_guardian_notification_delivered,
                        live_checkout_result.quote.quote_id,
                        notification_kind,
                        guardian_message_id,
                    )
                except Exception:
                    logger.exception(
                        "Live checkout persisted but guardian notification failed"
                    )

                if live_checkout_result.outcome in {
                    LiveCheckoutOutcome.ORDERED,
                    LiveCheckoutOutcome.RECONCILED,
                }:
                    try:
                        preference_store: PreferenceStore = context.bot_data[
                            "preference_store"
                        ]
                        review = await asyncio.to_thread(
                            preference_store.prepare_review,
                            allowed_chat_id,
                            live_checkout_result.quote,
                        )
                        if review.delivered_at is None:
                            review_message = await message.reply_text(
                                render_review(review)
                            )
                            review_message_id = getattr(
                                review_message, "message_id", None
                            )
                            if review_message_id is None:
                                raise RuntimeError(
                                    "Preference review message ID is missing"
                                )
                            await asyncio.to_thread(
                                preference_store.mark_review_delivered,
                                review.review_id,
                                review_message_id,
                            )
                    except Exception:
                        logger.exception(
                            "Live order persisted but preference review failed"
                        )

            if mock_order_result is not None:
                order_store = context.bot_data["order_store"]
                response_message_id = getattr(response_message, "message_id", None)
                if response_message_id is None:
                    raise RuntimeError("Telegram receipt message ID is missing")
                order = await asyncio.to_thread(
                    order_store.mark_user_receipt_delivered,
                    mock_order_result.order.order_id,
                    allowed_chat_id,
                    response_message_id,
                )
                if order.guardian_fyi_delivered_at is None:
                    guardian_notifier: GuardianNotifier = context.bot_data[
                        "guardian_notifier"
                    ]
                    guardian_message_id = await guardian_notifier.send(
                        render_guardian_fyi(order)
                    )
                    await asyncio.to_thread(
                        order_store.mark_guardian_fyi_delivered,
                        order.order_id,
                        allowed_chat_id,
                        guardian_message_id,
                    )

            if cancel_result is not None and cancel_result.mock_order_id is not None:
                order_store = context.bot_data["order_store"]
                cancelled_order = await asyncio.to_thread(
                    order_store.get_order, cancel_result.mock_order_id
                )
                if cancelled_order.guardian_cancel_delivered_at is None:
                    guardian_notifier = context.bot_data["guardian_notifier"]
                    guardian_message_id = await guardian_notifier.send(
                        render_guardian_cancel_fyi(cancelled_order)
                    )
                    await asyncio.to_thread(
                        order_store.mark_guardian_cancel_delivered,
                        cancelled_order.order_id,
                        allowed_chat_id,
                        guardian_message_id,
                    )

            readback_script = (
                quote_script
                or live_preview_script
                or catalog_discovery_script
                or clarification_script
            )
            if (
                readback_script is not None
                and (
                    quote_to_present is not None
                    or live_preview_to_present is not None
                    or catalog_discovery_ready
                    or clarification_script is not None
                )
            ):
                with quote_audio_path.open("rb") as audio_file:
                    voice_message = await message.reply_voice(
                        voice=audio_file,
                        caption=(
                            "सामान pending shopping list में जोड़ दिया है।"
                            if catalog_exact_auto_select
                            else "Swiggy पर मिले विकल्प। अपना विकल्प चुनिए।"
                            if catalog_discovery_ready
                            else "एक छोटी-सी जानकारी चाहिए। कृपया जवाब दें।"
                            if clarification_script is not None
                            else "कृपया सामान और कुल राशि जाँचकर COD से पुष्टि करें।"
                        ),
                    )
                voice_delivered = True
                if quote_to_present is not None:
                    voice_message_id = getattr(voice_message, "message_id", None)
                    update_id = getattr(update, "update_id", None)
                    if voice_message_id is None or update_id is None:
                        raise RuntimeError("Telegram delivery identifiers are missing")
                    quote_store = context.bot_data["quote_store"]
                    await asyncio.to_thread(
                        quote_store.mark_presented,
                        quote_to_present.quote_id,
                        allowed_chat_id,
                        expected_cart_version=quote_to_present.cart_version,
                        presented_update_id=update_id,
                        presented_voice_message_id=voice_message_id,
                        spoken_script=readback_script,
                    )
                    quote_presented = True

            total_seconds = perf_counter() - started
            logger.info(
                "Voice note processed: ack=%.2fs download=%.2fs convert=%.2fs "
                "stt=%.2fs parse=%.2fs tts=%.2fs total=%.2fs clarification=%s "
                "quote_presented=%s swiggy_live_previewed=%s",
                acknowledgement_seconds,
                download_seconds,
                conversion_seconds,
                transcription.elapsed_seconds,
                parse_seconds,
                tts_seconds,
                total_seconds,
                parse_result.needs_clarification,
                quote_to_present is not None,
                swiggy_live_previewed,
            )
    except Exception:
        if durable_edit:
            logger.exception("Post-commit Telegram response failed")
            try:
                if live_checkout_persisted:
                    await message.reply_text(
                        "Live checkout की स्थिति सेव है। पुष्टि दोबारा मत भेजिए। "
                        "कृपया Swiggy app में Orders जाँचें।"
                    )
                elif mock_order_saved:
                    await message.reply_text(
                        "MOCK ORDER सेव है—कोई असली खरीद नहीं हुई। "
                        "डेमो संदेश पूरा नहीं पहुँच पाया; वही कुल दोबारा बोलने पर "
                        "दूसरा ऑर्डर नहीं बनेगा।"
                    )
                elif cancellation_saved:
                    await message.reply_text(
                        "कार्ट cancellation सेव है। कोई असली ऑर्डर या भुगतान नहीं हुआ।"
                    )
                elif confirmation_accepted:
                    await message.reply_text(
                        "डेमो कार्ट की पुष्टि सेव हो गई है। पुष्टि दोबारा मत भेजिए। "
                        "कोई ऑर्डर नहीं बनाया गया।"
                    )
                else:
                    await message.reply_text(
                        "कार्ट का बदलाव सेव है, लेकिन आवाज़ वाला कोट सक्रिय नहीं हुआ। "
                        "वही सामान दोबारा मत भेजिए और अभी पुष्टि मत कीजिए।"
                    )
            except Exception:
                logger.exception("Post-commit safety warning also failed")
        elif catalog_exact_selected:
            logger.exception("Post-selection Telegram response failed")
            try:
                await message.reply_text(
                    "Exact item pending shopping list में सुरक्षित है। Audio पूरा नहीं पहुँचा, "
                    "लेकिन item दोबारा मत भेजिए। अभी कोई असली order नहीं हुआ।"
                )
            except Exception:
                logger.exception("Exact-selection safety warning also failed")
        elif catalog_choices_persisted:
            logger.exception("Post-presentation Telegram response failed")
            try:
                await message.reply_text(
                    "Numbered options session में सुरक्षित हैं। Audio पूरा नहीं पहुँचा, "
                    "लेकिन आप पहला या दूसरा option चुन सकती हैं।"
                )
            except Exception:
                logger.exception("Catalogue-session safety warning also failed")
        else:
            logger.exception("Voice-note processing failed before cart commit")
            await message.reply_text("आवाज़ समझ नहीं पाई। कृपया फिर से बोलिए।")


def build_application(
    settings: Settings,
    *,
    transcriber: SpeechTranscriber | None = None,
    cart_parser: CartParser | None = None,
    cart_store: CartStore | None = None,
    quote_store: QuoteStore | None = None,
    order_store: MockOrderStore | None = None,
    guardian_notifier: GuardianNotifier | None = None,
    speech_synthesizer: SpeechSynthesizer | None = None,
    catalog_discovery_service: SwiggyCatalogDiscoveryService | None = None,
    swiggy_preview_service: SwiggyLivePreviewService | None = None,
    live_checkout_store: LiveCheckoutStore | None = None,
    swiggy_checkout_service: SwiggyLiveCheckoutService | None = None,
    preference_store: PreferenceStore | None = None,
    mum_memory: MumMemory | None = None,
    mum_memory_file_store: MumMemoryFileStore | None = None,
    catalog_session_store: CatalogSessionStore | None = None,
    database_path: str | Path | None = None,
) -> Application:
    application = Application.builder().token(settings.telegram_bot_token).build()
    application.bot_data["allowed_chat_id"] = settings.telegram_allowed_chat_id
    application.bot_data["transcriber"] = transcriber or SpeechTranscriber(
        api_key=settings.openai_api_key
    )
    application.bot_data["cart_parser"] = cart_parser or CartParser(
        api_key=settings.openai_api_key
    )
    default_database_path = (
        Path(__file__).resolve().parents[2] / ".runtime" / "dadi_cart.db"
    )
    application.bot_data["cart_store"] = cart_store or CartStore(
        database_path or default_database_path
    )
    application.bot_data["quote_store"] = quote_store or QuoteStore(
        database_path or default_database_path
    )
    application.bot_data["order_store"] = order_store or MockOrderStore(
        database_path or default_database_path
    )
    application.bot_data["preference_store"] = preference_store or PreferenceStore(
        database_path or default_database_path
    )
    memory_path = Path(__file__).resolve().parents[2] / "MUM_MEMORY.md"
    application.bot_data["mum_memory_file_store"] = (
        mum_memory_file_store or MumMemoryFileStore(memory_path)
    )
    application.bot_data["mum_memory"] = mum_memory or MumMemory.load(memory_path)
    application.bot_data["catalog_session_store"] = (
        catalog_session_store
        or CatalogSessionStore(database_path or default_database_path)
    )
    application.bot_data["guardian_notifier"] = guardian_notifier or GuardianNotifier(
        settings.telegram_guardian_bot_token,
        settings.telegram_allowed_chat_id,
    )
    application.bot_data["speech_synthesizer"] = (
        speech_synthesizer or SpeechSynthesizer(api_key=settings.openai_api_key)
    )
    if settings.swiggy_live_preview_enabled:
        if settings.swiggy_address_label is None:
            raise ValueError("Swiggy address label is required for live preview")
        application.bot_data["swiggy_preview_service"] = (
            swiggy_preview_service
            or SwiggyLivePreviewService(
                address_label=settings.swiggy_address_label,
                auth_dir=settings.swiggy_mcp_auth_dir,
            )
        )
        application.bot_data["catalog_discovery_service"] = (
            catalog_discovery_service
            or (
                SwiggyCatalogDiscoveryService(
                    address_label=settings.swiggy_address_label,
                    auth_dir=settings.swiggy_mcp_auth_dir,
                )
                if settings.swiggy_catalog_discovery_enabled
                else None
            )
        )
        application.bot_data["live_checkout_store"] = (
            live_checkout_store
            or LiveCheckoutStore(database_path or default_database_path)
        )
        application.bot_data["swiggy_checkout_service"] = (
            swiggy_checkout_service
            or SwiggyLiveCheckoutService(
                application.bot_data["live_checkout_store"],
                address_label=settings.swiggy_address_label,
                checkout_enabled=settings.swiggy_live_checkout_enabled,
                guardian_dry_run_enabled=settings.guardian_approval_dry_run_enabled,
                auth_dir=settings.swiggy_mcp_auth_dir,
            )
        )
        application.bot_data["swiggy_address_label"] = settings.swiggy_address_label
        application.bot_data["swiggy_checkout_enabled"] = (
            settings.swiggy_live_checkout_enabled
        )
        application.bot_data["guardian_dry_run_enabled"] = (
            settings.guardian_approval_dry_run_enabled
        )
    else:
        application.bot_data["swiggy_preview_service"] = None
        application.bot_data["catalog_discovery_service"] = None
        application.bot_data["live_checkout_store"] = None
        application.bot_data["swiggy_checkout_service"] = None
        application.bot_data["swiggy_address_label"] = None
        application.bot_data["swiggy_checkout_enabled"] = False
        application.bot_data["guardian_dry_run_enabled"] = False
    application.add_handler(CommandHandler("start", handle_start))
    application.add_handler(CommandHandler("reset", handle_reset))
    application.add_handler(MessageHandler(filters.VOICE, handle_voice))
    return application
