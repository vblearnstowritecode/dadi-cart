"""Persistent, bounded conversational state for catalogue shopping."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

from dadi_cart.catalog_discovery import CatalogDiscoveryChoice, CatalogDiscoveryResult


MAX_DRAFT_PACKS = 20
MAX_PACKS_PER_ITEM = 5


class CatalogSessionError(ValueError):
    """An understood session operation that cannot be applied safely."""

    def __init__(self, message: str, user_message_hi: str) -> None:
        super().__init__(message)
        self.user_message_hi = user_message_hi


@dataclass(frozen=True)
class CatalogDraftItem:
    spin_id: str
    sku_id: str
    name: str
    pack_size: str | None
    price_display: str | None
    price_paise: int | None
    quantity: int


@dataclass(frozen=True)
class CatalogSelection:
    session_id: int
    choice: CatalogDiscoveryChoice
    draft: tuple[CatalogDraftItem, ...]
    replayed: bool = False


@dataclass(frozen=True)
class CatalogExactAddition:
    choice: CatalogDiscoveryChoice
    query_text: str
    quantity: int = 1


@dataclass(frozen=True)
class CatalogDraftRemoval:
    product: str
    preferred_pack: str | None
    quantity: int | None = None


@dataclass(frozen=True)
class CatalogEditResult:
    session_id: int
    draft: tuple[CatalogDraftItem, ...]
    replayed: bool = False


@dataclass(frozen=True)
class CatalogPendingClarification:
    original_transcript: str
    question_hi: str


_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_sessions (
    session_id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    opened_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_catalog_session_per_owner
ON catalog_sessions(owner_chat_id) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS catalog_choice_sets (
    choice_set_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES catalog_sessions(session_id),
    status TEXT NOT NULL CHECK (status IN ('presented', 'selected', 'superseded')),
    query_text TEXT NOT NULL,
    presented_update_id INTEGER NOT NULL,
    presented_message_id INTEGER NOT NULL,
    presented_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_choices (
    choice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    choice_set_id INTEGER NOT NULL REFERENCES catalog_choice_sets(choice_set_id),
    option_index INTEGER NOT NULL CHECK (option_index BETWEEN 1 AND 3),
    spin_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    name TEXT NOT NULL,
    pack_size TEXT,
    price_display TEXT,
    price_paise INTEGER,
    in_stock INTEGER,
    UNIQUE(choice_set_id, option_index),
    UNIQUE(choice_set_id, spin_id, sku_id)
);

CREATE TABLE IF NOT EXISTS catalog_draft_items (
    draft_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES catalog_sessions(session_id),
    spin_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    name TEXT NOT NULL,
    pack_size TEXT,
    price_display TEXT,
    price_paise INTEGER,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
    selected_at TEXT NOT NULL,
    UNIQUE(session_id, spin_id, sku_id)
);

CREATE TABLE IF NOT EXISTS catalog_selection_requests (
    request_key TEXT PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES catalog_sessions(session_id),
    choice_id INTEGER NOT NULL REFERENCES catalog_choices(choice_id),
    selected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_pending_clarifications (
    session_id INTEGER PRIMARY KEY REFERENCES catalog_sessions(session_id),
    original_transcript TEXT NOT NULL,
    question_hi TEXT NOT NULL,
    source_update_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_edit_requests (
    request_key TEXT PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES catalog_sessions(session_id),
    edited_at TEXT NOT NULL
);
"""


