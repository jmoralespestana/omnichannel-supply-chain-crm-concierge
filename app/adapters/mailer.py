from __future__ import annotations

import asyncio
from email.message import EmailMessage
import smtplib
import ssl
from typing import Any

from app.config import Settings, get_settings
from app.db import get_connection, new_id, utc_now_iso


def _fmt_usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def render_order_confirmation_email_html(
    *,
    delivery_code: str,
    customer_name: str,
    company_name: str,
    status_label: str,
    scheduled_window: str,
    inbound_supply_ref: str,
    lines: list[dict[str, Any]],
    subtotal_cents: int,
    freight_cents: int,
    tax_cents: int,
    total_cents: int,
    checkout_url: str,
    is_paid: bool = False,
    card_last4: str = "",
) -> str:
    rows_html = "".join(
        f"""
        <tr>
          <td style="padding:8px 10px;border-bottom:1px solid #263241;font-family:monospace;color:#7dd3fc;">{ln['sku']}</td>
          <td style="padding:8px 10px;border-bottom:1px solid #263241;">{ln['product_name']}</td>
          <td style="padding:8px 10px;border-bottom:1px solid #263241;text-align:center;font-weight:700;">{ln['requested_qty']}</td>
          <td style="padding:8px 10px;border-bottom:1px solid #263241;font-size:12px;color:#cbd5e1;">
            {ln['reserved_from_on_hand_qty']} floor reserved
            {f" + {ln['allocated_from_inbound_qty']} on #{ln['inbound_ref']}" if ln['allocated_from_inbound_qty'] > 0 else ""}
          </td>
          <td style="padding:8px 10px;border-bottom:1px solid #263241;text-align:right;font-weight:700;">{_fmt_usd(ln['line_total_cents'])}</td>
        </tr>
        """
        for ln in lines
    )

    supply_banner = (
        f"""
        <div style="margin:12px 0;padding:10px 12px;border-radius:8px;background:rgba(245,158,11,0.14);border:1px solid rgba(245,158,11,0.4);color:#fde68a;font-size:13px;">
          <strong>Inbound Supply-Line Allocation Active (#{inbound_supply_ref}):</strong>
          Shortfall units are hard-allocated against incoming factory shipment #{inbound_supply_ref} so your entire delivery ships complete in your scheduled window.
        </div>
        """
        if inbound_supply_ref and inbound_supply_ref != "NONE"
        else ""
    )

    cta_block = (
        f"""
        <div style="margin-top:16px;padding:12px 14px;border-radius:8px;background:rgba(34,197,94,0.16);border:1px solid rgba(34,197,94,0.45);color:#bbf7d0;font-weight:700;">
          ✅ Card Payment Confirmed (Corporate Visa •••• {card_last4 or '4242'}) — Total Settled: {_fmt_usd(total_cents)} USD.
          Warehouse dispatch ticket is locked for {scheduled_window}.
        </div>
        """
        if is_paid
        else f"""
        <div style="margin-top:16px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:12px 14px;border-radius:8px;background:#162231;border:1px solid #38bdf8;">
          <div style="font-size:13px;color:#e2e8f0;">
            Inventory is <strong>soft-reserved</strong> under <code>{delivery_code}</code> (not yet deducted from physical floor stock). Confirm by card to release warehouse dispatch:
          </div>
          <a href="{checkout_url}" data-delivery="{delivery_code}" onclick="if(window.openCheckoutModal){{event.preventDefault();window.openCheckoutModal('{delivery_code}');}}"
             style="display:inline-block;background:#22c55e;color:#08110c;font-weight:800;text-decoration:none;padding:9px 16px;border-radius:7px;font-size:13px;">
            💳 Confirm &amp; Pay {_fmt_usd(total_cents)} by Card →
          </a>
        </div>
        """
    )

    return f"""
    <div style="background:#0f1722;color:#f1f5f9;padding:18px;border-radius:10px;border:1px solid #293548;font-family:system-ui,-apple-system,sans-serif;">
      <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #263241;padding-bottom:10px;margin-bottom:12px;">
        <div>
          <div style="font-weight:800;font-size:15px;color:#f8fafc;">APEX INDUSTRIAL SUPPLY · ORDER DESK</div>
          <div style="font-size:12px;color:#94a3b8;">To: {customer_name} ({company_name}) · Delivery Ref: <strong>{delivery_code}</strong></div>
        </div>
        <span style="background:#1e293b;border:1px solid #475569;padding:4px 10px;border-radius:999px;font-size:11px;font-weight:700;color:#7dd3fc;">{status_label}</span>
      </div>
      <div style="font-size:13px;color:#cbd5e1;margin-bottom:10px;">
        Scheduled Delivery Window: <strong style="color:#f8fafc;">{scheduled_window}</strong>
      </div>
      {supply_banner}
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:8px;">
        <thead>
          <tr style="color:#94a3b8;text-align:left;border-bottom:1px solid #334155;">
            <th style="padding:6px 10px;">SKU</th>
            <th style="padding:6px 10px;">Description</th>
            <th style="padding:6px 10px;text-align:center;">Qty</th>
            <th style="padding:6px 10px;">ERP Allocation</th>
            <th style="padding:6px 10px;text-align:right;">Line Total</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <div style="margin-top:12px;text-align:right;font-size:13px;color:#cbd5e1;">
        <div>Subtotal: <strong>{_fmt_usd(subtotal_cents)}</strong> · Commercial Freight: <strong>{_fmt_usd(freight_cents)}</strong> · Tax (8.25%): <strong>{_fmt_usd(tax_cents)}</strong></div>
        <div style="font-size:16px;color:#86efac;font-weight:800;margin-top:4px;">Total Due: {_fmt_usd(total_cents)} USD</div>
      </div>
      {cta_block}
    </div>
    """


def _send_smtp_sync(cfg: Settings, to_email: str, subject: str, html_body: str) -> bool:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.SMTP_FROM_EMAIL or cfg.SMTP_USER
    msg["To"] = to_email
    msg.set_content("View this order confirmation in an HTML-capable mail client.")
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(cfg.SMTP_HOST, cfg.SMTP_PORT, context=context, timeout=8) as server:
        server.login(cfg.SMTP_USER, cfg.SMTP_PASS)
        server.send_message(msg)
    return True


async def send_and_record_order_email(
    *,
    contact_id: str,
    delivery_code: str,
    to_email: str,
    subject: str,
    html_body: str,
    checkout_url: str,
    settings: Settings | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    delivery_mode = "BUILT_IN_INBOX"
    if cfg.smtp_configured:
        try:
            await asyncio.to_thread(_send_smtp_sync, cfg, to_email, subject, html_body)
            delivery_mode = "SMTP_AND_BUILT_IN_INBOX"
        except Exception:
            delivery_mode = "BUILT_IN_INBOX_FALLBACK"

    eid = new_id()
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO emails_outbox (
                id, delivery_code, contact_id, to_email, subject,
                html_body, checkout_url, delivery_mode, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (eid, delivery_code, contact_id, to_email, subject, html_body, checkout_url, delivery_mode, now),
        )
        conn.commit()
    return {
        "email_id": eid,
        "delivery_code": delivery_code,
        "to_email": to_email,
        "subject": subject,
        "checkout_url": checkout_url,
        "delivery_mode": delivery_mode,
        "created_at": now,
    }
