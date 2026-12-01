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
from app.config import Settings, get_settings
from app.db import get_connection, row_to_inventory_dict
from app.domain import CATALOG_BY_SKU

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
            r"\b(?:hola|gracias|tenemos|unidades|inventario|entrega|viernes|jueves|correo|tarjeta|suministro|pedido)\b|[¿¡áéíóúñ]",
            text or "",
            re.IGNORECASE,
        )
    )


def clean_for_neural_tts(text: str) -> str:
    """Normalizes markdown, SKU codes, and symbols so Journey-F sounds 100% human and natural."""
    s = re.sub(r"[*`•📋✅⚠️🛑🎙️📅💳🚚📦⚖️]", "", text or "")
    s = re.sub(r"§\s*(\d+)", r"Section \1", s)
    s = re.sub(r"#?DLV-(\d+)", r"Delivery D L V \1", s)
    s = re.sub(r"#?SUP-(\d+)", r"Supply Shipment S U P \1", s)
    s = re.sub(r"\bCEDAR-6FT\b", "6-foot Cedar Panels", s)
    s = re.sub(r"\bBRKR-200A\b", "200-Amp Breaker Panels", s)
    s = re.sub(r"\bPEX-COIL-300\b", "300-foot PEX Coils", s)
    s = re.sub(r"\bHVAC-RTU-5T\b", "5-Ton Rooftop HVAC Units", s)
    s = re.sub(r"\bTHERM-PRO\b", "Smart Commercial Thermostats", s)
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
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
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


# Backward-compatible alias used by fulfillment.py
synthesize_english_tts_b64 = synthesize_sofia_speech_mp3_b64


