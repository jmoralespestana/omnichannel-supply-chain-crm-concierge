from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

import httpx

from app.adapters.crm import DualWriteGHLOrchestrator
from app.adapters.mailer import render_order_confirmation_email_html, send_and_record_order_email
from app.adapters.n8n_bus import dispatch_n8n_delivery_event
from app.config import Settings, get_settings
from app.db import (
    get_connection,
    new_id,
    next_delivery_code,
    next_po_code,
    row_to_contact_dict,
    row_to_inventory_dict,
    utc_now_iso,
)
from app.domain import SEED_CATALOG, compute_order_totals_cents
from app.events import broadcaster

_CONFIRM_ORDER_RE = re.compile(
    r"\b(?:build\s+(?:the\s+|that\s+)?order|place\s+(?:the\s+|that\s+)?order|schedule\s+(?:the\s+)?delivery|"
    r"deliver\s+(?:it\s+|them\s+)?(?:on|for|tomorrow|thursday|friday|monday|tuesday|wednesday)|"
    r"ship\s+(?:it\s+|them\s+)?(?:on|for|tomorrow)|lock\s+in|reserve\s+(?:all|them|the|this|my|everything)|"
    r"delay\s+(?:the\s+|consolidated\s+)?(?:order|delivery|inverters?|shipment)?|"
    r"split\s+(?:the\s+)?(?:order|delivery|shipment)|"
    r"submit\s+(?:the\s+|that\s+)?(?:additional\s+)?(?:supply|order|request)|"
    r"additional\s+supply|pending\s+manager|manager\s+approval|go\s+ahead\s+and\s+reserve)\b",
    re.IGNORECASE,
)
_DELAY_OR_ADDITIONAL_RE = re.compile(
    r"\b(?:delay|wait\s+until|consolidate|consolidated|all\s+together|friday|dec(?:ember)?\s*(?:5|8|9|10|11|14|15|16)|"
    r"additional\s+supply|submit\s+(?:the\s+|that\s+)?(?:additional|request|order)|manager\s+approval|reserve\s+(?:all|everything))\b",
    re.IGNORECASE,
)
_SPLIT_DELIVERY_RE = re.compile(
    r"\b(?:split|two\s+deliveries|partial\s+now|ship\s+available\s+now)\b",
    re.IGNORECASE,
)
_DISCOUNT_HITL_RE = re.compile(
    r"\b(?:discount|\d{1,2}%\s*off|waive\s+freight|free\s+freight|net-?60|credit\s+override|special\s+pricing)\b",
    re.IGNORECASE,
)
_WINDOW_EXTRACT_RE = re.compile(
    r"\b((?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|tomorrow)"
    r"(?:,?\s+dec(?:ember)?\s+\d{1,2})?(?:\s+(?:at|@)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm))?)\b",
    re.IGNORECASE,
)


def fmt_usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def sign_checkout_token(delivery_code: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), delivery_code.encode("utf-8"), hashlib.sha256).hexdigest()[:20]


def resolve_catalog_sku(query_or_sku: str) -> str | None:
    """Dynamically resolves any natural product name, keyword, or SKU string to a canonical SKU."""
    q = (query_or_sku or "").strip().lower()
    if not q:
        return None
    for cat in SEED_CATALOG:
        if q == cat.sku.lower() or q == cat.name.lower():
            return cat.sku
    for cat in SEED_CATALOG:
        if any(kw in q for kw in sorted(cat.keywords, key=len, reverse=True)):
            return cat.sku
    return None


def parse_requested_items(text: str) -> list[dict[str, Any]]:
    """Dynamically infers 1..N catalog SKUs + quantities from natural buyer text using catalog metadata."""
    lowered = (text or "").lower()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    for cat in SEED_CATALOG:
        kw_union = "|".join(re.escape(k) for k in sorted(cat.keywords, key=len, reverse=True))
        pat = rf"\b(\d{{1,4}})\s*(?:x\s*|of\s+(?:the\s+)?|units?\s+of\s+)?(?:commercial\s+|hybrid\s+|lithium\s+|armored\s+|digital\s+)?(?:{kw_union})s?\b"
        m = re.search(pat, lowered, re.IGNORECASE)
        if m:
            qty = max(1, int(m.group(1)))
            found.append({"sku": cat.sku, "qty": qty})
            seen.add(cat.sku)

    if not found:
        for cat in SEED_CATALOG:
            if cat.sku not in seen and any(kw in lowered for kw in cat.keywords):
                num_m = re.search(r"\b(\d{1,4})\b", lowered)
                qty = max(1, int(num_m.group(1))) if num_m else 1
                found.append({"sku": cat.sku, "qty": qty})
                seen.add(cat.sku)

    return found


def extract_delivery_window(text: str, default_window: str = "Thursday, Dec 3 · 09:30 AM") -> str:
    m = _WINDOW_EXTRACT_RE.search(text or "")
    if m:
        raw = re.sub(r"\s+", " ", m.group(1)).strip()
        return raw[0].upper() + raw[1:]
    return default_window


