from __future__ import annotations

import json
import time
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.db import get_connection, new_id, utc_now_iso


async def dispatch_n8n_delivery_event(
    *,
    contact_id: str,
    delivery_code: str,
    customer_email: str,
    customer_name: str,
    event_type: str,
    delivery_status: str,
    scheduled_window: str,
    inbound_supply_ref: str,
    total_amount_cents: int,
    ghl_contact_id: str,
    items: list[dict[str, Any]],
    notify_telegram: bool = False,
    settings: Settings | None = None,
    db_path: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fires real-time fulfillment/checkout events into the production n8n Queue-Mode cluster."""
    cfg = settings or get_settings()
    url = cfg.N8N_DELIVERY_WEBHOOK_URL.strip()
    payload = {
        "deliveryCode": delivery_code,
        "customerEmail": customer_email,
        "customerName": customer_name,
        "eventType": event_type,
        "deliveryStatus": delivery_status,
        "scheduledWindow": scheduled_window,
        "inboundSupplyRef": inbound_supply_ref or "NONE",
        "totalAmountCents": total_amount_cents,
        "ghlContactId": ghl_contact_id or "pending",
        "notifyTelegram": notify_telegram,
        "items": items,
    }

    if not url:
        return {"mode": "LOCAL_PREVIEW", "http_status": 202, "execution_id": "local-preview"}

    started = time.perf_counter()
    owns = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=10.0,
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
    )
    status_code = 200
    exec_id = ""
    resp_json: dict[str, Any] = {}
    try:
        resp = await client.post(url, json=payload)
        status_code = resp.status_code
        if resp.is_success:
            resp_json = resp.json()
            exec_id = str(resp_json.get("executionId") or "n8n-ok")
    except Exception as exc:
        status_code = 503
        resp_json = {"error": str(exc)}
    finally:
        if owns:
            await client.aclose()

    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
    mode = "LIVE_N8N_QUEUE" if 200 <= status_code < 300 else "N8N_UNREACHABLE"
    with get_connection(db_path) as conn:
        if exec_id:
            conn.execute(
                "UPDATE deliveries SET n8n_last_execution_id = ?, updated_at = ? WHERE delivery_code = ?",
                (exec_id, utc_now_iso(), delivery_code),
            )
        conn.execute(
            """
            INSERT INTO sync_events (
                id, contact_id, target_system, operation, mode,
                http_status, latency_ms, external_id, payload_preview_json, created_at
            ) VALUES (?, ?, 'n8n_queue_cluster', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id(),
                contact_id,
                event_type,
                mode,
                status_code,
                latency_ms,
                f"exec#{exec_id}" if exec_id else delivery_code,
                json.dumps({"request": payload, "response": resp_json}, ensure_ascii=False),
                utc_now_iso(),
            ),
        )
        conn.commit()

    return {
        "mode": mode,
        "http_status": status_code,
        "latency_ms": latency_ms,
        "execution_id": exec_id,
        "response": resp_json,
    }