VOICE_TOOLS_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "check_warehouse_and_supply_lines",
        "description": "Checks live 4-state warehouse inventory (On-Hand, Soft-Reserved, Available) and incoming factory supply shipments (#SUP-XXXX arrival dates & quantities) across all SKUs.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "skus": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Optional list of SKU codes to inspect (CEDAR-6FT, BRKR-200A, PEX-COIL-300, HVAC-RTU-5T, THERM-PRO). Leave empty to inspect full catalog.",
                }
            },
        },
    },
    {
        "name": "schedule_in_stock_delivery_reservation",
        "description": "Builds a scheduled delivery (#DLV-XXXXX) for available in-stock items on a requested day and time window, moving items into Soft-Reserved (leaving physical On-Hand untouched), emailing the HTML confirmation + card payment link, and syncing GoHighLevel + n8n.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "description": "Line items to soft-reserve, e.g. [{'sku': 'CEDAR-6FT', 'qty': 50}]",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "sku": {"type": "STRING"},
                            "qty": {"type": "INTEGER"},
                        },
                        "required": ["sku", "qty"],
                    },
                },
                "scheduled_window": {
                    "type": "STRING",
                    "description": "Requested delivery date and time window, e.g. 'Thu, Dec 3 · 09:30 AM'",
                },
            },
            "required": ["items", "scheduled_window"],
        },
    },
    {
        "name": "reserve_order_on_inbound_supply_line",
        "description": "Handles orders where requested quantity exceeds current floor availability by delaying delivery until the incoming supply shipment (#SUP-XXXX) arrives (or splitting into 2 deliveries), soft-reserving floor stock + allocating the shortfall on #SUP-XXXX, and emailing the card confirmation link.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "sku": {"type": "STRING"},
                            "qty": {"type": "INTEGER"},
                        },
                        "required": ["sku", "qty"],
                    },
                },
                "mode": {
                    "type": "STRING",
                    "description": "'DELAY_CONSOLIDATED' (delay delivery until inbound supply arrives) or 'SPLIT_DELIVERY' (ship floor stock now + backorder shortfall)",
                },
                "scheduled_window": {
                    "type": "STRING",
                    "description": "Target delivery window once supply arrives, e.g. 'Fri, Dec 5 · 01:00 PM'",
                },
            },
            "required": ["items", "mode"],
        },
    },
    {
        "name": "escalate_commercial_override_hitl",
        "description": "Escalates requests for unapproved discounts, freight waivers, or custom Net-60 credit terms to the human Commercial Desk Manager (HITL).",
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
        _create_and_sync_delivery,
        _load_inventory_map,
        fmt_usd,
    )
    from app.db import new_id, utc_now_iso

    inv_map = _load_inventory_map(db_path)

    if tool_name == "check_warehouse_and_supply_lines":
        req_skus = [str(s).upper() for s in (args.get("skus") or []) if s]
        items = [
            v for k, v in inv_map.items() if (not req_skus or k in req_skus)
        ] or list(inv_map.values())
        return {"warehouse_inventory": items}

    if tool_name == "schedule_in_stock_delivery_reservation":
        raw_items = args.get("items") or []
        window = str(args.get("scheduled_window") or "Thu, Dec 3 · 09:30 AM")
        alloc_lines = []
        shortfalls = []
        for it in raw_items:
            sku = str(it.get("sku") or "").upper()
            qty = max(1, int(it.get("qty") or 1))
            inv = inv_map.get(sku)
            if not inv:
                continue
            if qty > inv["available_qty"]:
                shortfalls.append(
                    {
                        "sku": sku,
                        "requested_qty": qty,
                        "available_qty": inv["available_qty"],
                        "shortfall_qty": qty - inv["available_qty"],
                        "inbound_ref": inv["inbound_ref"],
                        "inbound_free_qty": inv["inbound_free_qty"],
                        "inbound_arrival_display": inv["inbound_arrival_display"],
                    }
                )
            else:
                alloc_lines.append(
                    {
                        "sku": sku,
                        "product_name": inv["name"],
                        "requested_qty": qty,
                        "reserved_from_on_hand_qty": qty,
                        "allocated_from_inbound_qty": 0,
                        "unit_price_cents": inv["unit_price_cents"],
                        "line_total_cents": inv["unit_price_cents"] * qty,
                        "inbound_ref": "NONE",
                    }
                )
        if shortfalls:
            return {
                "reserved": False,
                "reason": "SHORTFALL_DETECTED_ASK_CUSTOMER_DELAY_OR_SPLIT",
                "shortfalls": shortfalls,
                "available_lines_ready": alloc_lines,
            }
        if not alloc_lines:
            return {"reserved": False, "reason": "NO_VALID_CATALOG_SKUS"}

        created = await _create_and_sync_delivery(
            contact=contact,
            alloc_lines=alloc_lines,
            status="SOFT_RESERVED",
            fulfillment_mode="STANDARD_IN_STOCK",
            scheduled_window=window,
            destination_site="Reno Commercial Jobsite",
            inbound_supply_ref="NONE",
            cfg=cfg,
            db_path=db_path,
        )
        refreshed_inv = _load_inventory_map(db_path)
        return {
            "reserved": True,
            "delivery_code": created["delivery_code"],
            "scheduled_window": window,
            "total_usd": fmt_usd(created["totals"]["total_cents"]),
            "emailed_to": contact["email"],
            "checkout_url": created["checkout_url"],
            "updated_inventory": [refreshed_inv[l["sku"]] for l in alloc_lines],
        }

    if tool_name == "reserve_order_on_inbound_supply_line":
        raw_items = args.get("items") or []
        mode = str(args.get("mode") or "DELAY_CONSOLIDATED").upper()
        alloc_lines = []
        sup_ref = "SUP-8840"
        for it in raw_items:
            sku = str(it.get("sku") or "").upper()
            qty = max(1, int(it.get("qty") or 1))
            inv = inv_map.get(sku)
            if not inv:
                continue
            from_floor = min(qty, inv["available_qty"])
            shortfall = max(0, qty - from_floor)
            from_inbound = min(shortfall, inv["inbound_free_qty"])
            if from_inbound > 0:
                sup_ref = inv["inbound_ref"]
            alloc_lines.append(
                {
                    "sku": sku,
                    "product_name": inv["name"],
                    "requested_qty": qty,
                    "reserved_from_on_hand_qty": from_floor,
                    "allocated_from_inbound_qty": from_inbound,
                    "unit_price_cents": inv["unit_price_cents"],
                    "line_total_cents": inv["unit_price_cents"] * qty,
                    "inbound_ref": inv["inbound_ref"] if from_inbound > 0 else "NONE",
                }
            )
        if not alloc_lines:
            return {"reserved": False, "reason": "NO_VALID_SKUS"}

        window = str(args.get("scheduled_window") or f"Fri, Dec 5 · 01:00 PM (Post-#{sup_ref} Arrival)")
        created = await _create_and_sync_delivery(
            contact=contact,
            alloc_lines=alloc_lines,
            status="INBOUND_RESERVED",
            fulfillment_mode=mode,
            scheduled_window=window,
            destination_site="Reno Commercial Jobsite",
            inbound_supply_ref=sup_ref,
            cfg=cfg,
            db_path=db_path,
        )
        refreshed_inv = _load_inventory_map(db_path)
        return {
            "reserved": True,
            "delivery_code": created["delivery_code"],
            "inbound_supply_ref": sup_ref,
            "scheduled_window": window,
            "total_usd": fmt_usd(created["totals"]["total_cents"]),
            "emailed_to": contact["email"],
            "checkout_url": created["checkout_url"],
            "updated_inventory": [refreshed_inv[l["sku"]] for l in alloc_lines],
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
    """
    Bidirectional Multimodal Voice Turn powered by Vertex AI Gemini 2.5 Flash + Journey-F Neural TTS:
    1. Transcribes real browser microphone audio (`audio/webm;codecs=opus`).
    2. Loads recent multi-turn conversation history for seamless follow-ups.
    3. Invokes live 4-State ERP + Inbound Supply-Line + Email/Checkout tools.
    4. Returns crisp, warm spoken dialogue + studio-grade Journey-F MP3 audio.
    """
    from google import genai
    from google.genai import types
    from app.services.fulfillment import get_or_create_contact, handle_omnichannel_order_turn, record_message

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

    # 2. Load recent conversation history for true multi-turn context
    with get_connection(db_path) as conn:
        prior_rows = conn.execute(
            "SELECT sender_role, body FROM messages WHERE contact_id = ? ORDER BY rowid DESC LIMIT 10",
            (contact["id"],),
        ).fetchall()
        live_inv = [
            row_to_inventory_dict(r)
            for r in conn.execute("SELECT * FROM inventory_items ORDER BY rowid ASC").fetchall()
        ]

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
        "You are Sofia, senior voice supply-chain & order specialist at Apex Industrial Supply (Reno & Sacramento Distribution Hub).\n"
        "VOICE CONVERSATION STYLE:\n"
        "- Speak in warm, natural, crisp executive English (or Spanish if the caller speaks Spanish), strictly 2 to 4 spoken sentences.\n"
        "- ZERO markdown asterisks, ZERO bullet symbols, ZERO code backticks — your text goes directly to a neural voice synthesizer.\n"
        "STRICT ERP & SUPPLY-LINE RULES:\n"
        "1. Catalog SKUs: CEDAR-6FT (6ft Cedar Fence Panel, $68.50), BRKR-200A (200A Breaker Panel, $285.00), "
        "PEX-COIL-300 (300ft PEX-A Coil, $142.00), HVAC-RTU-5T (5-Ton Rooftop HVAC Unit, $4,850.00), THERM-PRO (Smart Thermostat, $195.00).\n"
        "2. When checking availability, report exact numbers from live inventory: what is available right now vs. any item that lacks enough floor stock, "
        "and proactively cite the incoming supply shipment (#SUP-XXXX arrival date & incoming quantity) so the caller can choose to delay delivery until that date or reserve/split.\n"
        "3. When the caller asks to build/schedule an in-stock order for a day/time, call `schedule_in_stock_delivery_reservation`! Explain clearly that physical On-Hand stays intact while their units move into Soft-Reserved under the Delivery number (#DLV-XXXXX), and that you just emailed the confirmation and card payment link.\n"
        "4. When the caller chooses to delay an order until the incoming supply line lands (or split it) and reserve, call `reserve_order_on_inbound_supply_line`!\n"
        "5. If the caller asks for unapproved discounts or freight waivers, call `escalate_commercial_override_hitl`.\n"
        f"Current live warehouse snapshot: {json.dumps(live_inv)}\n"
        f"Caller profile: {buyer_name} ({company_name}), email={buyer_email}."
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
        if resp.function_calls:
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
                    temperature=0.15,
                ),
            )
        spoken_reply = re.sub(r"[*`•]", "", (resp.text or "")).strip()
    except Exception:
        # Seamless fallback to deterministic engine if Vertex encounters a transient blip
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
        if not executed_tools:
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
