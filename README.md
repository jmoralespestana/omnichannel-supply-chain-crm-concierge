# Omnichannel B2B Supply-Chain, 4-State ERP Soft-Reservation, Card Checkout & GoHighLevel v2 + n8n Concierge

Production-grade full-stack reference system (**Apex Industrial Supply**) connecting **Omnichannel Voice & Chat Order Intake**, **4-Bucket ERP Warehouse Soft-Reservations (`#DLV-XXXXX`)**, **Inbound Factory Supply-Line Allocations (`#SUP-XXXX`)**, **Automated HTML Order Emails + Corporate Card Checkout**, **GoHighLevel (`GHL`) API v2**, and a **Queue-Mode `n8n` Event Bus**.

---

## End-to-End Architecture

```mermaid
flowchart LR
    subgraph Intake["Omnichannel Buyer & Voice Channels"]
        CHAT["Web / SMS / Email Order Desk"]
        VOICE["Sofia Bidirectional Voice WS\n(Hands-Free Mic VAD + Journey-F Neural TTS + CA § 632)"]
    end

    subgraph ERP["FastAPI 4-Bucket ERP & Checkout Core (:8095)"]
        PARSER["Multi-SKU Order Parser\n& BIGINT Cent Pricing"]
        LEDGER[("SQLite WAL 4-State Ledger\n• Physical On-Hand (e.g. 500)\n• Soft-Reserved (#DLV-XXXXX)\n• Available-to-Promise (450)\n• Inbound Supply (#SUP-XXXX)")]
        MAIL["HTML Confirmation Outbox\n+ Hosted Card Checkout (/checkout/DLV)"]
        HITL["Staff HITL & Dispatch Dock\n(Deducts On-Hand on Truck Dispatch)"]
    end

    subgraph Sync["Live External Orchestration"]
        GHL["GoHighLevel Cloud API v2\nContacts · Notes · Tags · 4-Stage Pipeline"]
        N8N["n8n v2 Queue-Mode Cluster\nPOST /webhook/apex-delivery-event\n(apexDeliveryLedger + Telegram Ops)"]
    end

    CHAT & VOICE --> PARSER --> LEDGER
    LEDGER --> MAIL --> HITL
    LEDGER --> GHL
    LEDGER --> N8N
```

---

## Core Engineering Highlights

1. **True 4-Bucket Warehouse & Inbound Supply-Line State Machine (`app/services/fulfillment.py`)**
   - **Soft-Reservation Without Premature Stock Deduction**: Scheduling a multi-item delivery (e.g., `50x CEDAR-6FT` + `15x BRKR-200A` under `#DLV-10421`) moves units into `Reserved` (`On-Hand: 500 | Reserved: 50 | Available: 450`). Physical `On-Hand` is **only** decremented (`500 → 450`) when warehouse staff clicks **`🚚 Dispatch Truck`**.
   - **Automatic Inbound Supply-Line Shortfall Resolution (`#SUP-8840`)**: When a customer requests more units than floor availability (e.g., `10x 5-Ton Rooftop HVAC Units` when only `4` are on the floor), the agent inspects incoming factory shipments (`#SUP-8840` arriving `Fri, Dec 5 · 08:00 AM` with `+15` units) and offers **Consolidated Delayed Delivery** or **Split Shipment**, allocating the exact `6`-unit shortfall against `#SUP-8840`.

2. **Automated HTML Order Emails & Corporate Card Checkout (`app/adapters/mailer.py`, `/checkout/{delivery_code}`)**
   - Every scheduled delivery dispatches an itemized HTML confirmation email with an HMAC-signed **Corporate Card Checkout** link (`/checkout/DLV-XXXXX`).
   - Authorizing card payment transitions the delivery to `PAID_CONFIRMED`, sends a paid receipt, advances the **GoHighLevel API v2 Opportunity** to `4. Card Paid & Dispatched`, and triggers the **n8n** fulfillment bus.

3. **Zero-Data-Loss Dual-Write to GoHighLevel API v2 + n8n Queue Cluster (`app/adapters/crm.py`, `app/adapters/n8n_bus.py`)**
   - Commits every state transition locally in `SQLite WAL` first, then upserts GoHighLevel Contacts, Notes, Tags, and Pipeline Opportunities (`Version: 2021-07-28`) alongside live webhook events to `n8n` (`Sync delivery reservation, inbound supply hold, and card payment`).
   - Includes `POST /api/v1/webhooks/ghl/inbound` to automatically lock `HUMAN_TAKEN_OVER` and silence the AI whenever a human dispatcher replies from GoHighLevel.

---

## Quickstart

```bash
chmod +x scripts/start_local_demo.sh
uv run pytest -v
./scripts/start_local_demo.sh
```

Open `http://localhost:8095/` to walk through:
1. **View 1 — Contractor Order Desk**: Live 4-state inventory table + guided multi-item inquiry, `#DLV` soft-reservation, and `#SUP-8840` supply-line hold.
2. **View 2 — Customer Email & Card Checkout**: Instant HTML order confirmation emails + 1-click corporate card authorization (`4242`).
3. **View 3 — Warehouse, GHL v2 & n8n Cockpit**: Loading-dock truck dispatch (`500 → 450` physical deduction), live GoHighLevel Kanban, HITL takeover, and real-time sync inspector.

---

## Author

**Juan Ignacio Morales Pestana** — Principal AI Systems & Backend Engineer  
- Website: [juanignaciomorales.com](https://juanignaciomorales.com)  
- LinkedIn: [linkedin.com/in/jimoralespestana](https://www.linkedin.com/in/jimoralespestana/)  
- GitHub: [@jmoralespestana](https://github.com/jmoralespestana)
