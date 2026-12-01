from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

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


def test_static_assets_and_initial_4_bucket_inventory(isolated_db: Path) -> None:
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/styles.css").status_code == 200
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/app.js").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        inv = client.get("/api/v1/inventory").json()["items"]
        cedar = next(i for i in inv if i["sku"] == "CEDAR-6FT")
        assert cedar["on_hand_qty"] == 500
        assert cedar["reserved_qty"] == 0
        assert cedar["available_qty"] == 500
        hvac = next(i for i in inv if i["sku"] == "HVAC-RTU-5T")
        assert hvac["on_hand_qty"] == 4
        assert hvac["inbound_ref"] == "SUP-8840"
        assert hvac["inbound_total_qty"] == 15


def test_full_erp_soft_reserve_supply_line_card_checkout_and_dispatch(isolated_db: Path) -> None:
    with TestClient(app) as client:
        # Step 1: Multi-item inquiry (in-stock + HVAC shortfall)
        r1 = client.post(
            "/api/v1/chat",
            json={
                "message": "Do you have 50 of the 6ft Cedar Fence Panels, 15 of the 200A Breaker Panels, and 10 of the 5-Ton Rooftop HVAC Units?",
            },
        ).json()
        assert r1["guardrail_triggered"] == "SUPPLY_LINE_SHORTFALL_ADVISORY"
        assert "SUP-8840" in r1["reply"]
        assert "500" in r1["reply"]

        # Step 2: Schedule in-stock items -> Soft-Reserve #DLV-10421 WITHOUT deducting physical On-Hand!
        r2 = client.post(
            "/api/v1/chat",
            json={
                "message": "Build the order for 50 Cedar Fence Panels and 15 200A Breaker Panels to deliver Thursday, Dec 3 at 09:30 AM.",
            },
        ).json()
        dlv1 = r2["delivery"]
        assert dlv1["delivery_code"] == "DLV-10421"
        assert dlv1["status"] == "SOFT_RESERVED"

        inv_after_res = client.get("/api/v1/inventory").json()["items"]
        cedar = next(i for i in inv_after_res if i["sku"] == "CEDAR-6FT")
        assert cedar["on_hand_qty"] == 500  # Physical stock NOT deducted yet!
        assert cedar["reserved_qty"] == 50
        assert cedar["available_qty"] == 450

        # Hosted checkout page renders 200 OK
        chk_page = client.get("/checkout/DLV-10421")
        assert chk_page.status_code == 200
        assert "DLV-10421" in chk_page.text

        # Step 3: Delay & reserve 10 HVAC units on Inbound Supply #SUP-8840 -> #DLV-10422
        r3 = client.post(
            "/api/v1/chat",
            json={
                "message": "Delay consolidated delivery for 10 5-Ton Rooftop HVAC Units until Friday, Dec 5 at 01:00 PM and reserve them.",
            },
        ).json()
        dlv2 = r3["delivery"]
        assert dlv2["delivery_code"] == "DLV-10422"
        assert dlv2["status"] == "INBOUND_RESERVED"
        assert dlv2["inbound_supply_ref"] == "SUP-8840"

        inv_after_sup = client.get("/api/v1/inventory").json()["items"]
        hvac = next(i for i in inv_after_sup if i["sku"] == "HVAC-RTU-5T")
        assert hvac["on_hand_qty"] == 4
        assert hvac["reserved_qty"] == 4
        assert hvac["available_qty"] == 0
        assert hvac["inbound_allocated_qty"] == 6
        assert hvac["inbound_free_qty"] == 9

        # Step 4: Confirm Card Payment on DLV-10421 -> PAID_CONFIRMED (On-Hand still 500 until truck leaves!)
        r_pay = client.post(
            "/api/v1/checkout/DLV-10421/pay",
            json={"cardholder_name": "Juan Ignacio Morales", "card_last4": "4242"},
        ).json()
        assert r_pay["status"] == "PAID_CONFIRMED"
        cedar_paid = next(
            i for i in client.get("/api/v1/inventory").json()["items"] if i["sku"] == "CEDAR-6FT"
        )
        assert cedar_paid["on_hand_qty"] == 500
        assert cedar_paid["reserved_qty"] == 50

        # Step 5: Warehouse Truck Dispatch -> Physical On-Hand drops 500 -> 450 and Reserved drops 50 -> 0!
        r_disp = client.post("/api/v1/deliveries/DLV-10421/dispatch").json()
        assert r_disp["status"] == "DISPATCHED"
        cedar_disp = next(
            i for i in client.get("/api/v1/inventory").json()["items"] if i["sku"] == "CEDAR-6FT"
        )
        assert cedar_disp["on_hand_qty"] == 450
        assert cedar_disp["reserved_qty"] == 0
        assert cedar_disp["available_qty"] == 450


async def test_live_ghl_v2_and_n8n_mock_transports_plus_hitl_and_ws(isolated_db: Path) -> None:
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
            message="Build the order for 20 PEX coils to deliver Thursday at 10:00 AM.",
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
            ws.send_json({"type": "user_utterance", "text": "Do you have 30 cedar fence panels?"})
            u = ws.receive_json()
            assert "CEDAR-6FT" in u["spoken_text"]
            ws.send_json({"type": "end_call", "duration_seconds": 25})
            done = ws.receive_json()
            assert done["type"] == "call_synced"
