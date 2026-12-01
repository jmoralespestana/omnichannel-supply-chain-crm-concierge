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
    "PENDING_SUPPLY_APPROVAL",
    "PAID_CONFIRMED",
    "DISPATCHED",
]

CA_TWO_PARTY_NOTICE_EN = (
    "Thank you for calling Apex Industrial Supply. "
    "For quality assurance and California two-party consent compliance, "
    "this call is recorded and assisted initially by Sofia, our AI supply-chain desk."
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
    supplemental_arrival_display: str
    supplier_name: str
    keywords: tuple[str, ...]

    def to_seed_dict(self) -> dict[str, Any]:
        return asdict(self)


# Voice-optimized B2B Commercial Solar & Electrical Supply Catalog:
# Crisp cognate names with zero embedded numbers so live STT never collides specs with quantities.
SEED_CATALOG: tuple[SeedInventorySKU, ...] = (
    SeedInventorySKU(
        sku="SOLAR-PANEL",
        name="Commercial Solar Panel",
        category="Solar Generation",
        unit="panel",
        unit_price_cents=24_000,  # $240.00
        initial_on_hand_qty=500,
        inbound_ref="SUP-9102",
        inbound_total_qty=200,
        inbound_arrival_date="2026-12-10",
        inbound_arrival_display="Thursday, December 10",
        supplemental_arrival_display="Tuesday, December 15",
        supplier_name="SunPower Industrial Manufacturing",
        keywords=("solar", "solar panel", "solar panels", "panel", "panels", "photovoltaic", "solar-panel"),
    ),
    SeedInventorySKU(
        sku="POWER-INVERTER",
        name="Hybrid Power Inverter",
        category="Power Conversion",
        unit="unit",
        unit_price_cents=145_000,  # $1,450.00
        initial_on_hand_qty=4,  # 4 on floor + 15 incoming on Fri Dec 5 (= 19 max before supplemental Manager PO)
        inbound_ref="SUP-8840",
        inbound_total_qty=15,
        inbound_arrival_date="2026-12-05",
        inbound_arrival_display="Friday, December 5",
        supplemental_arrival_display="Wednesday, December 10",
        supplier_name="Schneider Electric Factory",
        keywords=("inverter", "inverters", "power inverter", "power inverters", "hybrid inverter", "power-inverter"),
    ),
    SeedInventorySKU(
        sku="BATTERY-PACK",
        name="Lithium Battery Module",
        category="Energy Storage",
        unit="module",
        unit_price_cents=89_000,  # $890.00
        initial_on_hand_qty=120,
        inbound_ref="SUP-9105",
        inbound_total_qty=60,
        inbound_arrival_date="2026-12-09",
        inbound_arrival_display="Wednesday, December 9",
        supplemental_arrival_display="Monday, December 14",
        supplier_name="LG Commercial Energy",
        keywords=("battery", "batteries", "battery module", "battery modules", "battery pack", "lithium", "battery-pack"),
    ),
    SeedInventorySKU(
        sku="COPPER-CABLE",
        name="Armored Copper Cable Spool",
        category="Electrical Distribution",
        unit="spool",
        unit_price_cents=18_500,  # $185.00
        initial_on_hand_qty=200,
        inbound_ref="SUP-9108",
        inbound_total_qty=100,
        inbound_arrival_date="2026-12-11",
        inbound_arrival_display="Friday, December 11",
        supplemental_arrival_display="Wednesday, December 16",
        supplier_name="Southwire Commercial",
        keywords=("copper", "cable", "cables", "spool", "spools", "copper cable", "copper-cable"),
    ),
    SeedInventorySKU(
        sku="SMART-METER",
        name="Digital Smart Energy Meter",
        category="Telemetry & Controls",
        unit="meter",
        unit_price_cents=21_000,  # $210.00
        initial_on_hand_qty=80,
        inbound_ref="SUP-9112",
        inbound_total_qty=50,
        inbound_arrival_date="2026-12-08",
        inbound_arrival_display="Tuesday, December 8",
        supplemental_arrival_display="Friday, December 11",
        supplier_name="Siemens Grid Telemetry",
        keywords=("meter", "meters", "smart meter", "smart meters", "energy meter", "smart-meter"),
    ),
)

CATALOG_BY_SKU: dict[str, SeedInventorySKU] = {item.sku: item for item in SEED_CATALOG}


def compute_order_totals_cents(
    lines: list[dict[str, Any]], has_heavy_freight: bool = False
) -> dict[str, int]:
    """Deterministic integer-cent (BIGINT) invoice calculator — zero LLM math."""
    subtotal_cents = sum(
        int(line["unit_price_cents"]) * int(line["requested_qty"]) for line in lines
    )
    freight_cents = 35_000 if has_heavy_freight else (19_500 if subtotal_cents > 0 else 0)
    tax_cents = (subtotal_cents * TAX_RATE_BPS + 5_000) // 10_000
    total_cents = subtotal_cents + freight_cents + tax_cents
    return {
        "subtotal_cents": subtotal_cents,
        "freight_cents": freight_cents,
        "tax_cents": tax_cents,
        "total_cents": total_cents,
    }