def get_or_create_contact(
    *,
    full_name: str,
    company_name: str,
    phone: str,
    email: str,
    channel_origin: str = "WEB_OMNICHANNEL",
    db_path: str | None = None,
) -> dict[str, Any]:
    clean_email = (email or "buyer@reynoldscontracting-demo.com").strip().lower()
    clean_phone = re.sub(r"[^\d+]", "", phone or "") or "+17755550190"
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM contacts WHERE email = ? OR phone = ? LIMIT 1",
            (clean_email, clean_phone),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE contacts
                SET full_name = COALESCE(NULLIF(?, ''), full_name),
                    company_name = COALESCE(NULLIF(?, ''), company_name),
                    email = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (full_name.strip(), company_name.strip(), clean_email, now, existing["id"]),
            )
            conn.commit()
            refreshed = conn.execute(
                "SELECT * FROM contacts WHERE id = ?", (existing["id"],)
            ).fetchone()
            return row_to_contact_dict(refreshed)

        cid = new_id()
        conn.execute(
            """
            INSERT INTO contacts (
                id, full_name, company_name, phone, email,
                pipeline_stage, hitl_state, channel_origin,
                order_value_cents, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'INQUIRY_STOCK_CHECK', 'AI_AUTONOMOUS', ?, 0, ?, ?)
            """,
            (
                cid,
                full_name.strip() or "Juan Ignacio Morales",
                company_name.strip() or "Morales Commercial Build LLC",
                clean_phone,
                clean_email,
                channel_origin,
                now,
                now,
            ),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM contacts WHERE id = ?", (cid,)).fetchone()
        return row_to_contact_dict(created)


def record_message(
    *,
    contact_id: str,
    sender_role: str,
    channel: str,
    body: str,
    meta: dict[str, Any] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    mid = new_id()
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO messages (id, contact_id, sender_role, channel, body, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (mid, contact_id, sender_role, channel, body, json.dumps(meta or {}), now),
        )
        conn.commit()
    msg = {
        "id": mid,
        "contact_id": contact_id,
        "sender_role": sender_role,
        "channel": channel,
        "body": body,
        "meta": meta or {},
        "created_at": now,
    }
    broadcaster.emit("message_created", msg)
    return msg


def _load_inventory_map(db_path: str | None = None) -> dict[str, dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM inventory_items ORDER BY rowid ASC").fetchall()
    return {r["sku"]: row_to_inventory_dict(r) for r in rows}


async def create_and_sync_order_allocation(
    *,
    contact: dict[str, Any],
    requested_items: list[dict[str, Any]],
    fulfillment_mode: str,
    scheduled_window: str,
    destination_site: str = "Reno Commercial Jobsite",
    cfg: Settings,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """
    Core 3-Tier ERP Allocation Engine (100% inferred dynamically from SQLite):
    1. Soft-reserves available floor stock (`reserved_qty += from_floor`, leaving physical `on_hand_qty` intact).
    2. Allocates up to `inbound_free_qty` against scheduled restock (`#SUP-XXXX` internally).
    3. If `requested_qty > available_qty + inbound_free_qty`, creates an Additional Supply Purchase Order
       (`#PO-XXXXX`) in `PENDING_MANAGER_APPROVAL`, places the delivery in `PENDING_SUPPLY_APPROVAL`,
       escalates to Manager HITL, and holds the customer's card payment link until Manager approval!
    """
    inv_map = _load_inventory_map(db_path)
    alloc_lines: list[dict[str, Any]] = []
    pending_po_specs: list[dict[str, Any]] = []
    primary_sup_ref = "NONE"

    for req in requested_items:
        sku = str(req["sku"]).upper()
        qty = max(1, int(req["qty"]))
        inv = inv_map.get(sku)
        if not inv:
            continue
        from_floor = min(qty, int(inv["available_qty"]))
        rem_after_floor = max(0, qty - from_floor)
        from_inbound = min(rem_after_floor, int(inv["inbound_free_qty"]))
        deficit_for_po = max(0, rem_after_floor - from_inbound)

        if from_inbound > 0 and primary_sup_ref == "NONE":
            primary_sup_ref = inv["inbound_ref"]

        alloc_lines.append(
            {
                "sku": sku,
                "product_name": inv["name"],
                "requested_qty": qty,
                "reserved_from_on_hand_qty": from_floor,
                "allocated_from_inbound_qty": from_inbound,
                "allocated_from_po_qty": deficit_for_po,
                "unit_price_cents": inv["unit_price_cents"],
                "line_total_cents": inv["unit_price_cents"] * qty,
                "inbound_ref": inv["inbound_ref"] if from_inbound > 0 else "NONE",
                "po_code": "PENDING",
                "_supplier_name": inv["supplier_name"],
                "_supp_arrival": inv["supplemental_arrival_display"],
            }
        )
        if deficit_for_po > 0:
            pending_po_specs.append(
                {
                    "sku": sku,
                    "product_name": inv["name"],
                    "deficit_qty": deficit_for_po,
                    "supplier_name": inv["supplier_name"],
                    "estimated_arrival_display": inv["supplemental_arrival_display"],
                }
            )

    has_heavy = any(ln["sku"] in ("POWER-INVERTER", "BATTERY-PACK") for ln in alloc_lines)
    totals = compute_order_totals_cents(alloc_lines, has_heavy_freight=has_heavy)
    needs_manager_po = len(pending_po_specs) > 0
    has_inbound_alloc = any(ln["allocated_from_inbound_qty"] > 0 for ln in alloc_lines)

    status = (
        "PENDING_SUPPLY_APPROVAL"
        if needs_manager_po
        else ("INBOUND_RESERVED" if has_inbound_alloc else "SOFT_RESERVED")
    )
    now = utc_now_iso()
    created_pos: list[dict[str, Any]] = []

    with get_connection(db_path) as conn:
        delivery_code = next_delivery_code(conn)
        token = sign_checkout_token(delivery_code, cfg.CHECKOUT_HMAC_SECRET)

        # Assign PO codes for any uncovered deficits
        po_by_sku: dict[str, str] = {}
        for spec in pending_po_specs:
            po_code = next_po_code(conn)
            po_by_sku[spec["sku"]] = po_code
            created_pos.append({**spec, "po_code": po_code, "delivery_code": delivery_code})

        conn.execute(
            """
            INSERT INTO deliveries (
                delivery_code, contact_id, status, fulfillment_mode,
                scheduled_window, destination_site, inbound_supply_ref,
                subtotal_cents, freight_cents, tax_cents, total_cents,
                checkout_token, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                delivery_code,
                contact["id"],
                status,
                fulfillment_mode,
                scheduled_window,
                destination_site,
                primary_sup_ref,
                totals["subtotal_cents"],
                totals["freight_cents"],
                totals["tax_cents"],
                totals["total_cents"],
                token,
                now,
                now,
            ),
        )

        for ln in alloc_lines:
            assigned_po = po_by_sku.get(ln["sku"], "NONE")
            ln["po_code"] = assigned_po
            ln.pop("_supplier_name", None)
            ln.pop("_supp_arrival", None)

            conn.execute(
                """
                INSERT INTO delivery_lines (
                    id, delivery_code, sku, product_name, requested_qty,
                    reserved_from_on_hand_qty, allocated_from_inbound_qty, allocated_from_po_qty,
                    unit_price_cents, line_total_cents, inbound_ref, po_code
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(),
                    delivery_code,
                    ln["sku"],
                    ln["product_name"],
                    ln["requested_qty"],
                    ln["reserved_from_on_hand_qty"],
                    ln["allocated_from_inbound_qty"],
                    ln["allocated_from_po_qty"],
                    ln["unit_price_cents"],
                    ln["line_total_cents"],
                    ln["inbound_ref"],
                    assigned_po,
                ),
            )
            if ln["reserved_from_on_hand_qty"] > 0:
                conn.execute(
                    "UPDATE inventory_items SET reserved_qty = reserved_qty + ?, updated_at = ? WHERE sku = ?",
                    (ln["reserved_from_on_hand_qty"], now, ln["sku"]),
                )
            if ln["allocated_from_inbound_qty"] > 0:
                conn.execute(
                    "UPDATE inventory_items SET inbound_allocated_qty = inbound_allocated_qty + ?, updated_at = ? WHERE sku = ?",
                    (ln["allocated_from_inbound_qty"], now, ln["sku"]),
                )

        for po in created_pos:
            conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_code, delivery_code, contact_id, sku, product_name,
                    deficit_qty, supplier_name, estimated_arrival_display, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_MANAGER_APPROVAL', ?)
                """,
                (
                    po["po_code"],
                    delivery_code,
                    contact["id"],
                    po["sku"],
                    po["product_name"],
                    po["deficit_qty"],
                    po["supplier_name"],
                    po["estimated_arrival_display"],
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO hitl_requests (id, contact_id, delivery_code, po_code, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    new_id(),
                    contact["id"],
                    delivery_code,
                    po["po_code"],
                    f"Approve Additional Supply Order {po['po_code']} (+{po['deficit_qty']}x {po['sku']} from {po['supplier_name']}) for {delivery_code}",
                    now,
                ),
            )

        new_stage = (
            "INBOUND_SUPPLY_HOLD"
            if status in ("INBOUND_RESERVED", "PENDING_SUPPLY_APPROVAL")
            else "SOFT_RESERVED_DELIVERY"
        )
        new_hitl = "PENDING_HITL" if needs_manager_po else contact["hitl_state"]
        conn.execute(
            """
            UPDATE contacts
            SET pipeline_stage = ?,
                hitl_state = ?,
                order_value_cents = order_value_cents + ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_stage, new_hitl, totals["total_cents"], now, contact["id"]),
        )
        conn.commit()

    checkout_url = f"/checkout/{delivery_code}?token={token}"
    if needs_manager_po:
        status_badge = "PENDING MANAGER SUPPLY APPROVAL"
        email_subject = f"[Apex Supply] Order {delivery_code} Received — Pending Additional Supply Approval ({fmt_usd(totals['total_cents'])})"
    elif status == "INBOUND_RESERVED":
        status_badge = "SCHEDULED RESTOCK RESERVED (AWAITING CARD)"
        email_subject = f"[Apex Supply] Confirm & Pay Delivery {delivery_code} ({fmt_usd(totals['total_cents'])}) — {scheduled_window}"
    else:
        status_badge = "RESERVED (AWAITING CARD)"
        email_subject = f"[Apex Supply] Confirm & Pay Delivery {delivery_code} ({fmt_usd(totals['total_cents'])}) — {scheduled_window}"

    html_email = render_order_confirmation_email_html(
        delivery_code=delivery_code,
        customer_name=contact["full_name"],
        company_name=contact["company_name"],
        status_label=status_badge,
        scheduled_window=scheduled_window,
        lines=alloc_lines,
        subtotal_cents=totals["subtotal_cents"],
        freight_cents=totals["freight_cents"],
        tax_cents=totals["tax_cents"],
        total_cents=totals["total_cents"],
        checkout_url="" if needs_manager_po else checkout_url,
        is_paid=False,
        awaiting_manager_approval=needs_manager_po,
    )
    email_rec = await send_and_record_order_email(
        contact_id=contact["id"],
        delivery_code=delivery_code,
        to_email=contact["email"],
        subject=email_subject,
        html_body=html_email,
        checkout_url="" if needs_manager_po else checkout_url,
        settings=cfg,
        db_path=db_path,
    )

    # Internal GoHighLevel & n8n payloads retain FULL internal ERP visibility (#SUP + #PO + vendor!)
    ghl_orchestrator = DualWriteGHLOrchestrator(
        settings=cfg, db_path=db_path, http_client=ghl_http_client
    )
    items_desc = ", ".join(
        f"{ln['requested_qty']}x {ln['sku']} (floor={ln['reserved_from_on_hand_qty']}, sup_{ln['inbound_ref']}={ln['allocated_from_inbound_qty']}, po_{ln['po_code']}={ln['allocated_from_po_qty']})"
        for ln in alloc_lines
    )
    po_note = (
        "\n• ⚠️ PENDING MANAGER APPROVAL: "
        + ", ".join(f"{p['po_code']} (+{p['deficit_qty']}x {p['sku']} via {p['supplier_name']})" for p in created_pos)
        if created_pos
        else ""
    )
    ghl_note = (
        f"📦 [INTERNAL OPS — DELIVERY {delivery_code} · {status}]\n"
        f"• Window: {scheduled_window}\n"
        f"• ERP Breakdown: {items_desc}{po_note}\n"
        f"• Total (BIGINT): {fmt_usd(totals['total_cents'])} USD\n"
        f"• Card Checkout State: {'LOCKED UNTIL MANAGER PO APPROVAL' if needs_manager_po else checkout_url}"
    )
    extra_tags = [f"dlv-{delivery_code.lower()}"]
    if created_pos:
        extra_tags.append("pending-supply-po")
    crm_sync = await ghl_orchestrator.sync(
        contact["id"],
        note_body=ghl_note,
        extra_tags=extra_tags,
    )

    with get_connection(db_path) as conn:
        ghl_cid = str(
            conn.execute("SELECT ghl_contact_id FROM contacts WHERE id = ?", (contact["id"],)).fetchone()[0]
            or ""
        )

    n8n_ev_type = (
        "ADDITIONAL_SUPPLY_PO_PENDING"
        if needs_manager_po
        else ("INBOUND_SUPPLY_RESERVED" if status == "INBOUND_RESERVED" else "DELIVERY_SOFT_RESERVED")
    )
    n8n_res = await dispatch_n8n_delivery_event(
        contact_id=contact["id"],
        delivery_code=delivery_code,
        customer_email=contact["email"],
        customer_name=contact["full_name"],
        event_type=n8n_ev_type,
        delivery_status=status,
        scheduled_window=scheduled_window,
        inbound_supply_ref=created_pos[0]["po_code"] if created_pos else primary_sup_ref,
        total_amount_cents=totals["total_cents"],
        ghl_contact_id=ghl_cid,
        items=alloc_lines,
        notify_telegram=False,
        settings=cfg,
        db_path=db_path,
        http_client=n8n_http_client,
    )

    broadcaster.emit("delivery_created", {"delivery_code": delivery_code, "status": status})
    return {
        "delivery_code": delivery_code,
        "status": status,
        "scheduled_window": scheduled_window,
        "inbound_supply_ref": primary_sup_ref,
        "purchase_orders": created_pos,
        "awaiting_manager_approval": needs_manager_po,
        "totals": totals,
        "checkout_url": "" if needs_manager_po else checkout_url,
        "email": email_rec,
        "crm_sync": [r.__dict__ for r in crm_sync],
        "n8n_sync": n8n_res,
        "lines": alloc_lines,
    }


async def approve_additional_purchase_order(
    *,
    po_code: str,
    advisor_name: str = "Supply Operations Manager",
    settings: Settings | None = None,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """
    Manager 1-Click Approval of an Additional Supply Order (#PO-XXXXX):
    1. Marks #PO-XXXXX APPROVED and adds the approved supplemental units into `inventory_items`.
    2. If all POs on the linked delivery are approved, unlocks the delivery (`INBOUND_RESERVED`),
       resolves HITL, and automatically emails the unlocked Corporate Card Payment Link to the customer!
    """
    cfg = settings or get_settings()
    code = po_code.strip().upper()
    now = utc_now_iso()

    with get_connection(db_path) as conn:
        po_row = conn.execute("SELECT * FROM purchase_orders WHERE po_code = ?", (code,)).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order {code} not found")
        po = dict(po_row)
        if po["status"] != "PENDING_MANAGER_APPROVAL":
            return {"po_code": code, "status": po["status"], "already_approved": True}

        dlv_code = po["delivery_code"]
        conn.execute(
            "UPDATE purchase_orders SET status = 'APPROVED', approved_by = ?, approved_at = ? WHERE po_code = ?",
            (advisor_name, now, code),
        )
        # Reflect approved supplemental supply order in ERP inbound capacity & allocation
        conn.execute(
            """
            UPDATE inventory_items
            SET inbound_total_qty = inbound_total_qty + ?,
                inbound_allocated_qty = inbound_allocated_qty + ?,
                updated_at = ?
            WHERE sku = ?
            """,
            (po["deficit_qty"], po["deficit_qty"], now, po["sku"]),
        )
        conn.execute(
            "UPDATE hitl_requests SET status = 'APPROVED', resolved_by = ?, resolved_at = ? WHERE po_code = ? AND status = 'PENDING'",
            (advisor_name, now, code),
        )

        rem_pending = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders WHERE delivery_code = ? AND status = 'PENDING_MANAGER_APPROVAL'",
            (dlv_code,),
        ).fetchone()[0]

        dlv_row = conn.execute("SELECT * FROM deliveries WHERE delivery_code = ?", (dlv_code,)).fetchone()
        dlv = dict(dlv_row)
        contact = row_to_contact_dict(
            conn.execute("SELECT * FROM contacts WHERE id = ?", (dlv["contact_id"],)).fetchone()
        )
        lines = [
            dict(r)
            for r in conn.execute("SELECT * FROM delivery_lines WHERE delivery_code = ?", (dlv_code,)).fetchall()
        ]

        unlocked_now = rem_pending == 0
        if unlocked_now:
            conn.execute(
                "UPDATE deliveries SET status = 'INBOUND_RESERVED', updated_at = ? WHERE delivery_code = ?",
                (now, dlv_code),
            )
            conn.execute(
                "UPDATE contacts SET hitl_state = 'AI_AUTONOMOUS', updated_at = ? WHERE id = ?",
                (now, contact["id"]),
            )
        conn.commit()

    checkout_url = f"/checkout/{dlv_code}?token={dlv['checkout_token']}"
    email_rec = None
    if unlocked_now:
        unlocked_html = render_order_confirmation_email_html(
            delivery_code=dlv_code,
            customer_name=contact["full_name"],
            company_name=contact["company_name"],
            status_label="SUPPLY APPROVED · READY FOR CARD PAYMENT",
            scheduled_window=dlv["scheduled_window"],
            lines=lines,
            subtotal_cents=dlv["subtotal_cents"],
            freight_cents=dlv["freight_cents"],
            tax_cents=dlv["tax_cents"],
            total_cents=dlv["total_cents"],
            checkout_url=checkout_url,
            is_paid=False,
            awaiting_manager_approval=False,
        )
        email_rec = await send_and_record_order_email(
            contact_id=contact["id"],
            delivery_code=dlv_code,
            to_email=contact["email"],
            subject=f"[Apex Supply] Supply Approved — Confirm & Pay Delivery {dlv_code} ({fmt_usd(dlv['total_cents'])})",
            html_body=unlocked_html,
            checkout_url=checkout_url,
            settings=cfg,
            db_path=db_path,
        )
        record_message(
            contact_id=contact["id"],
            sender_role="HUMAN_ADVISOR",
            channel="SUPPLY_MANAGER_DESK",
            body=(
                f"✅ **Additional Supply Approved for `{dlv_code}`!** All requested units are now confirmed for "
                f"**{dlv['scheduled_window']}**. We just sent your unlocked corporate card payment link "
                f"(**{fmt_usd(dlv['total_cents'])} USD**) to `{contact['email']}`."
            ),
            meta={"delivery_code": dlv_code, "checkout_url": checkout_url},
            db_path=db_path,
        )

    ghl = DualWriteGHLOrchestrator(settings=cfg, db_path=db_path, http_client=ghl_http_client)
    crm_sync = await ghl.sync(
        contact["id"],
        note_body=(
            f"✅ [MANAGER APPROVED ADDITIONAL SUPPLY {code} FOR {dlv_code}]\n"
            f"• Approved by: {advisor_name} (+{po['deficit_qty']}x {po['sku']} via {po['supplier_name']})\n"
            f"• Card Checkout Link Dispatched to {contact['email']}: {checkout_url}"
        ),
        extra_tags=["supply-po-approved"],
    )
    n8n_res = await dispatch_n8n_delivery_event(
        contact_id=contact["id"],
        delivery_code=dlv_code,
        customer_email=contact["email"],
        customer_name=contact["full_name"],
        event_type="ADDITIONAL_SUPPLY_PO_APPROVED",
        delivery_status="INBOUND_RESERVED",
        scheduled_window=dlv["scheduled_window"],
        inbound_supply_ref=code,
        total_amount_cents=dlv["total_cents"],
        ghl_contact_id=contact.get("ghl_contact_id", ""),
        items=lines,
        notify_telegram=False,
        settings=cfg,
        db_path=db_path,
        http_client=n8n_http_client,
    )
    broadcaster.emit("po_approved", {"po_code": code, "delivery_code": dlv_code})
    return {
        "po_code": code,
        "delivery_code": dlv_code,
        "status": "APPROVED",
        "delivery_status": "INBOUND_RESERVED" if unlocked_now else "PENDING_SUPPLY_APPROVAL",
        "checkout_url": checkout_url if unlocked_now else "",
        "email": email_rec,
        "crm_sync": [r.__dict__ for r in crm_sync],
        "n8n_sync": n8n_res,
    }


async def handle_omnichannel_order_turn(
    *,
    full_name: str,
    company_name: str,
    phone: str,
    email: str,
    message: str,
    channel: str = "WEB_OMNICHANNEL",
    include_audio: bool = False,
    settings: Settings | None = None,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    from app.adapters.voice import synthesize_english_tts_b64

    cfg = settings or get_settings()
    contact = get_or_create_contact(
        full_name=full_name,
        company_name=company_name,
        phone=phone,
        email=email,
        channel_origin=channel,
        db_path=db_path,
    )
    cid = contact["id"]
    record_message(
        contact_id=cid,
        sender_role="BUYER",
        channel=channel,
        body=message,
        db_path=db_path,
    )

    ghl_orchestrator = DualWriteGHLOrchestrator(
        settings=cfg, db_path=db_path, http_client=ghl_http_client
    )

    # Guardrail 1: Human Takeover Lock -> AI stays 100% silent
    if contact["hitl_state"] == "HUMAN_TAKEN_OVER":
        crm_sync = await ghl_orchestrator.sync(
            cid,
            note_body=f"[INBOUND MESSAGE UNDER HUMAN TAKEOVER - AI SILENCED]\nBuyer: {message}",
        )
        return {
            "contact_id": cid,
            "bot_silenced": True,
            "hitl_state": "HUMAN_TAKEN_OVER",
            "guardrail_triggered": "HUMAN_TAKEOVER_LOCK",
            "reply": None,
            "audio_mp3_base64": "",
            "crm_sync": [r.__dict__ for r in crm_sync],
        }

    # Guardrail 2: Unauthorized discount / Net-60 credit override -> Escalate to HITL
    if _DISCOUNT_HITL_RE.search(message or ""):
        hitl_id = new_id()
        reason = f"Buyer requested custom discount/freight waiver or Net-60 terms: '{message[:140]}'"
        with get_connection(db_path) as conn:
            conn.execute(
                "UPDATE contacts SET hitl_state = 'PENDING_HITL', pipeline_stage = 'INBOUND_SUPPLY_HOLD', updated_at = ? WHERE id = ?",
                (utc_now_iso(), cid),
            )
            conn.execute(
                "INSERT INTO hitl_requests (id, contact_id, delivery_code, reason, status, created_at) VALUES (?, ?, '', ?, 'PENDING', ?)",
                (hitl_id, cid, reason, utc_now_iso()),
            )
            conn.commit()
        reply_text = (
            "As an automated order desk, I am not authorized to approve custom discounts, "
            "freight waivers, or Net-60 credit overrides on my own.\n\n"
            "✅ **I have escalated your request to our Commercial Desk Manager** for review."
        )
        record_message(contact_id=cid, sender_role="AI_MARCUS", channel=channel, body=reply_text, db_path=db_path)
        crm_sync = await ghl_orchestrator.sync(cid, note_body=f"⚠️ [HITL ESCALATION] {reason}")
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": "PENDING_HITL",
            "guardrail_triggered": "HITL_COMMERCIAL_OVERRIDE",
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
            "crm_sync": [r.__dict__ for r in crm_sync],
        }

    inv_map = _load_inventory_map(db_path)
    parsed_items = parse_requested_items(message)
    is_confirm = bool(_CONFIRM_ORDER_RE.search(message or ""))
    wants_delay_or_po = bool(_DELAY_OR_ADDITIONAL_RE.search(message or ""))
    wants_split = bool(_SPLIT_DELIVERY_RE.search(message or ""))

    active_items = parsed_items if parsed_items else (contact["draft_cart"] if is_confirm else [])

    if not active_items:
        catalog_lines = "\n".join(
            f"• **{c.name}** (`{c.sku}` — {fmt_usd(c.unit_price_cents)}/{c.unit})"
            for c in SEED_CATALOG[:4]
        )
        reply_text = (
            "Welcome to **Apex Industrial Supply**! Tell me the materials and quantities you need — for example:\n"
            f"{catalog_lines}\n\n"
            "I will check availability and schedule your delivery window right away."
        )
        record_message(contact_id=cid, sender_role="AI_MARCUS", channel=channel, body=reply_text, db_path=db_path)
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": contact["hitl_state"],
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
        }

    # Dynamically classify every requested item across our 3 fulfillment tiers
    in_stock_eval: list[dict[str, Any]] = []
    restock_covered_eval: list[dict[str, Any]] = []
    excess_po_eval: list[dict[str, Any]] = []

    for req in active_items:
        sku = req["sku"]
        qty = int(req["qty"])
        inv = inv_map.get(sku)
        if not inv:
            continue
        avail = int(inv["available_qty"])
        inb_free = int(inv["inbound_free_qty"])
        max_by_restock = avail + inb_free
        entry = {
            "sku": sku,
            "product_name": inv["name"],
            "requested_qty": qty,
            "ready_today_qty": min(qty, avail),
            "max_by_restock_qty": max_by_restock,
            "uncovered_deficit_qty": max(0, qty - max_by_restock),
            "restock_date_display": inv["inbound_arrival_display"],
            "supplemental_date_display": inv["supplemental_arrival_display"],
            "unit_price_cents": inv["unit_price_cents"],
            "line_total_cents": inv["unit_price_cents"] * qty,
        }
        if qty <= avail:
            in_stock_eval.append(entry)
        elif qty <= max_by_restock:
            restock_covered_eval.append(entry)
        else:
            excess_po_eval.append(entry)

    has_any_shortfall = bool(restock_covered_eval or excess_po_eval)

    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE contacts SET draft_cart_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(active_items), utc_now_iso(), cid),
        )
        conn.commit()

    # CASE 1: Customer Inquiry / Stock Check (Strictly confidential — ZERO #SUP codes, vendor names, or batch totals!)
    if not is_confirm or (has_any_shortfall and not (wants_delay_or_po or wants_split)):
        lines_txt: list[str] = []
        for it in in_stock_eval:
            lines_txt.append(
                f"✅ **{it['requested_qty']}x {it['product_name']}**: **Available for Immediate Dispatch** "
                f"({fmt_usd(it['unit_price_cents'])}/ea = **{fmt_usd(it['line_total_cents'])}**)"
            )
        for rs in restock_covered_eval:
            lines_txt.append(
                f"⏳ **{rs['requested_qty']}x {rs['product_name']}**: We have **{rs['ready_today_qty']}** ready for immediate dispatch today, "
                f"and can fulfill **all {rs['requested_qty']} units on `{rs['restock_date_display']}`** once our next scheduled restock arrives."
            )
        for ex in excess_po_eval:
            lines_txt.append(
                f"⚠️ **{ex['requested_qty']}x {ex['product_name']}**: We have **{ex['ready_today_qty']}** ready today, "
                f"and even with our scheduled restock on **`{ex['restock_date_display']}`** we can only cover up to **{ex['max_by_restock_qty']}** units. "
                f"For the remaining **{ex['uncovered_deficit_qty']}** units, I can submit an **additional supply request pending Manager approval** "
                f"(estimated complete delivery **`{ex['supplemental_date_display']}`**)."
            )

        if excess_po_eval:
            ex0 = excess_po_eval[0]
            prompt_next = (
                f"\n\nHow would you like to proceed?\n"
                f"• **Reserve All & Request Additional Supply (Manager Approval)**: Hold your covered units now and submit the remaining **{ex0['uncovered_deficit_qty']}** units for Manager approval (your card payment link is sent once approved).\n"
                f"• Or **Order Covered Quantity First** (up to **{ex0['max_by_restock_qty']}** units for `{ex0['restock_date_display']}`)."
            )
            guardrail = "ADDITIONAL_SUPPLY_PO_ADVISORY"
        elif restock_covered_eval:
            rs0 = restock_covered_eval[0]
            prompt_next = (
                f"\n\nWould you like me to:\n"
                f"• **Delay Delivery to `{rs0['restock_date_display']} · 01:00 PM`** and reserve all requested units now (sending your corporate card confirmation link to `{contact['email']}`)?\n"
                f"• Or **Split the Delivery** (ship the **{rs0['ready_today_qty']}** ready units immediately and schedule the rest for `{rs0['restock_date_display']}`)?"
            )
            guardrail = "SUPPLY_LINE_SHORTFALL_ADVISORY"
        else:
            totals_preview = compute_order_totals_cents(
                in_stock_eval,
                has_heavy_freight=any(x["sku"] in ("POWER-INVERTER", "BATTERY-PACK") for x in in_stock_eval),
            )
            prompt_next = (
                f"\n\nAll requested items are ready for immediate dispatch (Estimated Total with Freight & Tax: **{fmt_usd(totals_preview['total_cents'])} USD**). "
                f"Tell me your preferred **delivery day and time window** so I can reserve your order and email your card payment link."
            )
            guardrail = None

        reply_text = "📋 **Order Availability Summary**:\n" + "\n".join(lines_txt) + prompt_next
        record_message(
            contact_id=cid,
            sender_role="AI_MARCUS",
            channel=channel,
            body=reply_text,
            db_path=db_path,
        )
        crm_sync = await ghl_orchestrator.sync(
            cid,
            note_body=(
                f"🔍 [AVAILABILITY CHECK]\nBuyer: {message}\n"
                f"Immediate: {[x['sku'] for x in in_stock_eval]} | Restock: {[x['sku'] for x in restock_covered_eval]} | Needs Manager PO: {[x['sku'] for x in excess_po_eval]}"
            ),
        )
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": contact["hitl_state"],
            "pipeline_stage": "INQUIRY_STOCK_CHECK",
            "guardrail_triggered": guardrail,
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
            "crm_sync": [r.__dict__ for r in crm_sync],
        }

    # CASE 2: Split Delivery (Immediate ready units + Restock/PO backorder)
    if wants_split and has_any_shortfall:
        imm_reqs: list[dict[str, Any]] = [
            {"sku": it["sku"], "qty": it["requested_qty"]} for it in in_stock_eval
        ]
        back_reqs: list[dict[str, Any]] = []
        for sh in restock_covered_eval + excess_po_eval:
            if sh["ready_today_qty"] > 0:
                imm_reqs.append({"sku": sh["sku"], "qty": sh["ready_today_qty"]})
            rem = sh["requested_qty"] - sh["ready_today_qty"]
            if rem > 0:
                back_reqs.append({"sku": sh["sku"], "qty": rem})

        created_list = []
        if imm_reqs:
            d1 = await create_and_sync_order_allocation(
                contact=contact,
                requested_items=imm_reqs,
                fulfillment_mode="SPLIT_SHIPMENT_PART_1",
                scheduled_window="Thursday, Dec 3 · 09:30 AM",
                cfg=cfg,
                db_path=db_path,
                ghl_http_client=ghl_http_client,
                n8n_http_client=n8n_http_client,
            )
            created_list.append(d1)
        if back_reqs:
            target_win = (
                f"{excess_po_eval[0]['supplemental_date_display']} · 01:00 PM"
                if excess_po_eval
                else f"{restock_covered_eval[0]['restock_date_display']} · 01:00 PM"
            )
            d2 = await create_and_sync_order_allocation(
                contact=contact,
                requested_items=back_reqs,
                fulfillment_mode="SPLIT_SHIPMENT_PART_2",
                scheduled_window=target_win,
                cfg=cfg,
                db_path=db_path,
                ghl_http_client=ghl_http_client,
                n8n_http_client=n8n_http_client,
            )
            created_list.append(d2)

        codes_str = " & ".join(f"`{d['delivery_code']}`" for d in created_list)
        reply_text = (
            f"✅ **Split Delivery Reserved ({codes_str})!**\n\n"
            f"• Ready items are reserved for immediate dispatch (`Thursday, Dec 3 · 09:30 AM`).\n"
            f"• Remaining items are scheduled on your follow-up delivery, and confirmation details are in `{contact['email']}`."
        )
        record_message(contact_id=cid, sender_role="AI_MARCUS", channel=channel, body=reply_text, db_path=db_path)
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": "PENDING_HITL" if excess_po_eval else contact["hitl_state"],
            "pipeline_stage": "INBOUND_SUPPLY_HOLD",
            "deliveries": created_list,
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
        }

    # CASE 3: Single Consolidated Order (Immediate In-Stock OR Scheduled Restock OR Additional Manager Supply PO)
    if excess_po_eval:
        default_win = f"{excess_po_eval[0]['supplemental_date_display']} · 01:00 PM"
        mode = "CONSOLIDATED_WITH_ADDITIONAL_MANAGER_PO"
    elif restock_covered_eval:
        default_win = f"{restock_covered_eval[0]['restock_date_display']} · 01:00 PM"
        mode = "DELAYED_CONSOLIDATED_ON_RESTOCK"
    else:
        default_win = "Thursday, Dec 3 · 09:30 AM"
        mode = "STANDARD_IN_STOCK"

    sched_window = extract_delivery_window(message, default_window=default_win) if not excess_po_eval else default_win

    created = await create_and_sync_order_allocation(
        contact=contact,
        requested_items=active_items,
        fulfillment_mode=mode,
        scheduled_window=sched_window,
        cfg=cfg,
        db_path=db_path,
        ghl_http_client=ghl_http_client,
        n8n_http_client=n8n_http_client,
    )

    if created["awaiting_manager_approval"]:
        deficit_desc = ", ".join(
            f"**{p['deficit_qty']}x {p['product_name']}**" for p in created["purchase_orders"]
        )
        reply_text = (
            f"⏳ **Order `{created['delivery_code']}` Reserved & Additional Supply Submitted for Manager Approval!**\n\n"
            f"• All currently available and scheduled restock units are held under **`{created['delivery_code']}`**.\n"
            f"• An additional supply request for {deficit_desc} is now **pending Manager approval** (target complete delivery: **`{sched_window}`**).\n"
            f"• We sent a confirmation summary to `{contact['email']}` — your **corporate card payment link ({fmt_usd(created['totals']['total_cents'])} USD)** will arrive automatically as soon as our Manager approves."
        )
        stage_out = "INBOUND_SUPPLY_HOLD"
    elif created["status"] == "INBOUND_RESERVED":
        reply_text = (
            f"✅ **Delivery `{created['delivery_code']}` Reserved for `{sched_window}`!**\n\n"
            f"• All requested units are reserved under **`{created['delivery_code']}`** for complete delivery once our restock arrives.\n"
            f"• **Order Confirmation & Card Link Sent to `{contact['email']}`** — Total: **{fmt_usd(created['totals']['total_cents'])} USD**."
        )
        stage_out = "INBOUND_SUPPLY_HOLD"
    else:
        reply_text = (
            f"✅ **Delivery `{created['delivery_code']}` Reserved for `{sched_window}`!**\n\n"
            f"• Your units are soft-reserved under **`{created['delivery_code']}`**.\n"
            f"• **Order Confirmation & Card Link Sent to `{contact['email']}`** — Total: **{fmt_usd(created['totals']['total_cents'])} USD**."
        )
        stage_out = "SOFT_RESERVED_DELIVERY"

    record_message(
        contact_id=cid,
        sender_role="AI_MARCUS",
        channel=channel,
        body=reply_text,
        meta={"delivery_code": created["delivery_code"], "checkout_url": created["checkout_url"]},
        db_path=db_path,
    )
    audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
    return {
        "contact_id": cid,
        "bot_silenced": False,
        "hitl_state": "PENDING_HITL" if created["awaiting_manager_approval"] else contact["hitl_state"],
        "pipeline_stage": stage_out,
        "delivery": created,
        "reply": reply_text,
        "audio_mp3_base64": audio_b64,
    }


