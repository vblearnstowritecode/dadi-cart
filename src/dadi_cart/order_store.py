"""SQLite-backed mock-order terminal state for the v0 demo."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from dadi_cart.cart_store import DATABASE_SCHEMA
from dadi_cart.order import MockOrderLine, MockOrderResult, MockOrderSnapshot


class MockOrderError(ValueError):
    """Raised when a quote cannot safely become a mock order."""


class MockOrderStore:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(DATABASE_SCHEMA)
            self._apply_migrations(connection)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _apply_migrations(connection: sqlite3.Connection) -> None:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(mock_orders)").fetchall()
        }
        if "guardian_cancel_delivered_at" not in columns:
            connection.execute(
                "ALTER TABLE mock_orders ADD COLUMN guardian_cancel_delivered_at TEXT"
            )
        if "guardian_cancel_message_id" not in columns:
            connection.execute(
                "ALTER TABLE mock_orders ADD COLUMN guardian_cancel_message_id INTEGER"
            )

    def create_from_confirmed_quote(
        self, owner_chat_id: int, quote_id: int
    ) -> MockOrderResult:
        """Create exactly one mock order from one exact confirmed quote."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT mo.order_id
                    FROM mock_orders mo
                    JOIN carts c ON c.cart_id = mo.cart_id
                    WHERE mo.quote_id = ? AND c.owner_chat_id = ?
                    """,
                    (quote_id, owner_chat_id),
                ).fetchone()
                if existing is not None:
                    order = self._load_order(connection, int(existing["order_id"]))
                    connection.commit()
                    return MockOrderResult(order=order, replayed=True)

                row = connection.execute(
                    """
                    SELECT q.quote_id, q.cart_id, q.cart_version, q.status,
                           q.subtotal_paise, q.delivery_fee_paise,
                           q.handling_fee_paise, q.cod_fee_paise,
                           q.surge_fee_paise, q.payable_total_paise,
                           q.payment_method,
                           q.confirmed_update_id, q.confirmed_amount_paise,
                           c.version AS current_cart_version, c.state
                    FROM cart_quotes q
                    JOIN carts c ON c.cart_id = q.cart_id
                    WHERE q.quote_id = ? AND c.owner_chat_id = ?
                    """,
                    (quote_id, owner_chat_id),
                ).fetchone()
                if row is None:
                    raise MockOrderError("quote does not belong to this cart")
                if str(row["status"]) != "confirmed" or str(row["state"]) != "confirmed":
                    raise MockOrderError("quote and cart must both be confirmed")
                if int(row["cart_version"]) != int(row["current_cart_version"]):
                    raise MockOrderError("confirmed quote is not for the current cart version")
                if row["confirmed_update_id"] is None or row["confirmed_amount_paise"] is None:
                    raise MockOrderError("confirmed quote is missing consent evidence")
                if int(row["confirmed_amount_paise"]) != int(row["payable_total_paise"]):
                    raise MockOrderError("confirmed amount does not match payable total")

                created_at = datetime.now(timezone.utc).isoformat()
                cursor = connection.execute(
                    """
                    INSERT INTO mock_orders (
                        cart_id, quote_id, cart_version, status,
                        subtotal_paise, delivery_fee_paise, handling_fee_paise,
                        cod_fee_paise, surge_fee_paise,
                        payable_total_paise, payment_method,
                        confirmed_update_id, confirmed_amount_paise, created_at
                    ) VALUES (?, ?, ?, 'mock_ordered', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(row["cart_id"]),
                        quote_id,
                        int(row["cart_version"]),
                        int(row["subtotal_paise"]),
                        int(row["delivery_fee_paise"]),
                        int(row["handling_fee_paise"]),
                        int(row["cod_fee_paise"]),
                        int(row["surge_fee_paise"]),
                        int(row["payable_total_paise"]),
                        str(row["payment_method"]),
                        int(row["confirmed_update_id"]),
                        int(row["confirmed_amount_paise"]),
                        created_at,
                    ),
                )
                order_id = int(cursor.lastrowid)
                connection.execute(
                    """
                    INSERT INTO mock_order_lines (
                        order_id, product_id, display_name, pack_size,
                        quantity, unit_price_paise, line_total_paise
                    )
                    SELECT ?, product_id, display_name, pack_size,
                           quantity, unit_price_paise, line_total_paise
                    FROM quote_lines WHERE quote_id = ? ORDER BY cart_line_id
                    """,
                    (order_id, quote_id),
                )
                line_count = connection.execute(
                    "SELECT COUNT(*) FROM mock_order_lines WHERE order_id = ?",
                    (order_id,),
                ).fetchone()[0]
                if int(line_count) == 0:
                    raise MockOrderError("confirmed quote has no lines")
                connection.execute(
                    """
                    UPDATE carts SET state = 'mock_ordered', updated_at = ?
                    WHERE cart_id = ? AND version = ? AND state = 'confirmed'
                    """,
                    (created_at, int(row["cart_id"]), int(row["cart_version"])),
                )
                order = self._load_order(connection, order_id)
                connection.commit()
                return MockOrderResult(order=order)
            except Exception:
                connection.rollback()
                raise

    def get_order(self, order_id: int) -> MockOrderSnapshot:
        with self._connect() as connection:
            return self._load_order(connection, order_id)

    def mark_user_receipt_delivered(
        self, order_id: int, owner_chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        return self._mark_delivery(
            order_id,
            owner_chat_id,
            timestamp_column="user_receipt_delivered_at",
            message_column="user_receipt_message_id",
            message_id=message_id,
        )

    def mark_guardian_fyi_delivered(
        self, order_id: int, owner_chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        return self._mark_delivery(
            order_id,
            owner_chat_id,
            timestamp_column="guardian_fyi_delivered_at",
            message_column="guardian_fyi_message_id",
            message_id=message_id,
        )

    def mark_guardian_cancel_delivered(
        self, order_id: int, owner_chat_id: int, message_id: int
    ) -> MockOrderSnapshot:
        return self._mark_delivery(
            order_id,
            owner_chat_id,
            timestamp_column="guardian_cancel_delivered_at",
            message_column="guardian_cancel_message_id",
            message_id=message_id,
        )

    def _mark_delivery(
        self,
        order_id: int,
        owner_chat_id: int,
        *,
        timestamp_column: str,
        message_column: str,
        message_id: int,
    ) -> MockOrderSnapshot:
        if message_id < 0:
            raise ValueError("Telegram message ID must be non-negative")
        if timestamp_column not in {
            "user_receipt_delivered_at",
            "guardian_fyi_delivered_at",
            "guardian_cancel_delivered_at",
        } or message_column not in {
            "user_receipt_message_id",
            "guardian_fyi_message_id",
            "guardian_cancel_message_id",
        }:
            raise ValueError("unsupported delivery field")
        delivered_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                owned = connection.execute(
                    """
                    SELECT mo.order_id
                    FROM mock_orders mo
                    JOIN carts c ON c.cart_id = mo.cart_id
                    WHERE mo.order_id = ? AND c.owner_chat_id = ?
                    """,
                    (order_id, owner_chat_id),
                ).fetchone()
                if owned is None:
                    raise MockOrderError("mock order does not belong to this cart")
                connection.execute(
                    f"""
                    UPDATE mock_orders
                    SET {timestamp_column} = COALESCE({timestamp_column}, ?),
                        {message_column} = COALESCE({message_column}, ?)
                    WHERE order_id = ?
                    """,
                    (delivered_at, message_id, order_id),
                )
                order = self._load_order(connection, order_id)
                connection.commit()
                return order
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _load_order(
        connection: sqlite3.Connection, order_id: int
    ) -> MockOrderSnapshot:
        row = connection.execute(
            "SELECT * FROM mock_orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row is None:
            raise MockOrderError("mock order does not exist")
        lines = connection.execute(
            """
            SELECT product_id, display_name, pack_size, quantity,
                   unit_price_paise, line_total_paise
            FROM mock_order_lines WHERE order_id = ? ORDER BY order_line_id
            """,
            (order_id,),
        ).fetchall()
        return MockOrderSnapshot(
            order_id=int(row["order_id"]),
            quote_id=int(row["quote_id"]),
            cart_version=int(row["cart_version"]),
            status=str(row["status"]),
            lines=tuple(
                MockOrderLine(
                    product_id=str(line["product_id"]),
                    display_name=str(line["display_name"]),
                    pack_size=str(line["pack_size"]),
                    quantity=int(line["quantity"]),
                    unit_price_paise=int(line["unit_price_paise"]),
                    line_total_paise=int(line["line_total_paise"]),
                )
                for line in lines
            ),
            subtotal_paise=int(row["subtotal_paise"]),
            delivery_fee_paise=int(row["delivery_fee_paise"]),
            handling_fee_paise=int(row["handling_fee_paise"]),
            cod_fee_paise=int(row["cod_fee_paise"]),
            surge_fee_paise=int(row["surge_fee_paise"]),
            payable_total_paise=int(row["payable_total_paise"]),
            payment_method=str(row["payment_method"]),
            confirmed_update_id=int(row["confirmed_update_id"]),
            confirmed_amount_paise=int(row["confirmed_amount_paise"]),
            created_at=str(row["created_at"]),
            cancelled_at=row["cancelled_at"],
            user_receipt_delivered_at=row["user_receipt_delivered_at"],
            user_receipt_message_id=row["user_receipt_message_id"],
            guardian_fyi_delivered_at=row["guardian_fyi_delivered_at"],
            guardian_fyi_message_id=row["guardian_fyi_message_id"],
            guardian_cancel_delivered_at=row["guardian_cancel_delivered_at"],
            guardian_cancel_message_id=row["guardian_cancel_message_id"],
        )
