from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

import httpx

try:
    import urllib3.util.connection as _urllib3_conn

    _urllib3_conn.HAS_IPV6 = False
except Exception:
    pass

from app.adapters.crm import DualWriteGHLOrchestrator
from app.config import Settings, build_tls_context, get_settings
from app.db import (
    get_connection,
    new_id,
    sanitize_inventory_for_customer_agent,
    utc_now_iso,
)

_TTS_CACHE: dict[str, str] = {}
_GCP_CREDS: Any = None


def _get_gcp_bearer_token() -> str:
    global _GCP_CREDS
    import google.auth
    import google.auth.transport.requests

    if _GCP_CREDS is None:
        _GCP_CREDS, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
    if not _GCP_CREDS.valid or _GCP_CREDS.expired or not _GCP_CREDS.token:
        _GCP_CREDS.refresh(google.auth.transport.requests.Request())
    return str(_GCP_CREDS.token)


def _looks_spanish(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:hola|gracias|tenemos|unidades|inventario|entrega|viernes|jueves|correo|tarjeta|suministro|pedido|paneles|inversores)\b|[¿¡áéíóúñ]",
            text or "",
            re.IGNORECASE,
        )
    )


def clean_for_neural_tts(text: str) -> str:
    """Normalizes markdown, SKU codes, and symbols so Journey-F sounds 100% human and confidential."""
    s = re.sub(r"[*`•📋✅⚠️🛑🎙️📅💳🚚📦⚖️⏳🔒]", "", text or "")
    s = re.sub(r"§\s*(\d+)", r"Section \1", s)
    s = re.sub(r"#?DLV-(\d+)", r"Delivery D L V \1", s)
    # Safety guardrail: strip any accidental internal #SUP or #PO reference before audio synthesis
    s = re.sub(r"#?SUP-\d+", "scheduled restock", s)
    s = re.sub(r"#?PO-\d+", "additional supply request", s)
    s = re.sub(r"\bSOLAR-PANEL\b", "Commercial Solar Panels", s)
    s = re.sub(r"\bPOWER-INVERTER\b", "Hybrid Power Inverters", s)
    s = re.sub(r"\bBATTERY-PACK\b", "Lithium Battery Modules", s)
    s = re.sub(r"\bCOPPER-CABLE\b", "Armored Copper Cable Spools", s)
    s = re.sub(r"\bSMART-METER\b", "Digital Smart Energy Meters", s)
    s = re.sub(r"/ea\b", " each", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


async def synthesize_sofia_speech_mp3_b64(
    text: str, settings: Settings | None = None
) -> str:
    """
    Synthesizes Sofia's natural Google Cloud Journey-F neural voice (`en-US-Journey-F` / `es-US-Journey-F`)
    over IPv4 (`0.0.0.0`) so it never times out on IPv6 or falls back to robotic browser voices.
    """
    cleaned = clean_for_neural_tts(text)
    if not cleaned:
        return ""
    is_es = _looks_spanish(cleaned)
    lang_code = "es-US" if is_es else "en-US"
    voices = (
        ("es-US-Journey-F", "es-US-Neural2-A")
        if is_es
        else ("en-US-Journey-F", "en-US-Chirp3-HD-Aoede", "en-US-Neural2-F")
    )

    key = hashlib.sha256(f"{lang_code}:{cleaned}".encode("utf-8")).hexdigest()[:24]
    if key in _TTS_CACHE:
        return _TTS_CACHE[key]

    cfg = settings or get_settings()
    if not cfg.VERTEX_USE_ADC or not cfg.VERTEX_PROJECT_ID.strip():
        return ""
    try:
        token = await asyncio.to_thread(_get_gcp_bearer_token)
        async with httpx.AsyncClient(
            timeout=10.0,
            verify=build_tls_context(),
        ) as client:
            for voice_name in voices:
                resp = await client.post(
                    "https://texttospeech.googleapis.com/v1/text:synthesize",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "x-goog-user-project": cfg.VERTEX_PROJECT_ID.strip(),
                        "Content-Type": "application/json",
                    },
                    json={
                        "input": {"text": cleaned[:1500]},
                        "voice": {"languageCode": lang_code, "name": voice_name},
                        "audioConfig": {"audioEncoding": "MP3", "speakingRate": 1.02},
                    },
                )
                if resp.is_success:
                    b64 = str(resp.json().get("audioContent") or "")
                    if b64:
                        if len(_TTS_CACHE) < 160:
                            _TTS_CACHE[key] = b64
                        return b64
    except Exception:
        return ""
    return ""


