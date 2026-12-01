from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

# Force IPv4 (AF_INET) on outbound sockets where IPv6 lacks routing and stalls 10s+
_orig_getaddrinfo = socket.getaddrinfo
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", None, ""}


def _ipv4_first_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host not in _LOCAL_HOSTS:
        if family == socket.AF_INET6:
            raise socket.gaierror(socket.EAI_NONAME, "IPv6 disabled on outbound socket")
        if family == 0:
            family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_first_getaddrinfo

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from app.adapters.crm import DualWriteGHLOrchestrator
from app.adapters.voice import (
    VOICE_TOOLS_DECLARATIONS,
    run_vertex_sofia_voice_turn,
    synthesize_sofia_speech_mp3_b64,
)
from app.config import get_settings
from app.db import (
    get_connection,
    init_db,
    new_id,
    row_to_contact_dict,
    row_to_inventory_dict,
    seed_inventory_table,
    utc_now_iso,
)
from app.domain import CA_TWO_PARTY_NOTICE_EN
from app.events import broadcaster
from app.services.fulfillment import (
    approve_additional_purchase_order,
    confirm_card_payment,
    dispatch_delivery_truck,
    fmt_usd,
    get_or_create_contact,
    handle_omnichannel_order_turn,
    record_message,
    resolve_hitl_action,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Apex Industrial Supply — Omnichannel ERP, GoHighLevel v2 & n8n Concierge",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class OrderChatRequest(BaseModel):
    full_name: str = "Juan Ignacio Morales"
    company_name: str = "Morales Commercial Build LLC"
    phone: str = "+17755550190"
    email: str = "juan@reynoldscontracting-demo.com"
    message: str
    channel: str = "WEB_OMNICHANNEL"
    include_audio: bool = False


class CardPayRequest(BaseModel):
    cardholder_name: str = "Juan Ignacio Morales"
    card_last4: str = "4242"


class HitlRequestPayload(BaseModel):
    contact_id: str
    action: Literal["APPROVE_OVERRIDE", "TAKE_OVER", "SEND_HUMAN_REPLY", "RELEASE_TO_AI"]
    advisor_name: str = "Commercial Desk Manager"
    custom_message: str = ""


class TtsPayload(BaseModel):
    text: str


@app.get("/", include_in_schema=False)
def serve_ui() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/styles.css", include_in_schema=False)
def serve_css() -> FileResponse:
    return FileResponse(STATIC_DIR / "styles.css", media_type="text/css")


@app.get("/app.js", include_in_schema=False)
def serve_js() -> FileResponse:
    return FileResponse(STATIC_DIR / "app.js", media_type="application/javascript")


@app.get("/api/v1/inventory")
def list_inventory_endpoint() -> dict[str, Any]:
    with get_connection() as conn:
        items = [
            row_to_inventory_dict(r)
            for r in conn.execute("SELECT * FROM inventory_items ORDER BY rowid ASC").fetchall()
        ]
    return {
        "company": "Apex Industrial Supply — Reno & Sacramento Distribution Hub",
        "items": items,
    }


@app.post("/api/v1/chat")
async def chat_order_endpoint(payload: OrderChatRequest) -> dict[str, Any]:
    return await handle_omnichannel_order_turn(
        full_name=payload.full_name,
        company_name=payload.company_name,
        phone=payload.phone,
        email=payload.email,
        message=payload.message,
        channel=payload.channel,
        include_audio=payload.include_audio,
    )


@app.post("/api/v1/voice/tts")
async def tts_endpoint(payload: TtsPayload) -> dict[str, str]:
    b64 = await synthesize_sofia_speech_mp3_b64(payload.text)
    return {"audio_mp3_base64": b64}


@app.get("/api/v1/deliveries/{delivery_code}")
def get_delivery_detail_endpoint(delivery_code: str) -> dict[str, Any]:
    code = delivery_code.strip().upper()
    with get_connection() as conn:
        dlv = conn.execute("SELECT * FROM deliveries WHERE delivery_code = ?", (code,)).fetchone()
        if dlv is None:
            raise HTTPException(status_code=404, detail=f"Delivery {code} not found")
        d = dict(dlv)
        d["total_usd"] = round(d["total_cents"] / 100, 2)
        d["subtotal_usd"] = round(d["subtotal_cents"] / 100, 2)
        d["freight_usd"] = round(d["freight_cents"] / 100, 2)
        d["tax_usd"] = round(d["tax_cents"] / 100, 2)
        contact = row_to_contact_dict(
            conn.execute("SELECT * FROM contacts WHERE id = ?", (d["contact_id"],)).fetchone()
        )
        lines = [
            dict(r)
            for r in conn.execute("SELECT * FROM delivery_lines WHERE delivery_code = ?", (code,)).fetchall()
        ]
    return {"delivery": d, "contact": contact, "lines": lines}


@app.get("/checkout/{delivery_code}", response_class=HTMLResponse, include_in_schema=False)
def hosted_card_checkout_page(delivery_code: str) -> HTMLResponse:
    data = get_delivery_detail_endpoint(delivery_code)
    dlv = data["delivery"]
    cnt = data["contact"]
    lines = data["lines"]
    is_paid = dlv["status"] in ("PAID_CONFIRMED", "DISPATCHED")
    is_locked_po = dlv["status"] == "PENDING_SUPPLY_APPROVAL"
    rows = "".join(
        f"<tr><td style='padding:8px;border-bottom:1px solid #263241;font-family:monospace;color:#7dd3fc;'>{l['sku']}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #263241;'>{l['product_name']}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #263241;text-align:center;'>{l['requested_qty']}</td>"
        f"<td style='padding:8px;border-bottom:1px solid #263241;text-align:right;font-weight:700;'>{fmt_usd(l['line_total_cents'])}</td></tr>"
        for l in lines
    )
    if is_paid:
        pay_area_html = "<div style='padding:14px;background:rgba(34,197,94,0.16);border:1px solid #22c55e;border-radius:9px;color:#bbf7d0;font-weight:700;'>✅ Payment Confirmed — Synced live to GoHighLevel API v2 &amp; n8n Queue Cluster.</div>"
    elif is_locked_po:
        pay_area_html = "<div style='padding:14px;background:rgba(245,158,11,0.15);border:1px solid #f59e0b;border-radius:9px;color:#fde68a;font-weight:700;'>🔒 Card Checkout Held Pending Manager Supply Approval — Payment unlocks automatically once Supply Management approves the additional units.</div>"
    else:
        pay_area_html = f"""
        <label style="font-size:12px;color:#94a3b8;">Cardholder Name</label>
        <input id="ch-name" value="{cnt['full_name']}" />
        <label style="font-size:12px;color:#94a3b8;">Corporate Card (Demo Pre-Filled)</label>
        <input id="ch-card" value="4242 •••• •••• 4242   |   12/29   |   CVC 842" readonly />
        <button id="pay-btn" onclick="payNow()">💳 Authorize {fmt_usd(dlv['total_cents'])} USD &amp; Lock Warehouse Dispatch</button>
        """
    html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Checkout {dlv['delivery_code']} · Apex Supply</title>
    <style>
      body {{ background:#0b1119; color:#f1f5f9; font-family:system-ui,-apple-system,sans-serif; display:flex; justify-content:center; padding:40px 16px; margin:0; }}
      .card {{ max-width:640px; width:100%; background:#141d29; border:1px solid #2a394d; border-radius:14px; padding:26px; box-shadow:0 20px 50px rgba(0,0,0,0.45); }}
      input {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #334155; background:#0f1722; color:#fff; margin-bottom:12px; font-size:14px; }}
      button {{ width:100%; padding:13px; border:none; border-radius:9px; background:#22c55e; color:#07120b; font-weight:800; font-size:15px; cursor:pointer; }}
    </style></head><body><div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
        <div><div style="font-size:12px;color:#38bdf8;font-weight:700;">APEX INDUSTRIAL SUPPLY · HOSTED CHECKOUT</div>
        <h2 style="margin:4px 0 0 0;">Delivery {dlv['delivery_code']}</h2></div>
        <span id="st-pill" style="background:#1e293b;padding:5px 12px;border-radius:999px;font-size:12px;font-weight:700;color:#86efac;">{dlv['status']}</span>
      </div>
      <div style="font-size:13px;color:#94a3b8;margin-bottom:14px;">Account: <strong style="color:#f1f5f9;">{cnt['full_name']} ({cnt['company_name']})</strong> · Window: <strong style="color:#f1f5f9;">{dlv['scheduled_window']}</strong></div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:14px;">
        <thead><tr style="color:#94a3b8;text-align:left;border-bottom:1px solid #334155;"><th style="padding:8px;">SKU</th><th style="padding:8px;">Product</th><th style="padding:8px;text-align:center;">Qty</th><th style="padding:8px;text-align:right;">Total</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
      <div style="text-align:right;font-size:14px;margin-bottom:18px;">
        <div style="color:#94a3b8;">Subtotal: {fmt_usd(dlv['subtotal_cents'])} · Freight: {fmt_usd(dlv['freight_cents'])} · Tax: {fmt_usd(dlv['tax_cents'])}</div>
        <div style="font-size:20px;font-weight:800;color:#86efac;margin-top:4px;">Total Due: {fmt_usd(dlv['total_cents'])} USD</div>
      </div>
      <div id="pay-area">{pay_area_html}</div>
      <div style="margin-top:14px;text-align:center;"><a href="/" style="color:#38bdf8;font-size:13px;">← Return to Apex Industrial Supply Cockpit</a></div>
    </div>
    <script>
      async function payNow() {{
        const btn = document.getElementById('pay-btn');
        btn.disabled = true; btn.textContent = 'Authorizing & Syncing GHL v2 + n8n…';
        const r = await fetch('/api/v1/checkout/{dlv['delivery_code']}/pay', {{
          method: 'POST', headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{ cardholder_name: document.getElementById('ch-name').value, card_last4: '4242' }})
        }});
        if (r.ok) {{ location.reload(); }}
      }}
    </script></body></html>"""
    return HTMLResponse(content=html)


@app.post("/api/v1/checkout/{delivery_code}/pay")
async def pay_delivery_endpoint(delivery_code: str, payload: CardPayRequest) -> dict[str, Any]:
    try:
        return await confirm_card_payment(
            delivery_code=delivery_code,
            card_last4=payload.card_last4,
            cardholder_name=payload.cardholder_name,
        )
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=409 if "awaiting Manager" in msg else 404, detail=msg) from exc


@app.post("/api/v1/purchase-orders/{po_code}/approve")
async def approve_po_endpoint(po_code: str) -> dict[str, Any]:
    try:
        return await approve_additional_purchase_order(po_code=po_code)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/deliveries/{delivery_code}/dispatch")
async def dispatch_delivery_endpoint(delivery_code: str) -> dict[str, Any]:
    try:
        return await dispatch_delivery_truck(delivery_code=delivery_code)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=409 if "Cannot dispatch" in msg else 404, detail=msg) from exc


@app.post("/api/v1/hitl/action")
async def hitl_endpoint(payload: HitlRequestPayload) -> dict[str, Any]:
    try:
        return await resolve_hitl_action(
            contact_id=payload.contact_id,
            action=payload.action,
            advisor_name=payload.advisor_name,
            custom_message=payload.custom_message,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/v1/webhooks/ghl/inbound")
async def ghl_inbound_webhook(request: Request) -> dict[str, Any]:
    payload = await request.json()
    if str(payload.get("type") or "") == "OutboundMessage" and payload.get("userId"):
        ghl_cid = str(payload.get("contactId") or "")
        phone = str(payload.get("phone") or "")
        body_text = str(payload.get("body") or payload.get("message") or "").strip()
        with get_connection() as conn:
            row = conn.execute(
                "SELECT id FROM contacts WHERE ghl_contact_id = ? OR phone = ? LIMIT 1",
                (ghl_cid, phone),
            ).fetchone()
            if row:
                cid = str(row["id"])
                conn.execute(
                    "UPDATE contacts SET hitl_state = 'HUMAN_TAKEN_OVER', updated_at = ? WHERE id = ?",
                    (utc_now_iso(), cid),
                )
                conn.commit()
                if body_text:
                    record_message(
                        contact_id=cid,
                        sender_role="HUMAN_ADVISOR",
                        channel="GHL_NATIVE_INBOX",
                        body=body_text,
                    )
                broadcaster.emit("ghl_human_takeover", {"contact_id": cid})
                return {"status": "human_takeover_locked", "contact_id": cid}
    return {"status": "ignored"}


@app.get("/api/v1/cockpit/snapshot")
def cockpit_snapshot_endpoint() -> dict[str, Any]:
    cfg = get_settings()
    loc_id = cfg.GHL_LOCATION_ID.strip()
    with get_connection() as conn:
        inventory = [
            row_to_inventory_dict(r)
            for r in conn.execute("SELECT * FROM inventory_items ORDER BY rowid ASC").fetchall()
        ]
        contacts = [
            row_to_contact_dict(r)
            for r in conn.execute("SELECT * FROM contacts ORDER BY updated_at DESC").fetchall()
        ]
        deliveries = []
        for r in conn.execute("SELECT * FROM deliveries ORDER BY created_at DESC").fetchall():
            d = dict(r)
            d["total_usd"] = round(d["total_cents"] / 100, 2)
            d["lines"] = [
                dict(lr)
                for lr in conn.execute(
                    "SELECT * FROM delivery_lines WHERE delivery_code = ?",
                    (d["delivery_code"],),
                ).fetchall()
            ]
            deliveries.append(d)
        emails = [
            dict(r)
            for r in conn.execute("SELECT * FROM emails_outbox ORDER BY created_at DESC LIMIT 30").fetchall()
        ]
        messages = [
            {**dict(r), "meta": json.loads(r["meta_json"] or "{}")}
            for r in conn.execute("SELECT * FROM messages ORDER BY created_at ASC LIMIT 200").fetchall()
        ]
        purchase_orders = [
            dict(r)
            for r in conn.execute("SELECT * FROM purchase_orders ORDER BY created_at DESC LIMIT 30").fetchall()
        ]
        hitl_requests = [
            dict(r)
            for r in conn.execute("SELECT * FROM hitl_requests ORDER BY created_at DESC LIMIT 30").fetchall()
        ]
        voice_calls = [
            dict(r)
            for r in conn.execute("SELECT * FROM voice_calls ORDER BY created_at DESC LIMIT 20").fetchall()
        ]
        sync_events = [
            {**dict(r), "payload_preview": json.loads(r["payload_preview_json"] or "{}")}
            for r in conn.execute("SELECT * FROM sync_events ORDER BY created_at DESC LIMIT 40").fetchall()
        ]

    return {
        "ghl": {
            "live_connected": cfg.ghl_live_configured,
            "location_id_masked": (
                f"{loc_id[:4]}•••{loc_id[-4:]}" if len(loc_id) >= 8 else (loc_id or None)
            ),
            "pipeline_id": cfg.GHL_PIPELINE_ID or None,
        },
        "n8n": {
            "configured": cfg.n8n_configured,
            "webhook_url": cfg.N8N_DELIVERY_WEBHOOK_URL,
        },
        "inventory": inventory,
        "contacts": contacts,
        "deliveries": deliveries,
        "purchase_orders": purchase_orders,
        "emails": emails,
        "messages": messages,
        "hitl_requests": hitl_requests,
        "voice_calls": voice_calls,
        "sync_events": sync_events,
    }


@app.post("/api/v1/cockpit/reset")
async def reset_demo_endpoint(seed_ghl: bool = True) -> dict[str, Any]:
    cfg = get_settings()
    purged_ghl = 0
    # Purge ONLY Apex Supply contacts/opportunities in GHL so Real Estate pipeline stays 100% untouched!
    if cfg.ghl_live_configured:
        headers = {
            "Authorization": f"Bearer {cfg.GHL_ACCESS_TOKEN.strip()}",
            "Version": cfg.GHL_API_VERSION,
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                base_url=cfg.GHL_BASE_URL.rstrip("/"),
                headers=headers,
                timeout=12.0,
                transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
            ) as ghl_client:
                if cfg.GHL_PIPELINE_ID.strip():
                    ro = await ghl_client.get(
                        "/opportunities/search",
                        params={
                            "location_id": cfg.GHL_LOCATION_ID.strip(),
                            "pipeline_id": cfg.GHL_PIPELINE_ID.strip(),
                            "limit": 100,
                        },
                    )
                    if ro.is_success:
                        opp_ids = [o["id"] for o in ro.json().get("opportunities", []) if o.get("id")]
                        if opp_ids:
                            await asyncio.gather(
                                *(ghl_client.delete(f"/opportunities/{oid}") for oid in opp_ids),
                                return_exceptions=True,
                            )
                rc = await ghl_client.get(
                    "/contacts/",
                    params={"locationId": cfg.GHL_LOCATION_ID.strip(), "limit": 100},
                )
                if rc.is_success:
                    cnt_ids = [
                        c["id"]
                        for c in rc.json().get("contacts", [])
                        if c.get("id") and "apex-supply-ai" in [str(t).lower() for t in (c.get("tags") or [])]
                    ]
                    if cnt_ids:
                        await asyncio.gather(
                            *(ghl_client.delete(f"/contacts/{cid}") for cid in cnt_ids),
                            return_exceptions=True,
                        )
                        purged_ghl = len(cnt_ids)
        except Exception:
            pass

    with get_connection() as conn:
        conn.executescript(
            """
            DELETE FROM purchase_orders;
            DELETE FROM delivery_lines;
            DELETE FROM deliveries;
            DELETE FROM emails_outbox;
            DELETE FROM messages;
            DELETE FROM hitl_requests;
            DELETE FROM voice_calls;
            DELETE FROM sync_events;
            DELETE FROM contacts;
            UPDATE delivery_seq SET next_num = 10421 WHERE id = 1;
            UPDATE po_seq SET next_num = 5001 WHERE id = 1;
            """
        )
        seed_inventory_table(conn)
        conn.commit()

    seeded = 0
    if seed_ghl:
        # Seed 1 baseline commercial inquiry in GHL so Kanban starts clean while leaving 100% of inventory unreserved!
        c = get_or_create_contact(
            full_name="Sierra Solar & Electric",
            company_name="Sierra Solar Contractors Inc.",
            phone="+17755550144",
            email="dispatch@sierrasolar-demo.com",
            channel_origin="VOICE_DESK",
        )
        record_message(
            contact_id=c["id"],
            sender_role="BUYER",
            channel="VOICE_DESK",
            body="Checking commercial trade pricing on 25 Armored Copper Cable Spools for next week's Tahoe solar array.",
        )
        record_message(
            contact_id=c["id"],
            sender_role="AI_MARCUS",
            channel="VOICE_DESK",
            body="All 25 Armored Copper Cable Spools are ready for immediate dispatch at $185.00 per spool. Let me know your preferred delivery window whenever you're ready.",
        )
        ghl = DualWriteGHLOrchestrator(settings=cfg)
        await ghl.sync(c["id"], note_body="[DEMO BASELINE ACCOUNT] Stock check on 25x COPPER-CABLE.")
        seeded = 1

    broadcaster.emit("demo_reset", {"seeded": seeded})
    return {"status": "reset_complete", "ghl_purged_contacts": purged_ghl, "seeded_contacts": seeded}


@app.websocket("/api/v1/voice/ws")
async def voice_websocket_endpoint(websocket: WebSocket) -> None:
    import base64

    await websocket.accept()
    session_id = f"ws-sofia-{utc_now_iso()[-12:].replace(':', '')}"
    buyer_name = websocket.query_params.get("buyer_name", "Juan Ignacio Morales")
    company_name = websocket.query_params.get("company_name", "Morales Commercial Build LLC")
    buyer_phone = websocket.query_params.get("buyer_phone", "+17755550190")
    buyer_email = websocket.query_params.get("buyer_email", "juan@reynoldscontracting-demo.com")

    greeting = (
        f"{CA_TWO_PARTY_NOTICE_EN} Tell me which materials and quantities you need, "
        "and I will check availability and delivery windows for your order right away."
    )
    greeting_mp3 = await synthesize_sofia_speech_mp3_b64(greeting)
    transcript_lines = [f"Sofia (t=0s CA §632): {greeting}"]

    await websocket.send_json(
        {
            "type": "ca_632_greeting",
            "session_id": session_id,
            "spoken_text": greeting,
            "audio_mp3_base64": greeting_mp3,
            "tools": [t["name"] for t in VOICE_TOOLS_DECLARATIONS],
        }
    )

    try:
        while True:
            msg = await websocket.receive_json()
            mtype = msg.get("type")
            if mtype == "user_audio":
                b64_data = str(msg.get("audio_base64") or "")
                mime_type = str(msg.get("mime_type") or "audio/webm")
                raw_audio = base64.b64decode(b64_data) if b64_data else b""
                vres = await run_vertex_sofia_voice_turn(
                    buyer_name=buyer_name,
                    company_name=company_name,
                    buyer_phone=buyer_phone,
                    buyer_email=buyer_email,
                    audio_bytes=raw_audio,
                    audio_mime_type=mime_type,
                )
                transcript_lines.append(f"Contractor (Mic): {vres['user_transcript']}")
                if vres["spoken_text"]:
                    transcript_lines.append(f"Sofia: {vres['spoken_text']}")
                await websocket.send_json(
                    {
                        "type": "assistant_utterance",
                        "user_transcript": vres["user_transcript"],
                        "spoken_text": vres["spoken_text"],
                        "audio_mp3_base64": vres["audio_mp3_base64"],
                        "tool_calls": vres["tool_calls"],
                        "bot_silenced": vres["bot_silenced"],
                        "hitl_state": vres["hitl_state"],
                    }
                )
            elif mtype == "user_utterance":
                utt = str(msg.get("text") or "").strip()
                if not utt:
                    continue
                vres = await run_vertex_sofia_voice_turn(
                    buyer_name=buyer_name,
                    company_name=company_name,
                    buyer_phone=buyer_phone,
                    buyer_email=buyer_email,
                    spoken_text=utt,
                )
                transcript_lines.append(f"Contractor: {utt}")
                if vres["spoken_text"]:
                    transcript_lines.append(f"Sofia: {vres['spoken_text']}")
                await websocket.send_json(
                    {
                        "type": "assistant_utterance",
                        "user_transcript": utt,
                        "spoken_text": vres["spoken_text"],
                        "audio_mp3_base64": vres["audio_mp3_base64"],
                        "tool_calls": vres["tool_calls"],
                        "bot_silenced": vres["bot_silenced"],
                        "hitl_state": vres["hitl_state"],
                    }
                )
            elif mtype == "end_call":
                dur = int(msg.get("duration_seconds") or 32)
                contact = get_or_create_contact(
                    full_name=buyer_name,
                    company_name=company_name,
                    phone=buyer_phone,
                    email=buyer_email,
                    channel_origin="VOICE_SOFIA_LIVE",
                )
                with get_connection() as conn:
                    conn.execute(
                        """
                        INSERT INTO voice_calls (
                            id, contact_id, provider, external_call_id,
                            ca_632_disclosure_played, duration_seconds, summary, transcript_text, created_at
                        ) VALUES (?, ?, 'gemini_live', ?, 1, ?, ?, ?, ?)
                        """,
                        (
                            new_id(),
                            contact["id"],
                            session_id,
                            dur,
                            f"Sofia bidirectional voice order session ({len(transcript_lines)} turns) synced to GoHighLevel API v2.",
                            "\n".join(transcript_lines),
                            utc_now_iso(),
                        ),
                    )
                    conn.commit()
                ghl = DualWriteGHLOrchestrator()
                await ghl.sync(
                    contact["id"],
                    note_body=f"🎙️ [SOFIA LIVE VOICE CALL — {dur}s · CA § 632 ✅]\n" + "\n".join(transcript_lines)[:1800],
                )
                broadcaster.emit("voice_call_completed", {"session_id": session_id})
                await websocket.send_json({"type": "call_synced", "session_id": session_id})
                break
    except WebSocketDisconnect:
        pass


@app.get("/api/v1/events/stream")
async def sse_stream(request: Request) -> StreamingResponse:
    q = broadcaster.subscribe()

    async def gen():
        try:
            yield 'event: connected\ndata: {"ok": true}\n\n'
            while True:
                if await request.is_disconnected():
                    break
                try:
                    m = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {m}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            broadcaster.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
