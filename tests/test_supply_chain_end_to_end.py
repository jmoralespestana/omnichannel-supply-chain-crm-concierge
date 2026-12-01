from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.adapters.voice import SOFIA_VOICE_SYSTEM_POLICIES
from app.config import Settings
from app.db import init_db
from app.main import app
from app.services.fulfillment import (
    confirm_card_payment,
    dispatch_delivery_truck,
    handle_omnichannel_order_turn,
)


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "test_apex.db"
    monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))
    monkeypatch.setenv("GHL_ACCESS_TOKEN", "")
    monkeypatch.setenv("GHL_LOCATION_ID", "")
    monkeypatch.setenv("N8N_DELIVERY_WEBHOOK_URL", "")
    monkeypatch.setenv("VERTEX_USE_ADC", "false")
    init_db(str(db_file))
    yield db_file


def test_static_assets_zero_hardcoded_prompt_and_initial_inventory(isolated_db: Path) -> None:
    # Verify system prompt has ZERO hardcoded SKUs, prices, or #SUP codes
    for forbidden in ("SOLAR-PANEL", "POWER-INVERTER", "SUP-8840", "1,450", "500"):
        assert forbidden not in SOFIA_VOICE_SYSTEM_POLICIES

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/styles.css").status_code == 200
        assert client.get("/app.js").status_code == 200

        inv = client.get("/api/v1/inventory").json()["items"]
        solar = next(i for i in inv if i["sku"] == "SOLAR-PANEL")
        assert solar["on_hand_qty"] == 500
        assert solar["reserved_qty"] == 0
        assert solar["available_qty"] == 500
        inv_unit = next(i for i in inv if i["sku"] == "POWER-INVERTER")
        assert inv_unit["on_hand_qty"] == 4
        assert inv_unit["inbound_ref"] == "SUP-8840"
        assert inv_unit["inbound_total_qty"] == 15


def test_confidentiality_soft_reserve_and_scheduled_restock(isolated_db: Path) -> None:
    with TestClient(app) as client:
        # Step 1: Inquiry for 10 Power Inverters (covered by Friday restock, MUST NOT leak #SUP-8840, vendor, or batch 15!)
        r1 = client.post(
            "/api/v1/chat",
            json={"message": "Do you have 50 Commercial Solar Panels and 10 Hybrid Power Inverters?"},
        ).json()
        assert r1["guardrail_triggered"] == "SUPPLY_LINE_SHORTFALL_ADVISORY"
        assert "Friday, December 5" in r1["reply"]
        assert "SUP-" not in r1["reply"]
        assert "Schneider" not in r1["reply"]
        assert "500" not in r1["reply"]
        assert " 15 " not in r1["reply"]

        # Step 2: Soft-Reserve In-Stock Order (#DLV-10421) WITHOUT deducting physical On-Hand!
        r2 = client.post(
            "/api/v1/chat",
            json={
                "message": "Build an immediate order for 50 Commercial Solar Panels and 15 Lithium Battery Modules to deliver Thursday, Dec 3 at 09:30 AM.",
            },
        ).json()
        dlv1 = r2["delivery"]
        assert dlv1["delivery_code"] == "DLV-10421"
        assert dlv1["status"] == "SOFT_RESERVED"
        assert "SUP-" not in r2["reply"]

        inv_after = client.get("/api/v1/inventory").json()["items"]
        solar = next(i for i in inv_after if i["sku"] == "SOLAR-PANEL")
        assert solar["on_hand_qty"] == 500  # Physical stock untouched!
        assert solar["reserved_qty"] == 50
        assert solar["available_qty"] == 450

        # Step 3: Card payment + Physical Truck Dispatch -> On-Hand drops 500 -> 450!
        assert client.post("/api/v1/checkout/DLV-10421/pay", json={"card_last4": "4242"}).status_code == 200
        assert client.post("/api/v1/deliveries/DLV-10421/dispatch").status_code == 200
        solar_disp = next(
            i for i in client.get("/api/v1/inventory").json()["items"] if i["sku"] == "SOLAR-PANEL"
        )
        assert solar_disp["on_hand_qty"] == 450
        assert solar_disp["reserved_qty"] == 0