class CatalogSessionStore:
    """Keep exact displayed choices and the active draft until session close."""

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = str(database_path)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    def present_choices(
        self,
        owner_chat_id: int,
        result: CatalogDiscoveryResult,
        *,
        presented_update_id: int,
        presented_message_id: int,
        presented_at: datetime,
    ) -> int:
        if owner_chat_id <= 0:
            raise ValueError("owner_chat_id must be positive")
        if not 1 <= len(result.choices) <= 3:
            raise ValueError("one to three choices must be presented")
        if presented_update_id <= 0 or presented_message_id <= 0:
            raise ValueError("presentation identifiers must be positive")
        if len({(item.spin_id, item.sku_id) for item in result.choices}) != len(
            result.choices
        ):
            raise ValueError("presented choices must be unique")
        moment = _utc(presented_at)
        timestamp = moment.isoformat()
        query_text = ", ".join(result.queries)[:500]

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                cursor = connection.execute(
                    """
                    INSERT INTO catalog_sessions(
                        owner_chat_id, status, opened_at, updated_at
                    ) VALUES (?, 'open', ?, ?)
                    """,
                    (owner_chat_id, timestamp, timestamp),
                )
                session_id = int(cursor.lastrowid)
            existing_set = connection.execute(
                """
                SELECT choice_set_id FROM catalog_choice_sets
                WHERE session_id = ? AND presented_update_id = ?
                """,
                (session_id, presented_update_id),
            ).fetchone()
            if existing_set is not None:
                connection.commit()
                return int(existing_set["choice_set_id"])
            connection.execute(
                """
                UPDATE catalog_choice_sets
                SET status = 'superseded'
                WHERE session_id = ? AND status = 'presented'
                """,
                (session_id,),
            )
            cursor = connection.execute(
                """
                INSERT INTO catalog_choice_sets(
                    session_id, status, query_text, presented_update_id,
                    presented_message_id, presented_at
                ) VALUES (?, 'presented', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    query_text,
                    presented_update_id,
                    presented_message_id,
                    timestamp,
                ),
            )
            choice_set_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO catalog_choices(
                    choice_set_id, option_index, spin_id, sku_id, name,
                    pack_size, price_display, price_paise, in_stock
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        choice_set_id,
                        index,
                        choice.spin_id,
                        choice.sku_id,
                        choice.name,
                        choice.pack_size,
                        choice.price_display,
                        choice.price_paise,
                        None
                        if choice.in_stock is None
                        else int(choice.in_stock),
                    )
                    for index, choice in enumerate(result.choices, start=1)
                ),
            )
            connection.execute(
                "UPDATE catalog_sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
            connection.commit()
        return choice_set_id

    def select_choice(
        self,
        owner_chat_id: int,
        choice_index: int,
        *,
        request_key: str,
        selected_at: datetime,
    ) -> CatalogSelection:
        if choice_index not in {1, 2, 3}:
            raise ValueError("choice_index must be between one and three")
        if not request_key or len(request_key) > 200:
            raise ValueError("request_key is invalid")
        timestamp = _utc(selected_at).isoformat()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = connection.execute(
                """
                SELECT r.session_id, c.*
                FROM catalog_selection_requests r
                JOIN catalog_choices c ON c.choice_id = r.choice_id
                JOIN catalog_sessions s ON s.session_id = r.session_id
                WHERE r.request_key = ? AND s.owner_chat_id = ?
                """,
                (request_key, owner_chat_id),
            ).fetchone()
            if replay is not None:
                draft = self._load_draft(connection, int(replay["session_id"]))
                connection.commit()
                return CatalogSelection(
                    session_id=int(replay["session_id"]),
                    choice=_choice_from_row(replay),
                    draft=draft,
                    replayed=True,
                )

            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                raise CatalogSessionError(
                    "no open catalogue session",
                    "अभी कोई active shopping session नहीं है। पहले सामान खोजिए।",
                )
            row = connection.execute(
                """
                SELECT c.*, cs.choice_set_id
                FROM catalog_choice_sets cs
                JOIN catalog_choices c ON c.choice_set_id = cs.choice_set_id
                WHERE cs.session_id = ? AND cs.status = 'presented'
                  AND c.option_index = ?
                ORDER BY cs.choice_set_id DESC
                LIMIT 1
                """,
                (session_id, choice_index),
            ).fetchone()
            if row is None:
                raise CatalogSessionError(
                    "no active displayed choice at that position",
                    "वह numbered option अभी active नहीं है। सामान फिर से खोजिए।",
                )
            if row["in_stock"] != 1:
                raise CatalogSessionError(
                    "selected choice is not confirmed in stock",
                    "वह option stock में confirm नहीं है। उपलब्ध option चुनिए।",
                )

            total_quantity = int(
                connection.execute(
                    """
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM catalog_draft_items WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()[0]
            )
            if total_quantity >= MAX_DRAFT_PACKS:
                raise CatalogSessionError(
                    "catalogue draft is full",
                    "इस shopping list में बीस packs हो चुके हैं। अब ‘done’ कहिए।",
                )
            existing = connection.execute(
                """
                SELECT draft_item_id, quantity FROM catalog_draft_items
                WHERE session_id = ? AND spin_id = ? AND sku_id = ?
                """,
                (session_id, row["spin_id"], row["sku_id"]),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO catalog_draft_items(
                        session_id, spin_id, sku_id, name, pack_size,
                        price_display, price_paise, quantity, selected_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        session_id,
                        row["spin_id"],
                        row["sku_id"],
                        row["name"],
                        row["pack_size"],
                        row["price_display"],
                        row["price_paise"],
                        timestamp,
                    ),
                )
            else:
                if int(existing["quantity"]) >= MAX_PACKS_PER_ITEM:
                    raise CatalogSessionError(
                        "catalogue item quantity is full",
                        "इस item के पाँच packs पहले से list में हैं।",
                    )
                connection.execute(
                    """
                    UPDATE catalog_draft_items
                    SET quantity = quantity + 1, selected_at = ?
                    WHERE draft_item_id = ?
                    """,
                    (timestamp, int(existing["draft_item_id"])),
                )
            connection.execute(
                "UPDATE catalog_choice_sets SET status = 'selected' WHERE choice_set_id = ?",
                (int(row["choice_set_id"]),),
            )
            connection.execute(
                """
                INSERT INTO catalog_selection_requests(
                    request_key, session_id, choice_id, selected_at
                ) VALUES (?, ?, ?, ?)
                """,
                (request_key, session_id, int(row["choice_id"]), timestamp),
            )
            connection.execute(
                "UPDATE catalog_sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
            draft = self._load_draft(connection, session_id)
            connection.commit()
            return CatalogSelection(
                session_id=session_id,
                choice=_choice_from_row(row),
                draft=draft,
            )

    def add_exact_choice(
        self,
        owner_chat_id: int,
        choice: CatalogDiscoveryChoice,
        *,
        query_text: str,
        request_key: str,
        source_update_id: int,
        source_message_id: int,
        selected_at: datetime,
        quantity: int = 1,
    ) -> CatalogSelection:
        """Replay-safely add one confirmed exact memory match without options."""

        if choice.in_stock is not True:
            raise CatalogSessionError(
                "exact choice is not confirmed available",
                "याद किया exact item stock में confirm नहीं है।",
            )
        if not request_key or len(request_key) > 200:
            raise ValueError("request_key is invalid")
        if source_update_id <= 0 or source_message_id <= 0:
            raise ValueError("source identifiers must be positive")
        if not 1 <= quantity <= MAX_PACKS_PER_ITEM:
            raise ValueError("quantity must be between one and five")
        normalized_query = " ".join(query_text.split())[:500]
        if not normalized_query:
            raise ValueError("query_text is invalid")
        timestamp = _utc(selected_at).isoformat()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = connection.execute(
                """
                SELECT r.session_id, c.*
                FROM catalog_selection_requests r
                JOIN catalog_choices c ON c.choice_id = r.choice_id
                JOIN catalog_sessions s ON s.session_id = r.session_id
                WHERE r.request_key = ? AND s.owner_chat_id = ?
                """,
                (request_key, owner_chat_id),
            ).fetchone()
            if replay is not None:
                draft = self._load_draft(connection, int(replay["session_id"]))
                connection.commit()
                return CatalogSelection(
                    session_id=int(replay["session_id"]),
                    choice=_choice_from_row(replay),
                    draft=draft,
                    replayed=True,
                )

            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                cursor = connection.execute(
                    """
                    INSERT INTO catalog_sessions(
                        owner_chat_id, status, opened_at, updated_at
                    ) VALUES (?, 'open', ?, ?)
                    """,
                    (owner_chat_id, timestamp, timestamp),
                )
                session_id = int(cursor.lastrowid)
            total_quantity = int(
                connection.execute(
                    """
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM catalog_draft_items WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()[0]
            )
            if total_quantity + quantity > MAX_DRAFT_PACKS:
                raise CatalogSessionError(
                    "catalogue draft is full",
                    "इस shopping list में बीस packs से ज़्यादा नहीं रख सकती।",
                )
            connection.execute(
                """
                UPDATE catalog_choice_sets SET status = 'superseded'
                WHERE session_id = ? AND status = 'presented'
                """,
                (session_id,),
            )
            set_cursor = connection.execute(
                """
                INSERT INTO catalog_choice_sets(
                    session_id, status, query_text, presented_update_id,
                    presented_message_id, presented_at
                ) VALUES (?, 'selected', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    normalized_query,
                    source_update_id,
                    source_message_id,
                    timestamp,
                ),
            )
            choice_cursor = connection.execute(
                """
                INSERT INTO catalog_choices(
                    choice_set_id, option_index, spin_id, sku_id, name,
                    pack_size, price_display, price_paise, in_stock
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    int(set_cursor.lastrowid),
                    choice.spin_id,
                    choice.sku_id,
                    choice.name,
                    choice.pack_size,
                    choice.price_display,
                    choice.price_paise,
                ),
            )
            existing = connection.execute(
                """
                SELECT draft_item_id FROM catalog_draft_items
                WHERE session_id = ? AND spin_id = ? AND sku_id = ?
                """,
                (session_id, choice.spin_id, choice.sku_id),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO catalog_draft_items(
                        session_id, spin_id, sku_id, name, pack_size,
                        price_display, price_paise, quantity, selected_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        choice.spin_id,
                        choice.sku_id,
                        choice.name,
                        choice.pack_size,
                        choice.price_display,
                        choice.price_paise,
                        quantity,
                        timestamp,
                    ),
                )
            else:
                existing_quantity = int(
                    connection.execute(
                        "SELECT quantity FROM catalog_draft_items WHERE draft_item_id = ?",
                        (int(existing["draft_item_id"]),),
                    ).fetchone()[0]
                )
                if existing_quantity + quantity > MAX_PACKS_PER_ITEM:
                    raise CatalogSessionError(
                        "catalogue item quantity is full",
                        "एक item के पाँच packs से ज़्यादा नहीं रख सकती।",
                    )
                connection.execute(
                    """
                    UPDATE catalog_draft_items SET quantity = quantity + ?,
                        selected_at = ? WHERE draft_item_id = ?
                    """,
                    (quantity, timestamp, int(existing["draft_item_id"])),
                )
            connection.execute(
                """
                INSERT INTO catalog_selection_requests(
                    request_key, session_id, choice_id, selected_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    request_key,
                    session_id,
                    int(choice_cursor.lastrowid),
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE catalog_sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
            draft = self._load_draft(connection, session_id)
            connection.commit()
            return CatalogSelection(session_id, choice, draft)

    def get_draft(self, owner_chat_id: int) -> tuple[CatalogDraftItem, ...]:
        """Return the current pending local list without changing session state."""

        with self._connect() as connection:
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                return ()
            return self._load_draft(connection, session_id)

    def apply_exact_edits(
        self,
        owner_chat_id: int,
        *,
        additions: tuple[CatalogExactAddition, ...],
        removals: tuple[CatalogDraftRemoval, ...],
        request_key: str,
        edited_at: datetime,
    ) -> CatalogEditResult:
        """Apply a mixed add/remove request atomically to the pending list."""

        if owner_chat_id <= 0:
            raise ValueError("owner_chat_id must be positive")
        if (
            not additions and not removals
        ) or len(additions) + len(removals) > 5:
            raise ValueError("edit requires one to five additions/removals")
        if not request_key or len(request_key) > 200:
            raise ValueError("request_key is invalid")
        if any(
            addition.choice.in_stock is not True
            or not 1 <= addition.quantity <= MAX_PACKS_PER_ITEM
            or not " ".join(addition.query_text.split())
            for addition in additions
        ) or any(
            not removal.product.strip()
            or (
                removal.quantity is not None
                and not 1 <= removal.quantity <= MAX_PACKS_PER_ITEM
            )
            for removal in removals
        ):
            raise ValueError("mixed edit payload is invalid")
        timestamp = _utc(edited_at).isoformat()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = connection.execute(
                """
                SELECT r.session_id FROM catalog_edit_requests r
                JOIN catalog_sessions s ON s.session_id = r.session_id
                WHERE r.request_key = ? AND s.owner_chat_id = ?
                """,
                (request_key, owner_chat_id),
            ).fetchone()
            if replay is not None:
                session_id = int(replay["session_id"])
                draft = self._load_draft(connection, session_id)
                connection.commit()
                return CatalogEditResult(session_id, draft, replayed=True)

            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                if not additions:
                    raise CatalogSessionError(
                        "edit has no active shopping list",
                        "अभी shopping list खाली है। पहले सामान जोड़िए।",
                    )
                cursor = connection.execute(
                    """
                    INSERT INTO catalog_sessions(
                        owner_chat_id, status, opened_at, updated_at
                    ) VALUES (?, 'open', ?, ?)
                    """,
                    (owner_chat_id, timestamp, timestamp),
                )
                session_id = int(cursor.lastrowid)
            rows = connection.execute(
                """SELECT * FROM catalog_draft_items
                   WHERE session_id = ? ORDER BY draft_item_id""",
                (session_id,),
            ).fetchall()

            resolved_removals: list[tuple[sqlite3.Row, int]] = []
            used_ids: set[int] = set()
            for removal in removals:
                product_tokens = set(_word_tokens(removal.product))
                pack = _normalized_pack(removal.preferred_pack)
                matches = [
                    row
                    for row in rows
                    if product_tokens
                    and product_tokens.issubset(set(_word_tokens(str(row["name"]))))
                    and (pack is None or _normalized_pack(row["pack_size"]) == pack)
                ]
                if len(matches) != 1 or int(matches[0]["draft_item_id"]) in used_ids:
                    raise CatalogSessionError(
                        "requested removal is not uniquely present",
                        f"{removal.product} shopping list में नहीं मिला; कोई बदलाव नहीं किया।",
                    )
                row = matches[0]
                removal_quantity = (
                    int(row["quantity"])
                    if removal.quantity is None
                    else removal.quantity
                )
                if int(row["quantity"]) < removal_quantity:
                    raise CatalogSessionError(
                        "requested removal exceeds draft quantity",
                        f"{removal.product} की इतनी quantity list में नहीं है; कोई बदलाव नहीं किया।",
                    )
                used_ids.add(int(row["draft_item_id"]))
                resolved_removals.append((row, removal_quantity))

            simulated = {
                (str(row["spin_id"]), str(row["sku_id"])): int(row["quantity"])
                for row in rows
            }
            for row, quantity in resolved_removals:
                key = (str(row["spin_id"]), str(row["sku_id"]))
                simulated[key] -= quantity
            for addition in additions:
                key = (addition.choice.spin_id, addition.choice.sku_id)
                simulated[key] = simulated.get(key, 0) + addition.quantity
                if simulated[key] > MAX_PACKS_PER_ITEM:
                    raise CatalogSessionError(
                        "catalogue item quantity is full",
                        "एक item के पाँच packs से ज़्यादा नहीं रख सकती। कोई बदलाव नहीं किया।",
                    )
            if sum(simulated.values()) > MAX_DRAFT_PACKS:
                raise CatalogSessionError(
                    "catalogue draft is full",
                    "Shopping list में बीस packs से ज़्यादा नहीं रख सकती। कोई बदलाव नहीं किया।",
                )

            for row, quantity in resolved_removals:
                draft_item_id = int(row["draft_item_id"])
                remaining = int(row["quantity"]) - quantity
                if remaining:
                    connection.execute(
                        "UPDATE catalog_draft_items SET quantity = ?, selected_at = ? WHERE draft_item_id = ?",
                        (remaining, timestamp, draft_item_id),
                    )
                else:
                    connection.execute(
                        "DELETE FROM catalog_draft_items WHERE draft_item_id = ?",
                        (draft_item_id,),
                    )
            for addition in additions:
                choice = addition.choice
                existing = connection.execute(
                    """SELECT draft_item_id FROM catalog_draft_items
                       WHERE session_id = ? AND spin_id = ? AND sku_id = ?""",
                    (session_id, choice.spin_id, choice.sku_id),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO catalog_draft_items(
                            session_id, spin_id, sku_id, name, pack_size,
                            price_display, price_paise, quantity, selected_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            choice.spin_id,
                            choice.sku_id,
                            choice.name,
                            choice.pack_size,
                            choice.price_display,
                            choice.price_paise,
                            addition.quantity,
                            timestamp,
                        ),
                    )
                else:
                    connection.execute(
                        """UPDATE catalog_draft_items
                           SET quantity = quantity + ?, selected_at = ?
                           WHERE draft_item_id = ?""",
                        (addition.quantity, timestamp, int(existing["draft_item_id"])),
                    )
            connection.execute(
                """UPDATE catalog_choice_sets SET status = 'superseded'
                   WHERE session_id = ? AND status = 'presented'""",
                (session_id,),
            )
            connection.execute(
                "INSERT INTO catalog_edit_requests(request_key, session_id, edited_at) VALUES (?, ?, ?)",
                (request_key, session_id, timestamp),
            )
            connection.execute(
                "UPDATE catalog_sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
            draft = self._load_draft(connection, session_id)
            connection.commit()
            return CatalogEditResult(session_id, draft)

    def save_pending_clarification(
        self,
        owner_chat_id: int,
        *,
        original_transcript: str,
        question_hi: str,
        source_update_id: int,
        created_at: datetime,
    ) -> CatalogPendingClarification:
        transcript = " ".join(original_transcript.split())
        question = " ".join(question_hi.split())
        if not transcript or len(transcript) > 1_000:
            raise ValueError("pending transcript is invalid")
        if not question or len(question) > 500:
            raise ValueError("pending clarification question is invalid")
        if source_update_id <= 0:
            raise ValueError("source_update_id must be positive")
        timestamp = _utc(created_at).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                cursor = connection.execute(
                    """
                    INSERT INTO catalog_sessions(
                        owner_chat_id, status, opened_at, updated_at
                    ) VALUES (?, 'open', ?, ?)
                    """,
                    (owner_chat_id, timestamp, timestamp),
                )
                session_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO catalog_pending_clarifications(
                    session_id, original_transcript, question_hi,
                    source_update_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    original_transcript = excluded.original_transcript,
                    question_hi = excluded.question_hi,
                    source_update_id = excluded.source_update_id,
                    updated_at = excluded.updated_at
                """,
                (
                    session_id,
                    transcript,
                    question,
                    source_update_id,
                    timestamp,
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE catalog_sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
            connection.commit()
        return CatalogPendingClarification(transcript, question)

    def get_pending_clarification(
        self, owner_chat_id: int
    ) -> CatalogPendingClarification | None:
        with self._connect() as connection:
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                return None
            row = connection.execute(
                """
                SELECT original_transcript, question_hi
                FROM catalog_pending_clarifications WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return CatalogPendingClarification(
                str(row["original_transcript"]), str(row["question_hi"])
            )

    def clear_pending_clarification(self, owner_chat_id: int) -> bool:
        with self._connect() as connection:
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                return False
            cursor = connection.execute(
                "DELETE FROM catalog_pending_clarifications WHERE session_id = ?",
                (session_id,),
            )
            connection.commit()
            return bool(cursor.rowcount)

    def context_summary(self, owner_chat_id: int) -> str | None:
        with self._connect() as connection:
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                return None
            draft = self._load_draft(connection, session_id)
            choices = connection.execute(
                """
                SELECT c.* FROM catalog_choice_sets cs
                JOIN catalog_choices c ON c.choice_set_id = cs.choice_set_id
                WHERE cs.session_id = ? AND cs.status = 'presented'
                ORDER BY c.option_index
                """,
                (session_id,),
            ).fetchall()
            pending = connection.execute(
                """
                SELECT original_transcript, question_hi
                FROM catalog_pending_clarifications WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        lines = [f"Active shopping session {session_id}."]
        if choices:
            lines.append("Last numbered options shown:")
            for row in choices:
                lines.append(
                    f"{row['option_index']}. {_display_line(row['name'], row['pack_size'], row['price_display'])}"
                )
        if draft:
            lines.append("Current pending draft (not yet ordered):")
            for index, item in enumerate(draft, start=1):
                lines.append(
                    f"{index}. {item.name}, {item.pack_size or 'pack unknown'}, quantity {item.quantity}"
                )
        else:
            lines.append("Current pending draft is empty.")
        if pending is not None:
            lines.extend(
                (
                    "Pending clarification (continue this request only if the current utterance answers it):",
                    f"Original request: {pending['original_transcript']}",
                    f"Assistant asked: {pending['question_hi']}",
                )
            )
        return "\n".join(lines)[:4_000]

    def close_session(
        self,
        owner_chat_id: int,
        *,
        reason: str,
        closed_at: datetime,
    ) -> bool:
        if not reason or len(reason) > 100:
            raise ValueError("close reason is invalid")
        timestamp = _utc(closed_at).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session_id = self._get_open_session_id(connection, owner_chat_id)
            if session_id is None:
                connection.commit()
                return False
            connection.execute(
                """
                UPDATE catalog_choice_sets SET status = 'superseded'
                WHERE session_id = ? AND status = 'presented'
                """,
                (session_id,),
            )
            connection.execute(
                """
                UPDATE catalog_sessions
                SET status = 'closed', updated_at = ?, closed_at = ?, close_reason = ?
                WHERE session_id = ?
                """,
                (timestamp, timestamp, reason, session_id),
            )
            connection.commit()
            return True

    @staticmethod
    def _get_open_session_id(
        connection: sqlite3.Connection, owner_chat_id: int
    ) -> int | None:
        row = connection.execute(
            """
            SELECT session_id FROM catalog_sessions
            WHERE owner_chat_id = ? AND status = 'open'
            """,
            (owner_chat_id,),
        ).fetchone()
        return None if row is None else int(row["session_id"])

    @staticmethod
    def _load_draft(
        connection: sqlite3.Connection, session_id: int
    ) -> tuple[CatalogDraftItem, ...]:
        rows = connection.execute(
            """
            SELECT * FROM catalog_draft_items
            WHERE session_id = ? ORDER BY draft_item_id
            """,
            (session_id,),
        ).fetchall()
        return tuple(
            CatalogDraftItem(
                spin_id=str(row["spin_id"]),
                sku_id=str(row["sku_id"]),
                name=str(row["name"]),
                pack_size=row["pack_size"],
                price_display=row["price_display"],
                price_paise=row["price_paise"],
                quantity=int(row["quantity"]),
            )
            for row in rows
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def parse_catalog_choice_ordinal(transcript: str) -> int | None:
    """Recognize an explicit first/second option reference, never a bare quantity."""

    normalized = " ".join(transcript.casefold().split())
    padded = f" {normalized} "
    if any(
        marker in padded
        for marker in (
            " not ",
            " don't ",
            " do not ",
            " नहीं ",
            " मत ",
            " nahi ",
            " mat ",
        )
    ):
        return None

    first = bool(
        re.search(r"\bfirst(?:\s+(?:option|one))?\b", normalized)
        or re.search(r"\b(?:option|number|no\.?|choice)\s*(?:1|one|first)\b", normalized)
        or re.search(r"\b1(?:st)?\s+(?:option|choice)\b", normalized)
        or any(
            marker in normalized
            for marker in (
                "पहला",
                "पहली",
                "पहले वाला",
                "पहली वाली",
                "ऑप्शन एक",
                "विकल्प एक",
                "नंबर एक",
            )
        )
    )
    second = bool(
        re.search(r"\bsecond(?:\s+(?:option|one))?\b", normalized)
        or re.search(r"\b(?:option|number|no\.?|choice)\s*(?:2|two|second)\b", normalized)
        or re.search(r"\b2(?:nd)?\s+(?:option|choice)\b", normalized)
        or any(
            marker in normalized
            for marker in (
                "दूसरा",
                "दूसरी",
                "दूसरे वाला",
                "दूसरी वाली",
                "ऑप्शन दो",
                "विकल्प दो",
                "नंबर दो",
            )
        )
    )
    if first == second:
        return None
    return 1 if first else 2


def _choice_from_row(row: sqlite3.Row) -> CatalogDiscoveryChoice:
    return CatalogDiscoveryChoice(
        spin_id=str(row["spin_id"]),
        sku_id=str(row["sku_id"]),
        name=str(row["name"]),
        pack_size=row["pack_size"],
        price_display=row["price_display"],
        price_paise=row["price_paise"],
        in_stock=(None if row["in_stock"] is None else bool(row["in_stock"])),
    )


def _display_line(name: str, pack_size: str | None, price_display: str | None) -> str:
    return f"{name}, {pack_size or 'pack unknown'}, {price_display or 'price unknown'}"


def _word_tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))


def _normalized_pack(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.casefold().split())
    return normalized or None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc)
