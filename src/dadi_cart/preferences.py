"""Explicit, correctable preference memory for the live Swiggy flow."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
from pathlib import Path
import re
import sqlite3

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.live_checkout import LiveQuoteSnapshot


class PreferenceError(ValueError):
    """Raised when a preference change cannot be applied safely."""


class PreferenceCommandType(str, Enum):
    LOAD_USUAL = "load_usual"
    SAVE_USUAL = "save_usual"
    FORGET_USUAL = "forget_usual"
    LIST_MEMORY = "list_memory"
    LEARN = "learn"
    FORGET = "forget"
    CLARIFY = "clarify"


@dataclass(frozen=True)
class PreferenceCommand:
    type: PreferenceCommandType
    product_ids: tuple[str, ...] = ()
    all_items: bool = False


@dataclass(frozen=True)
class PreferenceLine:
    product_id: str
    quantity: int


@dataclass(frozen=True)
class UsualCartSnapshot:
    version: int
    status: str
    source_live_quote_id: int
    lines: tuple[PreferenceLine, ...]


@dataclass(frozen=True)
class PreferenceMemory:
    memory_id: int
    product_id: str
    quantity: int
    status: str
    source_live_quote_id: int


@dataclass(frozen=True)
class PreferenceReview:
    review_id: int
    source_live_quote_id: int
    learn_options: tuple[PreferenceLine, ...]
    forget_options: tuple[PreferenceMemory, ...]
    delivered_at: datetime | None = None


_USUAL_MARKERS = ("usual", "यूज़ुअल", "हमेशा वाला", "hamesha wala")
_FORGET_MARKERS = (
    "bhool jao",
    "भूल जाओ",
    "bhulo",
    "भूलो",
    "forget ",
    "delete from memory",
    "memory se hatao",
    "मेमोरी से हटाओ",
)
_REMEMBER_MARKERS = ("yaad rakho", "याद रखो", "remember", "learn")
_LIST_MARKERS = (
    "kya yaad",
    "क्या याद",
    "what do you remember",
    "memory dikha",
    "मेमोरी दिखा",
)
_CURRENT_ORDER_MARKERS = (
    "is order",
    "इस ऑर्डर",
    "इस order",
    "this order",
    "aaj ke order",
    "आज के ऑर्डर",
    "latest order",
    "last order",
    "update usual",
)
_ALL_MARKERS = ("sab", "सभी", "सारा", "all", "everything", "पूरी")
_LOAD_USUAL_MARKERS = (
    "banao",
    "बनाओ",
    "mangao",
    "मंगाओ",
    "load",
    "phir",
    "फिर",
    "again",
)
_NEGATION_MARKERS = (
    " mat ",
    " मत ",
    " nahi",
    " नहीं",
    " not ",
    " never ",
    "don't",
    "do not",
)
_MEMORY_ROOT_MARKERS = ("याद", "yaad", "remember", "memory", "मेमोरी")
_QUESTION_MARKERS = (
    "?",
    "did you",
    "do you",
    "have you",
    "should ",
    "gaye kya",
    "गए क्या",
    "गये क्या",
)
PREFERENCE_REVIEW_WINDOW = timedelta(hours=24)


def parse_preference_command(transcript: str) -> PreferenceCommand | None:
    """Recognize only explicit memory/usually-cart commands.

    This is deliberately separate from the cart/checkout model schema. A bare yes
    and an ordinary grocery request therefore cannot change memory.
    """

    normalized = " ".join(transcript.casefold().split())
    has_usual = any(marker in normalized for marker in _USUAL_MARKERS)
    has_forget = any(marker in normalized for marker in _FORGET_MARKERS)
    has_remember = any(marker in normalized for marker in _REMEMBER_MARKERS)
    product_ids = _mentioned_product_ids(normalized)
    all_items = any(marker in normalized for marker in _ALL_MARKERS)
    has_list = any(marker in normalized for marker in _LIST_MARKERS)
    padded = f" {normalized} "

    has_memory_root = any(marker in normalized for marker in _MEMORY_ROOT_MARKERS)
    if (has_usual or has_forget or has_remember or has_memory_root) and any(
        marker in padded for marker in _NEGATION_MARKERS
    ):
        return PreferenceCommand(PreferenceCommandType.CLARIFY)
    if has_list:
        return PreferenceCommand(PreferenceCommandType.LIST_MEMORY)
    if (has_usual or has_forget or has_remember or has_memory_root) and any(
        marker in normalized for marker in _QUESTION_MARKERS
    ):
        return PreferenceCommand(PreferenceCommandType.CLARIFY)

    if has_usual:
        if has_forget and has_remember:
            return PreferenceCommand(PreferenceCommandType.CLARIFY)
        if has_forget:
            return PreferenceCommand(PreferenceCommandType.FORGET_USUAL)
        if any(marker in normalized for marker in _CURRENT_ORDER_MARKERS):
            return PreferenceCommand(PreferenceCommandType.SAVE_USUAL)
        if any(
            marker in normalized
            for marker in ("save", "update", "याद रखो", "yaad rakho")
        ):
            return PreferenceCommand(PreferenceCommandType.SAVE_USUAL)
        if any(marker in normalized for marker in _LOAD_USUAL_MARKERS):
            return PreferenceCommand(PreferenceCommandType.LOAD_USUAL)
        return PreferenceCommand(PreferenceCommandType.CLARIFY)

    if has_remember and has_forget:
        return PreferenceCommand(PreferenceCommandType.CLARIFY)
    if has_remember:
        return PreferenceCommand(
            PreferenceCommandType.LEARN, product_ids, all_items
        )
    if has_forget:
        return PreferenceCommand(
            PreferenceCommandType.FORGET, product_ids, all_items
        )
    return None


def _mentioned_product_ids(normalized: str) -> tuple[str, ...]:
    markers = {
        "amul_taaza_1l": ("doodh", "दूध", "milk", "amul", "अमूल"),
        "potato_1kg": ("aloo", "आलू", "potato"),
        "tata_salt_1kg": ("namak", "नमक", "salt"),
        "fortune_sunflower_oil_1l": (
            "tel",
            "तेल",
            "oil",
            "fortune",
            "फॉर्च्यून",
        ),
        "parle_g_800g": ("biscuit", "बिस्कुट", "parle", "पारले"),
    }
    return tuple(
        product_id
        for product_id, aliases in markers.items()
        if any(_contains_marker(normalized, alias) for alias in aliases)
    )


def _contains_marker(text: str, marker: str) -> bool:
    if re.fullmatch(r"[a-z0-9]+", marker):
        return bool(re.search(rf"\b{re.escape(marker)}\b", text))
    return marker in text


class PreferenceStore:
    """SQLite store for one versioned usual cart and explicit item memories."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS usual_carts (
        usual_cart_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat_id INTEGER NOT NULL,
        name_key TEXT NOT NULL CHECK (name_key = 'usual'),
        status TEXT NOT NULL CHECK (status IN ('active', 'forgotten')),
        version INTEGER NOT NULL CHECK (version >= 1),
        source_live_quote_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        forgotten_at TEXT,
        UNIQUE (owner_chat_id, name_key)
    );

    CREATE TABLE IF NOT EXISTS usual_cart_items (
        usual_cart_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
        usual_cart_id INTEGER NOT NULL REFERENCES usual_carts(usual_cart_id) ON DELETE RESTRICT,
        position INTEGER NOT NULL CHECK (position BETWEEN 0 AND 4),
        product_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
        UNIQUE (usual_cart_id, position),
        UNIQUE (usual_cart_id, product_id)
    );

    CREATE TABLE IF NOT EXISTS preference_memories (
        memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat_id INTEGER NOT NULL,
        product_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
        status TEXT NOT NULL CHECK (status IN ('active', 'forgotten')),
        source_live_quote_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        forgotten_at TEXT,
        UNIQUE (owner_chat_id, product_id)
    );

    CREATE TABLE IF NOT EXISTS preference_reviews (
        review_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat_id INTEGER NOT NULL,
        source_live_quote_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN ('pending', 'superseded')),
        created_at TEXT NOT NULL,
        delivered_at TEXT,
        delivered_message_id INTEGER
    );

    CREATE INDEX IF NOT EXISTS idx_preference_reviews_owner
        ON preference_reviews(owner_chat_id, review_id DESC);

    CREATE TABLE IF NOT EXISTS preference_review_options (
        option_id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_id INTEGER NOT NULL REFERENCES preference_reviews(review_id) ON DELETE RESTRICT,
        option_code TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('learn', 'forget')),
        product_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
        source_memory_id INTEGER,
        UNIQUE (review_id, option_code),
        UNIQUE (review_id, kind, product_id)
    );

    CREATE TABLE IF NOT EXISTS preference_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat_id INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        request_key TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(self._SCHEMA)

    def prepare_review(
        self, owner_chat_id: int, quote: LiveQuoteSnapshot
    ) -> PreferenceReview:
        self._validate_ordered_quote(owner_chat_id, quote)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT review_id, owner_chat_id, status
                    FROM preference_reviews WHERE source_live_quote_id = ?
                    """,
                    (quote.quote_id,),
                ).fetchone()
                if existing is None:
                    now = _now()
                    connection.execute(
                        "UPDATE preference_reviews SET status = 'superseded' WHERE owner_chat_id = ? AND status = 'pending'",
                        (owner_chat_id,),
                    )
                    cursor = connection.execute(
                        """
                        INSERT INTO preference_reviews (
                            owner_chat_id, source_live_quote_id, status, created_at
                        ) VALUES (?, ?, 'pending', ?)
                        """,
                        (owner_chat_id, quote.quote_id, now),
                    )
                    review_id = int(cursor.lastrowid)
                    for index, item in enumerate(quote.items, start=1):
                        connection.execute(
                            """
                            INSERT INTO preference_review_options (
                                review_id, option_code, kind, product_id, quantity
                            ) VALUES (?, ?, 'learn', ?, ?)
                            """,
                            (review_id, f"L{index}", item.product_id, item.quantity),
                        )
                    active = connection.execute(
                        """
                        SELECT memory_id, product_id, quantity
                        FROM preference_memories
                        WHERE owner_chat_id = ? AND status = 'active'
                        ORDER BY memory_id
                        """,
                        (owner_chat_id,),
                    ).fetchall()
                    for index, row in enumerate(active, start=1):
                        connection.execute(
                            """
                            INSERT INTO preference_review_options (
                                review_id, option_code, kind, product_id,
                                quantity, source_memory_id
                            ) VALUES (?, ?, 'forget', ?, ?, ?)
                            """,
                            (
                                review_id,
                                f"F{index}",
                                str(row["product_id"]),
                                int(row["quantity"]),
                                int(row["memory_id"]),
                            ),
                        )
                else:
                    if (
                        int(existing["owner_chat_id"]) != owner_chat_id
                        or str(existing["status"]) != "pending"
                    ):
                        raise PreferenceError(
                            "This order's memory review is no longer active"
                        )
                    review_id = int(existing["review_id"])
                review = self._load_review(connection, review_id)
                connection.commit()
                return review
            except Exception:
                connection.rollback()
                raise

    def get_pending_review(self, owner_chat_id: int) -> PreferenceReview | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT review_id, created_at FROM preference_reviews
                WHERE owner_chat_id = ? AND status = 'pending'
                  AND delivered_at IS NOT NULL
                ORDER BY review_id DESC LIMIT 1
                """,
                (owner_chat_id,),
            ).fetchone()
            if row is None:
                return None
            if _review_expired(str(row["created_at"])):
                connection.execute(
                    "UPDATE preference_reviews SET status = 'superseded' WHERE review_id = ?",
                    (int(row["review_id"]),),
                )
                connection.commit()
                return None
            return self._load_review(connection, int(row["review_id"]))

    def mark_review_delivered(
        self, review_id: int, telegram_message_id: int
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE preference_reviews
                SET delivered_at = COALESCE(delivered_at, ?),
                    delivered_message_id = COALESCE(delivered_message_id, ?)
                WHERE review_id = ?
                """,
                (_now(), telegram_message_id, review_id),
            )
            connection.commit()

    def apply_review_selection(
        self,
        owner_chat_id: int,
        *,
        learn_product_ids: tuple[str, ...] = (),
        forget_product_ids: tuple[str, ...] = (),
        request_key: str,
    ) -> tuple[PreferenceMemory, ...]:
        if not learn_product_ids and not forget_product_ids:
            raise PreferenceError("No explicit memory selection was provided")
        if set(learn_product_ids) & set(forget_product_ids):
            raise PreferenceError("The same product cannot be learned and forgotten")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if self._event_exists(connection, request_key):
                    memories = self._list_memories(connection, owner_chat_id)
                    connection.commit()
                    return memories
                row = connection.execute(
                    """
                    SELECT review_id, source_live_quote_id, created_at
                    FROM preference_reviews
                    WHERE owner_chat_id = ? AND status = 'pending'
                      AND delivered_at IS NOT NULL
                    ORDER BY review_id DESC LIMIT 1
                    """,
                    (owner_chat_id,),
                ).fetchone()
                if row is None:
                    raise PreferenceError("There is no completed-order memory review")
                if _review_expired(str(row["created_at"])):
                    connection.execute(
                        "UPDATE preference_reviews SET status = 'superseded' WHERE review_id = ?",
                        (int(row["review_id"]),),
                    )
                    connection.commit()
                    raise PreferenceError("The completed-order memory review has expired")
                review_id = int(row["review_id"])
                options = connection.execute(
                    """
                    SELECT kind, product_id, quantity FROM preference_review_options
                    WHERE review_id = ?
                    """,
                    (review_id,),
                ).fetchall()
                learn_allowed = {
                    str(option["product_id"]): int(option["quantity"])
                    for option in options
                    if option["kind"] == "learn"
                }
                forget_allowed = {
                    str(option["product_id"])
                    for option in options
                    if option["kind"] == "forget"
                }
                if any(product_id not in learn_allowed for product_id in learn_product_ids):
                    raise PreferenceError("Learning selection is not in the latest order")
                if any(product_id not in forget_allowed for product_id in forget_product_ids):
                    raise PreferenceError("Forget selection is not in the review list")
                now = _now()
                source_quote_id = int(row["source_live_quote_id"])
                for product_id in learn_product_ids:
                    connection.execute(
                        """
                        INSERT INTO preference_memories (
                            owner_chat_id, product_id, quantity, status,
                            source_live_quote_id, created_at, updated_at
                        ) VALUES (?, ?, ?, 'active', ?, ?, ?)
                        ON CONFLICT(owner_chat_id, product_id) DO UPDATE SET
                            quantity = excluded.quantity,
                            status = 'active',
                            source_live_quote_id = excluded.source_live_quote_id,
                            updated_at = excluded.updated_at,
                            forgotten_at = NULL
                        """,
                        (
                            owner_chat_id,
                            product_id,
                            learn_allowed[product_id],
                            source_quote_id,
                            now,
                            now,
                        ),
                    )
                    memory_row = connection.execute(
                        """
                        SELECT memory_id FROM preference_memories
                        WHERE owner_chat_id = ? AND product_id = ?
                        """,
                        (owner_chat_id, product_id),
                    ).fetchone()
                    if memory_row is None:
                        raise PreferenceError("Learned memory was not persisted")
                    memory_id = int(memory_row["memory_id"])
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO preference_review_options (
                            review_id, option_code, kind, product_id,
                            quantity, source_memory_id
                        ) VALUES (?, ?, 'forget', ?, ?, ?)
                        """,
                        (
                            review_id,
                            f"FN{memory_id}",
                            product_id,
                            learn_allowed[product_id],
                            memory_id,
                        ),
                    )
                for product_id in forget_product_ids:
                    connection.execute(
                        """
                        UPDATE preference_memories
                        SET status = 'forgotten', updated_at = ?, forgotten_at = ?
                        WHERE owner_chat_id = ? AND product_id = ? AND status = 'active'
                        """,
                        (now, now, owner_chat_id, product_id),
                    )
                self._record_event(
                    connection,
                    owner_chat_id,
                    "review_selection",
                    request_key,
                    {
                        "review_id": review_id,
                        "learn": list(learn_product_ids),
                        "forget": list(forget_product_ids),
                    },
                )
                memories = self._list_memories(connection, owner_chat_id)
                connection.commit()
                return memories
            except Exception:
                connection.rollback()
                raise

    def save_usual(
        self,
        owner_chat_id: int,
        quote: LiveQuoteSnapshot,
        *,
        request_key: str,
    ) -> UsualCartSnapshot:
        self._validate_ordered_quote(owner_chat_id, quote)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if self._event_exists(connection, request_key):
                    snapshot = self._get_usual(connection, owner_chat_id)
                    if snapshot is None:
                        raise PreferenceError("Saved usual cart is unavailable")
                    connection.commit()
                    return snapshot
                row = connection.execute(
                    "SELECT usual_cart_id, version FROM usual_carts WHERE owner_chat_id = ? AND name_key = 'usual'",
                    (owner_chat_id,),
                ).fetchone()
                now = _now()
                if row is None:
                    cursor = connection.execute(
                        """
                        INSERT INTO usual_carts (
                            owner_chat_id, name_key, status, version,
                            source_live_quote_id, created_at, updated_at
                        ) VALUES (?, 'usual', 'active', 1, ?, ?, ?)
                        """,
                        (owner_chat_id, quote.quote_id, now, now),
                    )
                    cart_id = int(cursor.lastrowid)
                    version = 1
                else:
                    cart_id = int(row["usual_cart_id"])
                    version = int(row["version"]) + 1
                    connection.execute(
                        """
                        UPDATE usual_carts SET status = 'active', version = ?,
                            source_live_quote_id = ?, updated_at = ?, forgotten_at = NULL
                        WHERE usual_cart_id = ?
                        """,
                        (version, quote.quote_id, now, cart_id),
                    )
                    connection.execute(
                        "DELETE FROM usual_cart_items WHERE usual_cart_id = ?",
                        (cart_id,),
                    )
                connection.executemany(
                    """
                    INSERT INTO usual_cart_items (
                        usual_cart_id, position, product_id, quantity
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        (cart_id, index, item.product_id, item.quantity)
                        for index, item in enumerate(quote.items)
                    ),
                )
                self._record_event(
                    connection,
                    owner_chat_id,
                    "save_usual",
                    request_key,
                    {
                        "source_live_quote_id": quote.quote_id,
                        "version": version,
                        "items": [
                            {"product_id": item.product_id, "quantity": item.quantity}
                            for item in quote.items
                        ],
                    },
                )
                snapshot = self._get_usual(connection, owner_chat_id)
                if snapshot is None:
                    raise PreferenceError("Usual cart was not saved")
                connection.commit()
                return snapshot
            except Exception:
                connection.rollback()
                raise

    def get_usual(self, owner_chat_id: int) -> UsualCartSnapshot | None:
        with self._connect() as connection:
            return self._get_usual(connection, owner_chat_id)

    def forget_usual(self, owner_chat_id: int, *, request_key: str) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                prior = connection.execute(
                    """
                    SELECT event_type, payload_json FROM preference_events
                    WHERE request_key = ?
                    """,
                    (request_key,),
                ).fetchone()
                if prior is not None:
                    if str(prior["event_type"]) != "forget_usual":
                        raise PreferenceError("Preference request key was already used")
                    payload = json.loads(str(prior["payload_json"]))
                    connection.commit()
                    return bool(payload["forgotten"])
                now = _now()
                cursor = connection.execute(
                    """
                    UPDATE usual_carts SET status = 'forgotten', updated_at = ?, forgotten_at = ?
                    WHERE owner_chat_id = ? AND name_key = 'usual' AND status = 'active'
                    """,
                    (now, now, owner_chat_id),
                )
                self._record_event(
                    connection,
                    owner_chat_id,
                    "forget_usual",
                    request_key,
                    {"forgotten": bool(cursor.rowcount)},
                )
                connection.commit()
                return bool(cursor.rowcount)
            except Exception:
                connection.rollback()
                raise

    def list_memories(self, owner_chat_id: int) -> tuple[PreferenceMemory, ...]:
        with self._connect() as connection:
            return self._list_memories(connection, owner_chat_id)

    @staticmethod
    def _validate_ordered_quote(
        owner_chat_id: int, quote: LiveQuoteSnapshot
    ) -> None:
        if quote.owner_chat_id != owner_chat_id or quote.status != "ordered":
            raise PreferenceError("Preferences require this user's successful live order")
        if not 1 <= len(quote.items) <= 5:
            raise PreferenceError("Ordered quote has an invalid number of items")
        if len({item.product_id for item in quote.items}) != len(quote.items):
            raise PreferenceError("Ordered quote contains duplicate products")
        if any(item.product_id not in CATALOG_BY_ID for item in quote.items):
            raise PreferenceError("Ordered quote contains an unknown product")

    @staticmethod
    def _get_usual(
        connection: sqlite3.Connection, owner_chat_id: int
    ) -> UsualCartSnapshot | None:
        row = connection.execute(
            """
            SELECT usual_cart_id, version, status, source_live_quote_id
            FROM usual_carts
            WHERE owner_chat_id = ? AND name_key = 'usual' AND status = 'active'
            """,
            (owner_chat_id,),
        ).fetchone()
        if row is None:
            return None
        items = connection.execute(
            """
            SELECT product_id, quantity FROM usual_cart_items
            WHERE usual_cart_id = ? ORDER BY position
            """,
            (int(row["usual_cart_id"]),),
        ).fetchall()
        return UsualCartSnapshot(
            version=int(row["version"]),
            status=str(row["status"]),
            source_live_quote_id=int(row["source_live_quote_id"]),
            lines=tuple(
                PreferenceLine(str(item["product_id"]), int(item["quantity"]))
                for item in items
            ),
        )

    @staticmethod
    def _list_memories(
        connection: sqlite3.Connection, owner_chat_id: int
    ) -> tuple[PreferenceMemory, ...]:
        rows = connection.execute(
            """
            SELECT memory_id, product_id, quantity, status, source_live_quote_id
            FROM preference_memories
            WHERE owner_chat_id = ? AND status = 'active'
            ORDER BY memory_id
            """,
            (owner_chat_id,),
        ).fetchall()
        return tuple(
            PreferenceMemory(
                memory_id=int(row["memory_id"]),
                product_id=str(row["product_id"]),
                quantity=int(row["quantity"]),
                status=str(row["status"]),
                source_live_quote_id=int(row["source_live_quote_id"]),
            )
            for row in rows
        )

    @staticmethod
    def _load_review(
        connection: sqlite3.Connection, review_id: int
    ) -> PreferenceReview:
        row = connection.execute(
            "SELECT * FROM preference_reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise PreferenceError("Preference review does not exist")
        options = connection.execute(
            """
            SELECT options.*,
                   memories.source_live_quote_id AS memory_source_live_quote_id
            FROM preference_review_options AS options
            LEFT JOIN preference_memories AS memories
              ON memories.memory_id = options.source_memory_id
            WHERE options.review_id = ? ORDER BY options.option_id
            """,
            (review_id,),
        ).fetchall()
        learn = tuple(
            PreferenceLine(str(option["product_id"]), int(option["quantity"]))
            for option in options
            if option["kind"] == "learn"
        )
        forget = tuple(
            PreferenceMemory(
                memory_id=int(option["source_memory_id"]),
                product_id=str(option["product_id"]),
                quantity=int(option["quantity"]),
                status="active",
                source_live_quote_id=int(option["memory_source_live_quote_id"]),
            )
            for option in options
            if option["kind"] == "forget"
        )
        return PreferenceReview(
            review_id=review_id,
            source_live_quote_id=int(row["source_live_quote_id"]),
            learn_options=learn,
            forget_options=forget,
            delivered_at=(
                datetime.fromisoformat(str(row["delivered_at"]))
                if row["delivered_at"]
                else None
            ),
        )

    @staticmethod
    def _event_exists(connection: sqlite3.Connection, request_key: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM preference_events WHERE request_key = ?", (request_key,)
        ).fetchone() is not None

    @staticmethod
    def _record_event(
        connection: sqlite3.Connection,
        owner_chat_id: int,
        event_type: str,
        request_key: str,
        payload: dict[str, object],
    ) -> None:
        connection.execute(
            """
            INSERT INTO preference_events (
                owner_chat_id, event_type, request_key, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                owner_chat_id,
                event_type,
                request_key,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                _now(),
            ),
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection


def render_usual(snapshot: UsualCartSnapshot, *, saved: bool) -> str:
    heading = "Usual cart अपडेट हो गया।" if saved else "आपका usual cart:"
    lines = [heading]
    lines.extend(
        f"{index}. {CATALOG_BY_ID[line.product_id].name}, "
        f"{CATALOG_BY_ID[line.product_id].pack_size} × {line.quantity}"
        for index, line in enumerate(snapshot.lines, start=1)
    )
    return "\n".join(lines)


def render_memories(memories: tuple[PreferenceMemory, ...]) -> str:
    if not memories:
        return "अभी कोई item preference याद नहीं है।"
    lines = ["मुझे यह याद है:"]
    lines.extend(
        f"{index}. {CATALOG_BY_ID[memory.product_id].name} × {memory.quantity}"
        for index, memory in enumerate(memories, start=1)
    )
    lines.append("कुछ हटाना हो तो साफ़ कहिए, जैसे: ‘तेल भूल जाओ’।")
    return "\n".join(lines)


def render_review(review: PreferenceReview) -> str:
    lines = [
        "ऑर्डर हो गया। अब आपकी पसंद अपडेट कर सकते हैं:",
        "आज के order में से क्या याद रखूँ?",
    ]
    lines.extend(
        f"L{index}. {CATALOG_BY_ID[item.product_id].name} × {item.quantity}"
        for index, item in enumerate(review.learn_options, start=1)
    )
    lines.append("कहिए: ‘दूध और नमक याद रखो’ या ‘सभी याद रखो’।")
    lines.append("इस पूरे cart को usual बनाने के लिए कहिए: ‘इस order को usual cart बनाओ’।")
    if review.forget_options:
        lines.append("पहले से याद चीज़ों में से क्या भूलूँ?")
        lines.extend(
            f"F{index}. {CATALOG_BY_ID[item.product_id].name} × {item.quantity}"
            for index, item in enumerate(review.forget_options, start=1)
        )
        lines.append("हटाने के लिए अलग voice note में कहिए: ‘तेल भूल जाओ’।")
    lines.append("सिर्फ ‘हाँ’ कहने से आपकी पसंद नहीं बदलेगी।")
    return "\n".join(lines)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _review_expired(created_at: str) -> bool:
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= created.astimezone(timezone.utc) + PREFERENCE_REVIEW_WINDOW
