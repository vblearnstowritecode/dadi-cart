"""SQLite-backed, deterministic draft-cart state for Dadi-Cart v0."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Iterable

from dadi_cart.catalog import CATALOG_BY_ID
from dadi_cart.models import ActionType, CartAction, ParseResult
from dadi_cart.validator import validate_parse_result


MAX_CART_LINES = 5
MAX_LINE_QUANTITY = 5


class CartEditRejected(ValueError):
    """An understood action that is unsafe or impossible in the current cart."""

    def __init__(self, message: str, user_message_hi: str) -> None:
        super().__init__(message)
        self.user_message_hi = user_message_hi


@dataclass(frozen=True)
class CartLine:
    line_id: int
    product_id: str
    quantity: int


@dataclass(frozen=True)
class CartSnapshot:
    version: int
    state: str
    lines: tuple[CartLine, ...]


@dataclass(frozen=True)
class CartEditResult:
    snapshot: CartSnapshot
    replayed: bool = False


@dataclass(frozen=True)
class CartCancelResult:
    snapshot: CartSnapshot
    previous_state: str
    mock_order_id: int | None = None
    replayed: bool = False


@dataclass
class _WorkingLine:
    line_id: int | None
    product_id: str
    quantity: int


DATABASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS carts (
    cart_id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_chat_id INTEGER NOT NULL UNIQUE,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    state TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cart_lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER NOT NULL REFERENCES carts(cart_id) ON DELETE CASCADE,
    product_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (cart_id, product_id)
);

CREATE TABLE IF NOT EXISTS cart_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER NOT NULL REFERENCES carts(cart_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    request_key TEXT UNIQUE,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (cart_id, version)
);

CREATE TABLE IF NOT EXISTS cart_quotes (
    quote_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER NOT NULL REFERENCES carts(cart_id) ON DELETE CASCADE,
    cart_version INTEGER NOT NULL,
    status TEXT NOT NULL,
    subtotal_paise INTEGER NOT NULL CHECK (subtotal_paise >= 0),
    delivery_fee_paise INTEGER NOT NULL CHECK (delivery_fee_paise >= 0),
    handling_fee_paise INTEGER NOT NULL CHECK (handling_fee_paise >= 0),
    cod_fee_paise INTEGER NOT NULL CHECK (cod_fee_paise >= 0),
    surge_fee_paise INTEGER NOT NULL CHECK (surge_fee_paise >= 0),
    payable_total_paise INTEGER NOT NULL CHECK (payable_total_paise > 0),
    payment_method TEXT NOT NULL,
    prepared_at TEXT NOT NULL,
    text_delivered_at TEXT,
    presented_at TEXT,
    presented_update_id INTEGER,
    presented_voice_message_id INTEGER,
    spoken_script TEXT,
    confirmation_expires_at TEXT,
    confirmed_at TEXT,
    confirmed_update_id INTEGER,
    confirmed_amount_paise INTEGER,
    invalidated_at TEXT,
    UNIQUE (cart_id, cart_version)
);

CREATE TABLE IF NOT EXISTS quote_lines (
    quote_line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id INTEGER NOT NULL REFERENCES cart_quotes(quote_id) ON DELETE CASCADE,
    cart_line_id INTEGER NOT NULL,
    product_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    pack_size TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise > 0),
    line_total_paise INTEGER NOT NULL CHECK (line_total_paise > 0),
    UNIQUE (quote_id, product_id)
);

CREATE TABLE IF NOT EXISTS confirmation_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER REFERENCES carts(cart_id) ON DELETE CASCADE,
    quote_id INTEGER REFERENCES cart_quotes(quote_id) ON DELETE CASCADE,
    cart_version INTEGER,
    confirmation_update_id INTEGER NOT NULL UNIQUE,
    confirmation_message_id INTEGER NOT NULL,
    spoken_amount_paise INTEGER CHECK (
        spoken_amount_paise IS NULL OR spoken_amount_paise > 0
    ),
    expected_amount_paise INTEGER,
    outcome TEXT NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mock_orders (
    order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cart_id INTEGER NOT NULL REFERENCES carts(cart_id) ON DELETE RESTRICT,
    quote_id INTEGER NOT NULL UNIQUE REFERENCES cart_quotes(quote_id) ON DELETE RESTRICT,
    cart_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('mock_ordered', 'mock_cancelled')),
    subtotal_paise INTEGER NOT NULL CHECK (subtotal_paise >= 0),
    delivery_fee_paise INTEGER NOT NULL CHECK (delivery_fee_paise >= 0),
    handling_fee_paise INTEGER NOT NULL CHECK (handling_fee_paise >= 0),
    cod_fee_paise INTEGER NOT NULL CHECK (cod_fee_paise >= 0),
    surge_fee_paise INTEGER NOT NULL CHECK (surge_fee_paise >= 0),
    payable_total_paise INTEGER NOT NULL CHECK (payable_total_paise > 0),
    payment_method TEXT NOT NULL,
    confirmed_update_id INTEGER NOT NULL,
    confirmed_amount_paise INTEGER NOT NULL CHECK (confirmed_amount_paise > 0),
    created_at TEXT NOT NULL,
    cancelled_at TEXT,
    user_receipt_delivered_at TEXT,
    user_receipt_message_id INTEGER,
    guardian_fyi_delivered_at TEXT,
    guardian_fyi_message_id INTEGER,
    guardian_cancel_delivered_at TEXT,
    guardian_cancel_message_id INTEGER
);

CREATE TABLE IF NOT EXISTS mock_order_lines (
    order_line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES mock_orders(order_id) ON DELETE RESTRICT,
    product_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    pack_size TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise > 0),
    line_total_paise INTEGER NOT NULL CHECK (line_total_paise > 0),
    UNIQUE (order_id, product_id)
);
"""


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


