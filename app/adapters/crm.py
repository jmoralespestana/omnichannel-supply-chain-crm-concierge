from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.db import get_connection, new_id, row_to_contact_dict, utc_now_iso
from app.domain import HitlState, PipelineStage


@dataclass(frozen=True)
class SyncResult:
    target_system: str
    mode: str
    external_id: str
    opportunity_id: str
    http_status: int
    latency_ms: int
    detail: str


def compute_contact_tags(contact: dict[str, Any], extra_tags: list[str] | None = None) -> list[str]:
    tags: set[str] = {"apex-supply-ai", "b2b-contractor"}
    stage = contact.get("pipeline_stage", "INQUIRY_STOCK_CHECK")
    if stage == "SOFT_RESERVED_DELIVERY":
        tags.add("soft-reserved")
    elif stage == "INBOUND_SUPPLY_HOLD":
        tags.add("inbound-supply-hold")
    elif stage == "CARD_PAID_DISPATCHED":
        tags.add("card-paid")
    hitl: HitlState = contact.get("hitl_state", "AI_AUTONOMOUS")
    if hitl == "HUMAN_TAKEN_OVER":
        tags.add("human-takeover")
        tags.add("ai-paused")
    elif hitl == "PENDING_HITL":
        tags.add("pending-hitl")
    else:
        tags.add("ai-autonomous")
    for t in extra_tags or []:
        if t:
            tags.add(t)
    return sorted(tags)


