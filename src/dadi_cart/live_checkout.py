"""Durable, exact-consent boundary for a feature-gated Swiggy COD checkout."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
from pathlib import Path
import re
import sqlite3
from typing import Protocol

from dadi_cart.swiggy import (
    SwiggyCartRequestItem,
    SwiggyCheckoutClient,
    SwiggyCheckoutReceipt,
    SwiggyMcpError,
    SwiggyOrderSummary,
)
from dadi_cart.swiggy_preview import (
    SwiggyLivePreview,
    SwiggyLivePreviewItem,
    SwiggyLivePreviewService,
)


LIVE_QUOTE_WINDOW_SECONDS = 300
MIN_LIVE_CONFIRMATION_DELAY_SECONDS = 3
MAX_LIVE_CHECKOUT_TOTAL_PAISE = 100_000
GUARDIAN_APPROVAL_THRESHOLD_PAISE = 50_000
GUARDIAN_APPROVAL_WINDOW_SECONDS = 300


class LiveCheckoutError(RuntimeError):
    """Raised when the local live-checkout contract cannot be maintained."""


class LiveConsentOutcome(str, Enum):
    ACCEPTED = "accepted"
    NO_ACTIVE_QUOTE = "no_active_quote"
    TOO_EARLY = "too_early"
    EXPIRED = "expired"
    WRONG_TOTAL = "wrong_total"
    COD_NOT_EXPLICIT = "cod_not_explicit"
    CHECKOUT_ALREADY_STARTED = "checkout_already_started"


class LiveCheckoutOutcome(str, Enum):
    CONSENT_REJECTED = "consent_rejected"
    CHECKOUT_DISABLED = "checkout_disabled"
    QUOTE_CHANGED = "quote_changed"
    ORDERED = "ordered"
    RECONCILED = "reconciled"
    UNKNOWN = "unknown"
    ALREADY_STARTED = "already_started"
    GUARDIAN_REQUIRED = "guardian_required"
    GUARDIAN_DECLINED = "guardian_declined"
    GUARDIAN_EXPIRED = "guardian_expired"
    GUARDIAN_ALREADY_DECIDED = "guardian_already_decided"


class GuardianDecisionOutcome(str, Enum):
    APPROVED = "approved"
    DECLINED = "declined"
    EXPIRED = "expired"
    NOT_DELIVERED = "not_delivered"
    ALREADY_DECIDED = "already_decided"


@dataclass(frozen=True)
class LiveQuoteItem:
    product_id: str
    spin_id: str
    sku_id: str
    display_name: str
    pack_size: str
    quantity: int
    unit_price_paise: int
    line_total_paise: int


@dataclass(frozen=True)
class LiveQuoteSnapshot:
    quote_id: int
    owner_chat_id: int
    status: str
    items: tuple[LiveQuoteItem, ...]
    bill_lines: tuple[tuple[str, int], ...]
    payable_total_paise: int
    cod_display_name: str
    address_label: str
    presented_update_id: int
    presented_message_id: int
    presented_at: datetime
    expires_at: datetime
    external_order_ids: tuple[str, ...] = ()
    provider_message: str | None = None


@dataclass(frozen=True)
class LiveConsentDecision:
    outcome: LiveConsentOutcome
    quote: LiveQuoteSnapshot | None
    replayed: bool = False

    @property
    def accepted(self) -> bool:
        return self.outcome is LiveConsentOutcome.ACCEPTED


@dataclass(frozen=True)
class LiveCheckoutResult:
    outcome: LiveCheckoutOutcome
    quote: LiveQuoteSnapshot | None
    consent_outcome: LiveConsentOutcome
    order_ids: tuple[str, ...] = ()
    provider_message: str | None = None


@dataclass(frozen=True)
class GuardianApprovalSnapshot:
    quote_id: int
    owner_chat_id: int
    status: str
    requested_at: datetime
    expires_at: datetime
    request_message_id: int | None = None
    delivered_at: datetime | None = None
    decision_update_id: int | None = None
    decision_message_id: int | None = None
    decided_at: datetime | None = None


@dataclass(frozen=True)
class GuardianDecision:
    outcome: GuardianDecisionOutcome
    approval: GuardianApprovalSnapshot
    quote: LiveQuoteSnapshot
    replayed: bool = False


_COD_MARKERS = re.compile(
    r"(?:\bcod\b|\bcash\s+on\s+delivery\b|\bcash\b|कैश\s+ऑन\s+डिलीवरी|नकद)",
    re.IGNORECASE,
)
_ORDER_MARKERS = re.compile(
    r"(?:\border\b|\bplace\b|ऑर्डर|आर्डर)",
    re.IGNORECASE,
)
_NEGATED_CHECKOUT_MARKERS = re.compile(
    r"(?:\bmat\b|\bnahi(?:n)?\b|\bdon['’]?t\b|\bdo\s+not\b|\bnot\b|मत|नहीं)",
    re.IGNORECASE,
)


def has_explicit_cod_checkout_consent(transcript: str) -> bool:
    """Require both the COD choice and explicit order intent in the same utterance."""

    normalized = " ".join(transcript.split())
    return bool(
        not _NEGATED_CHECKOUT_MARKERS.search(normalized)
        and _COD_MARKERS.search(normalized)
        and _ORDER_MARKERS.search(normalized)
    )


class LiveCheckoutStore:
    """Own immutable live quotes and the one-attempt checkout barrier."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS live_quotes (
        quote_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat_id INTEGER NOT NULL,
        provider TEXT NOT NULL CHECK (provider = 'swiggy'),
        status TEXT NOT NULL CHECK (status IN (
            'presented', 'consented', 'expired', 'superseded', 'quote_changed',
            'checkout_started', 'ordered', 'checkout_unknown'
        )),
        product_id TEXT NOT NULL,
        spin_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        pack_size TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
        unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise > 0),
        line_total_paise INTEGER NOT NULL CHECK (line_total_paise > 0),
        bill_lines_json TEXT NOT NULL,
        payable_total_paise INTEGER NOT NULL CHECK (payable_total_paise > 0),
        payment_method TEXT NOT NULL CHECK (payment_method = 'Cash'),
        cod_display_name TEXT NOT NULL,
        address_label TEXT NOT NULL,
        cleanup_verified_at TEXT NOT NULL,
        presented_update_id INTEGER NOT NULL,
        presented_message_id INTEGER NOT NULL,
        presented_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        confirmed_update_id INTEGER,
        confirmed_message_id INTEGER,
        confirmed_amount_paise INTEGER,
        confirmed_at TEXT,
        external_order_ids_json TEXT,
        provider_message TEXT,
        finished_at TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_live_quotes_owner
        ON live_quotes(owner_chat_id, quote_id DESC);

    CREATE TABLE IF NOT EXISTS live_quote_items (
        quote_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
        quote_id INTEGER NOT NULL REFERENCES live_quotes(quote_id) ON DELETE RESTRICT,
        line_index INTEGER NOT NULL,
        product_id TEXT NOT NULL,
        spin_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        pack_size TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5),
        unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise > 0),
        line_total_paise INTEGER NOT NULL CHECK (line_total_paise > 0),
        UNIQUE (quote_id, line_index),
        UNIQUE (quote_id, product_id),
        UNIQUE (quote_id, spin_id, sku_id)
    );

    CREATE TABLE IF NOT EXISTS live_confirmation_attempts (
        attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
        quote_id INTEGER REFERENCES live_quotes(quote_id) ON DELETE RESTRICT,
        owner_chat_id INTEGER NOT NULL,
        confirmation_update_id INTEGER NOT NULL UNIQUE,
        confirmation_message_id INTEGER NOT NULL,
        spoken_amount_paise INTEGER,
        explicit_cod_order INTEGER NOT NULL CHECK (explicit_cod_order IN (0, 1)),
        outcome TEXT NOT NULL,
        received_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS swiggy_checkout_attempts (
        attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
        quote_id INTEGER NOT NULL UNIQUE REFERENCES live_quotes(quote_id) ON DELETE RESTRICT,
        attempt_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN (
            'revalidating', 'blocked_requote', 'checkout_pending',
            'ordered', 'checkout_unknown'
        )),
        started_at TEXT NOT NULL,
        checkout_dispatched_at TEXT,
        history_checked_at TEXT,
        external_order_ids_json TEXT,
        sanitized_outcome TEXT,
        finished_at TEXT
    );

    CREATE TABLE IF NOT EXISTS live_checkout_notifications (
        notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
        quote_id INTEGER NOT NULL REFERENCES live_quotes(quote_id) ON DELETE RESTRICT,
        notification_kind TEXT NOT NULL CHECK (notification_kind IN (
            'guardian_ordered', 'guardian_unknown'
        )),
        telegram_message_id INTEGER NOT NULL,
        delivered_at TEXT NOT NULL,
        UNIQUE (quote_id, notification_kind)
    );

    CREATE TABLE IF NOT EXISTS guardian_approval_requests (
        approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
        quote_id INTEGER NOT NULL UNIQUE REFERENCES live_quotes(quote_id) ON DELETE RESTRICT,
        owner_chat_id INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'pending', 'approved', 'declined', 'expired'
        )),
        requested_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        request_message_id INTEGER,
        delivered_at TEXT,
        decision_update_id INTEGER UNIQUE,
        decision_message_id INTEGER,
        decided_at TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_guardian_approval_owner
        ON guardian_approval_requests(owner_chat_id, approval_id DESC);
    """

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(self._SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def present_preview(
        self,
        owner_chat_id: int,
        preview: SwiggyLivePreview,
        *,
        address_label: str,
        presented_update_id: int,
        presented_message_id: int,
        presented_at: datetime | None = None,
    ) -> LiveQuoteSnapshot:
        if not preview.cart_cleared:
            raise LiveCheckoutError("A live quote requires verified external-cart cleanup")
        if (
            not 1 <= len(preview.items) <= 5
            or len({item.product_id for item in preview.items}) != len(preview.items)
            or len({(item.spin_id, item.sku_id) for item in preview.items})
            != len(preview.items)
        ):
            raise LiveCheckoutError("A live quote requires unique exact Swiggy items")
        first_item = preview.items[0]
        moment = _utc(presented_at or datetime.now(timezone.utc))
        expires_at = moment + timedelta(seconds=LIVE_QUOTE_WINDOW_SECONDS)
        bill_lines = _canonical_bill_lines(preview.bill_lines)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                unresolved = connection.execute(
                    """
                    SELECT quotes.quote_id FROM live_quotes AS quotes
                    LEFT JOIN guardian_approval_requests AS approvals
                      ON approvals.quote_id = quotes.quote_id
                    WHERE quotes.owner_chat_id = ?
                      AND (
                        quotes.status IN ('checkout_started', 'checkout_unknown')
                        OR (
                          quotes.status = 'consented'
                          AND approvals.status IN ('pending', 'approved')
                        )
                      )
                    LIMIT 1
                    """,
                    (owner_chat_id,),
                ).fetchone()
                if unresolved is not None:
                    raise LiveCheckoutError(
                        "An earlier Swiggy checkout result is unresolved"
                    )
                connection.execute(
                    """
                    UPDATE live_quotes SET status = 'superseded', finished_at = ?
                    WHERE owner_chat_id = ? AND status IN ('presented', 'consented', 'quote_changed')
                    """,
                    (moment.isoformat(), owner_chat_id),
                )
                cursor = connection.execute(
                    """
                    INSERT INTO live_quotes (
                        owner_chat_id, provider, status, product_id, spin_id, sku_id,
                        display_name, pack_size, quantity, unit_price_paise,
                        line_total_paise, bill_lines_json, payable_total_paise,
                        payment_method, cod_display_name, address_label,
                        cleanup_verified_at, presented_update_id, presented_message_id,
                        presented_at, expires_at
                    ) VALUES (?, 'swiggy', 'presented', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              'Cash', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_chat_id,
                        first_item.product_id,
                        first_item.spin_id,
                        first_item.sku_id,
                        first_item.display_name,
                        first_item.pack_size,
                        first_item.quantity,
                        first_item.unit_price_paise,
                        first_item.line_total_paise,
                        json.dumps(bill_lines, ensure_ascii=False, separators=(",", ":")),
                        preview.payable_total_paise,
                        preview.cod_display_name,
                        " ".join(address_label.split()),
                        moment.isoformat(),
                        presented_update_id,
                        presented_message_id,
                        moment.isoformat(),
                        expires_at.isoformat(),
                    ),
                )
                quote_id = int(cursor.lastrowid)
                connection.executemany(
                    """
                    INSERT INTO live_quote_items (
                        quote_id, line_index, product_id, spin_id, sku_id,
                        display_name, pack_size, quantity, unit_price_paise,
                        line_total_paise
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (
                            quote_id,
                            index,
                            item.product_id,
                            item.spin_id,
                            item.sku_id,
                            item.display_name,
                            item.pack_size,
                            item.quantity,
                            item.unit_price_paise,
                            item.line_total_paise,
                        )
                        for index, item in enumerate(preview.items)
                    ),
                )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    def get_open_quote(
        self, owner_chat_id: int, *, at: datetime | None = None
    ) -> LiveQuoteSnapshot | None:
        moment = _utc(at or datetime.now(timezone.utc))
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT quote_id, status, expires_at FROM live_quotes
                WHERE owner_chat_id = ?
                  AND status IN ('presented', 'consented', 'checkout_started', 'checkout_unknown')
                ORDER BY quote_id DESC LIMIT 1
                """,
                (owner_chat_id,),
            ).fetchone()
            if row is None:
                return None
            if str(row["status"]) in {"presented", "consented"} and moment >= _parse_utc(
                str(row["expires_at"])
            ):
                connection.execute(
                    "UPDATE live_quotes SET status = 'expired', finished_at = ? WHERE quote_id = ?",
                    (moment.isoformat(), int(row["quote_id"])),
                )
                connection.commit()
                return None
            return self._load_quote(connection, int(row["quote_id"]))

    def record_consent(
        self,
        owner_chat_id: int,
        amount_paise: int | None,
        *,
        explicit_cod_order: bool,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> LiveConsentDecision:
        received = _utc(received_at)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                prior = connection.execute(
                    "SELECT quote_id, outcome FROM live_confirmation_attempts WHERE confirmation_update_id = ?",
                    (confirmation_update_id,),
                ).fetchone()
                if prior is not None:
                    quote = (
                        self._load_quote(connection, int(prior["quote_id"]))
                        if prior["quote_id"] is not None
                        else None
                    )
                    connection.commit()
                    return LiveConsentDecision(
                        LiveConsentOutcome(str(prior["outcome"])), quote, replayed=True
                    )

                row = connection.execute(
                    """
                    SELECT quote_id, status, payable_total_paise, presented_update_id,
                           presented_message_id, presented_at, expires_at
                    FROM live_quotes
                    WHERE owner_chat_id = ?
                      AND status IN ('presented', 'consented', 'checkout_started', 'checkout_unknown')
                    ORDER BY quote_id DESC LIMIT 1
                    """,
                    (owner_chat_id,),
                ).fetchone()
                outcome = LiveConsentOutcome.NO_ACTIVE_QUOTE
                quote_id: int | None = None
                if row is not None:
                    quote_id = int(row["quote_id"])
                    status = str(row["status"])
                    if status in {"checkout_started", "checkout_unknown"}:
                        outcome = LiveConsentOutcome.CHECKOUT_ALREADY_STARTED
                    elif received >= _parse_utc(str(row["expires_at"])):
                        outcome = LiveConsentOutcome.EXPIRED
                        connection.execute(
                            "UPDATE live_quotes SET status = 'expired', finished_at = ? WHERE quote_id = ?",
                            (received.isoformat(), quote_id),
                        )
                    elif (
                        confirmation_update_id <= int(row["presented_update_id"])
                        or confirmation_message_id <= int(row["presented_message_id"])
                        or received
                        < _parse_utc(str(row["presented_at"]))
                        + timedelta(seconds=MIN_LIVE_CONFIRMATION_DELAY_SECONDS)
                    ):
                        outcome = LiveConsentOutcome.TOO_EARLY
                    elif amount_paise != int(row["payable_total_paise"]):
                        outcome = LiveConsentOutcome.WRONG_TOTAL
                    elif not explicit_cod_order:
                        outcome = LiveConsentOutcome.COD_NOT_EXPLICIT
                    elif status == "consented":
                        outcome = LiveConsentOutcome.ACCEPTED
                    else:
                        outcome = LiveConsentOutcome.ACCEPTED
                        connection.execute(
                            """
                            UPDATE live_quotes
                            SET status = 'consented', confirmed_update_id = ?,
                                confirmed_message_id = ?, confirmed_amount_paise = ?,
                                confirmed_at = ?
                            WHERE quote_id = ? AND status = 'presented'
                            """,
                            (
                                confirmation_update_id,
                                confirmation_message_id,
                                amount_paise,
                                received.isoformat(),
                                quote_id,
                            ),
                        )
                connection.execute(
                    """
                    INSERT INTO live_confirmation_attempts (
                        quote_id, owner_chat_id, confirmation_update_id,
                        confirmation_message_id, spoken_amount_paise,
                        explicit_cod_order, outcome, received_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quote_id,
                        owner_chat_id,
                        confirmation_update_id,
                        confirmation_message_id,
                        amount_paise,
                        int(explicit_cod_order),
                        outcome.value,
                        received.isoformat(),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                quote = self._load_quote(connection, quote_id) if quote_id else None
                connection.commit()
                return LiveConsentDecision(outcome, quote)
            except Exception:
                connection.rollback()
                raise

    def reserve_revalidation(self, quote_id: int) -> bool:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                quote = connection.execute(
                    "SELECT status, payable_total_paise FROM live_quotes WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if quote is None:
                    raise LiveCheckoutError("Live quote does not exist")
                existing = connection.execute(
                    "SELECT attempt_id FROM swiggy_checkout_attempts WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if existing is not None:
                    connection.commit()
                    return False
                if str(quote["status"]) != "consented":
                    raise LiveCheckoutError("Live quote is not consented")
                if int(quote["payable_total_paise"]) > GUARDIAN_APPROVAL_THRESHOLD_PAISE:
                    approval = connection.execute(
                        """
                        SELECT status, delivered_at, expires_at,
                               decision_update_id, decision_message_id, decided_at
                        FROM guardian_approval_requests WHERE quote_id = ?
                        """,
                        (quote_id,),
                    ).fetchone()
                    if (
                        approval is None
                        or str(approval["status"]) != "approved"
                        or approval["delivered_at"] is None
                        or approval["decision_update_id"] is None
                        or approval["decision_message_id"] is None
                        or approval["decided_at"] is None
                        or now >= _parse_utc(str(approval["expires_at"]))
                    ):
                        raise LiveCheckoutError(
                            "High-value checkout lacks valid delivered guardian approval"
                        )
                connection.execute(
                    """
                    INSERT INTO swiggy_checkout_attempts (
                        quote_id, attempt_key, status, started_at
                    ) VALUES (?, ?, 'revalidating', ?)
                    """,
                    (quote_id, f"swiggy-live-quote:{quote_id}", now_text),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def request_guardian_approval(
        self, quote_id: int, *, requested_at: datetime | None = None
    ) -> GuardianApprovalSnapshot:
        """Create one delivered-later approval request for a high-value quote."""

        moment = _utc(requested_at or datetime.now(timezone.utc))
        expires_at = moment + timedelta(seconds=GUARDIAN_APPROVAL_WINDOW_SECONDS)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                quote = connection.execute(
                    """
                    SELECT owner_chat_id, status, payable_total_paise
                    FROM live_quotes WHERE quote_id = ?
                    """,
                    (quote_id,),
                ).fetchone()
                if quote is None:
                    raise LiveCheckoutError("Live quote does not exist")
                if int(quote["payable_total_paise"]) <= GUARDIAN_APPROVAL_THRESHOLD_PAISE:
                    raise LiveCheckoutError("Guardian approval is only for totals above threshold")
                existing = connection.execute(
                    "SELECT * FROM guardian_approval_requests WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if existing is None:
                    if str(quote["status"]) != "consented":
                        raise LiveCheckoutError("High-value quote is not consented")
                    connection.execute(
                        """
                        INSERT INTO guardian_approval_requests (
                            quote_id, owner_chat_id, status, requested_at, expires_at
                        ) VALUES (?, ?, 'pending', ?, ?)
                        """,
                        (
                            quote_id,
                            int(quote["owner_chat_id"]),
                            moment.isoformat(),
                            expires_at.isoformat(),
                        ),
                    )
                    connection.execute(
                        "UPDATE live_quotes SET expires_at = ? WHERE quote_id = ? AND status = 'consented'",
                        (expires_at.isoformat(), quote_id),
                    )
                approval = self._load_guardian_approval(connection, quote_id)
                connection.commit()
                return approval
            except Exception:
                connection.rollback()
                raise

    def get_guardian_approval(
        self, quote_id: int
    ) -> GuardianApprovalSnapshot | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM guardian_approval_requests WHERE quote_id = ?",
                (quote_id,),
            ).fetchone()
            return self._load_guardian_approval(connection, quote_id) if row else None

    def mark_guardian_approval_delivered(
        self, quote_id: int, telegram_message_id: int
    ) -> GuardianApprovalSnapshot:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                approval = connection.execute(
                    "SELECT status, request_message_id FROM guardian_approval_requests WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if approval is None or str(approval["status"]) != "pending":
                    raise LiveCheckoutError("Guardian approval is not pending")
                existing_message_id = approval["request_message_id"]
                if existing_message_id is not None and int(existing_message_id) != telegram_message_id:
                    raise LiveCheckoutError("Guardian approval was delivered in another message")
                connection.execute(
                    """
                    UPDATE guardian_approval_requests
                    SET request_message_id = COALESCE(request_message_id, ?),
                        delivered_at = COALESCE(delivered_at, ?)
                    WHERE quote_id = ? AND status = 'pending'
                    """,
                    (telegram_message_id, now, quote_id),
                )
                result = self._load_guardian_approval(connection, quote_id)
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise

    def decide_guardian_approval(
        self,
        quote_id: int,
        owner_chat_id: int,
        *,
        approve: bool,
        decision_update_id: int,
        decision_message_id: int,
        received_at: datetime,
    ) -> GuardianDecision:
        received = _utc(received_at)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM guardian_approval_requests WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if row is None or int(row["owner_chat_id"]) != owner_chat_id:
                    raise LiveCheckoutError("Guardian approval request does not exist")
                quote = self._load_quote(connection, quote_id)
                if row["decision_update_id"] is not None:
                    replayed = int(row["decision_update_id"]) == decision_update_id
                    outcome = (
                        GuardianDecisionOutcome.APPROVED
                        if str(row["status"]) == "approved" and replayed
                        else GuardianDecisionOutcome.DECLINED
                        if str(row["status"]) == "declined" and replayed
                        else GuardianDecisionOutcome.EXPIRED
                        if str(row["status"]) == "expired" and replayed
                        else GuardianDecisionOutcome.ALREADY_DECIDED
                    )
                    approval = self._load_guardian_approval(connection, quote_id)
                    connection.commit()
                    return GuardianDecision(outcome, approval, quote, replayed=replayed)
                if row["delivered_at"] is None or row["request_message_id"] is None:
                    approval = self._load_guardian_approval(connection, quote_id)
                    connection.commit()
                    return GuardianDecision(
                        GuardianDecisionOutcome.NOT_DELIVERED, approval, quote
                    )
                if int(row["request_message_id"]) != decision_message_id:
                    raise LiveCheckoutError("Guardian decision came from the wrong message")
                if received >= _parse_utc(str(row["expires_at"])):
                    connection.execute(
                        """
                        UPDATE guardian_approval_requests
                        SET status = 'expired', decision_update_id = ?,
                            decision_message_id = ?, decided_at = ?
                        WHERE quote_id = ? AND status = 'pending'
                        """,
                        (
                            decision_update_id,
                            decision_message_id,
                            received.isoformat(),
                            quote_id,
                        ),
                    )
                    connection.execute(
                        "UPDATE live_quotes SET status = 'expired', finished_at = ? WHERE quote_id = ? AND status = 'consented'",
                        (received.isoformat(), quote_id),
                    )
                    outcome = GuardianDecisionOutcome.EXPIRED
                elif str(row["status"]) != "pending":
                    outcome = GuardianDecisionOutcome.ALREADY_DECIDED
                else:
                    new_status = "approved" if approve else "declined"
                    connection.execute(
                        """
                        UPDATE guardian_approval_requests
                        SET status = ?, decision_update_id = ?,
                            decision_message_id = ?, decided_at = ?
                        WHERE quote_id = ? AND status = 'pending'
                        """,
                        (
                            new_status,
                            decision_update_id,
                            decision_message_id,
                            received.isoformat(),
                            quote_id,
                        ),
                    )
                    if not approve:
                        connection.execute(
                            "UPDATE live_quotes SET status = 'superseded', finished_at = ? WHERE quote_id = ? AND status = 'consented'",
                            (received.isoformat(), quote_id),
                        )
                    outcome = (
                        GuardianDecisionOutcome.APPROVED
                        if approve
                        else GuardianDecisionOutcome.DECLINED
                    )
                approval = self._load_guardian_approval(connection, quote_id)
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return GuardianDecision(outcome, approval, quote)
            except Exception:
                connection.rollback()
                raise

    def mark_blocked_requote(self, quote_id: int, reason: str) -> LiveQuoteSnapshot:
        return self._finish_attempt(
            quote_id,
            attempt_status="blocked_requote",
            quote_status="quote_changed",
            sanitized_outcome=reason,
        )

    def mark_checkout_pending(
        self, quote_id: int, *, at: datetime | None = None
    ) -> LiveQuoteSnapshot:
        moment = _utc(at or datetime.now(timezone.utc))
        now = moment.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                quote_row = connection.execute(
                    "SELECT status, payable_total_paise FROM live_quotes WHERE quote_id = ?",
                    (quote_id,),
                ).fetchone()
                if quote_row is None or str(quote_row["status"]) != "consented":
                    raise LiveCheckoutError(
                        "Live quote was cancelled or changed before checkout dispatch"
                    )
                if int(quote_row["payable_total_paise"]) > GUARDIAN_APPROVAL_THRESHOLD_PAISE:
                    approval = connection.execute(
                        """
                        SELECT status, delivered_at, expires_at,
                               decision_update_id, decision_message_id, decided_at
                        FROM guardian_approval_requests WHERE quote_id = ?
                        """,
                        (quote_id,),
                    ).fetchone()
                    if (
                        approval is None
                        or str(approval["status"]) != "approved"
                        or approval["delivered_at"] is None
                        or approval["decision_update_id"] is None
                        or approval["decision_message_id"] is None
                        or approval["decided_at"] is None
                        or moment >= _parse_utc(str(approval["expires_at"]))
                    ):
                        raise LiveCheckoutError(
                            "Guardian approval expired before checkout dispatch"
                        )
                cursor = connection.execute(
                    """
                    UPDATE swiggy_checkout_attempts
                    SET status = 'checkout_pending', checkout_dispatched_at = ?
                    WHERE quote_id = ? AND status = 'revalidating'
                    """,
                    (now, quote_id),
                )
                if cursor.rowcount != 1:
                    raise LiveCheckoutError("Checkout attempt is not revalidating")
                quote_cursor = connection.execute(
                    "UPDATE live_quotes SET status = 'checkout_started' WHERE quote_id = ? AND status = 'consented'",
                    (quote_id,),
                )
                if quote_cursor.rowcount != 1:
                    raise LiveCheckoutError(
                        "Live quote was cancelled or changed before checkout dispatch"
                    )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    def mark_ordered(
        self,
        quote_id: int,
        order_ids: tuple[str, ...],
        provider_message: str,
        *,
        reconciled: bool = False,
    ) -> LiveQuoteSnapshot:
        if not order_ids:
            raise LiveCheckoutError("An ordered checkout requires an external order ID")
        now = datetime.now(timezone.utc).isoformat()
        encoded_ids = json.dumps(order_ids, separators=(",", ":"))
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    UPDATE swiggy_checkout_attempts
                    SET status = 'ordered', history_checked_at = ?,
                        external_order_ids_json = ?, sanitized_outcome = ?, finished_at = ?
                    WHERE quote_id = ? AND status IN ('checkout_pending', 'checkout_unknown')
                    """,
                    (
                        now if reconciled else None,
                        encoded_ids,
                        "reconciled" if reconciled else "checkout_success",
                        now,
                        quote_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE live_quotes
                    SET status = 'ordered', external_order_ids_json = ?,
                        provider_message = ?, finished_at = ?
                    WHERE quote_id = ? AND status IN ('checkout_started', 'checkout_unknown')
                    """,
                    (encoded_ids, provider_message[:500], now, quote_id),
                )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    def mark_unknown(self, quote_id: int, reason: str) -> LiveQuoteSnapshot:
        return self._finish_attempt(
            quote_id,
            attempt_status="checkout_unknown",
            quote_status="checkout_unknown",
            sanitized_outcome=reason,
            allowed_attempt_statuses=("checkout_pending",),
            allowed_quote_statuses=("checkout_started",),
        )

    def get_quote(self, quote_id: int) -> LiveQuoteSnapshot:
        with self._connect() as connection:
            return self._load_quote(connection, quote_id)

    def get_latest_ordered_quote(
        self, owner_chat_id: int
    ) -> LiveQuoteSnapshot | None:
        """Return the latest confirmed provider order for preference provenance."""

        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT quote_id FROM live_quotes
                WHERE owner_chat_id = ? AND status = 'ordered'
                ORDER BY quote_id DESC LIMIT 1
                """,
                (owner_chat_id,),
            ).fetchone()
            return self._load_quote(connection, int(row["quote_id"])) if row else None

    def mark_guardian_notification_delivered(
        self,
        quote_id: int,
        notification_kind: str,
        telegram_message_id: int,
    ) -> None:
        if notification_kind not in {"guardian_ordered", "guardian_unknown"}:
            raise ValueError("Unknown live guardian notification kind")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO live_checkout_notifications (
                    quote_id, notification_kind, telegram_message_id, delivered_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    quote_id,
                    notification_kind,
                    telegram_message_id,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()

    def cancel_open_quote(self, owner_chat_id: int) -> bool:
        """Invalidate consentable live quotes; never imply an external order cancellation."""

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            now_value = now
            connection.execute(
                """
                UPDATE guardian_approval_requests
                SET status = 'declined', decided_at = ?
                WHERE owner_chat_id = ? AND status IN ('pending', 'approved')
                  AND quote_id IN (
                    SELECT quote_id FROM live_quotes WHERE status = 'consented'
                  )
                """,
                (now_value, owner_chat_id),
            )
            cursor = connection.execute(
                """
                UPDATE live_quotes SET status = 'superseded', finished_at = ?
                WHERE owner_chat_id = ? AND status IN ('presented', 'consented')
                """,
                (now, owner_chat_id),
            )
            connection.commit()
            return bool(cursor.rowcount)

    @staticmethod
    def _load_guardian_approval(
        connection: sqlite3.Connection, quote_id: int
    ) -> GuardianApprovalSnapshot:
        row = connection.execute(
            "SELECT * FROM guardian_approval_requests WHERE quote_id = ?",
            (quote_id,),
        ).fetchone()
        if row is None:
            raise LiveCheckoutError("Guardian approval request does not exist")
        return GuardianApprovalSnapshot(
            quote_id=int(row["quote_id"]),
            owner_chat_id=int(row["owner_chat_id"]),
            status=str(row["status"]),
            requested_at=_parse_utc(str(row["requested_at"])),
            expires_at=_parse_utc(str(row["expires_at"])),
            request_message_id=(
                int(row["request_message_id"])
                if row["request_message_id"] is not None
                else None
            ),
            delivered_at=(
                _parse_utc(str(row["delivered_at"]))
                if row["delivered_at"] is not None
                else None
            ),
            decision_update_id=(
                int(row["decision_update_id"])
                if row["decision_update_id"] is not None
                else None
            ),
            decision_message_id=(
                int(row["decision_message_id"])
                if row["decision_message_id"] is not None
                else None
            ),
            decided_at=(
                _parse_utc(str(row["decided_at"]))
                if row["decided_at"] is not None
                else None
            ),
        )

    def _finish_attempt(
        self,
        quote_id: int,
        *,
        attempt_status: str,
        quote_status: str,
        sanitized_outcome: str,
        allowed_attempt_statuses: tuple[str, ...] = ("revalidating",),
        allowed_quote_statuses: tuple[str, ...] = ("consented",),
    ) -> LiveQuoteSnapshot:
        now = datetime.now(timezone.utc).isoformat()
        attempt_placeholders = ",".join("?" for _ in allowed_attempt_statuses)
        quote_placeholders = ",".join("?" for _ in allowed_quote_statuses)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    f"""
                    UPDATE swiggy_checkout_attempts
                    SET status = ?, sanitized_outcome = ?, finished_at = ?
                    WHERE quote_id = ? AND status IN ({attempt_placeholders})
                    """,
                    (
                        attempt_status,
                        sanitized_outcome[:200],
                        now,
                        quote_id,
                        *allowed_attempt_statuses,
                    ),
                )
                connection.execute(
                    f"""
                    UPDATE live_quotes SET status = ?, finished_at = ?
                    WHERE quote_id = ? AND status IN ({quote_placeholders})
                    """,
                    (quote_status, now, quote_id, *allowed_quote_statuses),
                )
                quote = self._load_quote(connection, quote_id)
                connection.commit()
                return quote
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _load_quote(
        connection: sqlite3.Connection, quote_id: int
    ) -> LiveQuoteSnapshot:
        row = connection.execute(
            "SELECT * FROM live_quotes WHERE quote_id = ?", (quote_id,)
        ).fetchone()
        if row is None:
            raise LiveCheckoutError("Live quote does not exist")
        item_rows = connection.execute(
            """
            SELECT * FROM live_quote_items
            WHERE quote_id = ? ORDER BY line_index
            """,
            (quote_id,),
        ).fetchall()
        if item_rows:
            items = tuple(
                LiveQuoteItem(
                    product_id=str(item["product_id"]),
                    spin_id=str(item["spin_id"]),
                    sku_id=str(item["sku_id"]),
                    display_name=str(item["display_name"]),
                    pack_size=str(item["pack_size"]),
                    quantity=int(item["quantity"]),
                    unit_price_paise=int(item["unit_price_paise"]),
                    line_total_paise=int(item["line_total_paise"]),
                )
                for item in item_rows
            )
        else:
            items = (
                LiveQuoteItem(
                    product_id=str(row["product_id"]),
                    spin_id=str(row["spin_id"]),
                    sku_id=str(row["sku_id"]),
                    display_name=str(row["display_name"]),
                    pack_size=str(row["pack_size"]),
                    quantity=int(row["quantity"]),
                    unit_price_paise=int(row["unit_price_paise"]),
                    line_total_paise=int(row["line_total_paise"]),
                ),
            )
        return LiveQuoteSnapshot(
            quote_id=int(row["quote_id"]),
            owner_chat_id=int(row["owner_chat_id"]),
            status=str(row["status"]),
            items=items,
            bill_lines=tuple(
                (str(label), int(amount))
                for label, amount in json.loads(str(row["bill_lines_json"]))
            ),
            payable_total_paise=int(row["payable_total_paise"]),
            cod_display_name=str(row["cod_display_name"]),
            address_label=str(row["address_label"]),
            presented_update_id=int(row["presented_update_id"]),
            presented_message_id=int(row["presented_message_id"]),
            presented_at=_parse_utc(str(row["presented_at"])),
            expires_at=_parse_utc(str(row["expires_at"])),
            external_order_ids=(
                tuple(str(value) for value in json.loads(row["external_order_ids_json"]))
                if row["external_order_ids_json"]
                else ()
            ),
            provider_message=(
                str(row["provider_message"]) if row["provider_message"] else None
            ),
        )


class CheckoutClient(Protocol):
    def __enter__(self) -> "CheckoutClient": ...
    def __exit__(self, *exc_info: object) -> None: ...
    def get_addresses(self): ...
    def get_cart(self): ...
    def resolve_usual(self, address_id: str, product_id: str): ...
    def replace_cart(self, address_id: str, items: tuple[SwiggyCartRequestItem, ...]): ...
    def get_payment_options(self, **kwargs): ...
    def clear_cart(self): ...
    def get_recent_orders(self, *, count: int = 10, active_only: bool = False): ...
    def checkout_cod(self, address_id: str) -> SwiggyCheckoutReceipt: ...


CheckoutClientFactory = Callable[[], CheckoutClient]


class SwiggyLiveCheckoutService:
    """Revalidate an immutable quote and dispatch at most one COD checkout call."""

    def __init__(
        self,
        store: LiveCheckoutStore,
        *,
        address_label: str,
        checkout_enabled: bool = False,
        guardian_dry_run_enabled: bool = False,
        auth_dir: Path | str | None = None,
        client_factory: CheckoutClientFactory | None = None,
    ) -> None:
        self._store = store
        self._address_label = " ".join(address_label.split())
        self._checkout_enabled = checkout_enabled
        self._guardian_dry_run_enabled = guardian_dry_run_enabled
        self._client_factory = client_factory or (
            lambda: SwiggyCheckoutClient(auth_dir=auth_dir)
        )

    def confirm(
        self,
        owner_chat_id: int,
        amount_paise: int | None,
        transcript: str,
        *,
        confirmation_update_id: int,
        confirmation_message_id: int,
        received_at: datetime,
    ) -> LiveCheckoutResult:
        decision = self._store.record_consent(
            owner_chat_id,
            amount_paise,
            explicit_cod_order=has_explicit_cod_checkout_consent(transcript),
            confirmation_update_id=confirmation_update_id,
            confirmation_message_id=confirmation_message_id,
            received_at=received_at,
        )
        if not decision.accepted or decision.quote is None:
            return LiveCheckoutResult(
                LiveCheckoutOutcome.CONSENT_REJECTED,
                decision.quote,
                decision.outcome,
            )
        quote = decision.quote
        if not self._checkout_enabled and not (
            self._guardian_dry_run_enabled
            and quote.payable_total_paise > GUARDIAN_APPROVAL_THRESHOLD_PAISE
        ):
            return LiveCheckoutResult(
                LiveCheckoutOutcome.CHECKOUT_DISABLED,
                quote,
                decision.outcome,
            )
        if quote.payable_total_paise > GUARDIAN_APPROVAL_THRESHOLD_PAISE:
            pending = self._store.request_guardian_approval(
                quote.quote_id, requested_at=received_at
            )
            if pending.status == "declined":
                return LiveCheckoutResult(
                    LiveCheckoutOutcome.GUARDIAN_DECLINED,
                    self._store.get_quote(quote.quote_id),
                    decision.outcome,
                )
            if pending.status == "expired":
                return LiveCheckoutResult(
                    LiveCheckoutOutcome.GUARDIAN_EXPIRED,
                    self._store.get_quote(quote.quote_id),
                    decision.outcome,
                )
            if pending.status == "approved":
                return LiveCheckoutResult(
                    LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED,
                    self._store.get_quote(quote.quote_id),
                    decision.outcome,
                )
            return LiveCheckoutResult(
                LiveCheckoutOutcome.GUARDIAN_REQUIRED,
                self._store.get_quote(quote.quote_id),
                decision.outcome,
                provider_message=(
                    "guardian_approval_dry_run"
                    if self._guardian_dry_run_enabled and not self._checkout_enabled
                    else None
                ),
            )
        if not self._store.reserve_revalidation(quote.quote_id):
            current = self._store.get_quote(quote.quote_id)
            outcome = (
                LiveCheckoutOutcome.ORDERED
                if current.status == "ordered"
                else LiveCheckoutOutcome.ALREADY_STARTED
            )
            return LiveCheckoutResult(
                outcome,
                current,
                decision.outcome,
                order_ids=current.external_order_ids,
                provider_message=current.provider_message,
            )
        return self._revalidate_and_checkout(quote)

    def guardian_decide(
        self,
        quote_id: int,
        owner_chat_id: int,
        *,
        approve: bool,
        decision_update_id: int,
        decision_message_id: int,
        received_at: datetime,
    ) -> LiveCheckoutResult:
        """Apply one authenticated guardian decision, then revalidate if approved."""

        decision = self._store.decide_guardian_approval(
            quote_id,
            owner_chat_id,
            approve=approve,
            decision_update_id=decision_update_id,
            decision_message_id=decision_message_id,
            received_at=received_at,
        )
        if decision.outcome is GuardianDecisionOutcome.DECLINED:
            return LiveCheckoutResult(
                LiveCheckoutOutcome.GUARDIAN_DECLINED,
                decision.quote,
                LiveConsentOutcome.ACCEPTED,
            )
        if decision.outcome is GuardianDecisionOutcome.EXPIRED:
            return LiveCheckoutResult(
                LiveCheckoutOutcome.GUARDIAN_EXPIRED,
                decision.quote,
                LiveConsentOutcome.ACCEPTED,
            )
        if decision.outcome in {
            GuardianDecisionOutcome.NOT_DELIVERED,
            GuardianDecisionOutcome.ALREADY_DECIDED,
        }:
            return LiveCheckoutResult(
                LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED,
                decision.quote,
                LiveConsentOutcome.ACCEPTED,
                order_ids=decision.quote.external_order_ids,
                provider_message=decision.quote.provider_message,
            )
        if not self._checkout_enabled:
            return LiveCheckoutResult(
                LiveCheckoutOutcome.CHECKOUT_DISABLED,
                decision.quote,
                LiveConsentOutcome.ACCEPTED,
            )
        if not self._store.reserve_revalidation(quote_id):
            current = self._store.get_quote(quote_id)
            outcome = (
                LiveCheckoutOutcome.ORDERED
                if current.status == "ordered"
                else LiveCheckoutOutcome.ALREADY_STARTED
            )
            return LiveCheckoutResult(
                outcome,
                current,
                LiveConsentOutcome.ACCEPTED,
                order_ids=current.external_order_ids,
                provider_message=current.provider_message,
            )
        return self._revalidate_and_checkout(decision.quote)

    def _revalidate_and_checkout(self, quote: LiveQuoteSnapshot) -> LiveCheckoutResult:
        if quote.payable_total_paise >= MAX_LIVE_CHECKOUT_TOTAL_PAISE:
            blocked = self._store.mark_blocked_requote(
                quote.quote_id, "cart_total_not_below_provider_limit"
            )
            return LiveCheckoutResult(
                LiveCheckoutOutcome.QUOTE_CHANGED,
                blocked,
                LiveConsentOutcome.ACCEPTED,
            )

        cart_mutated = False
        checkout_pending = False
        client: CheckoutClient | None = None
        try:
            with self._client_factory() as active_client:
                client = active_client
                addresses = [
                    address
                    for address in client.get_addresses()
                    if address.label == self._address_label
                ]
                if len(addresses) != 1:
                    raise LiveCheckoutError("Saved Swiggy address did not resolve uniquely")
                address = addresses[0]
                initial_cart = client.get_cart()
                if not initial_cart.is_empty or initial_cart.item_count != 0:
                    raise LiveCheckoutError("Swiggy cart was not empty before revalidation")
                variants = tuple(
                    client.resolve_usual(address.address_id, item.product_id)
                    for item in quote.items
                )
                if any(
                    variant.spin_id != item.spin_id or variant.sku_id != item.sku_id
                    for item, variant in zip(quote.items, variants)
                ):
                    blocked = self._store.mark_blocked_requote(
                        quote.quote_id, "resolved_live_sku_changed"
                    )
                    return LiveCheckoutResult(
                        LiveCheckoutOutcome.QUOTE_CHANGED,
                        blocked,
                        LiveConsentOutcome.ACCEPTED,
                    )
                requests = tuple(
                    (item.product_id, item.quantity) for item in quote.items
                )
                try:
                    cart = client.replace_cart(
                        address.address_id,
                        tuple(
                            SwiggyCartRequestItem(
                                spin_id=variant.spin_id,
                                sku_id=variant.sku_id,
                                quantity=item.quantity,
                            )
                            for item, variant in zip(quote.items, variants)
                        ),
                    )
                except SwiggyMcpError:
                    # update_cart may have landed even when its response was lost.
                    try:
                        client.clear_cart()
                    except SwiggyMcpError:
                        pass
                    raise
                cart_mutated = True
                try:
                    refreshed_items = (
                        SwiggyLivePreviewService._validated_preview_items(
                            cart, requests, variants
                        )
                    )
                    payment = client.get_payment_options(
                        address_id=address.address_id,
                        cart_total_paise=cart.total_paise,
                    )
                except (SwiggyMcpError, RuntimeError):
                    try:
                        client.clear_cart()
                        cart_mutated = False
                    except SwiggyMcpError:
                        pass
                    raise
                cash_enabled = any(
                    code.casefold() in {"cash", "cod", "cash on delivery"}
                    for code in payment.enabled_codes
                )
                refreshed = SwiggyLivePreview(
                    items=refreshed_items,
                    bill_lines=tuple((line.label, line.amount_paise) for line in cart.fees),
                    payable_total_paise=cart.total_paise,
                    cod_display_name=payment.cod_display_name or "Cash on Delivery",
                    cart_cleared=False,
                )
                if (
                    not payment.cod_available
                    or not cash_enabled
                    or not _matches_quote(quote, refreshed)
                ):
                    client.clear_cart()
                    cart_mutated = False
                    blocked = self._store.mark_blocked_requote(
                        quote.quote_id, "live_quote_or_cod_changed"
                    )
                    return LiveCheckoutResult(
                        LiveCheckoutOutcome.QUOTE_CHANGED,
                        blocked,
                        LiveConsentOutcome.ACCEPTED,
                    )

                try:
                    baseline_ids = {
                        order.order_id
                        for order in client.get_recent_orders(
                            count=10, active_only=False
                        )
                    }
                    self._store.mark_checkout_pending(quote.quote_id)
                except (SwiggyMcpError, LiveCheckoutError):
                    try:
                        client.clear_cart()
                        cart_mutated = False
                    except SwiggyMcpError:
                        pass
                    raise
                checkout_pending = True
                try:
                    receipt = client.checkout_cod(address.address_id)
                except SwiggyMcpError:
                    reconciled = self._reconcile_new_order(
                        client, baseline_ids, quote.payable_total_paise
                    )
                    if reconciled is not None:
                        ordered = self._store.mark_ordered(
                            quote.quote_id,
                            (reconciled.order_id,),
                            "Instamart order placed successfully",
                            reconciled=True,
                        )
                        return LiveCheckoutResult(
                            LiveCheckoutOutcome.RECONCILED,
                            ordered,
                            LiveConsentOutcome.ACCEPTED,
                            order_ids=ordered.external_order_ids,
                            provider_message=ordered.provider_message,
                        )
                    unknown = self._store.mark_unknown(
                        quote.quote_id, "checkout_result_ambiguous"
                    )
                    return LiveCheckoutResult(
                        LiveCheckoutOutcome.UNKNOWN,
                        unknown,
                        LiveConsentOutcome.ACCEPTED,
                    )
                ordered = self._store.mark_ordered(
                    quote.quote_id,
                    receipt.order_ids,
                    receipt.message,
                )
                return LiveCheckoutResult(
                    LiveCheckoutOutcome.ORDERED,
                    ordered,
                    LiveConsentOutcome.ACCEPTED,
                    order_ids=receipt.order_ids,
                    provider_message=receipt.message,
                )
        except (LiveCheckoutError, SwiggyMcpError):
            if checkout_pending:
                unknown = self._store.mark_unknown(
                    quote.quote_id, "checkout_or_reconciliation_failed"
                )
                return LiveCheckoutResult(
                    LiveCheckoutOutcome.UNKNOWN,
                    unknown,
                    LiveConsentOutcome.ACCEPTED,
                )
            if cart_mutated and client is not None:
                try:
                    client.clear_cart()
                except SwiggyMcpError:
                    pass
            blocked = self._store.mark_blocked_requote(
                quote.quote_id, "revalidation_failed_before_checkout"
            )
            return LiveCheckoutResult(
                LiveCheckoutOutcome.QUOTE_CHANGED,
                blocked,
                LiveConsentOutcome.ACCEPTED,
            )

    @staticmethod
    def _reconcile_new_order(
        client: CheckoutClient,
        baseline_ids: set[str],
        expected_total_paise: int,
    ) -> SwiggyOrderSummary | None:
        try:
            after = client.get_recent_orders(count=10, active_only=False)
        except SwiggyMcpError:
            return None
        new_orders = [
            order
            for order in after
            if order.order_id not in baseline_ids
            and order.total_paise == expected_total_paise
        ]
        return new_orders[0] if len(new_orders) == 1 else None


def render_live_checkout_result(result: LiveCheckoutResult) -> str:
    """Render outcomes without implying success when the provider result is uncertain."""

    if result.outcome is LiveCheckoutOutcome.CHECKOUT_DISABLED:
        return (
            "सही कुल और COD की अनुमति सेव हो गई।\n"
            "अभी live checkout switch बंद है—कोई असली ऑर्डर नहीं किया गया।"
        )
    if result.outcome is LiveCheckoutOutcome.GUARDIAN_REQUIRED:
        if result.provider_message == "guardian_approval_dry_run":
            return (
                "DRY RUN: कुल ₹500 से अधिक है। कोई order नहीं हुआ।\n"
                "Exact cart और total Guardian को button test के लिए भेजे गए हैं; approval भी checkout नहीं करेगा।"
            )
        return (
            "कुल ₹500 से अधिक है। Mum की पुष्टि सेव है, लेकिन अभी कोई order नहीं हुआ।\n"
            "Exact cart और total Guardian को Approve/Decline के लिए भेजे गए हैं।"
        )
    if result.outcome is LiveCheckoutOutcome.GUARDIAN_DECLINED:
        return "Guardian ने यह cart अस्वीकार कर दिया। कोई order या payment नहीं हुआ।"
    if result.outcome is LiveCheckoutOutcome.GUARDIAN_EXPIRED:
        return "Guardian approval का समय समाप्त हो गया। कोई order नहीं हुआ; नया preview बनाइए।"
    if result.outcome is LiveCheckoutOutcome.GUARDIAN_ALREADY_DECIDED:
        return "यह Guardian request पहले ही तय हो चुकी है। कोई दूसरा checkout शुरू नहीं किया गया।"
    if result.outcome is LiveCheckoutOutcome.QUOTE_CHANGED:
        return (
            "Swiggy की live कीमत, fees, सामान या COD स्थिति बदल गई।\n"
            "Checkout रोक दिया गया और कोई ऑर्डर नहीं किया गया। नया preview बनाइए।"
        )
    if result.outcome in {LiveCheckoutOutcome.ORDERED, LiveCheckoutOutcome.RECONCILED}:
        ids = ", ".join(result.order_ids)
        message = result.provider_message or "Instamart order placed successfully"
        return f"{message}\nOrder ID: {ids}\nPayment: Cash on Delivery"
    if result.outcome in {LiveCheckoutOutcome.UNKNOWN, LiveCheckoutOutcome.ALREADY_STARTED}:
        return (
            "Checkout का परिणाम निश्चित नहीं है। दोबारा order नहीं किया जाएगा।\n"
            "कृपया Swiggy app में Orders जाँचें।"
        )
    messages = {
        LiveConsentOutcome.NO_ACTIVE_QUOTE: "कोई सक्रिय live Swiggy quote नहीं है।",
        LiveConsentOutcome.TOO_EARLY: "यह पुष्टि live preview के बाद की नहीं है।",
        LiveConsentOutcome.EXPIRED: "Live quote की पाँच मिनट की समय-सीमा समाप्त हो गई।",
        LiveConsentOutcome.WRONG_TOTAL: "बोली गई राशि live quote के कुल से नहीं मिली।",
        LiveConsentOutcome.COD_NOT_EXPLICIT: (
            "कुल राशि के साथ साफ़ कहिए: ‘COD से ऑर्डर करो’।"
        ),
        LiveConsentOutcome.CHECKOUT_ALREADY_STARTED: (
            "इस quote का checkout पहले ही शुरू हो चुका है; इसे दोबारा नहीं किया जाएगा।"
        ),
    }
    return messages.get(result.consent_outcome, "Live checkout की पुष्टि स्वीकार नहीं हुई।")


def render_guardian_live_checkout_fyi(result: LiveCheckoutResult) -> str:
    """Render a caregiver FYI only after dispatch or an ambiguous dispatch result."""

    quote = result.quote
    if quote is None:
        raise ValueError("Guardian FYI requires a persisted live quote")
    total = _format_rupees(quote.payable_total_paise)
    item_lines = tuple(
        f"{index}. {item.display_name}, {item.pack_size} × {item.quantity}"
        for index, item in enumerate(quote.items, start=1)
    )
    if result.outcome in {LiveCheckoutOutcome.ORDERED, LiveCheckoutOutcome.RECONCILED}:
        order_ids = ", ".join(result.order_ids)
        return "\n".join(
            (
                "[DADI GUARDIAN — LIVE ORDER FYI]",
                *item_lines,
                f"Total: {total} · Cash on Delivery",
                f"Delivery: saved Swiggy address ‘{quote.address_label}’",
                f"Swiggy order ID: {order_ids}",
                "To cancel, use Swiggy app/customer care; Dadi-Cart cannot cancel this order.",
            )
        )
    if result.outcome is LiveCheckoutOutcome.UNKNOWN:
        return "\n".join(
            (
                "[DADI GUARDIAN — URGENT CHECK]",
                f"A {total} Cash on Delivery checkout result is uncertain.",
                *item_lines,
                "Dadi-Cart will NOT retry. Please inspect Swiggy Orders manually.",
            )
        )
    raise ValueError("Guardian FYI is only valid after checkout dispatch")


def render_guardian_approval_request(result: LiveCheckoutResult) -> str:
    """Render the exact high-value cart that requires a guardian decision."""

    quote = result.quote
    if result.outcome is not LiveCheckoutOutcome.GUARDIAN_REQUIRED or quote is None:
        raise ValueError("Guardian approval request requires a pending high-value quote")
    item_lines = tuple(
        f"{index}. {item.display_name}, {item.pack_size} × {item.quantity}"
        for index, item in enumerate(quote.items, start=1)
    )
    fee_lines = tuple(
        f"{label.title()}: {_format_rupees(amount)}"
        for label, amount in quote.bill_lines
    )
    return "\n".join(
        (
            (
                "[DADI GUARDIAN — DRY-RUN APPROVAL]"
                if result.provider_message == "guardian_approval_dry_run"
                else "[DADI GUARDIAN — APPROVAL REQUIRED]"
            ),
            *item_lines,
            *fee_lines,
            f"Total: {_format_rupees(quote.payable_total_paise)} · Cash on Delivery",
            f"Delivery: saved Swiggy address ‘{quote.address_label}’",
            (
                "TEST ONLY: Approval will not place an order because live checkout is disabled."
                if result.provider_message == "guardian_approval_dry_run"
                else "Mum confirmed this exact total. No order has been placed yet."
            ),
            "Approve only if every item and the total are correct. This request expires in five minutes.",
        )
    )


def _matches_quote(quote: LiveQuoteSnapshot, preview: SwiggyLivePreview) -> bool:
    return (
        _canonical_quote_items(quote.items) == _canonical_preview_items(preview.items)
        and _canonical_bill_lines(preview.bill_lines) == quote.bill_lines
        and preview.payable_total_paise == quote.payable_total_paise
    )


def _canonical_quote_items(
    items: tuple[LiveQuoteItem, ...]
) -> tuple[tuple[object, ...], ...]:
    return tuple(
        sorted(
            (
                item.product_id,
                item.spin_id,
                item.sku_id,
                _text(item.display_name),
                _text(item.pack_size),
                item.quantity,
                item.unit_price_paise,
                item.line_total_paise,
            )
            for item in items
        )
    )


def _canonical_preview_items(
    items: tuple[SwiggyLivePreviewItem, ...]
) -> tuple[tuple[object, ...], ...]:
    return tuple(
        sorted(
            (
                item.product_id,
                item.spin_id,
                item.sku_id,
                _text(item.display_name),
                _text(item.pack_size),
                item.quantity,
                item.unit_price_paise,
                item.line_total_paise,
            )
            for item in items
        )
    )


def _canonical_bill_lines(
    lines: tuple[tuple[str, int], ...]
) -> tuple[tuple[str, int], ...]:
    return tuple(sorted((_text(label), int(amount)) for label, amount in lines))


def _text(value: str) -> str:
    return " ".join(value.casefold().split())


def _format_rupees(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    return f"₹{rupees}" if remainder == 0 else f"₹{rupees}.{remainder:02d}"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_utc(value: str) -> datetime:
    return _utc(datetime.fromisoformat(value))