class CartStore:
    """Own one SQLite transaction per utterance and one cart per chat."""

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(DATABASE_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def get_cart(self, owner_chat_id: int) -> CartSnapshot:
        with self._connect() as connection:
            return self._snapshot(connection, owner_chat_id)

    def apply_actions(
        self,
        owner_chat_id: int,
        actions: Iterable[CartAction],
        *,
        request_key: str | None = None,
    ) -> CartEditResult:
        action_list = list(actions)
        if not action_list:
            raise CartEditRejected("empty edit", "कार्ट में क्या बदलना है?")
        validate_parse_result(
            ParseResult(actions=action_list, needs_clarification=False)
        )
        if any(
            action.type not in {ActionType.ADD, ActionType.REMOVE, ActionType.REPLACE}
            for action in action_list
        ):
            raise CartEditRejected(
                "unsupported action in draft-cart step",
                "अभी सिर्फ सामान जोड़ना, हटाना या बदलना संभव है।",
            )

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if request_key is not None:
                    replay = connection.execute(
                        "SELECT event_id FROM cart_events WHERE request_key = ?",
                        (request_key,),
                    ).fetchone()
                    if replay is not None:
                        snapshot = self._snapshot(connection, owner_chat_id)
                        connection.commit()
                        return CartEditResult(snapshot=snapshot, replayed=True)

                cart_row = connection.execute(
                    "SELECT cart_id, version, state FROM carts WHERE owner_chat_id = ?",
                    (owner_chat_id,),
                ).fetchone()
                cart_id = int(cart_row["cart_id"]) if cart_row is not None else None
                old_version = int(cart_row["version"]) if cart_row is not None else 0
                old_state = str(cart_row["state"]) if cart_row is not None else "draft"
                working = self._load_working_lines(connection, cart_id)
                started_new_session = old_state in {
                    "confirmed",
                    "cancelled",
                    "mock_ordered",
                }
                if started_new_session:
                    working = {}

                for action in action_list:
                    self._apply_one(working, action)
                self._validate_final_cart(working)

                timestamp = _now_utc()
                new_version = old_version + 1
                if cart_id is None:
                    cursor = connection.execute(
                        """
                        INSERT INTO carts
                            (owner_chat_id, version, state, created_at, updated_at)
                        VALUES (?, ?, 'draft', ?, ?)
                        """,
                        (owner_chat_id, new_version, timestamp, timestamp),
                    )
                    cart_id = int(cursor.lastrowid)
                else:
                    if not started_new_session:
                        connection.execute(
                            """
                            UPDATE cart_quotes
                            SET status = 'invalidated', invalidated_at = ?
                            WHERE cart_id = ?
                              AND status IN ('prepared', 'presented', 'confirmed')
                            """,
                            (timestamp, cart_id),
                        )
                    connection.execute(
                        """
                        UPDATE carts
                        SET version = ?, state = 'draft', updated_at = ?
                        WHERE cart_id = ?
                        """,
                        (new_version, timestamp, cart_id),
                    )

                self._persist_lines(connection, cart_id, working, timestamp)
                snapshot = self._snapshot(connection, owner_chat_id)
                payload = {
                    "actions": [action.model_dump(mode="json") for action in action_list],
                    "started_new_session": started_new_session,
                    "resulting_lines": [
                        {"line_id": line.line_id, "product_id": line.product_id, "quantity": line.quantity}
                        for line in snapshot.lines
                    ],
                }
                connection.execute(
                    """
                    INSERT INTO cart_events
                        (cart_id, version, event_type, request_key, payload_json, created_at)
                    VALUES (?, ?, 'cart_edited', ?, ?, ?)
                    """,
                    (
                        cart_id,
                        new_version,
                        request_key,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        timestamp,
                    ),
                )
                connection.commit()
                return CartEditResult(snapshot=snapshot)
            except Exception:
                connection.rollback()
                raise

    def cancel_current(
        self,
        owner_chat_id: int,
        *,
        request_key: str | None = None,
    ) -> CartCancelResult:
        """Close the active session without deleting its lines or audit history."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if request_key is not None:
                    replay = connection.execute(
                        "SELECT event_id FROM cart_events WHERE request_key = ?",
                        (request_key,),
                    ).fetchone()
                    if replay is not None:
                        snapshot = self._snapshot(connection, owner_chat_id)
                        order = connection.execute(
                            """
                            SELECT mo.order_id
                            FROM mock_orders mo
                            JOIN carts c ON c.cart_id = mo.cart_id
                            WHERE c.owner_chat_id = ? AND mo.status = 'mock_cancelled'
                            ORDER BY mo.order_id DESC LIMIT 1
                            """,
                            (owner_chat_id,),
                        ).fetchone()
                        connection.commit()
                        return CartCancelResult(
                            snapshot=snapshot,
                            previous_state="cancelled",
                            mock_order_id=(
                                int(order["order_id"]) if order is not None else None
                            ),
                            replayed=True,
                        )

                cart = connection.execute(
                    """
                    SELECT cart_id, version, state
                    FROM carts WHERE owner_chat_id = ?
                    """,
                    (owner_chat_id,),
                ).fetchone()
                if cart is None:
                    raise CartEditRejected(
                        "cart does not exist", "अभी रद्द करने के लिए कोई कार्ट नहीं है।"
                    )
                previous_state = str(cart["state"])
                if previous_state == "cancelled":
                    order = connection.execute(
                        """
                        SELECT order_id FROM mock_orders
                        WHERE cart_id = ? AND status = 'mock_cancelled'
                        ORDER BY order_id DESC LIMIT 1
                        """,
                        (int(cart["cart_id"]),),
                    ).fetchone()
                    snapshot = self._snapshot(connection, owner_chat_id)
                    connection.commit()
                    return CartCancelResult(
                        snapshot=snapshot,
                        previous_state=previous_state,
                        mock_order_id=(
                            int(order["order_id"]) if order is not None else None
                        ),
                        replayed=True,
                    )

                cart_id = int(cart["cart_id"])
                old_version = int(cart["version"])
                new_version = old_version + 1
                timestamp = _now_utc()
                mock_order_id: int | None = None
                if previous_state == "mock_ordered":
                    order = connection.execute(
                        """
                        SELECT order_id FROM mock_orders
                        WHERE cart_id = ? AND cart_version = ?
                          AND status = 'mock_ordered'
                        ORDER BY order_id DESC LIMIT 1
                        """,
                        (cart_id, old_version),
                    ).fetchone()
                    if order is None:
                        raise CartEditRejected(
                            "mock order state has no order",
                            "डेमो ऑर्डर सुरक्षित रूप से रद्द नहीं हो पाया।",
                        )
                    mock_order_id = int(order["order_id"])
                    connection.execute(
                        """
                        UPDATE mock_orders
                        SET status = 'mock_cancelled', cancelled_at = ?
                        WHERE order_id = ? AND status = 'mock_ordered'
                        """,
                        (timestamp, mock_order_id),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE cart_quotes
                        SET status = 'invalidated', invalidated_at = ?
                        WHERE cart_id = ?
                          AND status IN ('prepared', 'presented', 'confirmed')
                        """,
                        (timestamp, cart_id),
                    )

                connection.execute(
                    """
                    UPDATE carts
                    SET version = ?, state = 'cancelled', updated_at = ?
                    WHERE cart_id = ?
                    """,
                    (new_version, timestamp, cart_id),
                )
                payload = {
                    "previous_state": previous_state,
                    "mock_order_id": mock_order_id,
                }
                connection.execute(
                    """
                    INSERT INTO cart_events
                        (cart_id, version, event_type, request_key, payload_json, created_at)
                    VALUES (?, ?, 'cart_cancelled', ?, ?, ?)
                    """,
                    (
                        cart_id,
                        new_version,
                        request_key,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        timestamp,
                    ),
                )
                snapshot = self._snapshot(connection, owner_chat_id)
                connection.commit()
                return CartCancelResult(
                    snapshot=snapshot,
                    previous_state=previous_state,
                    mock_order_id=mock_order_id,
                )
            except Exception:
                connection.rollback()
                raise

    def repeat_last_order(
        self,
        owner_chat_id: int,
        *,
        request_key: str | None = None,
    ) -> CartEditResult:
        """Copy the latest mock order into a new editable draft session."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if request_key is not None:
                    replay = connection.execute(
                        "SELECT event_id FROM cart_events WHERE request_key = ?",
                        (request_key,),
                    ).fetchone()
                    if replay is not None:
                        snapshot = self._snapshot(connection, owner_chat_id)
                        connection.commit()
                        return CartEditResult(snapshot=snapshot, replayed=True)

                cart = connection.execute(
                    """
                    SELECT cart_id, version, state
                    FROM carts WHERE owner_chat_id = ?
                    """,
                    (owner_chat_id,),
                ).fetchone()
                if cart is None or str(cart["state"]) not in {
                    "cancelled",
                    "mock_ordered",
                }:
                    raise CartEditRejected(
                        "repeat requires a closed session",
                        "पहले मौजूदा कार्ट पूरा या रद्द कीजिए।",
                    )
                cart_id = int(cart["cart_id"])
                order = connection.execute(
                    """
                    SELECT order_id FROM mock_orders
                    WHERE cart_id = ?
                    ORDER BY order_id DESC LIMIT 1
                    """,
                    (cart_id,),
                ).fetchone()
                if order is None:
                    raise CartEditRejected(
                        "no previous mock order",
                        "अभी दोहराने के लिए कोई पिछला डेमो ऑर्डर नहीं है।",
                    )
                line_rows = connection.execute(
                    """
                    SELECT product_id, quantity FROM mock_order_lines
                    WHERE order_id = ? ORDER BY order_line_id
                    """,
                    (int(order["order_id"]),),
                ).fetchall()
                working = {
                    str(row["product_id"]): _WorkingLine(
                        line_id=None,
                        product_id=str(row["product_id"]),
                        quantity=int(row["quantity"]),
                    )
                    for row in line_rows
                }
                self._validate_final_cart(working)

                timestamp = _now_utc()
                new_version = int(cart["version"]) + 1
                connection.execute(
                    """
                    UPDATE carts
                    SET version = ?, state = 'draft', updated_at = ?
                    WHERE cart_id = ?
                    """,
                    (new_version, timestamp, cart_id),
                )
                self._persist_lines(connection, cart_id, working, timestamp)
                snapshot = self._snapshot(connection, owner_chat_id)
                payload = {
                    "source_mock_order_id": int(order["order_id"]),
                    "resulting_lines": [
                        {
                            "line_id": line.line_id,
                            "product_id": line.product_id,
                            "quantity": line.quantity,
                        }
                        for line in snapshot.lines
                    ],
                }
                connection.execute(
                    """
                    INSERT INTO cart_events
                        (cart_id, version, event_type, request_key, payload_json, created_at)
                    VALUES (?, ?, 'repeat_last_order', ?, ?, ?)
                    """,
                    (
                        cart_id,
                        new_version,
                        request_key,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        timestamp,
                    ),
                )
                connection.commit()
                return CartEditResult(snapshot=snapshot)
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _load_working_lines(
        connection: sqlite3.Connection, cart_id: int | None
    ) -> dict[str, _WorkingLine]:
        if cart_id is None:
            return {}
        rows = connection.execute(
            """
            SELECT line_id, product_id, quantity
            FROM cart_lines WHERE cart_id = ? ORDER BY line_id
            """,
            (cart_id,),
        ).fetchall()
        return {
            str(row["product_id"]): _WorkingLine(
                line_id=int(row["line_id"]),
                product_id=str(row["product_id"]),
                quantity=int(row["quantity"]),
            )
            for row in rows
        }

    @staticmethod
    def _apply_one(working: dict[str, _WorkingLine], action: CartAction) -> None:
        product_id = action.product_id
        if product_id not in CATALOG_BY_ID:
            raise CartEditRejected("unknown product", "यह सामान हमारी छोटी सूची में नहीं है।")

        if action.type is ActionType.ADD:
            if product_id in working:
                raise CartEditRejected(
                    "add quantity is ambiguous for an existing line",
                    "यह सामान कार्ट में पहले से है। कुल कितने पैकेट रखने हैं?",
                )
            if action.quantity is None:
                raise CartEditRejected("add requires quantity", "कितने पैकेट जोड़ने हैं?")
            working[product_id] = _WorkingLine(None, product_id, action.quantity)
            return

        if action.type is ActionType.REMOVE:
            current = working.get(product_id)
            if current is None:
                raise CartEditRejected(
                    "remove target is absent",
                    "यह सामान कार्ट में पहले से नहीं है।",
                )
            if action.quantity is None or action.quantity == current.quantity:
                del working[product_id]
                return
            if action.quantity > current.quantity:
                raise CartEditRejected(
                    "remove quantity exceeds cart quantity",
                    f"कार्ट में सिर्फ {current.quantity} पैकेट हैं। कितने हटाने हैं?",
                )
            current.quantity -= action.quantity
            return

        if action.type is ActionType.REPLACE:
            current = working.get(product_id)
            replacement_id = action.replacement_product_id
            if current is None:
                raise CartEditRejected(
                    "replacement source is absent",
                    "जिस सामान को बदलना है, वह कार्ट में नहीं है।",
                )
            if replacement_id not in CATALOG_BY_ID:
                raise CartEditRejected(
                    "unknown replacement product",
                    "नया सामान हमारी छोटी सूची में नहीं है।",
                )
            if replacement_id in working:
                raise CartEditRejected(
                    "replacement target already exists",
                    "नया सामान कार्ट में पहले से है। पहले उसकी मात्रा साफ़ बताइए।",
                )
            quantity = action.quantity if action.quantity is not None else current.quantity
            del working[product_id]
            working[replacement_id] = _WorkingLine(
                current.line_id, replacement_id, quantity
            )

    @staticmethod
    def _validate_final_cart(working: dict[str, _WorkingLine]) -> None:
        if len(working) > MAX_CART_LINES:
            raise CartEditRejected(
                "too many cart lines", "एक कार्ट में अधिकतम पाँच अलग सामान रख सकते हैं।"
            )
        if any(
            line.quantity < 1 or line.quantity > MAX_LINE_QUANTITY
            for line in working.values()
        ):
            raise CartEditRejected(
                "line quantity outside limits",
                "हर सामान के एक से पाँच पैकेट ही रख सकते हैं।",
            )

    @staticmethod
    def _persist_lines(
        connection: sqlite3.Connection,
        cart_id: int,
        working: dict[str, _WorkingLine],
        timestamp: str,
    ) -> None:
        kept_ids = [line.line_id for line in working.values() if line.line_id is not None]
        if kept_ids:
            placeholders = ", ".join("?" for _ in kept_ids)
            connection.execute(
                f"DELETE FROM cart_lines WHERE cart_id = ? AND line_id NOT IN ({placeholders})",
                (cart_id, *kept_ids),
            )
        else:
            connection.execute("DELETE FROM cart_lines WHERE cart_id = ?", (cart_id,))

        for line in working.values():
            if line.line_id is None:
                cursor = connection.execute(
                    """
                    INSERT INTO cart_lines
                        (cart_id, product_id, quantity, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (cart_id, line.product_id, line.quantity, timestamp, timestamp),
                )
                line.line_id = int(cursor.lastrowid)
            else:
                connection.execute(
                    """
                    UPDATE cart_lines
                    SET product_id = ?, quantity = ?, updated_at = ?
                    WHERE cart_id = ? AND line_id = ?
                    """,
                    (line.product_id, line.quantity, timestamp, cart_id, line.line_id),
                )

    @staticmethod
    def _snapshot(
        connection: sqlite3.Connection, owner_chat_id: int
    ) -> CartSnapshot:
        cart_row = connection.execute(
            "SELECT cart_id, version, state FROM carts WHERE owner_chat_id = ?",
            (owner_chat_id,),
        ).fetchone()
        if cart_row is None:
            return CartSnapshot(version=0, state="draft", lines=())
        rows = connection.execute(
            """
            SELECT line_id, product_id, quantity
            FROM cart_lines WHERE cart_id = ? ORDER BY line_id
            """,
            (int(cart_row["cart_id"]),),
        ).fetchall()
        return CartSnapshot(
            version=int(cart_row["version"]),
            state=str(cart_row["state"]),
            lines=tuple(
                CartLine(
                    line_id=int(row["line_id"]),
                    product_id=str(row["product_id"]),
                    quantity=int(row["quantity"]),
                )
                for row in rows
            ),
        )