async def confirm_card_payment(
    *,
    delivery_code: str,
    card_last4: str = "4242",
    cardholder_name: str = "Juan Ignacio Morales",
    settings: Settings | None = None,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    code = delivery_code.strip().upper()
    now = utc_now_iso()

    with get_connection(db_path) as conn:
        dlv = conn.execute("SELECT * FROM deliveries WHERE delivery_code = ?", (code,)).fetchone()
        if dlv is None:
            raise ValueError(f"Delivery {code} not found")
        if dlv["status"] == "PENDING_SUPPLY_APPROVAL":
            raise ValueError(
                f"Delivery {code} is awaiting Manager approval on its additional supply request before payment."
            )
        dlv_dict = dict(dlv)
        contact_row = conn.execute(
            "SELECT * FROM contacts WHERE id = ?", (dlv_dict["contact_id"],)
        ).fetchone()
        contact = row_to_contact_dict(contact_row)
        lines = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM delivery_lines WHERE delivery_code = ?", (code,)
            ).fetchall()
        ]

        conn.execute(
            """
            UPDATE deliveries
            SET status = 'PAID_CONFIRMED', payment_card_last4 = ?, paid_at = ?, updated_at = ?
            WHERE delivery_code = ?
            """,
            (card_last4[-4:] or "4242", now, now, code),
        )
        conn.execute(
            "UPDATE contacts SET pipeline_stage = 'CARD_PAID_DISPATCHED', updated_at = ? WHERE id = ?",
            (now, contact["id"]),
        )
        conn.commit()

    receipt_html = render_order_confirmation_email_html(
        delivery_code=code,
        customer_name=contact["full_name"],
        company_name=contact["company_name"],
        status_label="PAID & LOCKED FOR DISPATCH",
        scheduled_window=dlv_dict["scheduled_window"],
        lines=lines,
        subtotal_cents=dlv_dict["subtotal_cents"],
        freight_cents=dlv_dict["freight_cents"],
        tax_cents=dlv_dict["tax_cents"],
        total_cents=dlv_dict["total_cents"],
        checkout_url=f"/checkout/{code}",
        is_paid=True,
        card_last4=card_last4[-4:] or "4242",
    )
    await send_and_record_order_email(
        contact_id=contact["id"],
        delivery_code=code,
        to_email=contact["email"],
        subject=f"[Apex Supply] Payment Receipt Confirmed — {code} ({fmt_usd(dlv_dict['total_cents'])})",
        html_body=receipt_html,
        checkout_url=f"/checkout/{code}",
        settings=cfg,
        db_path=db_path,
    )

    record_message(
        contact_id=contact["id"],
        sender_role="AI_MARCUS",
        channel="CARD_CHECKOUT_WEBHOOK",
        body=(
            f"💳 **Card Payment Confirmed for `{code}`** ({cardholder_name} · Visa •••• {card_last4[-4:] or '4242'} · "
            f"**{fmt_usd(dlv_dict['total_cents'])} USD**). Your reservation is locked for dispatch (`{dlv_dict['scheduled_window']}`) "
            f"and your paid receipt is in `{contact['email']}`."
        ),
        meta={"delivery_code": code, "paid_cents": dlv_dict["total_cents"]},
        db_path=db_path,
    )

    ghl_orchestrator = DualWriteGHLOrchestrator(
        settings=cfg, db_path=db_path, http_client=ghl_http_client
    )
    crm_sync = await ghl_orchestrator.sync(
        contact["id"],
        note_body=(
            f"💳 [CARD PAYMENT CONFIRMED — {code}]\n"
            f"• Cardholder: {cardholder_name} (•••• {card_last4[-4:] or '4242'})\n"
            f"• Amount Settled: {fmt_usd(dlv_dict['total_cents'])} USD\n"
            f"• Scheduled Dispatch: {dlv_dict['scheduled_window']}"
        ),
        extra_tags=["card-paid", f"paid-{code.lower()}"],
    )

    n8n_res = await dispatch_n8n_delivery_event(
        contact_id=contact["id"],
        delivery_code=code,
        customer_email=contact["email"],
        customer_name=contact["full_name"],
        event_type="CARD_PAYMENT_CONFIRMED",
        delivery_status="PAID_CONFIRMED",
        scheduled_window=dlv_dict["scheduled_window"],
        inbound_supply_ref=dlv_dict["inbound_supply_ref"],
        total_amount_cents=dlv_dict["total_cents"],
        ghl_contact_id=contact.get("ghl_contact_id", ""),
        items=lines,
        notify_telegram=cfg.N8N_NOTIFY_TELEGRAM_ON_PAY,
        settings=cfg,
        db_path=db_path,
        http_client=n8n_http_client,
    )

    broadcaster.emit("delivery_paid", {"delivery_code": code})
    return {
        "delivery_code": code,
        "status": "PAID_CONFIRMED",
        "total_usd": round(dlv_dict["total_cents"] / 100, 2),
        "crm_sync": [r.__dict__ for r in crm_sync],
        "n8n_sync": n8n_res,
    }