synthesize_english_tts_b64 = synthesize_sofia_speech_mp3_b64


VOICE_TOOLS_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "evaluate_order_feasibility",
        "description": (
            "Dynamically looks up catalog items, unit pricing, and real-time fulfillment feasibility for any requested "
            "products and quantities: whether they can ship immediately, can be covered by the next scheduled restock date, "
            "or exceed even the scheduled restock and require an additional supply order pending Manager approval."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "description": "Requested items with natural product names/keywords and quantities. Leave empty to list catalog items.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "product_or_sku": {
                                "type": "STRING",
                                "description": "Natural product name, keyword, or SKU spoken by the caller (e.g. 'solar panels', 'power inverters', 'battery modules')",
                            },
                            "requested_qty": {
                                "type": "INTEGER",
                                "description": "Quantity requested by the caller",
                            },
                        },
                        "required": ["product_or_sku"],
                    },
                }
            },
        },
    },
    {
        "name": "place_or_reserve_customer_order",
        "description": (
            "Reserves the caller's confirmed order in the ERP under a Delivery number (#DLV-XXXXX) and syncs CRM + n8n. "
            "Automatically handles immediate in-stock soft-reservation, delayed restock reservation, split shipments, "
            "or placing an additional supply request pending Manager approval (holding the card payment link until Manager approval)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "description": "Confirmed line items and quantities to reserve",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "product_or_sku": {"type": "STRING"},
                            "qty": {"type": "INTEGER"},
                        },
                        "required": ["product_or_sku", "qty"],
                    },
                },
                "fulfillment_preference": {
                    "type": "STRING",
                    "description": "'CONSOLIDATED' (single delivery — immediate, on restock date, or with additional supply pending Manager approval) or 'SPLIT_DELIVERY' (ship ready units first + remaining later)",
                },
                "scheduled_window": {
                    "type": "STRING",
                    "description": "Requested delivery day and time window if specified by caller",
                },
            },
            "required": ["items"],
        },
    },
    {
        "name": "escalate_commercial_override_hitl",
        "description": "Escalates requests for unapproved price discounts, freight waivers, or custom Net-60 credit terms to the Commercial Desk Manager (HITL).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Summary of the requested commercial override"}
            },
            "required": ["reason"],
        },
    },
]