class DualWriteGHLOrchestrator:
    """Writes first to canonical SQLite WAL ledger, then syncs live to GoHighLevel API v2."""

    def __init__(
        self,
        settings: Settings | None = None,
        db_path: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db_path = db_path
        self._client = http_client

    def _stage_id_for(self, stage: PipelineStage | str) -> str:
        mapping = {
            "INQUIRY_STOCK_CHECK": self.settings.GHL_STAGE_INQUIRY_ID,
            "SOFT_RESERVED_DELIVERY": self.settings.GHL_STAGE_RESERVED_ID,
            "INBOUND_SUPPLY_HOLD": self.settings.GHL_STAGE_INBOUND_HOLD_ID,
            "CARD_PAID_DISPATCHED": self.settings.GHL_STAGE_PAID_DISPATCHED_ID,
        }
        return (mapping.get(stage) or self.settings.GHL_STAGE_INQUIRY_ID or "").strip()

    async def sync(
        self,
        contact_id: str,
        note_body: str | None = None,
        extra_tags: list[str] | None = None,
    ) -> list[SyncResult]:
        with get_connection(self.db_path) as conn:
            row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if row is None:
            raise ValueError(f"Contact {contact_id} not found")
        contact = row_to_contact_dict(row)
        tags = compute_contact_tags(contact, extra_tags=extra_tags)

        # 1. Canonical Local SQLite WAL Write
        t0 = time.perf_counter()
        with get_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE contacts SET tags_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(tags), utc_now_iso(), contact_id),
            )
            local_ms = max(1, int((time.perf_counter() - t0) * 1000))
            conn.execute(
                """
                INSERT INTO sync_events (
                    id, contact_id, target_system, operation, mode,
                    http_status, latency_ms, external_id, payload_preview_json, created_at
                ) VALUES (?, ?, 'sqlite_wal', 'UPSERT_CANONICAL_LEDGER', 'LOCAL_WAL', 200, ?, ?, ?, ?)
                """,
                (
                    new_id(),
                    contact_id,
                    local_ms,
                    contact_id,
                    json.dumps({"stage": contact["pipeline_stage"], "tags": tags}),
                    utc_now_iso(),
                ),
            )
            conn.commit()

        results: list[SyncResult] = [
            SyncResult(
                target_system="sqlite_wal",
                mode="LOCAL_WAL",
                external_id=contact_id,
                opportunity_id=f"local-opp-{contact_id[:8]}",
                http_status=200,
                latency_ms=local_ms,
                detail="Canonical SQLite WAL ledger updated.",
            )
        ]

        if self.settings.CRM_PROVIDER != "dual_ghl":
            return results

        # 2. Secondary Live Sync -> GoHighLevel Cloud API v2
        t1 = time.perf_counter()
        token = self.settings.GHL_ACCESS_TOKEN.strip()
        location_id = self.settings.GHL_LOCATION_ID.strip()
        upsert_payload: dict[str, Any] = {
            "locationId": location_id or "PENDING_GHL_LOCATION_ID",
            "name": contact["full_name"],
            "companyName": contact["company_name"],
            "phone": contact["phone"],
            "email": contact["email"],
            "source": "Apex Industrial Supply — Omnichannel ERP Concierge",
            "tags": tags,
        }

        if not token or not location_id:
            digest = hashlib.sha256(f"{contact_id}:{contact['email']}".encode()).hexdigest()[:10]
            preview_cid = contact.get("ghl_contact_id") or f"ghl_sbx_{digest}"
            preview_oid = contact.get("ghl_opportunity_id") or f"ghl_opp_{digest}"
            ms = max(1, int((time.perf_counter() - t1) * 1000))
            self._record_ghl(
                contact_id=contact_id,
                mode="SANDBOX_PREVIEW",
                http_status=202,
                latency_ms=ms,
                ghl_cid=preview_cid,
                ghl_oid=preview_oid,
                preview={"upsert": upsert_payload, "note": (note_body or "")[:240]},
            )
            results.append(
                SyncResult(
                    target_system="gohighlevel_v2",
                    mode="SANDBOX_PREVIEW",
                    external_id=preview_cid,
                    opportunity_id=preview_oid,
                    http_status=202,
                    latency_ms=ms,
                    detail="GHL v2 payload staged locally.",
                )
            )
            return results

        headers = {
            "Authorization": f"Bearer {token}",
            "Version": self.settings.GHL_API_VERSION,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        base = self.settings.GHL_BASE_URL.rstrip("/")
        owns = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=12.0,
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
        )
        ghl_cid = str(contact.get("ghl_contact_id") or "")
        ghl_oid = str(contact.get("ghl_opportunity_id") or "")
        status_code = 200
        detail_msg = "Synced live via GHL Private Integration Token"

        try:
            resp = await client.post(f"{base}/contacts/upsert", headers=headers, json=upsert_payload)
            status_code = resp.status_code
            if resp.is_success:
                body = resp.json()
                c_obj = body.get("contact") or body
                ghl_cid = str(c_obj.get("id") or ghl_cid)
            else:
                detail_msg = f"GHL contacts/upsert HTTP {resp.status_code}: {resp.text[:160]}"

            if ghl_cid and note_body:
                await client.post(
                    f"{base}/contacts/{ghl_cid}/notes",
                    headers=headers,
                    json={"body": note_body[:4000]},
                )

            stage_id = self._stage_id_for(contact["pipeline_stage"])
            if ghl_cid and self.settings.GHL_PIPELINE_ID.strip() and stage_id:
                opp_payload = {
                    "pipelineId": self.settings.GHL_PIPELINE_ID.strip(),
                    "locationId": location_id,
                    "contactId": ghl_cid,
                    "name": f"{contact['company_name']} ({contact['full_name']})",
                    "pipelineStageId": stage_id,
                    "status": "open",
                    "monetaryValue": round(int(contact.get("order_value_cents", 0)) / 100, 2),
                }
                opp_resp = await client.post(
                    f"{base}/opportunities/upsert", headers=headers, json=opp_payload
                )
                if opp_resp.is_success:
                    opp_data = opp_resp.json()
                    opp_obj = opp_data.get("opportunity") or opp_data
                    ghl_oid = str(opp_obj.get("id") or ghl_oid)
        except httpx.HTTPError as exc:
            status_code = 503
            detail_msg = f"GHL network error: {exc}"
        finally:
            if owns:
                await client.aclose()

        ms = max(1, int((time.perf_counter() - t1) * 1000))
        mode = "LIVE_GHL_V2" if 200 <= status_code < 300 else "LIVE_GHL_ERROR"
        self._record_ghl(
            contact_id=contact_id,
            mode=mode,
            http_status=status_code,
            latency_ms=ms,
            ghl_cid=ghl_cid,
            ghl_oid=ghl_oid,
            preview={"upsert": upsert_payload, "detail": detail_msg},
        )
        results.append(
            SyncResult(
                target_system="gohighlevel_v2",
                mode=mode,
                external_id=ghl_cid,
                opportunity_id=ghl_oid,
                http_status=status_code,
                latency_ms=ms,
                detail=detail_msg,
            )
        )
        return results

    def _record_ghl(
        self,
        *,
        contact_id: str,
        mode: str,
        http_status: int,
        latency_ms: int,
        ghl_cid: str,
        ghl_oid: str,
        preview: dict[str, Any],
    ) -> None:
        with get_connection(self.db_path) as conn:
            conn.execute(
                """
                UPDATE contacts
                SET ghl_contact_id = ?, ghl_opportunity_id = ?, ghl_sync_mode = ?,
                    ghl_last_latency_ms = ?, updated_at = ?
                WHERE id = ?
                """,
                (ghl_cid, ghl_oid, mode, latency_ms, utc_now_iso(), contact_id),
            )
            conn.execute(
                """
                INSERT INTO sync_events (
                    id, contact_id, target_system, operation, mode,
                    http_status, latency_ms, external_id, payload_preview_json, created_at
                ) VALUES (?, ?, 'gohighlevel_v2', 'CONTACTS_AND_PIPELINE_UPSERT', ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(),
                    contact_id,
                    mode,
                    http_status,
                    latency_ms,
                    ghl_cid,
                    json.dumps(preview, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            conn.commit()