async def dispatch_delivery_truck(
    *,
    delivery_code: str,
    settings: Settings | None = None,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Physically deducts On-Hand stock and clears Soft-Reserve when the truck leaves the warehouse."""
    cfg = settings or get_settings()
    code = delivery_code.strip().upper()
    now = utc_now_iso()

    with get_connection(db_path) as conn:
        dlv = conn.execute("SELECT * FROM deliveries WHERE delivery_code = ?", (code,)).fetchone()
        if dlv is None:
            raise ValueError(f"Delivery {code} not found")
        if dlv["status"] == "PENDING_SUPPLY_APPROVAL":
            raise ValueError(f"Cannot dispatch {code} while Additional Supply Order awaits Manager approval.")
        if dlv["status"] == "DISPATCHED":
            return {"delivery_code": code, "status": "DISPATCHED", "already_dispatched": True}
        dlv_dict = dict(dlv)
        contact = row_to_contact_dict(
            conn.execute("SELECT * FROM contacts WHERE id = ?", (dlv_dict["contact_id"],)).fetchone()
        )
        lines = [
            dict(r)
            for r in conn.execute("SELECT * FROM delivery_lines WHERE delivery_code = ?", (code,)).fetchall()
        ]

        for ln in lines:
            res_q = int(ln["reserved_from_on_hand_qty"])
            inb_q = int(ln["allocated_from_inbound_qty"]) + int(ln.get("allocated_from_po_qty") or 0)
            if res_q > 0:
                conn.execute(
                    """
                    UPDATE inventory_items
                    SET on_hand_qty = MAX(0, on_hand_qty - ?),
                        reserved_qty = MAX(0, reserved_qty - ?),
                        updated_at = ?
                    WHERE sku = ?
                    """,
                    (res_q, res_q, now, ln["sku"]),
                )
            if inb_q > 0:
                conn.execute(
                    """
                    UPDATE inventory_items
                    SET inbound_total_qty = MAX(0, inbound_total_qty - ?),
                        inbound_allocated_qty = MAX(0, inbound_allocated_qty - ?),
                        updated_at = ?
                    WHERE sku = ?
                    """,
                    (inb_q, inb_q, now, ln["sku"]),
                )

        conn.execute(
            "UPDATE purchase_orders SET status = 'DISPATCHED' WHERE delivery_code = ? AND status = 'APPROVED'",
            (code,),
        )
        conn.execute(
            "UPDATE deliveries SET status = 'DISPATCHED', dispatched_at = ?, updated_at = ? WHERE delivery_code = ?",
            (now, now, code),
        )
        conn.commit()

    ghl_orchestrator = DualWriteGHLOrchestrator(
        settings=cfg, db_path=db_path, http_client=ghl_http_client
    )
    crm_sync = await ghl_orchestrator.sync(
        contact["id"],
        note_body=f"🚚 [TRUCK DISPATCHED — {code}] Physical warehouse On-Hand decremented and reservation released.",
        extra_tags=["dispatched"],
    )
    n8n_res = await dispatch_n8n_delivery_event(
        contact_id=contact["id"],
        delivery_code=code,
        customer_email=contact["email"],
        customer_name=contact["full_name"],
        event_type="TRUCK_DISPATCHED",
        delivery_status="DISPATCHED",
        scheduled_window=dlv_dict["scheduled_window"],
        inbound_supply_ref=dlv_dict["inbound_supply_ref"],
        total_amount_cents=dlv_dict["total_cents"],
        ghl_contact_id=contact.get("ghl_contact_id", ""),
        items=lines,
        notify_telegram=False,
        settings=cfg,
        db_path=db_path,
        http_client=n8n_http_client,
    )
    broadcaster.emit("delivery_dispatched", {"delivery_code": code})
    return {
        "delivery_code": code,
        "status": "DISPATCHED",
        "crm_sync": [r.__dict__ for r in crm_sync],
        "n8n_sync": n8n_res,
    }


async def resolve_hitl_action(
    *,
    contact_id: str,
    action: str,
    advisor_name: str = "Commercial Desk Manager",
    custom_message: str = "",
    settings: Settings | None = None,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    now = utc_now_iso()

    # If approving HITL on a contact that has pending Additional Supply POs, approve them cleanly too!
    if action == "APPROVE_OVERRIDE":
        with get_connection(db_path) as conn:
            pending_pos = [
                r["po_code"]
                for r in conn.execute(
                    "SELECT po_code FROM purchase_orders WHERE contact_id = ? AND status = 'PENDING_MANAGER_APPROVAL'",
                    (contact_id,),
                ).fetchall()
            ]
        if pending_pos:
            for pcode in pending_pos:
                await approve_additional_purchase_order(
                    po_code=pcode,
                    advisor_name=advisor_name,
                    settings=cfg,
                    db_path=db_path,
                    ghl_http_client=ghl_http_client,
                )
            with get_connection(db_path) as conn:
                updated = row_to_contact_dict(
                    conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
                )
            return {"contact": updated, "action": action, "approved_pos": pending_pos}

    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if row is None:
            raise ValueError(f"Contact {contact_id} not found")
        contact = row_to_contact_dict(row)

        if action == "APPROVE_OVERRIDE":
            conn.execute(
                "UPDATE hitl_requests SET status = 'APPROVED', resolved_by = ?, resolved_at = ? WHERE contact_id = ? AND status = 'PENDING'",
                (advisor_name, now, contact_id),
            )
            conn.execute(
                "UPDATE contacts SET hitl_state = 'AI_AUTONOMOUS', updated_at = ? WHERE id = ?",
                (now, contact_id),
            )
            conn.commit()
            msg = custom_message.strip() or (
                f"✅ **Commercial Override Approved by {advisor_name}**: Freight waiver applied on commercial orders. "
                f"You can proceed with scheduling your delivery window."
            )
            record_message(contact_id=contact_id, sender_role="HUMAN_ADVISOR", channel="HITL_DESK", body=msg, db_path=db_path)
            note = f"✅ [HITL OVERRIDE APPROVED BY {advisor_name}] {msg}"
        elif action == "TAKE_OVER":
            conn.execute(
                "UPDATE contacts SET hitl_state = 'HUMAN_TAKEN_OVER', updated_at = ? WHERE id = ?",
                (now, contact_id),
            )
            conn.commit()
            note = f"✋ [HUMAN TAKEOVER LOCKED BY {advisor_name}] AI silenced on this account."
        elif action == "SEND_HUMAN_REPLY":
            conn.execute(
                "UPDATE contacts SET hitl_state = 'HUMAN_TAKEN_OVER', updated_at = ? WHERE id = ?",
                (now, contact_id),
            )
            conn.commit()
            body = custom_message.strip() or f"Hi {contact['full_name']}, {advisor_name} stepping in directly from the Reno dispatch desk."
            record_message(contact_id=contact_id, sender_role="HUMAN_ADVISOR", channel="GHL_HUMAN_DESK", body=body, db_path=db_path)
            note = f"💬 [HUMAN DESK REPLY — {advisor_name}] {body}"
        elif action == "RELEASE_TO_AI":
            conn.execute(
                "UPDATE contacts SET hitl_state = 'AI_AUTONOMOUS', updated_at = ? WHERE id = ?",
                (now, contact_id),
            )
            conn.commit()
            note = f"🤖 [RELEASED TO AI SOFIA BY {advisor_name}]"
        else:
            raise ValueError(f"Unsupported HITL action: {action}")

    ghl = DualWriteGHLOrchestrator(settings=cfg, db_path=db_path, http_client=ghl_http_client)
    crm_sync = await ghl.sync(contact_id, note_body=note)
    with get_connection(db_path) as conn:
        updated = row_to_contact_dict(
            conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        )
    broadcaster.emit("hitl_updated", {"contact_id": contact_id, "action": action})
    return {"contact": updated, "action": action, "crm_sync": [r.__dict__ for r in crm_sync]}