async def execute_supply_voice_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    contact: dict[str, Any],
    cfg: Settings,
    db_path: str | None = None,
) -> dict[str, Any]:
    from app.services.fulfillment import (
        _load_inventory_map,
        create_and_sync_order_allocation,
        fmt_usd,
        resolve_catalog_sku,
    )

    inv_map = _load_inventory_map(db_path)

    if tool_name == "evaluate_order_feasibility":
        raw_items = args.get("items") or []
        if not raw_items:
            return {
                "catalog_items": [
                    sanitize_inventory_for_customer_agent(v, None) for v in inv_map.values()
                ]
            }
        evaluations = []
        unmatched = []
        draft_cart = []
        for it in raw_items:
            q_str = str(it.get("product_or_sku") or "")
            qty = int(it.get("requested_qty") or 0)
            resolved_sku = resolve_catalog_sku(q_str)
            if not resolved_sku or resolved_sku not in inv_map:
                unmatched.append(q_str)
                continue
            evaluations.append(sanitize_inventory_for_customer_agent(inv_map[resolved_sku], qty))
            if qty > 0:
                draft_cart.append({"sku": resolved_sku, "qty": qty})

        if draft_cart:
            with get_connection(db_path) as conn:
                conn.execute(
                    "UPDATE contacts SET draft_cart_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(draft_cart), utc_now_iso(), contact["id"]),
                )
                conn.commit()

        return {
            "order_feasibility": evaluations,
            "unmatched_queries": unmatched,
            "available_catalog_names": [v["name"] for v in inv_map.values()] if unmatched else [],
        }

    if tool_name == "place_or_reserve_customer_order":
        raw_items = args.get("items") or []
        pref = str(args.get("fulfillment_preference") or "CONSOLIDATED").upper()
        req_list: list[dict[str, Any]] = []
        for it in raw_items:
            resolved_sku = resolve_catalog_sku(str(it.get("product_or_sku") or ""))
            qty = max(1, int(it.get("qty") or 1))
            if resolved_sku and resolved_sku in inv_map:
                req_list.append({"sku": resolved_sku, "qty": qty})

        if not req_list and contact.get("draft_cart"):
            req_list = list(contact["draft_cart"])
        if not req_list:
            return {"reserved": False, "reason": "NO_MATCHING_CATALOG_ITEMS"}

        # Infer target delivery window dynamically from live DB tiers if caller didn't give one
        needs_po_dates = []
        restock_dates = []
        for r in req_list:
            inv = inv_map[r["sku"]]
            avail = int(inv["available_qty"])
            max_res = avail + int(inv["inbound_free_qty"])
            if r["qty"] > max_res:
                needs_po_dates.append(inv["supplemental_arrival_display"])
            elif r["qty"] > avail:
                restock_dates.append(inv["inbound_arrival_display"])

        caller_win = str(args.get("scheduled_window") or "").strip()
        if needs_po_dates:
            target_win = f"{needs_po_dates[0]} · 01:00 PM"
            mode = "CONSOLIDATED_WITH_ADDITIONAL_MANAGER_PO"
        elif restock_dates:
            target_win = caller_win or f"{restock_dates[0]} · 01:00 PM"
            mode = "SPLIT_DELIVERY" if "SPLIT" in pref else "DELAYED_CONSOLIDATED_ON_RESTOCK"
        else:
            target_win = caller_win or "Thursday, Dec 3 · 09:30 AM"
            mode = "STANDARD_IN_STOCK"

        created = await create_and_sync_order_allocation(
            contact=contact,
            requested_items=req_list,
            fulfillment_mode=mode,
            scheduled_window=target_win,
            cfg=cfg,
            db_path=db_path,
        )
        # Return strictly customer-safe fields (never expose internal #SUP or #PO codes to caller!)
        return {
            "reserved": True,
            "delivery_code": created["delivery_code"],
            "status": created["status"],
            "awaiting_manager_approval": created["awaiting_manager_approval"],
            "additional_units_pending_manager_approval": [
                {"product_name": p["product_name"], "additional_qty": p["deficit_qty"]}
                for p in created["purchase_orders"]
            ],
            "scheduled_window": created["scheduled_window"],
            "total_usd": fmt_usd(created["totals"]["total_cents"]),
            "emailed_to": contact["email"],
            "card_payment_link_sent_now": not created["awaiting_manager_approval"],
        }

    if tool_name == "escalate_commercial_override_hitl":
        reason = str(args.get("reason") or "Customer requested custom commercial discount/override")
        with get_connection(db_path) as conn:
            conn.execute(
                "UPDATE contacts SET hitl_state = 'PENDING_HITL', pipeline_stage = 'INBOUND_SUPPLY_HOLD', updated_at = ? WHERE id = ?",
                (utc_now_iso(), contact["id"]),
            )
            conn.execute(
                "INSERT INTO hitl_requests (id, contact_id, delivery_code, reason, status, created_at) VALUES (?, ?, '', ?, 'PENDING', ?)",
                (new_id(), contact["id"], reason, utc_now_iso()),
            )
            conn.commit()
        ghl = DualWriteGHLOrchestrator(settings=cfg, db_path=db_path)
        await ghl.sync(contact["id"], note_body=f"⚠️ [VOICE HITL ESCALATION] {reason}")
        return {"escalated": True, "hitl_state": "PENDING_HITL"}

    raise ValueError(f"Unknown voice tool: {tool_name}")


