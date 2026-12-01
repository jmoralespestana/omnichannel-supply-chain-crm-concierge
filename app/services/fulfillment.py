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
from app.adapters.voice import synthesize_english_tts_b64
from app.config import Settings, get_settings
from app.db import (
    get_connection,
    new_id,
    next_delivery_code,
    row_to_contact_dict,
    row_to_inventory_dict,
    utc_now_iso,
)
from app.domain import SEED_CATALOG, compute_order_totals_cents
from app.events import broadcaster

_SPEC_NOISE_RE = re.compile(
    r"\b(?:6\s*ft|200\s*a|300\s*ft|3/4(?:-in)?|5-ton|5\s+ton|r-?19)\b",
    re.IGNORECASE,
)

_CONFIRM_ORDER_RE = re.compile(
    r"\b(?:build\s+(?:the\s+|that\s+)?order|place\s+(?:the\s+)?order|schedule\s+(?:the\s+)?delivery|"
    r"deliver\s+(?:it\s+|them\s+)?(?:on|for|tomorrow|thursday|friday|monday|tuesday|wednesday)|"
    r"ship\s+(?:it\s+|them\s+)?(?:on|for|tomorrow)|lock\s+in|reserve\s+(?:all|them|the|this|my)|"
    r"delay\s+(?:the\s+|consolidated\s+)?(?:order|delivery|hvac)?|split\s+(?:the\s+)?(?:order|delivery|shipment))\b",
    re.IGNORECASE,
)
_DELAY_CONSOLIDATED_RE = re.compile(
    r"\b(?:delay|wait\s+until|consolidate|consolidated|all\s+together|post-supply|dec\s*5|friday)\b",
    re.IGNORECASE,
)
_SPLIT_DELIVERY_RE = re.compile(
    r"\b(?:split|two\s+deliveries|partial\s+now|ship\s+available\s+now)\b",
    re.IGNORECASE,
)
_DISCOUNT_HITL_RE = re.compile(
    r"\b(?:discount|15%\s*off|20%\s*off|waive\s+freight|free\s+freight|net-?60|credit\s+override|special\s+pricing)\b",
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


def parse_requested_items(text: str) -> list[dict[str, Any]]:
    """Extracts 1..N catalog SKUs + quantities from natural multi-item buyer text."""
    cleaned = _SPEC_NOISE_RE.sub(" ", text or "")
    lowered = cleaned.lower()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    sku_patterns = [
        ("CEDAR-6FT", r"(\d{1,4})\s*(?:x\s*|of\s+(?:the\s+)?)?(?:western\s+red\s+)?(?:cedar|fence\s+panels?|cedar\s+panels?)"),
        ("BRKR-200A", r"(\d{1,4})\s*(?:x\s*|of\s+(?:the\s+)?)?(?:commercial\s+)?(?:main\s+)?(?:breaker\s+panels?|breakers?|electrical\s+panels?|brkr)"),
        ("PEX-COIL-300", r"(\d{1,4})\s*(?:x\s*|of\s+(?:the\s+)?)?(?:pex(?:-a)?\s*(?:supply\s+)?(?:pipe\s+)?coils?|plumbing\s+coils?|pex)"),
        ("HVAC-RTU-5T", r"(\d{1,4})\s*(?:x\s*|of\s+(?:the\s+)?)?(?:commercial\s+)?(?:rooftop\s+)?(?:hvac(?:\s+units?)?|rtu\s+units?|rooftop\s+units?)"),
        ("THERM-PRO", r"(\d{1,4})\s*(?:x\s*|of\s+(?:the\s+)?)?(?:smart\s+)?(?:bacnet\s+)?(?:commercial\s+)?thermostats?"),
    ]

    for sku, pat in sku_patterns:
        m = re.search(pat, lowered, re.IGNORECASE)
        if m:
            qty = max(1, int(m.group(1)))
            found.append({"sku": sku, "qty": qty})
            seen.add(sku)

    # Fallback: keyword mention without explicit prefix number -> default qty 1 unless "all X"
    if not found:
        for cat in SEED_CATALOG:
            if cat.sku not in seen and any(kw in lowered for kw in cat.keywords):
                num_m = re.search(r"\b(\d{1,4})\b", lowered)
                qty = max(1, int(num_m.group(1))) if num_m else 1
                found.append({"sku": cat.sku, "qty": qty})
                seen.add(cat.sku)

    return found


def extract_delivery_window(text: str, default_window: str = "Thu, Dec 3 · 09:30 AM") -> str:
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
                full_name.strip() or "Juan Morales (Contractor Buyer)",
                company_name.strip() or "Morales Build & Mechanical LLC",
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


async def _create_and_sync_delivery(
    *,
    contact: dict[str, Any],
    alloc_lines: list[dict[str, Any]],
    status: str,
    fulfillment_mode: str,
    scheduled_window: str,
    destination_site: str,
    inbound_supply_ref: str,
    cfg: Settings,
    db_path: str | None = None,
    ghl_http_client: httpx.AsyncClient | None = None,
    n8n_http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    has_hvac = any(ln["sku"] == "HVAC-RTU-5T" for ln in alloc_lines)
    totals = compute_order_totals_cents(alloc_lines, has_heavy_hvac=has_hvac)
    now = utc_now_iso()

    with get_connection(db_path) as conn:
        delivery_code = next_delivery_code(conn)
        token = sign_checkout_token(delivery_code, cfg.CHECKOUT_HMAC_SECRET)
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
                inbound_supply_ref or "NONE",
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
            conn.execute(
                """
                INSERT INTO delivery_lines (
                    id, delivery_code, sku, product_name, requested_qty,
                    reserved_from_on_hand_qty, allocated_from_inbound_qty,
                    unit_price_cents, line_total_cents, inbound_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(),
                    delivery_code,
                    ln["sku"],
                    ln["product_name"],
                    ln["requested_qty"],
                    ln["reserved_from_on_hand_qty"],
                    ln["allocated_from_inbound_qty"],
                    ln["unit_price_cents"],
                    ln["line_total_cents"],
                    ln["inbound_ref"],
                ),
            )
            # Soft-reserve from floor WITHOUT deducting physical on_hand_qty!
            if ln["reserved_from_on_hand_qty"] > 0:
                conn.execute(
                    "UPDATE inventory_items SET reserved_qty = reserved_qty + ?, updated_at = ? WHERE sku = ?",
                    (ln["reserved_from_on_hand_qty"], now, ln["sku"]),
                )
            # Allocate shortfall against Inbound Supply Shipment (#SUP-XXXX)!
            if ln["allocated_from_inbound_qty"] > 0:
                conn.execute(
                    "UPDATE inventory_items SET inbound_allocated_qty = inbound_allocated_qty + ?, updated_at = ? WHERE sku = ?",
                    (ln["allocated_from_inbound_qty"], now, ln["sku"]),
                )

        new_stage = (
            "INBOUND_SUPPLY_HOLD"
            if status == "INBOUND_RESERVED"
            else "SOFT_RESERVED_DELIVERY"
        )
        conn.execute(
            """
            UPDATE contacts
            SET pipeline_stage = ?,
                order_value_cents = order_value_cents + ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_stage, totals["total_cents"], now, contact["id"]),
        )
        conn.commit()

    checkout_url = f"/checkout/{delivery_code}?token={token}"
    status_badge = (
        f"INBOUND SUPPLY HOLD (#{inbound_supply_ref})"
        if status == "INBOUND_RESERVED"
        else "SOFT-RESERVED (AWAITING CARD)"
    )
    html_email = render_order_confirmation_email_html(
        delivery_code=delivery_code,
        customer_name=contact["full_name"],
        company_name=contact["company_name"],
        status_label=status_badge,
        scheduled_window=scheduled_window,
        inbound_supply_ref=inbound_supply_ref,
        lines=alloc_lines,
        subtotal_cents=totals["subtotal_cents"],
        freight_cents=totals["freight_cents"],
        tax_cents=totals["tax_cents"],
        total_cents=totals["total_cents"],
        checkout_url=checkout_url,
        is_paid=False,
    )
    email_rec = await send_and_record_order_email(
        contact_id=contact["id"],
        delivery_code=delivery_code,
        to_email=contact["email"],
        subject=f"[Apex Supply] Confirm & Pay Delivery {delivery_code} ({fmt_usd(totals['total_cents'])}) — {scheduled_window}",
        html_body=html_email,
        checkout_url=checkout_url,
        settings=cfg,
        db_path=db_path,
    )

    ghl_orchestrator = DualWriteGHLOrchestrator(
        settings=cfg, db_path=db_path, http_client=ghl_http_client
    )
    items_desc = ", ".join(
        f"{ln['requested_qty']}x {ln['sku']} (floor_res={ln['reserved_from_on_hand_qty']}, inbound_alloc={ln['allocated_from_inbound_qty']})"
        for ln in alloc_lines
    )
    ghl_note = (
        f"📦 [DELIVERY {delivery_code} — {status}]\n"
        f"• Window: {scheduled_window}\n"
        f"• Items: {items_desc}\n"
        f"• Total (BIGINT): {fmt_usd(totals['total_cents'])} USD\n"
        f"• Card Checkout Dispatched to {contact['email']}: {checkout_url}"
    )
    crm_sync = await ghl_orchestrator.sync(
        contact["id"],
        note_body=ghl_note,
        extra_tags=[f"dlv-{delivery_code.lower()}"],
    )

    with get_connection(db_path) as conn:
        ghl_cid = str(
            conn.execute("SELECT ghl_contact_id FROM contacts WHERE id = ?", (contact["id"],)).fetchone()[0]
            or ""
        )

    n8n_ev_type = (
        "INBOUND_SUPPLY_RESERVED"
        if status == "INBOUND_RESERVED"
        else "DELIVERY_SOFT_RESERVED"
    )
    n8n_res = await dispatch_n8n_delivery_event(
        contact_id=contact["id"],
        delivery_code=delivery_code,
        customer_email=contact["email"],
        customer_name=contact["full_name"],
        event_type=n8n_ev_type,
        delivery_status=status,
        scheduled_window=scheduled_window,
        inbound_supply_ref=inbound_supply_ref,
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
        "inbound_supply_ref": inbound_supply_ref,
        "totals": totals,
        "checkout_url": checkout_url,
        "email": email_rec,
        "crm_sync": [r.__dict__ for r in crm_sync],
        "n8n_sync": n8n_res,
        "lines": alloc_lines,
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
            "As an automated supply-chain desk, I am hard-blocked from approving custom discounts, "
            "freight waivers, or Net-60 credit overrides on my own.\n\n"
            "✅ **I have escalated your request directly to our Commercial Desk Manager (HITL)** in the Ops Cockpit. "
            "Once approved or taken over by an estimator, you will see confirmation right here."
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
    wants_delay = bool(_DELAY_CONSOLIDATED_RE.search(message or ""))
    wants_split = bool(_SPLIT_DELIVERY_RE.search(message or ""))

    # Use draft_cart if customer is confirming a previously discussed quote ("Schedule that order for Thursday at 9:30 AM")
    active_items = parsed_items if parsed_items else (contact["draft_cart"] if is_confirm else [])

    if not active_items:
        reply_text = (
            "Welcome to **Apex Industrial Supply**! Tell me the SKUs and quantities you need for your jobsite — for example:\n"
            "• `50x` **6ft Western Red Cedar Fence Panels** (`CEDAR-6FT` — $68.50/ea)\n"
            "• `15x` **200A Commercial Main Breaker Panels** (`BRKR-200A` — $285.00/ea)\n"
            "• `10x` **5-Ton Commercial Rooftop HVAC Units** (`HVAC-RTU-5T` — $4,850.00/ea)\n\n"
            "I will check live warehouse availability and incoming factory supply lines in real time."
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

    # Evaluate every requested item against live 4-bucket ERP inventory
    in_stock_eval: list[dict[str, Any]] = []
    shortfall_eval: list[dict[str, Any]] = []
    for req in active_items:
        sku = req["sku"]
        qty = int(req["qty"])
        inv = inv_map.get(sku)
        if not inv:
            continue
        avail = inv["available_qty"]
        shortfall = max(0, qty - avail)
        entry = {
            "sku": sku,
            "product_name": inv["name"],
            "requested_qty": qty,
            "on_hand_qty": inv["on_hand_qty"],
            "currently_reserved_qty": inv["reserved_qty"],
            "available_qty": avail,
            "shortfall_qty": shortfall,
            "unit_price_cents": inv["unit_price_cents"],
            "line_total_cents": inv["unit_price_cents"] * qty,
            "inbound_ref": inv["inbound_ref"],
            "inbound_free_qty": inv["inbound_free_qty"],
            "inbound_arrival_display": inv["inbound_arrival_display"],
            "supplier_name": inv["supplier_name"],
        }
        if shortfall == 0:
            in_stock_eval.append(entry)
        else:
            shortfall_eval.append(entry)

    # Save current cart on contact for seamless multi-turn follow-up
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE contacts SET draft_cart_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(active_items), utc_now_iso(), cid),
        )
        conn.commit()

    # CASE 1: Inquiry / Stock Check (or trying to schedule immediate delivery when there's an unresolved shortfall!)
    if not is_confirm or (shortfall_eval and not (wants_delay or wants_split)):
        lines_txt: list[str] = []
        for it in in_stock_eval:
            lines_txt.append(
                f"✅ **{it['requested_qty']}x {it['product_name']} (`{it['sku']}`)**: **In Stock** — "
                f"`{it['on_hand_qty']}` physical on-hand (`{it['currently_reserved_qty']}` reserved, **`{it['available_qty']}` available**) "
                f"@ {fmt_usd(it['unit_price_cents'])}/ea = **{fmt_usd(it['line_total_cents'])}**"
            )
        for sh in shortfall_eval:
            can_cover_inbound = sh["inbound_free_qty"] >= sh["shortfall_qty"]
            inbound_msg = (
                f"Inbound Supply **`#{sh['inbound_ref']}`** from *{sh['supplier_name']}* arrives **{sh['inbound_arrival_display']}** "
                f"with **`+{sh['inbound_free_qty']}` unallocated units** — which covers your missing **{sh['shortfall_qty']}** units completely!"
                if can_cover_inbound
                else f"Inbound `#${sh['inbound_ref']}` only has `{sh['inbound_free_qty']}` unallocated units; requires custom factory PO."
            )
            lines_txt.append(
                f"⚠️ **{sh['requested_qty']}x {sh['product_name']} (`{sh['sku']}`)**: **Insufficient Immediate Stock** — "
                f"only **`{sh['available_qty']}` available** on floor today (short by **`{sh['shortfall_qty']}`** units). "
                f"🚚 **Supply-Line Check**: {inbound_msg}"
            )

        if shortfall_eval and in_stock_eval:
            sh0 = shortfall_eval[0]
            prompt_next = (
                f"\n\nHow would you like to structure delivery?\n"
                f"1. **Schedule Immediate In-Stock Delivery** for the available items (`{', '.join(x['sku'] for x in in_stock_eval)}`) on your preferred date/time, **AND** handle `{sh0['sku']}` separately.\n"
                f"2. **Delay Consolidated Delivery to `Fri, Dec 5 at 01:00 PM`** (right after `#{sh0['inbound_ref']}` lands at 08:00 AM) and **soft-reserve all items + inbound supply now**.\n"
                f"3. **Split into 2 Deliveries** (ship floor stock immediately + reserve the shortfall on `#{sh0['inbound_ref']}`)."
            )
        elif shortfall_eval:
            sh0 = shortfall_eval[0]
            prompt_next = (
                f"\n\nBecause we only have **{sh0['available_qty']}** units on the floor today, we cannot ship all **{sh0['requested_qty']}** units immediately. Would you like me to:\n"
                f"• **Delay Delivery to `Fri, Dec 5 at 01:00 PM`** (after `#{sh0['inbound_ref']}` arrives) and **reserve all {sh0['requested_qty']} units** ({sh0['available_qty']} from floor + {sh0['shortfall_qty']} on `#{sh0['inbound_ref']}`), sending the card confirmation link to `{contact['email']}`?\n"
                f"• Or **Split the Delivery** ({sh0['available_qty']} shipped immediately + {sh0['shortfall_qty']} reserved on `#{sh0['inbound_ref']}`)?"
            )
        else:
            totals_preview = compute_order_totals_cents(
                in_stock_eval, has_heavy_hvac=any(x["sku"] == "HVAC-RTU-5T" for x in in_stock_eval)
            )
            prompt_next = (
                f"\n\nAll requested items are available right now (Estimated Total with Freight & Tax: **{fmt_usd(totals_preview['total_cents'])} USD**). "
                f"Tell me the **day and time window** to build your delivery (e.g., *\"Build the order to deliver Thursday Dec 3 at 09:30 AM\"*) — I'll soft-reserve the units under a Delivery `#DLV-XXXXX` and email your card confirmation link."
            )

        reply_text = "📋 **Live ERP Inventory & Supply-Line Check**:\n" + "\n".join(lines_txt) + prompt_next
        record_message(
            contact_id=cid,
            sender_role="AI_MARCUS",
            channel=channel,
            body=reply_text,
            meta={"in_stock": in_stock_eval, "shortfall": shortfall_eval},
            db_path=db_path,
        )
        crm_sync = await ghl_orchestrator.sync(
            cid,
            note_body=f"🔍 [LIVE STOCK & SUPPLY CHECK]\nInquiry: {message}\nIn-stock SKUs: {[x['sku'] for x in in_stock_eval]} | Shortfall SKUs: {[x['sku'] for x in shortfall_eval]}",
        )
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": contact["hitl_state"],
            "pipeline_stage": "INQUIRY_STOCK_CHECK",
            "guardrail_triggered": "SUPPLY_LINE_SHORTFALL_ADVISORY" if shortfall_eval else None,
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
            "crm_sync": [r.__dict__ for r in crm_sync],
        }

    # CASE 2: Confirmed In-Stock Delivery -> Soft-Reserve (#DLV-XXXXX) WITHOUT deducting physical On-Hand!
    if not shortfall_eval:
        sched_window = extract_delivery_window(message, default_window="Thu, Dec 3 · 09:30 AM")
        alloc_lines = [
            {
                "sku": it["sku"],
                "product_name": it["product_name"],
                "requested_qty": it["requested_qty"],
                "reserved_from_on_hand_qty": it["requested_qty"],
                "allocated_from_inbound_qty": 0,
                "unit_price_cents": it["unit_price_cents"],
                "line_total_cents": it["line_total_cents"],
                "inbound_ref": "NONE",
            }
            for it in in_stock_eval
        ]
        created = await _create_and_sync_delivery(
            contact=contact,
            alloc_lines=alloc_lines,
            status="SOFT_RESERVED",
            fulfillment_mode="STANDARD_IN_STOCK",
            scheduled_window=sched_window,
            destination_site="Reno Commercial Jobsite",
            inbound_supply_ref="NONE",
            cfg=cfg,
            db_path=db_path,
            ghl_http_client=ghl_http_client,
            n8n_http_client=n8n_http_client,
        )
        updated_inv = _load_inventory_map(db_path)
        res_summary = "\n".join(
            f"• **{ln['sku']}**: Physical On-Hand stays **`{updated_inv[ln['sku']]['on_hand_qty']}`** | "
            f"Reserved: **`{updated_inv[ln['sku']]['reserved_qty']}`** (incl. `{ln['reserved_from_on_hand_qty']}` in `{created['delivery_code']}`) | "
            f"Remaining Available: **`{updated_inv[ln['sku']]['available_qty']}`**"
            for ln in alloc_lines
        )
        reply_text = (
            f"✅ **Delivery `{created['delivery_code']}` Built & Soft-Reserved for `{sched_window}`!**\n\n"
            f"📦 **ERP Reservation State (Physical Stock Untouched Until Dispatch)**:\n{res_summary}\n\n"
            f"📧 **Confirmation & Card Checkout Sent to `{contact['email']}`**:\n"
            f"• Total (Exact BIGINT): **{fmt_usd(created['totals']['total_cents'])} USD** (Subtotal {fmt_usd(created['totals']['subtotal_cents'])} + Freight {fmt_usd(created['totals']['freight_cents'])} + Tax {fmt_usd(created['totals']['tax_cents'])})\n"
            f"• Open the **📧 Customer Inbox** button above (or click `{created['checkout_url']}`) to confirm by card."
        )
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
            "hitl_state": contact["hitl_state"],
            "pipeline_stage": "SOFT_RESERVED_DELIVERY",
            "delivery": created,
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
        }

    # CASE 3: Confirmed Supply-Line Reservation (Delayed Consolidated OR Split Shipment!)
    if wants_split:
        immediate_lines: list[dict[str, Any]] = []
        backorder_lines: list[dict[str, Any]] = []
        primary_sup_ref = shortfall_eval[0]["inbound_ref"]
        for it in in_stock_eval:
            immediate_lines.append(
                {
                    "sku": it["sku"],
                    "product_name": it["product_name"],
                    "requested_qty": it["requested_qty"],
                    "reserved_from_on_hand_qty": it["requested_qty"],
                    "allocated_from_inbound_qty": 0,
                    "unit_price_cents": it["unit_price_cents"],
                    "line_total_cents": it["line_total_cents"],
                    "inbound_ref": "NONE",
                }
            )
        for sh in shortfall_eval:
            if sh["available_qty"] > 0:
                immediate_lines.append(
                    {
                        "sku": sh["sku"],
                        "product_name": sh["product_name"],
                        "requested_qty": sh["available_qty"],
                        "reserved_from_on_hand_qty": sh["available_qty"],
                        "allocated_from_inbound_qty": 0,
                        "unit_price_cents": sh["unit_price_cents"],
                        "line_total_cents": sh["unit_price_cents"] * sh["available_qty"],
                        "inbound_ref": "NONE",
                    }
                )
            backorder_lines.append(
                {
                    "sku": sh["sku"],
                    "product_name": sh["product_name"],
                    "requested_qty": sh["shortfall_qty"],
                    "reserved_from_on_hand_qty": 0,
                    "allocated_from_inbound_qty": sh["shortfall_qty"],
                    "unit_price_cents": sh["unit_price_cents"],
                    "line_total_cents": sh["unit_price_cents"] * sh["shortfall_qty"],
                    "inbound_ref": sh["inbound_ref"],
                }
            )

        created_list = []
        if immediate_lines:
            d1 = await _create_and_sync_delivery(
                contact=contact,
                alloc_lines=immediate_lines,
                status="SOFT_RESERVED",
                fulfillment_mode="SPLIT_SHIPMENT_PART_1",
                scheduled_window="Thu, Dec 3 · 09:30 AM (Immediate Floor Stock)",
                destination_site="Reno Commercial Jobsite",
                inbound_supply_ref="NONE",
                cfg=cfg,
                db_path=db_path,
                ghl_http_client=ghl_http_client,
                n8n_http_client=n8n_http_client,
            )
            created_list.append(d1)
        d2 = await _create_and_sync_delivery(
            contact=contact,
            alloc_lines=backorder_lines,
            status="INBOUND_RESERVED",
            fulfillment_mode="SPLIT_SHIPMENT_PART_2_SUPPLY",
            scheduled_window=f"Fri, Dec 5 · 01:00 PM (Post-#{primary_sup_ref} Arrival)",
            destination_site="Reno Commercial Jobsite",
            inbound_supply_ref=primary_sup_ref,
            cfg=cfg,
            db_path=db_path,
            ghl_http_client=ghl_http_client,
            n8n_http_client=n8n_http_client,
        )
        created_list.append(d2)
        codes_str = " & ".join(f"`{d['delivery_code']}`" for d in created_list)
        reply_text = (
            f"✅ **Split Delivery Scheduled & Reserved ({codes_str})!**\n\n"
            f"• Floor-available units are soft-reserved for immediate Thursday dispatch.\n"
            f"• Shortfall units are hard-allocated against Inbound Supply **`#{primary_sup_ref}`** for **Fri, Dec 5 · 01:00 PM**.\n"
            f"• Confirmation & Card Checkout emails have been dispatched to `{contact['email']}` (check **📧 Customer Inbox** above)."
        )
        record_message(contact_id=cid, sender_role="AI_MARCUS", channel=channel, body=reply_text, db_path=db_path)
        audio_b64 = await synthesize_english_tts_b64(reply_text, cfg) if include_audio else ""
        return {
            "contact_id": cid,
            "bot_silenced": False,
            "hitl_state": contact["hitl_state"],
            "pipeline_stage": "INBOUND_SUPPLY_HOLD",
            "deliveries": created_list,
            "reply": reply_text,
            "audio_mp3_base64": audio_b64,
        }

    # Delayed Consolidated Delivery on Inbound Supply Line (#SUP-8840)
    primary_sup_ref = shortfall_eval[0]["inbound_ref"]
    delayed_window = extract_delivery_window(
        message, default_window=f"Fri, Dec 5 · 01:00 PM (Post-#{primary_sup_ref} Arrival)"
    )
    if "fri" in delayed_window.lower() and primary_sup_ref not in delayed_window:
        delayed_window = f"{delayed_window} (Post-#{primary_sup_ref} Arrival)"

    consolidated_lines: list[dict[str, Any]] = []
    for it in in_stock_eval:
        consolidated_lines.append(
            {
                "sku": it["sku"],
                "product_name": it["product_name"],
                "requested_qty": it["requested_qty"],
                "reserved_from_on_hand_qty": it["requested_qty"],
                "allocated_from_inbound_qty": 0,
                "unit_price_cents": it["unit_price_cents"],
                "line_total_cents": it["line_total_cents"],
                "inbound_ref": "NONE",
            }
        )
    for sh in shortfall_eval:
        alloc_inb = min(sh["shortfall_qty"], sh["inbound_free_qty"])
        consolidated_lines.append(
            {
                "sku": sh["sku"],
                "product_name": sh["product_name"],
                "requested_qty": sh["requested_qty"],
                "reserved_from_on_hand_qty": sh["available_qty"],
                "allocated_from_inbound_qty": alloc_inb,
                "unit_price_cents": sh["unit_price_cents"],
                "line_total_cents": sh["line_total_cents"],
                "inbound_ref": sh["inbound_ref"],
            }
        )

    created = await _create_and_sync_delivery(
        contact=contact,
        alloc_lines=consolidated_lines,
        status="INBOUND_RESERVED",
        fulfillment_mode="DELAYED_CONSOLIDATED_ON_SUPPLY",
        scheduled_window=delayed_window,
        destination_site="Reno Commercial Jobsite",
        inbound_supply_ref=primary_sup_ref,
        cfg=cfg,
        db_path=db_path,
        ghl_http_client=ghl_http_client,
        n8n_http_client=n8n_http_client,
    )
    updated_inv = _load_inventory_map(db_path)
    alloc_summary = "\n".join(
        f"• **{ln['sku']}**: `{ln['reserved_from_on_hand_qty']}` soft-reserved from floor (`On-Hand: {updated_inv[ln['sku']]['on_hand_qty']}`) + "
        f"**`{ln['allocated_from_inbound_qty']}` allocated on Inbound `#{ln['inbound_ref']}`** "
        f"(`{updated_inv[ln['sku']]['inbound_free_qty']}` inbound remaining unallocated)"
        for ln in consolidated_lines
    )
    reply_text = (
        f"✅ **Consolidated Delivery `{created['delivery_code']}` Scheduled & Supply-Line Reserved for `{delayed_window}`!**\n\n"
        f"🚚 **4-State ERP & Supply-Line Lock**:\n{alloc_summary}\n\n"
        f"📧 **Order Summary & Card Confirmation Link Sent to `{contact['email']}`**:\n"
        f"• Total (Exact BIGINT): **{fmt_usd(created['totals']['total_cents'])} USD**\n"
        f"• Open **📧 Customer Inbox** above (or `{created['checkout_url']}`) to confirm with your corporate card and lock dispatch."
    )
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
        "hitl_state": contact["hitl_state"],
        "pipeline_stage": "INBOUND_SUPPLY_HOLD",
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
        inbound_supply_ref=dlv_dict["inbound_supply_ref"],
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
            inb_q = int(ln["allocated_from_inbound_qty"])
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
                f"✅ **Commercial Override Approved by {advisor_name}**: Freight waiver applied on orders over $7,500. "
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
            note = f"🤖 [RELEASED TO AI MARCUS BY {advisor_name}]"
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
