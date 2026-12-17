"""Durable SQLite WAL state store and append-only JSONL loggers."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harness.config import VALID_ORDER_STATES
from harness.redaction import redact_data


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_filename(value: str, fallback: str = "default") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned[:120] if cleaned else fallback


@dataclass(slots=True)
class RelayMessageRecord:
    message_id: str
    kind: str
    status: str
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    created_at: str
    updated_at: str


@dataclass(slots=True)
class OrderRecord:
    order_id: str
    run_id: str
    kind: str
    product_id: str
    client_name: str
    request_text: str
    virtual_now: str
    world_mcp_url: str
    state: str
    stage: str | None
    note: str | None
    release: str | None
    submit_response: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(slots=True)
class DeliveryRecord:
    request_id: str
    product_id: str
    run_id: str
    kind: str
    virtual_now: str
    ticket_id: str | None
    policy_version: str
    response: dict[str, Any]
    created_at: str


@dataclass(slots=True)
class WebhookOutboxRecord:
    id: int
    webhook_id: str
    entity_key: str | None
    event_type: str
    run_id: str | None
    payload: dict[str, Any]
    status: str
    received_at: str
    processed_at: str | None


@dataclass(slots=True)
class PendingApprovalRecord:
    approval_id: str
    product_id: str
    run_id: str
    ticket_id: str
    order_id: str
    line_id: str | None
    policy_version: str
    action: str
    amount_cents: int
    reason: str
    rules: list[str]
    status: str
    created_at: str
    decided_at: str | None


@dataclass(slots=True)
class TicketDecisionRecord:
    product_id: str
    ticket_id: str
    policy_version: str
    action: str
    amount_cents: int
    target_status: str
    deliver_status: str
    summary: str
    rules: list[str]
    updated_at: str


class StateStore:
    """SQLite WAL durable state + append-only JSONL logs for deliveries, ledger, and envelopes."""

    def __init__(
        self,
        db_path: Path,
        deliveries_dir: Path,
        ledger_dir: Path,
        logs_dir: Path,
        conversations_dir: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.deliveries_dir = Path(deliveries_dir)
        self.ledger_dir = Path(ledger_dir)
        self.logs_dir = Path(logs_dir)
        self.conversations_dir = (
            Path(conversations_dir) if conversations_dir is not None else self.ledger_dir.parent / "conversations"
        )

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.deliveries_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.conversations_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS relay_messages (
                    message_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_json TEXT,
                    error_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    request_text TEXT NOT NULL,
                    virtual_now TEXT NOT NULL,
                    world_mcp_url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT,
                    note TEXT,
                    release TEXT,
                    submit_response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, order_id)
                );

                CREATE INDEX IF NOT EXISTS idx_orders_order_id
                    ON orders(order_id, created_at);

                CREATE TABLE IF NOT EXISTS products (
                    product_id TEXT PRIMARY KEY,
                    run_id TEXT,
                    active_version TEXT NOT NULL,
                    latest_order_id TEXT,
                    pin_existing_entities INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    request_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    virtual_now TEXT NOT NULL,
                    ticket_id TEXT,
                    policy_version TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (product_id, request_id)
                );

                CREATE TABLE IF NOT EXISTS ticket_policies (
                    product_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    first_request_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (product_id, ticket_id)
                );

                CREATE TABLE IF NOT EXISTS webhook_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    webhook_id TEXT NOT NULL,
                    entity_key TEXT,
                    event_type TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    received_at TEXT NOT NULL,
                    processed_at TEXT,
                    UNIQUE (run_id, webhook_id),
                    UNIQUE (run_id, entity_key)
                );

                CREATE INDEX IF NOT EXISTS idx_webhook_outbox_status
                    ON webhook_outbox(status, run_id, id);

                CREATE TABLE IF NOT EXISTS pending_approvals (
                    approval_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    line_id TEXT,
                    policy_version TEXT NOT NULL,
                    action TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    PRIMARY KEY (run_id, approval_id)
                );

                CREATE INDEX IF NOT EXISTS idx_pending_approvals_ticket
                    ON pending_approvals(run_id, ticket_id);

                CREATE TABLE IF NOT EXISTS ticket_decisions (
                    product_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    action TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    target_status TEXT NOT NULL,
                    deliver_status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (product_id, ticket_id)
                );
                """
            )
            # Safe additive migrations for existing DBs
            prod_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(products);").fetchall()}
            if "pin_existing_entities" not in prod_cols:
                self._conn.execute(
                    "ALTER TABLE products ADD COLUMN pin_existing_entities INTEGER NOT NULL DEFAULT 1;"
                )
            wh_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(webhook_outbox);").fetchall()}
            if "retry_count" not in wh_cols:
                self._conn.execute(
                    "ALTER TABLE webhook_outbox ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0;"
                )
            if "last_error" not in wh_cols:
                self._conn.execute("ALTER TABLE webhook_outbox ADD COLUMN last_error TEXT;")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    # ------------------------------------------------------------------
    # Relay message_id deduplication
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_relay_message(row: sqlite3.Row) -> RelayMessageRecord:
        return RelayMessageRecord(
            message_id=row["message_id"],
            kind=row["kind"],
            status=row["status"],
            output=json.loads(row["output_json"]) if row["output_json"] else None,
            error=json.loads(row["error_json"]) if row["error_json"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_relay_message(self, message_id: str) -> RelayMessageRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM relay_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return self._row_to_relay_message(row) if row else None

    def claim_relay_message(
        self, message_id: str, kind: str
    ) -> tuple[bool, RelayMessageRecord | None]:
        """Atomically claim message_id. Returns (True, None) if new, or (False, existing)."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM relay_messages WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT;")
                    return False, self._row_to_relay_message(existing)
                self._conn.execute(
                    """
                    INSERT INTO relay_messages (
                        message_id, kind, status, output_json, error_json, created_at, updated_at
                    ) VALUES (?, ?, 'in_flight', NULL, NULL, ?, ?)
                    """,
                    (message_id, kind, now, now),
                )
                self._conn.execute("COMMIT;")
                return True, None
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def complete_relay_message(
        self,
        message_id: str,
        *,
        output: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        output_json = json.dumps(output, ensure_ascii=False) if output is not None else None
        error_json = json.dumps(error, ensure_ascii=False) if error is not None else None
        with self._lock:
            self._conn.execute(
                """
                UPDATE relay_messages
                SET status = 'completed',
                    output_json = ?,
                    error_json = ?,
                    updated_at = ?
                WHERE message_id = ?
                """,
                (output_json, error_json, now, message_id),
            )

    # ------------------------------------------------------------------
    # Orders & Product Versions
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            order_id=row["order_id"],
            run_id=row["run_id"],
            kind=row["kind"],
            product_id=row["product_id"],
            client_name=row["client_name"],
            request_text=row["request_text"],
            virtual_now=row["virtual_now"],
            world_mcp_url=row["world_mcp_url"],
            state=row["state"],
            stage=row["stage"],
            note=row["note"],
            release=row["release"],
            submit_response=json.loads(row["submit_response_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_order(self, order_id: str, *, run_id: str | None = None) -> OrderRecord | None:
        with self._lock:
            if run_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM orders WHERE run_id = ? AND order_id = ?",
                    (run_id, order_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM orders WHERE order_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (order_id,),
                ).fetchone()
            return self._row_to_order(row) if row else None

    def list_incomplete_orders(self) -> list[OrderRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM orders
                WHERE state NOT IN ('live', 'failed')
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def create_order_if_absent(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world_mcp_url: str,
        submit_response: dict[str, Any],
        initial_state: str = "queued",
        stage: str | None = "accepted",
        note: str | None = None,
        release: str | None = None,
    ) -> tuple[bool, OrderRecord]:
        """Atomically insert (run_id, order_id) if absent; returns (created, OrderRecord)."""
        if initial_state not in VALID_ORDER_STATES:
            raise ValueError(f"Invalid order state: {initial_state!r}")
        if release is not None and not isinstance(release, str):
            raise TypeError(f"release must be a string or None, got {type(release).__name__}")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM orders WHERE run_id = ? AND order_id = ?",
                    (run_id, order_id),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT;")
                    return False, self._row_to_order(existing)
                self._conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, run_id, kind, product_id, client_name, request_text,
                        virtual_now, world_mcp_url, state, stage, note, release,
                        submit_response_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        run_id,
                        kind,
                        product_id,
                        client_name,
                        request_text,
                        virtual_now,
                        world_mcp_url,
                        initial_state,
                        stage,
                        note,
                        release,
                        json.dumps(submit_response, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM orders WHERE run_id = ? AND order_id = ?",
                    (run_id, order_id),
                ).fetchone()
                self._conn.execute("COMMIT;")
                assert row is not None
                return True, self._row_to_order(row)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def update_order_status(
        self,
        order_id: str,
        *,
        state: str,
        run_id: str | None = None,
        stage: str | None = None,
        note: str | None = None,
        release: str | None = None,
    ) -> OrderRecord:
        if state not in VALID_ORDER_STATES:
            raise ValueError(f"Invalid order state: {state!r}")
        if release is not None and not isinstance(release, str):
            raise TypeError(f"release must be a string or None, got {type(release).__name__}")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                if run_id is not None:
                    existing = self._conn.execute(
                        "SELECT * FROM orders WHERE run_id = ? AND order_id = ?",
                        (run_id, order_id),
                    ).fetchone()
                else:
                    existing = self._conn.execute(
                        "SELECT * FROM orders WHERE order_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (order_id,),
                    ).fetchone()
                if existing is None:
                    raise KeyError(f"Order not found: {order_id} (run_id={run_id})")
                target_run_id = str(existing["run_id"])
                new_stage = stage if stage is not None else existing["stage"]
                new_note = note if note is not None else existing["note"]
                new_release = release if release is not None else existing["release"]
                self._conn.execute(
                    """
                    UPDATE orders
                    SET state = ?, stage = ?, note = ?, release = ?, updated_at = ?
                    WHERE run_id = ? AND order_id = ?
                    """,
                    (state, new_stage, new_note, new_release, now, target_run_id, order_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM orders WHERE run_id = ? AND order_id = ?",
                    (target_run_id, order_id),
                ).fetchone()
                self._conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_order(row)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def set_product_version(
        self,
        product_id: str,
        version: str,
        *,
        run_id: str | None = None,
        order_id: str | None = None,
        pin_existing_entities: bool | None = None,
    ) -> None:
        if not isinstance(version, str) or not version.strip():
            raise ValueError("version must be a non-empty string")
        now = utc_now_iso()
        pin_int = 1 if pin_existing_entities is None else (1 if pin_existing_entities else 0)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO products (
                    product_id, run_id, active_version, latest_order_id, pin_existing_entities, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    run_id = COALESCE(excluded.run_id, products.run_id),
                    active_version = excluded.active_version,
                    latest_order_id = COALESCE(excluded.latest_order_id, products.latest_order_id),
                    pin_existing_entities = CASE
                        WHEN ? IS NULL THEN products.pin_existing_entities
                        ELSE excluded.pin_existing_entities
                    END,
                    updated_at = excluded.updated_at
                """,
                (product_id, run_id, version, order_id, pin_int, now, pin_existing_entities),
            )

    def get_product_version(self, product_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT active_version FROM products WHERE product_id = ?",
                (product_id,),
            ).fetchone()
            return str(row["active_version"]) if row else None

    def get_product_run_id(self, product_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id FROM products WHERE product_id = ?",
                (product_id,),
            ).fetchone()
            return str(row["run_id"]) if row and row["run_id"] else None

    # ------------------------------------------------------------------
    # Per-entity policy_version pinning across v1 -> v2 (atomic inside txn)
    # ------------------------------------------------------------------
    def pin_or_get_entity_policy(
        self,
        *,
        product_id: str,
        entity_key: str | None,
        first_request_id: str,
        fallback_version: str = "1.0.0",
    ) -> str:
        """Atomically read active_version and (if enabled by Mold & entity_key present) pin in ONE txn.

        Prevents cutover race where active_version changes between reading it and inserting the pin.
        """
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                prod_row = self._conn.execute(
                    "SELECT active_version, pin_existing_entities FROM products WHERE product_id = ?",
                    (product_id,),
                ).fetchone()
                active_ver = str(prod_row["active_version"]) if prod_row else fallback_version
                pin_enabled = bool(prod_row["pin_existing_entities"]) if prod_row else True

                if not entity_key or not pin_enabled:
                    self._conn.execute("COMMIT;")
                    return active_ver

                existing = self._conn.execute(
                    """
                    SELECT policy_version FROM ticket_policies
                    WHERE product_id = ? AND ticket_id = ?
                    """,
                    (product_id, entity_key),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT;")
                    return str(existing["policy_version"])
                self._conn.execute(
                    """
                    INSERT INTO ticket_policies (
                        product_id, ticket_id, policy_version, first_request_id, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (product_id, entity_key, active_ver, first_request_id, now),
                )
                self._conn.execute("COMMIT;")
                return active_ver
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def pin_or_get_ticket_policy(
        self,
        *,
        product_id: str,
        ticket_id: str,
        default_policy_version: str,
        first_request_id: str,
    ) -> str:
        """Backward-compatible wrapper reading products.active_version inside the pin transaction."""
        return self.pin_or_get_entity_policy(
            product_id=product_id,
            entity_key=ticket_id,
            first_request_id=first_request_id,
            fallback_version=default_policy_version,
        )

    def get_ticket_policy(self, product_id: str, ticket_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT policy_version FROM ticket_policies
                WHERE product_id = ? AND ticket_id = ?
                """,
                (product_id, ticket_id),
            ).fetchone()
            return str(row["policy_version"]) if row else None

    # ------------------------------------------------------------------
    # Delivery request_id deduplication
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> DeliveryRecord:
        return DeliveryRecord(
            request_id=row["request_id"],
            product_id=row["product_id"],
            run_id=row["run_id"],
            kind=row["kind"],
            virtual_now=row["virtual_now"],
            ticket_id=row["ticket_id"],
            policy_version=row["policy_version"],
            response=json.loads(row["response_json"]),
            created_at=row["created_at"],
        )

    def get_delivery(
        self, request_id: str, *, product_id: str | None = None
    ) -> DeliveryRecord | None:
        with self._lock:
            if product_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE product_id = ? AND request_id = ?",
                    (product_id, request_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE request_id = ? ORDER BY created_at DESC LIMIT 1",
                    (request_id,),
                ).fetchone()
            return self._row_to_delivery(row) if row else None

    def record_delivery_if_absent(
        self,
        *,
        request_id: str,
        product_id: str,
        run_id: str,
        kind: str,
        virtual_now: str,
        ticket_id: str | None,
        policy_version: str,
        response: dict[str, Any],
    ) -> tuple[bool, DeliveryRecord]:
        """Atomically store delivery response for (product_id, request_id); returns (created, DeliveryRecord)."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM deliveries WHERE product_id = ? AND request_id = ?",
                    (product_id, request_id),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT;")
                    return False, self._row_to_delivery(existing)
                self._conn.execute(
                    """
                    INSERT INTO deliveries (
                        request_id, product_id, run_id, kind, virtual_now,
                        ticket_id, policy_version, response_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request_id,
                        product_id,
                        run_id,
                        kind,
                        virtual_now,
                        ticket_id,
                        policy_version,
                        json.dumps(response, ensure_ascii=False),
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE product_id = ? AND request_id = ?",
                    (product_id, request_id),
                ).fetchone()
                self._conn.execute("COMMIT;")
                assert row is not None
                return True, self._row_to_delivery(row)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # ------------------------------------------------------------------
    # Durable Webhook Outbox (dedupe on (run_id, webhook-id) AND (run_id, approval_id/refund_id))
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_webhook(row: sqlite3.Row) -> WebhookOutboxRecord:
        return WebhookOutboxRecord(
            id=int(row["id"]),
            webhook_id=row["webhook_id"],
            entity_key=row["entity_key"],
            event_type=row["event_type"],
            run_id=row["run_id"],
            payload=json.loads(row["payload_json"]),
            status=row["status"],
            received_at=row["received_at"],
            processed_at=row["processed_at"],
        )

    def enqueue_webhook(
        self,
        *,
        webhook_id: str,
        event_type: str,
        payload: dict[str, Any],
        run_id: str | None = None,
        entity_key: str | None = None,
    ) -> tuple[bool, WebhookOutboxRecord]:
        """Persist webhook durably before replying ok.

        Deduplicates on BOTH (run_id, webhook_id) AND (run_id, entity_key).
        Returns (is_duplicate, record).
        """
        now = utc_now_iso()
        norm_run_id = (run_id or "default").strip() or "default"
        redacted_payload = redact_data(payload)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM webhook_outbox WHERE run_id = ? AND webhook_id = ?",
                    (norm_run_id, webhook_id),
                ).fetchone()
                if existing is None and entity_key is not None:
                    existing = self._conn.execute(
                        "SELECT * FROM webhook_outbox WHERE run_id = ? AND entity_key = ?",
                        (norm_run_id, entity_key),
                    ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT;")
                    return True, self._row_to_webhook(existing)

                cursor = self._conn.execute(
                    """
                    INSERT INTO webhook_outbox (
                        webhook_id, entity_key, event_type, run_id, payload_json,
                        status, received_at, processed_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL)
                    """,
                    (
                        webhook_id,
                        entity_key,
                        event_type,
                        norm_run_id,
                        json.dumps(redacted_payload, ensure_ascii=False),
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM webhook_outbox WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
                self._conn.execute("COMMIT;")
                assert row is not None
                return False, self._row_to_webhook(row)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def list_pending_webhooks(
        self, limit: int = 50, *, run_id: str | None = None
    ) -> list[WebhookOutboxRecord]:
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM webhook_outbox
                    WHERE status = 'pending' AND run_id = ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (run_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM webhook_outbox
                    WHERE status = 'pending'
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_webhook(r) for r in rows]

    def mark_webhook_processed(self, outbox_id: int, status: str = "processed") -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE webhook_outbox
                SET status = ?, processed_at = ?
                WHERE id = ?
                """,
                (status, now, outbox_id),
            )

    def requeue_webhook_outbox(self, outbox_id: int, reason: str) -> None:
        """Keep webhook pending for retry (e.g., unknown approval_id racing with intent bind)."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE webhook_outbox
                SET status = 'pending',
                    retry_count = retry_count + 1,
                    last_error = ?
                WHERE id = ?
                """,
                (reason[:500], outbox_id),
            )

    # ------------------------------------------------------------------
    # Pending Approvals & Per-Ticket Decisions (Exactly-Once + v1->v2 Pinning)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_pending_approval(row: sqlite3.Row) -> PendingApprovalRecord:
        return PendingApprovalRecord(
            approval_id=row["approval_id"],
            product_id=row["product_id"],
            run_id=row["run_id"],
            ticket_id=row["ticket_id"],
            order_id=row["order_id"],
            line_id=row["line_id"],
            policy_version=row["policy_version"],
            action=row["action"],
            amount_cents=int(row["amount_cents"]),
            reason=row["reason"],
            rules=json.loads(row["rules_json"]),
            status=row["status"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )

    def save_approval_intent(
        self,
        *,
        intent_key: str,
        product_id: str,
        run_id: str,
        ticket_id: str,
        order_id: str,
        line_id: str | None,
        policy_version: str,
        action: str,
        amount_cents: int,
        reason: str,
        rules: list[str],
    ) -> PendingApprovalRecord:
        """Persist approval intent with policy_version BEFORE calling the world approval tool."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO pending_approvals (
                    approval_id, product_id, run_id, ticket_id, order_id, line_id,
                    policy_version, action, amount_cents, reason, rules_json,
                    status, created_at, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'intent_pending', ?, NULL)
                """,
                (
                    intent_key,
                    product_id,
                    run_id,
                    ticket_id,
                    order_id,
                    line_id,
                    policy_version,
                    action,
                    int(amount_cents),
                    reason,
                    json.dumps(rules, ensure_ascii=False),
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                (run_id, intent_key),
            ).fetchone()
            assert row is not None
            return self._row_to_pending_approval(row)

    def bind_approval_id(
        self, *, run_id: str, intent_key: str, approval_id: str
    ) -> PendingApprovalRecord | None:
        """Atomically re-key a pre-saved approval intent to the world's returned approval_id."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing_bound = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                    (run_id, approval_id),
                ).fetchone()
                if existing_bound is not None:
                    self._conn.execute(
                        "DELETE FROM pending_approvals WHERE run_id = ? AND approval_id = ? AND status = 'intent_pending'",
                        (run_id, intent_key),
                    )
                    self._conn.execute("COMMIT;")
                    return self._row_to_pending_approval(existing_bound)

                self._conn.execute(
                    """
                    UPDATE pending_approvals
                    SET approval_id = ?, status = 'pending'
                    WHERE run_id = ? AND approval_id = ?
                    """,
                    (approval_id, run_id, intent_key),
                )
                row = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                    (run_id, approval_id),
                ).fetchone()
                self._conn.execute("COMMIT;")
                return self._row_to_pending_approval(row) if row else None
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def save_pending_approval(
        self,
        *,
        approval_id: str,
        product_id: str,
        run_id: str,
        ticket_id: str,
        order_id: str,
        line_id: str | None,
        policy_version: str,
        action: str,
        amount_cents: int,
        reason: str,
        rules: list[str],
    ) -> PendingApprovalRecord:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO pending_approvals (
                    approval_id, product_id, run_id, ticket_id, order_id, line_id,
                    policy_version, action, amount_cents, reason, rules_json,
                    status, created_at, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (
                    approval_id,
                    product_id,
                    run_id,
                    ticket_id,
                    order_id,
                    line_id,
                    policy_version,
                    action,
                    int(amount_cents),
                    reason,
                    json.dumps(rules, ensure_ascii=False),
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                (run_id, approval_id),
            ).fetchone()
            assert row is not None
            return self._row_to_pending_approval(row)

    def get_pending_approval(
        self, approval_id: str, *, run_id: str | None = None
    ) -> PendingApprovalRecord | None:
        with self._lock:
            if run_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                    (run_id, approval_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE approval_id = ? ORDER BY created_at DESC LIMIT 1",
                    (approval_id,),
                ).fetchone()
            return self._row_to_pending_approval(row) if row else None

    def find_pending_approval_by_subject(
        self, subject: str, *, run_id: str | None = None
    ) -> PendingApprovalRecord | None:
        with self._lock:
            if run_id is not None:
                row = self._conn.execute(
                    """
                    SELECT * FROM pending_approvals
                    WHERE run_id = ? AND (ticket_id = ? OR order_id = ?)
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (run_id, subject, subject),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM pending_approvals
                    WHERE ticket_id = ? OR order_id = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (subject, subject),
                ).fetchone()
            return self._row_to_pending_approval(row) if row else None

    def mark_approval_decided(
        self, approval_id: str, status: str, *, run_id: str | None = None
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            if run_id is not None:
                self._conn.execute(
                    """
                    UPDATE pending_approvals
                    SET status = ?, decided_at = ?
                    WHERE run_id = ? AND approval_id = ?
                    """,
                    (status, now, run_id, approval_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE pending_approvals
                    SET status = ?, decided_at = ?
                    WHERE approval_id = ?
                    """,
                    (status, now, approval_id),
                )

    @staticmethod
    def _row_to_ticket_decision(row: sqlite3.Row) -> TicketDecisionRecord:
        return TicketDecisionRecord(
            product_id=row["product_id"],
            ticket_id=row["ticket_id"],
            policy_version=row["policy_version"],
            action=row["action"],
            amount_cents=int(row["amount_cents"]),
            target_status=row["target_status"],
            deliver_status=row["deliver_status"],
            summary=row["summary"],
            rules=json.loads(row["rules_json"]),
            updated_at=row["updated_at"],
        )

    def save_ticket_decision(
        self,
        *,
        product_id: str,
        ticket_id: str,
        policy_version: str,
        action: str,
        amount_cents: int,
        target_status: str,
        deliver_status: str,
        summary: str,
        rules: list[str],
    ) -> TicketDecisionRecord:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ticket_decisions (
                    product_id, ticket_id, policy_version, action, amount_cents,
                    target_status, deliver_status, summary, rules_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, ticket_id) DO UPDATE SET
                    action = excluded.action,
                    amount_cents = excluded.amount_cents,
                    target_status = excluded.target_status,
                    deliver_status = excluded.deliver_status,
                    summary = excluded.summary,
                    rules_json = excluded.rules_json,
                    updated_at = excluded.updated_at
                """,
                (
                    product_id,
                    ticket_id,
                    policy_version,
                    action,
                    int(amount_cents),
                    target_status,
                    deliver_status,
                    summary,
                    json.dumps(rules, ensure_ascii=False),
                    now,
                ),
            )
            row = self._conn.execute(
                """
                SELECT * FROM ticket_decisions
                WHERE product_id = ? AND ticket_id = ?
                """,
                (product_id, ticket_id),
            ).fetchone()
            assert row is not None
            return self._row_to_ticket_decision(row)

    def get_ticket_decision(
        self, product_id: str, ticket_id: str
    ) -> TicketDecisionRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM ticket_decisions
                WHERE product_id = ? AND ticket_id = ?
                """,
                (product_id, ticket_id),
            ).fetchone()
            return self._row_to_ticket_decision(row) if row else None

    # ------------------------------------------------------------------
    # Append-only JSONL logs
    # ------------------------------------------------------------------
    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(redact_data(record), ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        return path

    def append_delivery_log(self, run_id: str, entry: dict[str, Any]) -> Path:
        filename = f"{_safe_filename(run_id, fallback='synthetic')}.jsonl"
        return self._append_jsonl(self.deliveries_dir / filename, entry)

    def append_ledger_log(
        self,
        *,
        run_id: str,
        stage: str,
        status: str,
        order_id: str | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        duration_ms: int | None = None,
        details: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> Path:
        now = utc_now_iso()
        record: dict[str, Any] = {
            "timestamp": now,
            "run_id": run_id,
            "order_id": order_id,
            "stage": stage,
            "status": status,
            "started_at": started_at or now,
            "ended_at": ended_at or now,
            "duration_ms": duration_ms if duration_ms is not None else 0,
            "details": details or {},
        }
        if error is not None:
            record["error"] = error
        filename = f"{_safe_filename(run_id, fallback='synthetic')}.jsonl"
        return self._append_jsonl(self.ledger_dir / filename, record)

    def append_conversation_log(self, run_id: str, entry: dict[str, Any]) -> Path:
        filename = f"{_safe_filename(run_id, fallback='synthetic')}.jsonl"
        payload = {"timestamp": utc_now_iso(), **entry}
        return self._append_jsonl(self.conversations_dir / filename, payload)

    def append_relay_envelope_log(self, entry: dict[str, Any]) -> Path:
        payload = {"timestamp": utc_now_iso(), **entry}
        return self._append_jsonl(self.logs_dir / "relay-envelopes.jsonl", payload)

    def append_routing_log(self, entry: dict[str, Any]) -> Path:
        """Record every routing change with its reason and measured effect (Final 3 rubric)."""
        payload = {"timestamp": utc_now_iso(), **entry}
        return self._append_jsonl(self.ledger_dir / "routing-changes.jsonl", payload)

    def append_builder_access_log(self, run_id: str, entry: dict[str, Any]) -> Path:
        """Append allowed & denied builder file-access events for isolation audit."""
        safe = _safe_filename(run_id, fallback="synthetic")
        payload = {"timestamp": utc_now_iso(), **entry}
        return self._append_jsonl(self.ledger_dir / f"builder-access-{safe}.jsonl", payload)
