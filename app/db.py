from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.domain import SEED_CATALOG


def new_id() -> str:
    uuid7_fn = getattr(uuid, "uuid7", None)
    if callable(uuid7_fn):
        return str(uuid7_fn())
    ts_ms = time.time_ns() // 1_000_000
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & 0x3FFFFFFFFFFFFFFF
    value = (
        ((ts_ms & 0xFFFFFFFFFFFF) << 80)
        | (0x7 << 76)
        | (rand_a << 64)
        | (0x2 << 62)
        | rand_b
    )
    return str(uuid.UUID(int=value))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    resolved = Path(db_path or get_settings().SQLITE_DB_PATH)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: str | None = None) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS inventory_items (
                sku TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                unit TEXT NOT NULL,
                unit_price_cents INTEGER NOT NULL,
                on_hand_qty INTEGER NOT NULL,
                reserved_qty INTEGER NOT NULL DEFAULT 0,
                inbound_ref TEXT NOT NULL,
                inbound_total_qty INTEGER NOT NULL,
                inbound_allocated_qty INTEGER NOT NULL DEFAULT 0,
                inbound_arrival_date TEXT NOT NULL,
                inbound_arrival_display TEXT NOT NULL,
                supplier_name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                company_name TEXT NOT NULL DEFAULT 'Commercial Account',
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                pipeline_stage TEXT NOT NULL DEFAULT 'INQUIRY_STOCK_CHECK',
                hitl_state TEXT NOT NULL DEFAULT 'AI_AUTONOMOUS',
                channel_origin TEXT NOT NULL DEFAULT 'WEB_OMNICHANNEL',
                order_value_cents INTEGER NOT NULL DEFAULT 0,
                ghl_contact_id TEXT NOT NULL DEFAULT '',
                ghl_opportunity_id TEXT NOT NULL DEFAULT '',
                ghl_sync_mode TEXT NOT NULL DEFAULT 'PENDING',
                ghl_last_latency_ms INTEGER NOT NULL DEFAULT 0,
                tags_json TEXT NOT NULL DEFAULT '[]',
                draft_cart_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deliveries (
                delivery_code TEXT PRIMARY KEY,
                contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                status TEXT NOT NULL,
                fulfillment_mode TEXT NOT NULL,
                scheduled_window TEXT NOT NULL,
                destination_site TEXT NOT NULL DEFAULT 'Reno Commercial Jobsite',
                inbound_supply_ref TEXT NOT NULL DEFAULT 'NONE',
                subtotal_cents INTEGER NOT NULL,
                freight_cents INTEGER NOT NULL,
                tax_cents INTEGER NOT NULL,
                total_cents INTEGER NOT NULL,
                checkout_token TEXT NOT NULL,
                payment_card_last4 TEXT NOT NULL DEFAULT '',
                paid_at TEXT NOT NULL DEFAULT '',
                dispatched_at TEXT NOT NULL DEFAULT '',
                n8n_last_execution_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS delivery_lines (
                id TEXT PRIMARY KEY,
                delivery_code TEXT NOT NULL REFERENCES deliveries(delivery_code) ON DELETE CASCADE,
                sku TEXT NOT NULL,
                product_name TEXT NOT NULL,
                requested_qty INTEGER NOT NULL,
                reserved_from_on_hand_qty INTEGER NOT NULL,
                allocated_from_inbound_qty INTEGER NOT NULL,
                unit_price_cents INTEGER NOT NULL,
                line_total_cents INTEGER NOT NULL,
                inbound_ref TEXT NOT NULL DEFAULT 'NONE'
            );

            CREATE TABLE IF NOT EXISTS emails_outbox (
                id TEXT PRIMARY KEY,
                delivery_code TEXT NOT NULL,
                contact_id TEXT NOT NULL,
                to_email TEXT NOT NULL,
                subject TEXT NOT NULL,
                html_body TEXT NOT NULL,
                checkout_url TEXT NOT NULL,
                delivery_mode TEXT NOT NULL DEFAULT 'BUILT_IN_INBOX',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                sender_role TEXT NOT NULL,
                channel TEXT NOT NULL,
                body TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS hitl_requests (
                id TEXT PRIMARY KEY,
                contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                delivery_code TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                resolved_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS voice_calls (
                id TEXT PRIMARY KEY,
                contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                external_call_id TEXT NOT NULL,
                ca_632_disclosure_played INTEGER NOT NULL DEFAULT 1,
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL,
                transcript_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sync_events (
                id TEXT PRIMARY KEY,
                contact_id TEXT NOT NULL,
                target_system TEXT NOT NULL,
                operation TEXT NOT NULL,
                mode TEXT NOT NULL,
                http_status INTEGER NOT NULL,
                latency_ms INTEGER NOT NULL,
                external_id TEXT NOT NULL DEFAULT '',
                payload_preview_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS delivery_seq (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                next_num INTEGER NOT NULL
            );
            """
        )
        seq_row = conn.execute("SELECT next_num FROM delivery_seq WHERE id = 1").fetchone()
        if seq_row is None:
            conn.execute("INSERT INTO delivery_seq (id, next_num) VALUES (1, 10421)")

        existing_inv = conn.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0]
        if existing_inv == 0:
            seed_inventory_table(conn)
        conn.commit()


def seed_inventory_table(conn: sqlite3.Connection) -> None:
    now = utc_now_iso()
    conn.execute("DELETE FROM inventory_items;")
    for item in SEED_CATALOG:
        conn.execute(
            """
            INSERT INTO inventory_items (
                sku, name, category, unit, unit_price_cents,
                on_hand_qty, reserved_qty, inbound_ref, inbound_total_qty,
                inbound_allocated_qty, inbound_arrival_date, inbound_arrival_display,
                supplier_name, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, ?, ?, ?)
            """,
            (
                item.sku,
                item.name,
                item.category,
                item.unit,
                item.unit_price_cents,
                item.initial_on_hand_qty,
                item.inbound_ref,
                item.inbound_total_qty,
                item.inbound_arrival_date,
                item.inbound_arrival_display,
                item.supplier_name,
                now,
            ),
        )


def next_delivery_code(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT next_num FROM delivery_seq WHERE id = 1").fetchone()
    num = int(row["next_num"]) if row else 10421
    conn.execute("UPDATE delivery_seq SET next_num = ? WHERE id = 1", (num + 1,))
    return f"DLV-{num}"


def row_to_inventory_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["unit_price_usd"] = round(d["unit_price_cents"] / 100, 2)
    d["available_qty"] = max(0, int(d["on_hand_qty"]) - int(d["reserved_qty"]))
    d["inbound_free_qty"] = max(0, int(d["inbound_total_qty"]) - int(d["inbound_allocated_qty"]))
    return d


def row_to_contact_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
    d["draft_cart"] = json.loads(d.pop("draft_cart_json", "[]") or "[]")
    d["order_value_usd"] = round(d["order_value_cents"] / 100, 2)
    return d