# System prompt contains ONLY role, spoken style, and operational/confidentiality policies —
# ZERO hardcoded SKUs, prices, dates, or inventory counts! Everything is inferred via live tools.
SOFIA_VOICE_SYSTEM_POLICIES = (
    "You are Sofia, senior B2B order and supply-chain specialist at Apex Industrial Supply.\n"
    "VOICE DELIVERY STYLE:\n"
    "- Speak in warm, natural, executive English (or Spanish if the caller speaks Spanish), strictly 2 to 4 concise spoken sentences.\n"
    "- Never output markdown asterisks, bullet symbols, or backticks — your text goes directly to a neural voice synthesizer.\n"
    "DYNAMIC INFERENCE & STRICT CONFIDENTIALITY POLICIES:\n"
    "1. Never guess products, prices, or stock. Always call `evaluate_order_feasibility` to look up live availability, restock coverage, and pricing dynamically.\n"
    "2. CONFIDENTIALITY BOUNDARY: Never disclose internal purchase or supply order codes, supplier names, total warehouse stock counts, or total incoming vendor batch sizes to the caller.\n"
    "3. When evaluating an order, share ONLY what pertains to the caller's requested quantity:\n"
    "   - If `IMMEDIATE_IN_STOCK`: confirm their requested quantity is ready for immediate dispatch and ask when they want delivery.\n"
    "   - If `COVERED_BY_SCHEDULED_RESTOCK`: state how many of their requested units are ready today, confirm that all of their requested units can be fulfilled on the `scheduled_restock_date`, and offer to schedule complete delivery then or split the shipment.\n"
    "   - If `REQUIRES_ADDITIONAL_MANAGER_SUPPLY_APPROVAL`: state how many units are ready today, explain that by `scheduled_restock_date` we can cover up to `max_coverable_by_scheduled_restock_qty` of their requested units in total (never subtract or state the incoming restock batch delta separately), and offer to hold those units while submitting an additional supply request pending Manager approval for the remaining `additional_units_needing_manager_supply_order` units.\n"
    "4. As soon as the caller confirms reserving/placing the order, call `place_or_reserve_customer_order`! Give them their Delivery reference (#DLV-XXXXX) and clarify whether their card payment link was just emailed now or will arrive automatically once the Manager approves the additional supply request.\n"
    "5. If the caller asks for unapproved price discounts, freight waivers, or Net-60 terms, call `escalate_commercial_override_hitl`."
)


