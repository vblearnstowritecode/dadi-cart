"""Immutable SQLite quote snapshots bound to an exact cart version."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from dadi_cart.cart_store import CartLine, CartSnapshot, DATABASE_SCHEMA
from dadi_cart.quote import (
    ConfirmationOutcome,
    ConfirmationResult,
    QuoteCalculationError,
    QuoteDraft,
    QuoteLine,
    QuoteSnapshot,
    calculate_quote,
)


MIN_CONFIRMATION_DELAY_SECONDS = 3
CONFIRMATION_WINDOW_SECONDS = 300


class QuotePreparationError(ValueError):
    """Raised when the requested cart version cannot safely be quoted."""


class QuotePresentationError(ValueError):
    """Raised when a delivered quote cannot safely become current."""


class QuoteStore:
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
            for row in connection.execute("PRAGMA table_info(cart_quotes)").fetchall()
        }
        if "presented_update_id" not in columns:
            connection.execute(
                "ALTER TABLE cart_quotes ADD COLUMN presented_update_id INTEGER"
            )
        if "presented_voice_message_id" not in columns:
            connection.execute(
                "ALTER TABLE cart_quotes ADD COLUMN presented_voice_message_id INTEGER"
            )
        if "spoken_script" not in columns:
            connection.execute(
                "ALTER TABLE cart_quotes ADD COLUMN spoken_script TEXT"
            )
        if "confirmed_at" not in columns:
            connection.execute("ALTER TABLE cart_quotes ADD COLUMN confirmed_at TEXT")
        if "confirmed_update_id" not in columns:
            connection.execute(
                "ALTER TABLE cart_quotes ADD COLUMN confirmed_update_id INTEGER"
            )
        if "confirmed_amount_paise" not in columns:
            connection.execute(
                "ALTER TABLE cart_quotes ADD COLUMN confirmed_amount_paise INTEGER"
            )

    def prepare_quote(
        self, owner_chat_id: int, *, expected_cart_version: int
    ) -> QuoteSnapshot:
        """Insert-or-return one immutable prepared quote for this cart version."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cart_row = connection.execute(
                    """
                    SELECT cart_id, version, state
                    FROM carts WHERE owner_chat_id = ?
                    """,
                    (owner_chat_id,),
                ).fetchone()
                if cart_row is None:
                    raise QuotePreparationError("cart does not exist")
                if int(cart_row["version"]) != expected_cart_version:
                    raise QuotePreparationError("cart version changed before quote")

                existing = connection.execute(
                    """
                    SELECT quote_id FROM cart_quotes
                    WHERE cart_id = ? AND cart_version = ?
                    """,
                    (int(cart_row["cart_id"]), expected_cart_version),
                ).fetchone()
                if existing is not None:
                    quote = self._load_quote(connection, int(existing["quote_id"]))
                    if quote.status not in {"prepared", "presented"}:
                        raise QuotePreparationError(
                            f"quote cannot be prepared from status {quote.status}"
                        )
                    connection.commit()
                    return quote

                cart_lines = connection.execute(
                    """
                    SELECT line_id, product_id, quantity
                    FROM cart_lines WHERE cart_id = ? ORDER BY line_id
                    """,
                    (int(cart_row["cart_id"]),),
                ).fetchall()
                snapshot = CartSnapshot(
                    version=int(cart_row["version"]),
                    state=str(cart_row["state"]),
                    lines=tuple(
                        CartLine(
                            line_id=int(row["line_id"]),
                            product_id=str(row["product_id"]),
                            quantity=int(row["quantity"]),
                        )
                        for row in cart_lines
                    ),
                )
                try:
                    draft = calculate_quote(snapshot)
                except QuoteCalculationError as exc:
                    raise QuotePreparationError(str(exc)) from exc
                quote_id = self._insert_quote(
                    connection, int(cart_row["cart_id"]), draft
                )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    def get_quote(self, quote_id: int) -> QuoteSnapshot:
        with self._connect() as connection:
            return self._load_quote(connection, quote_id)

    def mark_presented(
        self,
        quote_id: int,
        owner_chat_id: int,
        *,
        expected_cart_version: int,
        presented_update_id: int,
        presented_voice_message_id: int,
        spoken_script: str,
        presented_at: datetime | None = None,
    ) -> QuoteSnapshot:
        """Activate a quote only after Telegram accepted the full voice read-back."""

        moment = presented_at or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            raise QuotePresentationError("presented_at must be timezone-aware")
        if presented_update_id < 0 or presented_voice_message_id < 0:
            raise QuotePresentationError("Telegram identifiers must be non-negative")
        if not spoken_script.strip():
            raise QuotePresentationError("spoken script is required")
        moment = moment.astimezone(timezone.utc)
        expires_at = moment + timedelta(seconds=CONFIRMATION_WINDOW_SECONDS)

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT q.quote_id, q.status, q.cart_version, q.presented_update_id,
                           q.presented_voice_message_id, q.spoken_script,
                           c.cart_id, c.version AS current_cart_version, c.state
                    FROM cart_quotes q
                    JOIN carts c ON c.cart_id = q.cart_id
                    WHERE q.quote_id = ? AND c.owner_chat_id = ?
                    """,
                    (quote_id, owner_chat_id),
                ).fetchone()
                if row is None:
                    raise QuotePresentationError("quote does not belong to this cart")
                if (
                    int(row["cart_version"]) != expected_cart_version
                    or int(row["current_cart_version"]) != expected_cart_version
                ):
                    raise QuotePresentationError("cart version changed before presentation")
                if str(row["status"]) == "presented":
                    if (
                        int(row["presented_update_id"]) != presented_update_id
                        or int(row["presented_voice_message_id"])
                        != presented_voice_message_id
                        or str(row["spoken_script"]) != spoken_script
                    ):
                        raise QuotePresentationError(
                            "presented quote does not match this delivery"
                        )
                    connection.commit()
                    return self._load_quote(connection, quote_id)
                if str(row["status"]) != "prepared":
                    raise QuotePresentationError("quote is not prepared")
                if str(row["state"]) != "draft":
                    raise QuotePresentationError("cart is not draft")
                request_key = f"telegram:{owner_chat_id}:{presented_update_id}"
                source_event = connection.execute(
                    """
                    SELECT event_id FROM cart_events
                    WHERE cart_id = ? AND version = ? AND request_key = ?
                    """,
                    (int(row["cart_id"]), expected_cart_version, request_key),
                ).fetchone()
                if source_event is None:
                    raise QuotePresentationError(
                        "presentation update does not match the cart edit"
                    )

                connection.execute(
                    """
                    UPDATE cart_quotes
                    SET status = 'presented', presented_at = ?,
                        presented_update_id = ?, presented_voice_message_id = ?,
                        spoken_script = ?, confirmation_expires_at = ?
                    WHERE quote_id = ? AND status = 'prepared'
                    """,
                    (
                        moment.isoformat(),
                        presented_update_id,
                        presented_voice_message_id,
                        spoken_script,
                        expires_at.isoformat(),
                        quote_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE carts SET state = 'quoted', updated_at = ?
                    WHERE cart_id = ? AND version = ?
                    """,
                    (moment.isoformat(), int(row["cart_id"]), expected_cart_version),
                )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    def invalidate_current_quote(self, owner_chat_id: int) -> bool:
        """Invalidate a prepared/presented quote without changing cart lines/version."""

        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cart = connection.execute(
                    "SELECT cart_id FROM carts WHERE owner_chat_id = ?",
                    (owner_chat_id,),
                ).fetchone()
                if cart is None:
                    connection.commit()
                    return False
                cursor = connection.execute(
                    """
                    UPDATE cart_quotes
                    SET status = 'invalidated', invalidated_at = ?
                    WHERE cart_id = ? AND status IN ('prepared', 'presented', 'confirmed')
                    """,
                    (timestamp, int(cart["cart_id"])),
                )
                if cursor.rowcount:
                    connection.execute(
                        "UPDATE carts SET state = 'draft', updated_at = ? WHERE cart_id = ?",
                        (timestamp, int(cart["cart_id"])),
                    )
                connection.commit()
                return bool(cursor.rowcount)
            except Exception:
                connection.rollback()
                raise

    def record_bare_affirmation(
        self,
        owner_chat_id: int,
        *,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> ConfirmationResult:
        """Log a bare yes without consuming or extending the active quote."""

        return self._record_amountless_attempt(
            owner_chat_id,
            active_outcome=ConfirmationOutcome.BARE_AFFIRMATION,
            confirmation_update_id=confirmation_update_id,
            confirmation_message_id=confirmation_message_id,
            received_at=received_at,
        )

    def record_unclear_amount(
        self,
        owner_chat_id: int,
        *,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> ConfirmationResult:
        """Log an unclear amount while preserving the live quote for retry."""

        return self._record_amountless_attempt(
            owner_chat_id,
            active_outcome=ConfirmationOutcome.UNCLEAR_AMOUNT,
            confirmation_update_id=confirmation_update_id,
            confirmation_message_id=confirmation_message_id,
            received_at=received_at,
        )

    def _record_amountless_attempt(
        self,
        owner_chat_id: int,
        *,
        active_outcome: ConfirmationOutcome,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> ConfirmationResult:
        received = self._validated_received_at(received_at)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._existing_attempt(
                    connection, confirmation_update_id
                )
                if existing is not None:
                    connection.commit()
                    return existing
                cart, quote = self._current_cart_and_quote(connection, owner_chat_id)
                outcome = ConfirmationOutcome.NO_ACTIVE_QUOTE
                if cart is not None and quote is not None:
                    quote_status = str(quote["status"])
                    cart_state = str(cart["state"])
                    if quote_status == "confirmed" or cart_state == "confirmed":
                        outcome = ConfirmationOutcome.ALREADY_CONFIRMED
                    elif quote_status == "presented" and cart_state == "quoted":
                        presented_at = self._parse_utc(str(quote["presented_at"]))
                        expires_at = self._parse_utc(
                            str(quote["confirmation_expires_at"])
                        )
                        earliest = presented_at + timedelta(
                            seconds=MIN_CONFIRMATION_DELAY_SECONDS
                        )
                        if (
                            confirmation_update_id
                            <= int(quote["presented_update_id"])
                            or confirmation_message_id
                            <= int(quote["presented_voice_message_id"])
                            or received < earliest.replace(microsecond=0)
                        ):
                            outcome = ConfirmationOutcome.TOO_EARLY
                        elif received >= expires_at:
                            outcome = ConfirmationOutcome.EXPIRED
                            connection.execute(
                                """
                                UPDATE cart_quotes
                                SET status = 'expired', invalidated_at = ?
                                WHERE quote_id = ? AND status = 'presented'
                                """,
                                (received.isoformat(), int(quote["quote_id"])),
                            )
                            connection.execute(
                                """
                                UPDATE carts SET state = 'draft', updated_at = ?
                                WHERE cart_id = ? AND state = 'quoted'
                                """,
                                (received.isoformat(), int(cart["cart_id"])),
                            )
                        else:
                            outcome = active_outcome
                result = ConfirmationResult(
                    outcome=outcome,
                    spoken_amount_paise=None,
                    quote_id=int(quote["quote_id"]) if quote is not None else None,
                    cart_version=int(cart["version"]) if cart is not None else None,
                )
                self._insert_attempt(
                    connection,
                    cart,
                    quote,
                    confirmation_update_id=confirmation_update_id,
                    confirmation_message_id=confirmation_message_id,
                    spoken_amount_paise=None,
                    outcome=result.outcome,
                    received_at=received,
                )
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise

    def confirm_current_quote(
        self,
        owner_chat_id: int,
        amount_paise: int,
        *,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> ConfirmationResult:
        """Accept only an exact, current, post-read-back, in-window total."""

        if amount_paise <= 0:
            raise ValueError("confirmation amount must be positive")
        received = self._validated_received_at(received_at)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._existing_attempt(
                    connection, confirmation_update_id
                )
                if existing is not None:
                    connection.commit()
                    return existing

                cart, quote = self._current_cart_and_quote(connection, owner_chat_id)
                outcome = ConfirmationOutcome.NO_ACTIVE_QUOTE
                if cart is not None and quote is not None:
                    quote_status = str(quote["status"])
                    cart_state = str(cart["state"])
                    if quote_status == "confirmed" or cart_state == "confirmed":
                        outcome = ConfirmationOutcome.ALREADY_CONFIRMED
                    elif quote_status == "presented" and cart_state == "quoted":
                        presented_at = self._parse_utc(str(quote["presented_at"]))
                        expires_at = self._parse_utc(
                            str(quote["confirmation_expires_at"])
                        )
                        earliest = presented_at + timedelta(
                            seconds=MIN_CONFIRMATION_DELAY_SECONDS
                        )
                        if (
                            confirmation_update_id
                            <= int(quote["presented_update_id"])
                            or confirmation_message_id
                            <= int(quote["presented_voice_message_id"])
                            or received < earliest.replace(microsecond=0)
                        ):
                            outcome = ConfirmationOutcome.TOO_EARLY
                        elif received >= expires_at:
                            outcome = ConfirmationOutcome.EXPIRED
                            connection.execute(
                                """
                                UPDATE cart_quotes
                                SET status = 'expired', invalidated_at = ?
                                WHERE quote_id = ? AND status = 'presented'
                                """,
                                (received.isoformat(), int(quote["quote_id"])),
                            )
                            connection.execute(
                                """
                                UPDATE carts SET state = 'draft', updated_at = ?
                                WHERE cart_id = ? AND state = 'quoted'
                                """,
                                (received.isoformat(), int(cart["cart_id"])),
                            )
                        elif amount_paise != int(quote["payable_total_paise"]):
                            outcome = ConfirmationOutcome.WRONG_TOTAL
                        else:
                            outcome = ConfirmationOutcome.ACCEPTED
                            connection.execute(
                                """
                                UPDATE cart_quotes
                                SET status = 'confirmed', confirmed_at = ?,
                                    confirmed_update_id = ?, confirmed_amount_paise = ?
                                WHERE quote_id = ? AND status = 'presented'
                                """,
                                (
                                    received.isoformat(),
                                    confirmation_update_id,
                                    amount_paise,
                                    int(quote["quote_id"]),
                                ),
                            )
                            connection.execute(
                                """
                                UPDATE carts SET state = 'confirmed', updated_at = ?
                                WHERE cart_id = ? AND state = 'quoted'
                                """,
                                (received.isoformat(), int(cart["cart_id"])),
                            )

                result = ConfirmationResult(
                    outcome=outcome,
                    spoken_amount_paise=amount_paise,
                    quote_id=int(quote["quote_id"]) if quote is not None else None,
                    cart_version=int(cart["version"]) if cart is not None else None,
                )
                self._insert_attempt(
                    connection,
                    cart,
                    quote,
                    confirmation_update_id=confirmation_update_id,
                    confirmation_message_id=confirmation_message_id,
                    spoken_amount_paise=amount_paise,
                    outcome=outcome,
                    received_at=received,
                )
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _validated_received_at(received_at: datetime) -> datetime:
        if received_at.tzinfo is None:
            raise ValueError("received_at must be timezone-aware")
        return received_at.astimezone(timezone.utc)

    @staticmethod
    def _parse_utc(value: str) -> datetime:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("stored timestamp must be timezone-aware")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _current_cart_and_quote(
        connection: sqlite3.Connection, owner_chat_id: int
    ) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
        cart = connection.execute(
            "SELECT cart_id, version, state FROM carts WHERE owner_chat_id = ?",
            (owner_chat_id,),
        ).fetchone()
        if cart is None:
            return None, None
        quote = connection.execute(
            """
            SELECT * FROM cart_quotes
            WHERE cart_id = ? AND cart_version = ?
            """,
            (int(cart["cart_id"]), int(cart["version"])),
        ).fetchone()
        return cart, quote

    @staticmethod
    def _existing_attempt(
        connection: sqlite3.Connection, confirmation_update_id: int
    ) -> ConfirmationResult | None:
        row = connection.execute(
            """
            SELECT outcome, spoken_amount_paise, quote_id, cart_version
            FROM confirmation_attempts WHERE confirmation_update_id = ?
            """,
            (confirmation_update_id,),
        ).fetchone()
        if row is None:
            return None
        return ConfirmationResult(
            outcome=ConfirmationOutcome(str(row["outcome"])),
            spoken_amount_paise=row["spoken_amount_paise"],
            quote_id=row["quote_id"],
            cart_version=row["cart_version"],
        )

    @staticmethod
    def _insert_attempt(
        connection: sqlite3.Connection,
        cart: sqlite3.Row | None,
        quote: sqlite3.Row | None,
        *,
        confirmation_update_id: int,
        confirmation_message_id: int,
        spoken_amount_paise: int | None,
        outcome: ConfirmationOutcome,
        received_at: datetime,
    ) -> None:
        processed_at = datetime.now(timezone.utc).isoformat()
        connection.execute(
            """
            INSERT INTO confirmation_attempts (
                cart_id, quote_id, cart_version, confirmation_update_id,
                confirmation_message_id, spoken_amount_paise,
                expected_amount_paise, outcome, received_at, processed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(cart["cart_id"]) if cart is not None else None,
                int(quote["quote_id"]) if quote is not None else None,
                int(cart["version"]) if cart is not None else None,
                confirmation_update_id,
                confirmation_message_id,
                spoken_amount_paise,
                int(quote["payable_total_paise"]) if quote is not None else None,
                outcome.value,
                received_at.isoformat(),
                processed_at,
                processed_at,
            ),
        )

    @staticmethod
    def _insert_quote(
        connection: sqlite3.Connection, cart_id: int, draft: QuoteDraft
    ) -> int:
        prepared_at = connection.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
        ).fetchone()[0]
        cursor = connection.execute(
            """
            INSERT INTO cart_quotes (
                cart_id, cart_version, status, subtotal_paise,
                delivery_fee_paise, handling_fee_paise, cod_fee_paise,
                surge_fee_paise, payable_total_paise, payment_method, prepared_at
            ) VALUES (?, ?, 'prepared', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cart_id,
                draft.cart_version,
                draft.subtotal_paise,
                draft.delivery_fee_paise,
                draft.handling_fee_paise,
                draft.cod_fee_paise,
                draft.surge_fee_paise,
                draft.payable_total_paise,
                draft.payment_method,
                prepared_at,
            ),
        )
        quote_id = int(cursor.lastrowid)
        connection.executemany(
            """
            INSERT INTO quote_lines (
                quote_id, cart_line_id, product_id, display_name, pack_size,
                quantity, unit_price_paise, line_total_paise
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    quote_id,
                    line.cart_line_id,
                    line.product_id,
                    line.display_name,
                    line.pack_size,
                    line.quantity,
                    line.unit_price_paise,
                    line.line_total_paise,
                )
                for line in draft.lines
            ],
        )
        return quote_id

    @staticmethod
    def _load_quote(
        connection: sqlite3.Connection, quote_id: int
    ) -> QuoteSnapshot:
        row = connection.execute(
            "SELECT * FROM cart_quotes WHERE quote_id = ?", (quote_id,)
        ).fetchone()
        if row is None:
            raise QuotePreparationError("quote does not exist")
        line_rows = connection.execute(
            """
            SELECT cart_line_id, product_id, display_name, pack_size, quantity,
                   unit_price_paise, line_total_paise
            FROM quote_lines WHERE quote_id = ? ORDER BY cart_line_id
            """,
            (quote_id,),
        ).fetchall()
        return QuoteSnapshot(
            quote_id=int(row["quote_id"]),
            cart_version=int(row["cart_version"]),
            status=str(row["status"]),
            lines=tuple(
                QuoteLine(
                    cart_line_id=int(line["cart_line_id"]),
                    product_id=str(line["product_id"]),
                    display_name=str(line["display_name"]),
                    pack_size=str(line["pack_size"]),
                    quantity=int(line["quantity"]),
                    unit_price_paise=int(line["unit_price_paise"]),
                    line_total_paise=int(line["line_total_paise"]),
                )
                for line in line_rows
            ),
            subtotal_paise=int(row["subtotal_paise"]),
            delivery_fee_paise=int(row["delivery_fee_paise"]),
            handling_fee_paise=int(row["handling_fee_paise"]),
            cod_fee_paise=int(row["cod_fee_paise"]),
            surge_fee_paise=int(row["surge_fee_paise"]),
            payable_total_paise=int(row["payable_total_paise"]),
            payment_method=str(row["payment_method"]),
            prepared_at=str(row["prepared_at"]),
            text_delivered_at=row["text_delivered_at"],
            presented_at=row["presented_at"],
            presented_update_id=row["presented_update_id"],
            presented_voice_message_id=row["presented_voice_message_id"],
            spoken_script=row["spoken_script"],
            confirmation_expires_at=row["confirmation_expires_at"],
            confirmed_at=row["confirmed_at"],
            confirmed_update_id=row["confirmed_update_id"],
            confirmed_amount_paise=row["confirmed_amount_paise"],
            invalidated_at=row["invalidated_at"],
        )