def test_excess_demand_additional_supply_po_manager_approval_flow(isolated_db: Path) -> None:
    with TestClient(app) as client:
        # Ask for 22 Power Inverters (> 4 floor + 15 restock = 19 -> deficit of 3!)
        r_chk = client.post(
            "/api/v1/chat",
            json={"message": "I need 50 Commercial Solar Panels and 22 Hybrid Power Inverters."},
        ).json()
        assert r_chk["guardrail_triggered"] == "ADDITIONAL_SUPPLY_PO_ADVISORY"
        assert "19" in r_chk["reply"]
        assert "3" in r_chk["reply"]
        assert "SUP-8840" not in r_chk["reply"]

        # Confirm reserving all + submitting additional supply request pending Manager approval
        r_res = client.post(
            "/api/v1/chat",
            json={
                "message": "Go ahead and reserve all 50 Solar Panels and all 22 Power Inverters, and submit the additional supply request pending Manager approval.",
            },
        ).json()
        dlv = r_res["delivery"]
        assert dlv["delivery_code"] == "DLV-10421"
        assert dlv["status"] == "PENDING_SUPPLY_APPROVAL"
        assert dlv["awaiting_manager_approval"] is True
        assert dlv["checkout_url"] == ""
        assert len(dlv["purchase_orders"]) == 1
        assert dlv["purchase_orders"][0]["po_code"] == "PO-5001"
        assert dlv["purchase_orders"][0]["deficit_qty"] == 3
        assert "PO-5001" not in r_res["reply"]  # Confidential from customer!
        assert "SUP-8840" not in r_res["reply"]

        # Verify first email has NO active payment link and zero internal codes
        snap1 = client.get("/api/v1/cockpit/snapshot").json()
        assert len(snap1["emails"]) == 1
        em1_html = snap1["emails"][0]["html_body"]
        assert "Pending Manager Approval" in em1_html
        assert "Confirm &amp; Pay" not in em1_html
        assert "SUP-8840" not in em1_html
        assert "PO-5001" not in em1_html

        # Verify early card payment is blocked (HTTP 409) before Manager approves PO-5001
        early_pay = client.post("/api/v1/checkout/DLV-10421/pay", json={"card_last4": "4242"})
        assert early_pay.status_code == 409

        # Manager approves PO-5001 in Cockpit -> unlocks delivery & sends Email #2 with active Card Link!
        r_app = client.post("/api/v1/purchase-orders/PO-5001/approve")
        assert r_app.status_code == 200
        app_body = r_app.json()
        assert app_body["status"] == "APPROVED"
        assert app_body["delivery_status"] == "INBOUND_RESERVED"
        assert "/checkout/DLV-10421" in app_body["checkout_url"]

        snap2 = client.get("/api/v1/cockpit/snapshot").json()
        assert len(snap2["emails"]) == 2
        latest_email_html = snap2["emails"][0]["html_body"]
        assert "Confirm &amp; Pay" in latest_email_html
        assert "SUP-8840" not in latest_email_html
        assert "PO-5001" not in latest_email_html

        # Now customer pays by card & warehouse dispatches truck!
        pay_ok = client.post("/api/v1/checkout/DLV-10421/pay", json={"card_last4": "4242"})
        assert pay_ok.status_code == 200
        disp_ok = client.post("/api/v1/deliveries/DLV-10421/dispatch")
        assert disp_ok.status_code == 200


async def test_live_ghl_v2_and_n8n_mock_transports_plus_ws(isolated_db: Path) -> None:
    ghl_calls: list[str] = []
    n8n_calls: list[dict] = []

    def ghl_handler(req: httpx.Request) -> httpx.Response:
        ghl_calls.append(req.url.path)
        if req.url.path == "/contacts/upsert":
            return httpx.Response(200, json={"contact": {"id": "ghl_cnt_apex_01"}})
        if req.url.path == "/opportunities/upsert":
            return httpx.Response(200, json={"opportunity": {"id": "ghl_opp_apex_01"}})
        return httpx.Response(201, json={"ok": True})

    def n8n_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        n8n_calls.append(body)
        return httpx.Response(200, json={"status": "synced_to_n8n", "executionId": "99"})

    cfg = Settings(
        SQLITE_DB_PATH=str(isolated_db),
        CRM_PROVIDER="dual_ghl",
        GHL_ACCESS_TOKEN="mock-ghl-token",
        GHL_LOCATION_ID="loc_reno_nv",
        GHL_PIPELINE_ID="pipe_apex_b2b",
        GHL_STAGE_INQUIRY_ID="st_1",
        GHL_STAGE_RESERVED_ID="st_2",
        GHL_STAGE_INBOUND_HOLD_ID="st_3",
        GHL_STAGE_PAID_DISPATCHED_ID="st_4",
        N8N_DELIVERY_WEBHOOK_URL="https://n8n.example.com/webhook/apex-delivery-event",
        VERTEX_USE_ADC=False,
    )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(ghl_handler)) as mock_ghl,
        httpx.AsyncClient(transport=httpx.MockTransport(n8n_handler)) as mock_n8n,
    ):
        res = await handle_omnichannel_order_turn(
            full_name="Juan Ignacio Morales",
            company_name="Morales Build LLC",
            phone="+17755550199",
            email="juan@moralesbuild-demo.com",
            message="Build the order for 20 Copper Cable Spools to deliver Thursday at 10:00 AM.",
            settings=cfg,
            db_path=str(isolated_db),
            ghl_http_client=mock_ghl,
            n8n_http_client=mock_n8n,
        )
        code = res["delivery"]["delivery_code"]
        await confirm_card_payment(
            delivery_code=code,
            settings=cfg,
            db_path=str(isolated_db),
            ghl_http_client=mock_ghl,
            n8n_http_client=mock_n8n,
        )
        await dispatch_delivery_truck(
            delivery_code=code,
            settings=cfg,
            db_path=str(isolated_db),
            ghl_http_client=mock_ghl,
            n8n_http_client=mock_n8n,
        )

    assert "/contacts/upsert" in ghl_calls
    assert "/opportunities/upsert" in ghl_calls
    assert [c["eventType"] for c in n8n_calls] == [
        "DELIVERY_SOFT_RESERVED",
        "CARD_PAYMENT_CONFIRMED",
        "TRUCK_DISPATCHED",
    ]

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/voice/ws?buyer_name=Juan+Morales") as ws:
            g = ws.receive_json()
            assert g["type"] == "ca_632_greeting"
            ws.send_json({"type": "user_utterance", "text": "Do you have 30 Commercial Solar Panels?"})
            u = ws.receive_json()
            assert "Solar" in u["spoken_text"]
            assert "500" not in u["spoken_text"]
            ws.send_json({"type": "end_call", "duration_seconds": 25})
            done = ws.receive_json()
            assert done["type"] == "call_synced"