async def run_vertex_sofia_voice_turn(
    *,
    buyer_name: str,
    company_name: str,
    buyer_phone: str,
    buyer_email: str,
    spoken_text: str = "",
    audio_bytes: bytes | None = None,
    audio_mime_type: str = "audio/webm",
    settings: Settings | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    from google import genai
    from google.genai import types
    from app.services.fulfillment import (
        get_or_create_contact,
        handle_omnichannel_order_turn,
        record_message,
    )

    cfg = settings or get_settings()
    contact = get_or_create_contact(
        full_name=buyer_name,
        company_name=company_name,
        phone=buyer_phone,
        email=buyer_email,
        channel_origin="VOICE_GEMINI_LIVE",
        db_path=db_path,
    )

    if contact["hitl_state"] == "HUMAN_TAKEN_OVER":
        record_message(
            contact_id=contact["id"],
            sender_role="BUYER",
            channel="VOICE_GEMINI_LIVE",
            body=spoken_text or "[Caller spoke while human dispatcher holds takeover lock]",
            db_path=db_path,
        )
        return {
            "bot_silenced": True,
            "hitl_state": "HUMAN_TAKEN_OVER",
            "user_transcript": spoken_text or "[Voice audio]",
            "spoken_text": "",
            "audio_mp3_base64": "",
            "tool_calls": [],
        }

    # Deterministic fallback when Vertex ADC is disabled (e.g. unit tests)
    if not cfg.VERTEX_USE_ADC or not cfg.VERTEX_PROJECT_ID.strip():
        res = await handle_omnichannel_order_turn(
            full_name=buyer_name,
            company_name=company_name,
            phone=buyer_phone,
            email=buyer_email,
            message=spoken_text or "Check inventory",
            channel="VOICE_GEMINI_LIVE",
            include_audio=False,
            settings=cfg,
            db_path=db_path,
        )
        clean_reply = clean_for_neural_tts(res.get("reply") or "")
        return {
            "bot_silenced": res.get("bot_silenced", False),
            "hitl_state": res.get("hitl_state", "AI_AUTONOMOUS"),
            "user_transcript": spoken_text,
            "spoken_text": clean_reply,
            "audio_mp3_base64": "",
            "tool_calls": [],
        }

    client = genai.Client(
        vertexai=True,
        project=cfg.VERTEX_PROJECT_ID.strip(),
        location=cfg.VERTEX_LOCATION.strip(),
    )

    # 1. Transcribe raw microphone audio if spoken_text was not typed
    transcribed = ""
    if audio_bytes and not spoken_text:
        try:
            tr_resp = await client.aio.models.generate_content(
                model=cfg.GEMINI_MODEL,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_bytes(
                                data=audio_bytes, mime_type=audio_mime_type or "audio/webm"
                            ),
                            types.Part.from_text(
                                text=(
                                    "Transcribe accurately what the speaker says (in English or Spanish, matching the language spoken). "
                                    "If there is only background noise or silence with no speech, reply strictly: [SILENCE]"
                                )
                            ),
                        ],
                    )
                ],
                config=types.GenerateContentConfig(temperature=0.0),
            )
            transcribed = (tr_resp.text or "").strip()
        except Exception:
            transcribed = ""

    if audio_bytes and not spoken_text and (not transcribed or "[silence]" in transcribed.lower()):
        retry_msg = "Sorry, I didn't catch that clearly — go ahead whenever you're ready."
        b64_retry = await synthesize_sofia_speech_mp3_b64(retry_msg, cfg)
        return {
            "bot_silenced": False,
            "hitl_state": contact["hitl_state"],
            "user_transcript": "[Silence / low microphone input]",
            "spoken_text": retry_msg,
            "audio_mp3_base64": b64_retry,
            "tool_calls": [],
        }

    user_utterance = (spoken_text or transcribed).strip()

    # 2. Load recent conversation history for true multi-turn context (NO raw DB inventory injected!)
    with get_connection(db_path) as conn:
        prior_rows = conn.execute(
            "SELECT sender_role, body FROM messages WHERE contact_id = ? ORDER BY rowid DESC LIMIT 10",
            (contact["id"],),
        ).fetchall()

    merged_turns: list[tuple[str, str]] = []
    for row in reversed(prior_rows):
        role = "user" if row["sender_role"] == "BUYER" else "model"
        txt = str(row["body"] or "").strip()
        if not txt:
            continue
        if merged_turns and merged_turns[-1][0] == role:
            merged_turns[-1] = (role, f"{merged_turns[-1][1]}\n{txt[:450]}")
        else:
            merged_turns.append((role, txt[:500]))
    while merged_turns and merged_turns[0][0] != "user":
        merged_turns.pop(0)
    while merged_turns and merged_turns[-1][0] == "user":
        merged_turns.pop()

    contents: list[Any] = [
        types.Content(role=r, parts=[types.Part.from_text(text=t)])
        for r, t in merged_turns
    ]
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_utterance)]))

    fn_decls = [
        types.FunctionDeclaration(
            name=t["name"], description=t["description"], parameters=t["parameters"]
        )
        for t in VOICE_TOOLS_DECLARATIONS
    ]

    sys_prompt = (
        f"{SOFIA_VOICE_SYSTEM_POLICIES}\n"
        f"Caller contact context: {buyer_name} ({company_name}), confirmation email={buyer_email}."
    )

    executed_tools: list[dict[str, Any]] = []
    try:
        resp = await client.aio.models.generate_content(
            model=cfg.GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=sys_prompt,
                tools=[types.Tool(function_declarations=fn_decls)],
                temperature=0.15,
            ),
        )
        # Support up to 2 chained tool rounds (e.g., evaluate -> place_or_reserve)
        rounds = 0
        while resp.function_calls and rounds < 2:
            rounds += 1
            contents.append(resp.candidates[0].content)
            fn_parts: list[Any] = []
            for fc in resp.function_calls:
                f_args = dict(fc.args or {})
                out = await execute_supply_voice_tool(
                    fc.name, f_args, contact=contact, cfg=cfg, db_path=db_path
                )
                executed_tools.append({"name": fc.name, "args": f_args, "output": out})
                fn_parts.append(types.Part.from_function_response(name=fc.name, response=out))
            contents.append(types.Content(role="user", parts=fn_parts))
            resp = await client.aio.models.generate_content(
                model=cfg.GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=sys_prompt,
                    tools=[types.Tool(function_declarations=fn_decls)] if rounds < 2 else None,
                    temperature=0.15,
                ),
            )
        spoken_reply = re.sub(r"[*`•]", "", (resp.text or "")).strip()
    except Exception:
        fb = await handle_omnichannel_order_turn(
            full_name=buyer_name,
            company_name=company_name,
            phone=buyer_phone,
            email=buyer_email,
            message=user_utterance,
            channel="VOICE_GEMINI_LIVE",
            include_audio=False,
            settings=cfg,
            db_path=db_path,
        )
        spoken_reply = clean_for_neural_tts(fb.get("reply") or "")
        audio_b64 = await synthesize_sofia_speech_mp3_b64(spoken_reply, cfg)
        return {
            "bot_silenced": fb.get("bot_silenced", False),
            "hitl_state": fb.get("hitl_state", "AI_AUTONOMOUS"),
            "user_transcript": user_utterance,
            "spoken_text": spoken_reply,
            "audio_mp3_base64": audio_b64,
            "tool_calls": executed_tools,
        }

    record_message(
        contact_id=contact["id"],
        sender_role="BUYER",
        channel="VOICE_SOFIA_LIVE",
        body=user_utterance,
        meta={"tools": [t["name"] for t in executed_tools]},
        db_path=db_path,
    )
    if spoken_reply:
        record_message(
            contact_id=contact["id"],
            sender_role="AI_MARCUS",
            channel="VOICE_SOFIA_LIVE",
            body=spoken_reply,
            meta={"tools": [t["name"] for t in executed_tools]},
            db_path=db_path,
        )

    async def _maybe_sync_ghl_voice_note() -> None:
        already_synced_by_tool = any(
            t["name"] in ("place_or_reserve_customer_order", "escalate_commercial_override_hitl")
            for t in executed_tools
        )
        if not already_synced_by_tool:
            ghl = DualWriteGHLOrchestrator(settings=cfg, db_path=db_path)
            await ghl.sync(
                contact["id"],
                note_body=f"🎙️ [SOFIA LIVE VOICE TURN]\nCaller: {user_utterance}\nSofia: {spoken_reply}",
            )

    _, audio_b64 = await asyncio.gather(
        _maybe_sync_ghl_voice_note(),
        synthesize_sofia_speech_mp3_b64(spoken_reply, cfg) if spoken_reply else asyncio.sleep(0, result=""),
    )
    with get_connection(db_path) as conn:
        st_row = conn.execute("SELECT hitl_state FROM contacts WHERE id = ?", (contact["id"],)).fetchone()

    return {
        "bot_silenced": False,
        "hitl_state": st_row["hitl_state"] if st_row else "AI_AUTONOMOUS",
        "user_transcript": user_utterance,
        "spoken_text": spoken_reply,
        "audio_mp3_base64": audio_b64,
        "tool_calls": executed_tools,
    }
