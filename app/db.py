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
                supplemental_arrival_display TEXT NOT NULL DEFAULT 'Wednesday, December 10',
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
                allocated_from_po_qty INTEGER NOT NULL DEFAULT 0,
                unit_price_cents INTEGER NOT NULL,
                line_total_cents INTEGER NOT NULL,
                inbound_ref TEXT NOT NULL DEFAULT 'NONE',
                po_code TEXT NOT NULL DEFAULT 'NONE'
            );

            CREATE TABLE IF NOT EXISTS purchase_orders (
                po_code TEXT PRIMARY KEY,
                delivery_code TEXT NOT NULL REFERENCES deliveries(delivery_code) ON DELETE CASCADE,
                contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                sku TEXT NOT NULL,
                product_name TEXT NOT NULL,
                deficit_qty INTEGER NOT NULL,
                supplier_name TEXT NOT NULL,
                estimated_arrival_display TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING_MANAGER_APPROVAL',
                approved_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                approved_at TEXT NOT NULL DEFAULT ''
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
                po_code TEXT NOT NULL DEFAULT '',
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

            CREATE TABLE IF NOT EXISTS po_seq (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                next_num INTEGER NOT NULL
            );
            """
        )

        # Safe column migrations if upgrading an existing local SQLite file
        inv_cols = {r[1] for r in conn.execute("PRAGMA table_info(inventory_items)").fetchall()}
        if "supplemental_arrival_display" not in inv_cols:
            conn.execute(
                "ALTER TABLE inventory_items ADD COLUMN supplemental_arrival_display TEXT NOT NULL DEFAULT 'Wednesday, December 10'"
            )
        dl_cols = {r[1] for r in conn.execute("PRAGMA table_info(delivery_lines)").fetchall()}
        if "allocated_from_po_qty" not in dl_cols:
            conn.execute("ALTER TABLE delivery_lines ADD COLUMN allocated_from_po_qty INTEGER NOT NULL DEFAULT 0")
        if "po_code" not in dl_cols:
            conn.execute("ALTER TABLE delivery_lines ADD COLUMN po_code TEXT NOT NULL DEFAULT 'NONE'")
        hitl_cols = {r[1] for r in conn.execute("PRAGMA table_info(hitl_requests)").fetchall()}
        if "po_code" not in hitl_cols:
            conn.execute("ALTER TABLE hitl_requests ADD COLUMN po_code TEXT NOT NULL DEFAULT ''")

        if conn.execute("SELECT next_num FROM delivery_seq WHERE id = 1").fetchone() is None:
            conn.execute("INSERT INTO delivery_seq (id, next_num) VALUES (1, 10421)")
        if conn.execute("SELECT next_num FROM po_seq WHERE id = 1").fetchone() is None:
            conn.execute("INSERT INTO po_seq (id, next_num) VALUES (1, 5001)")

        existing_skus = {r[0] for r in conn.execute("SELECT sku FROM inventory_items").fetchall()}
        expected_skus = {item.sku for item in SEED_CATALOG}
        if not existing_skus or existing_skus != expected_skus:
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
                supplemental_arrival_display, supplier_name, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, ?, ?, ?, ?)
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
                item.supplemental_arrival_display,
                item.supplier_name,
                now,
            ),
        )


def next_delivery_code(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT next_num FROM delivery_seq WHERE id = 1").fetchone()
    num = int(row["next_num"]) if row else 10421
    conn.execute("UPDATE delivery_seq SET next_num = ? WHERE id = 1", (num + 1,))
    return f"DLV-{num}"


def next_po_code(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT next_num FROM po_seq WHERE id = 1").fetchone()
    num = int(row["next_num"]) if row else 5001
    conn.execute("UPDATE po_seq SET next_num = ? WHERE id = 1", (num + 1,))
    return f"PO-{num}"


def row_to_inventory_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["unit_price_usd"] = round(d["unit_price_cents"] / 100, 2)
    d["available_qty"] = max(0, int(d["on_hand_qty"]) - int(d["reserved_qty"]))
    d["inbound_free_qty"] = max(0, int(d["inbound_total_qty"]) - int(d["inbound_allocated_qty"]))
    return d


def sanitize_inventory_for_customer_agent(
    inv: dict[str, Any], requested_qty: int | None = None
) -> dict[str, Any]:
    """
    Defense-in-Depth Customer Boundary Projection:
    Computes fulfillment feasibility dynamically from live SQLite inventory while stripping ALL
    confidential purchasing/warehouse fields (`inbound_ref` #SUP, `supplier_name`, `on_hand_qty`,
    `reserved_qty`, `inbound_total_qty`, `inbound_free_qty`) so neither chat nor LLM voice can ever leak them.
    """
    avail = int(inv["available_qty"])
    inb_free = int(inv["inbound_free_qty"])
    max_by_restock = avail + inb_free

    base: dict[str, Any] = {
        "sku": inv["sku"],
        "product_name": inv["name"],
        "category": inv["category"],
        "unit": inv["unit"],
        "unit_price_usd": inv["unit_price_usd"],
    }
    if requested_qty is None or requested_qty <= 0:
        base["in_stock_for_immediate_dispatch"] = avail > 0
        base["next_restock_date"] = inv["inbound_arrival_display"]
        return base

    req = int(requested_qty)
    if req <= avail:
        base.update(
            {
                "requested_qty": req,
                "fulfillment_tier": "IMMEDIATE_IN_STOCK",
                "can_fulfill_all_immediately": True,
                "line_subtotal_usd": round((inv["unit_price_cents"] * req) / 100, 2),
            }
        )
    elif req <= max_by_restock:
        base.update(
            {
                "requested_qty": req,
                "fulfillment_tier": "COVERED_BY_SCHEDULED_RESTOCK",
                "can_fulfill_all_immediately": False,
                "ready_today_qty": avail,
                "shortfall_today_qty": req - avail,
                "can_fulfill_all_on_scheduled_restock": True,
                "scheduled_restock_date": inv["inbound_arrival_display"],
                "line_subtotal_usd": round((inv["unit_price_cents"] * req) / 100, 2),
            }
        )
    else:
        deficit = req - max_by_restock
        base.update(
            {
                "requested_qty": req,
                "fulfillment_tier": "REQUIRES_ADDITIONAL_MANAGER_SUPPLY_APPROVAL",
                "can_fulfill_all_immediately": False,
                "ready_today_qty": avail,
                "max_coverable_by_scheduled_restock_qty": max_by_restock,
                "scheduled_restock_date": inv["inbound_arrival_display"],
                "additional_units_needing_manager_supply_order": deficit,
                "estimated_complete_date_after_manager_approval": inv["supplemental_arrival_display"],
                "line_subtotal_usd": round((inv["unit_price_cents"] * req) / 100, 2),
            }
        )
    return base


def row_to_contact_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
    d["draft_cart"] = json.loads(d.pop("draft_cart_json", "[]") or "[]")
    d["order_value_usd"] = round(d["order_value_cents"] / 100, 2)
    return d
