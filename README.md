# Omnichannel B2B Supply-Chain, Bidirectional Voice AI, 4-State ERP & GoHighLevel v2 + n8n Concierge

Production-grade full-stack reference system (**Apex Industrial Supply**) connecting **Bidirectional Live Voice & Omnichannel Order Intake (`Sofia` — Vertex AI Gemini 2.5 Flash + Google Cloud `Journey-F` Neural TTS)**, **Strict B2B Purchasing Confidentiality**, **4-State ERP Soft-Reservations (`#DLV-XXXXX`)**, **Additional Supply Purchase Orders (`#PO-XXXXX`) with Manager HITL Approval**, **HTML Order Emails + Corporate Card Checkout**, **GoHighLevel (`GHL`) API v2**, and a **Queue-Mode `n8n` Event Bus**.

---

## End-to-End Architecture

```mermaid
flowchart LR
    subgraph Intake["Omnichannel Buyer & Bidirectional Voice"]
        CHAT["Web / SMS / Email Order Desk"]
        VOICE["Sofia Bidirectional Voice WS\n(Hands-Free Mic VAD + Journey-F Neural TTS + CA § 632)"]
    end

    subgraph ERP["FastAPI 3-Tier ERP & Confidentiality Boundary (:8095)"]
        BOUNDARY["Sanitized Tool Inference\n(Zero Hardcoded Stock · Strips #SUP/#PO/Vendor from Caller)"]
        LEDGER[("SQLite WAL Ledger\n• On-Hand (e.g. 500 SOLAR-PANEL)\n• Soft-Reserved (#DLV-XXXXX)\n• Scheduled Restock (#SUP-XXXX)\n• Supplemental PO (#PO-XXXXX)")]
        HITL["Supply Ops Manager Cockpit\n• Approves #PO-XXXXX → Unlocks Card Link\n• Dispatches Truck → Deducts On-Hand"]
        MAIL["Confidential HTML Outbox\n+ Hosted Card Checkout (/checkout/DLV)"]
    end

    subgraph Sync["Live External Orchestration"]
        GHL["GoHighLevel Cloud API v2\nContacts · Internal Ops Notes · 4-Stage Pipeline"]
        N8N["n8n v2 Queue-Mode Cluster\nPOST /webhook/apex-delivery-event\n(apexDeliveryLedger + Ops Alerts)"]
    end

    CHAT & VOICE --> BOUNDARY --> LEDGER
    LEDGER --> HITL --> MAIL
    LEDGER --> GHL
    LEDGER --> N8N
```

---

## Core Engineering Highlights

1. **Zero Hardcoded Catalog in Prompts + Defense-in-Depth B2B Confidentiality (`app/db.py`, `app/adapters/voice.py`)**
   - `SOFIA_VOICE_SYSTEM_POLICIES` contains **only** behavioral and confidentiality rules — zero hardcoded SKUs, prices, dates, or inventory counts. Everything is inferred dynamically at runtime via `evaluate_order_feasibility` and `place_or_reserve_customer_order`.
   - `sanitize_inventory_for_customer_agent()` strips internal purchasing metadata (`#SUP-8840`, vendor names, incoming batch sizes, and total warehouse counts) before returning to the LLM or customer UI/emails, while preserving full `#SUP` and `#PO` traceability inside the Ops Cockpit, GoHighLevel internal notes, and `n8n`.

2. **3-Tier ERP Soft-Reservation & Manager-Approved Additional Supply Orders (`app/services/fulfillment.py`)**
   - **Tier 1 — Immediate In-Stock Soft-Reserve**: Ordering `50x SOLAR-PANEL` moves units into `Soft-Reserved` (`On-Hand: 500 | Reserved: 50 | Available: 450`) without prematurely deducting physical stock until warehouse staff clicks **`🚚 Dispatch Truck`**.
   - **Tier 2 — Scheduled Restock Coverage**: Ordering `10x POWER-INVERTER` (`4` on floor) dynamically allocates the `6`-unit shortfall against Friday's scheduled restock without leaking internal `#SUP-8840` details to the caller.
   - **Tier 3 — Excess Demand → Additional Supply Order (`#PO-5001`) Pending Manager Approval**: Ordering `22x POWER-INVERTER` exceeds even Friday's restock (`19` max). The engine holds the `19` units, creates **`#PO-5001` (`+3` units) in `PENDING_MANAGER_APPROVAL`**, and **locks corporate card payment** until the Manager clicks **`✅ Approve Additional Supply Order`** in the Cockpit — which automatically unlocks and emails the customer's card payment link.

3. **Zero-Data-Loss Dual-Write to GoHighLevel API v2 + n8n Queue Cluster (`app/adapters/crm.py`, `app/adapters/n8n_bus.py`)**
   - Commits every state transition locally in `SQLite WAL` first, then upserts GoHighLevel Contacts, Notes, Tags, and Pipeline Opportunities (`Version: 2021-07-28`) alongside live webhook events to `n8n` (`Sync delivery reservation, inbound supply hold, and card payment`).

---

## Quickstart

```bash
chmod +x scripts/start_local_demo.sh
uv run pytest -v
./scripts/start_local_demo.sh
```

Open `http://localhost:8095/` to test live microphone voice with Sofia, 3-tier supply allocation, Manager `#PO` approval, corporate card checkout (`4242`), and GoHighLevel + `n8n` Dual-Write.

---

## Author

**Juan Ignacio Morales Pestana** — Principal AI Systems & Backend Engineer  
- Website: [juanignaciomorales.com](https://juanignaciomorales.com)  
- LinkedIn: [linkedin.com/in/jimoralespestana](https://www.linkedin.com/in/jimoralespestana/)  
- GitHub: [@jmoralespestana](https://github.com/jmoralespestana)
