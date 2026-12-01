from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

PipelineStage = Literal[
    "INQUIRY_STOCK_CHECK",
    "SOFT_RESERVED_DELIVERY",
    "INBOUND_SUPPLY_HOLD",
    "CARD_PAID_DISPATCHED",
]
HitlState = Literal["AI_AUTONOMOUS", "PENDING_HITL", "HUMAN_TAKEN_OVER"]
DeliveryStatus = Literal[
    "SOFT_RESERVED",
    "INBOUND_RESERVED",
    "PAID_CONFIRMED",
    "DISPATCHED",
]

CA_TWO_PARTY_NOTICE_EN = (
    "Thank you for calling Apex Industrial Supply. "
    "For quality assurance and California two-party consent compliance, "
    "this call is recorded and assisted initially by Marcus, our AI supply-chain desk."
)

TAX_RATE_BPS = 825  # 8.25% commercial sales tax in integer basis points


@dataclass(frozen=True)
class SeedInventorySKU:
    sku: str
    name: str
    category: str
    unit: str
    unit_price_cents: int
    initial_on_hand_qty: int
    inbound_ref: str
    inbound_total_qty: int
    inbound_arrival_date: str
    inbound_arrival_display: str
    supplier_name: str
    keywords: tuple[str, ...]

    def to_seed_dict(self) -> dict[str, Any]:
        return asdict(self)


SEED_CATALOG: tuple[SeedInventorySKU, ...] = (
    SeedInventorySKU(
        sku="CEDAR-6FT",
        name="6ft Western Red Cedar Fence Panel",
        category="Structural Lumber",
        unit="panel",
        unit_price_cents=6_850,  # $68.50
        initial_on_hand_qty=500,
        inbound_ref="SUP-9102",
        inbound_total_qty=200,
        inbound_arrival_date="2026-12-10",
        inbound_arrival_display="Thu, Dec 10 · 08:00 AM",
        supplier_name="Pacific Timber Mill",
        keywords=("cedar", "fence", "panel", "panels", "cedar-6ft"),
    ),
    SeedInventorySKU(
        sku="BRKR-200A",
        name="200A Commercial Main Breaker Panel",
        category="Electrical Distribution",
        unit="panel",
        unit_price_cents=28_500,  # $285.00
        initial_on_hand_qty=120,
        inbound_ref="SUP-9105",
        inbound_total_qty=60,
        inbound_arrival_date="2026-12-09",
        inbound_arrival_display="Wed, Dec 9 · 09:00 AM",
        supplier_name="Eaton Electrical West",
        keywords=("breaker", "breakers", "200a", "electrical panel", "brkr-200a"),
    ),
    SeedInventorySKU(
        sku="PEX-COIL-300",
        name="300ft 3/4-in PEX-A Supply Pipe Coil",
        category="Commercial Plumbing",
        unit="coil",
        unit_price_cents=14_200,  # $142.00
        initial_on_hand_qty=200,
        inbound_ref="SUP-9108",
        inbound_total_qty=100,
        inbound_arrival_date="2026-12-11",
        inbound_arrival_display="Fri, Dec 11 · 07:30 AM",
        supplier_name="Uponor North America",
        keywords=("pex", "coil", "coils", "plumbing", "pipe", "pex-coil-300"),
    ),
    SeedInventorySKU(
        sku="HVAC-RTU-5T",
        name="5-Ton Commercial Rooftop HVAC Unit",
        category="Mechanical & HVAC",
        unit="unit",
        unit_price_cents=485_000,  # $4,850.00
        initial_on_hand_qty=4,  # Low on-hand to trigger live Inbound Supply-Line check!
        inbound_ref="SUP-8840",
        inbound_total_qty=15,
        inbound_arrival_date="2026-12-05",
        inbound_arrival_display="Fri, Dec 5 · 08:00 AM",
        supplier_name="Carrier Commercial Factory",
        keywords=("hvac", "rooftop", "rtu", "5-ton", "5 ton", "air conditioning", "hvac-rtu-5t"),
    ),
    SeedInventorySKU(
        sku="THERM-PRO",
        name="Smart BACnet Commercial Thermostat",
        category="Controls & Automation",
        unit="unit",
        unit_price_cents=19_500,  # $195.00
        initial_on_hand_qty=80,
        inbound_ref="SUP-9112",
        inbound_total_qty=50,
        inbound_arrival_date="2026-12-08",
        inbound_arrival_display="Tue, Dec 8 · 10:00 AM",
        supplier_name="Honeywell Building Tech",
        keywords=("thermostat", "thermostats", "bacnet", "therm-pro"),
    ),
)

CATALOG_BY_SKU: dict[str, SeedInventorySKU] = {item.sku: item for item in SEED_CATALOG}


def compute_order_totals_cents(
    lines: list[dict[str, Any]], has_heavy_hvac: bool = False
) -> dict[str, int]:
    """Deterministic integer-cent (BIGINT) invoice calculator — zero LLM math."""
    subtotal_cents = sum(
        int(line["unit_price_cents"]) * int(line["requested_qty"]) for line in lines
    )
    freight_cents = 35_000 if has_heavy_hvac else (19_500 if subtotal_cents > 0 else 0)
    tax_cents = (subtotal_cents * TAX_RATE_BPS + 5_000) // 10_000
    total_cents = subtotal_cents + freight_cents + tax_cents
    return {
        "subtotal_cents": subtotal_cents,
        "freight_cents": freight_cents,
        "tax_cents": tax_cents,
        "total_cents": total_cents,
    }
