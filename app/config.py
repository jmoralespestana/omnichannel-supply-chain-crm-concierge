from __future__ import annotations

import os
import ssl
from typing import Literal

import certifi
from pydantic_settings import BaseSettings, SettingsConfigDict


def build_tls_context() -> ssl.SSLContext:
    """Builds a TLS context combining Mozilla certifi root CAs + any host SSL_CERT_FILE CA."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    extra_ca = os.environ.get("SSL_CERT_FILE", "").strip()
    if extra_ca and os.path.isfile(extra_ca):
        try:
            ctx.load_verify_locations(cafile=extra_ca)
        except Exception:
            pass
    return ctx


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: str = "development"
    APP_PORT: int = 8095
    SQLITE_DB_PATH: str = "./data/apex_supply.db"
    DEMO_ACCESS_PIN: str = ""
    CHECKOUT_HMAC_SECRET: str = "apex-demo-hmac-secret-2026"

    VOICE_PROVIDER: Literal["gemini_live", "retell"] = "gemini_live"
    CRM_PROVIDER: Literal["dual_ghl", "local_only"] = "dual_ghl"
    CALIFORNIA_TWO_PARTY_CONSENT: bool = True

    GEMINI_API_KEY: str = ""
    VERTEX_USE_ADC: bool = True
    VERTEX_PROJECT_ID: str = ""
    VERTEX_LOCATION: str = "us-central1"
    GEMINI_MODEL: str = "gemini-2.5-flash"

    GHL_BASE_URL: str = "https://services.leadconnectorhq.com"
    GHL_API_VERSION: str = "2021-07-28"
    GHL_ACCESS_TOKEN: str = ""
    GHL_LOCATION_ID: str = ""
    GHL_PIPELINE_ID: str = ""
    GHL_STAGE_INQUIRY_ID: str = ""
    GHL_STAGE_RESERVED_ID: str = ""
    GHL_STAGE_INBOUND_HOLD_ID: str = ""
    GHL_STAGE_PAID_DISPATCHED_ID: str = ""

    N8N_DELIVERY_WEBHOOK_URL: str = "https://n8n.juanignaciomorales.com/webhook/apex-delivery-event"
    N8N_NOTIFY_TELEGRAM_ON_PAY: bool = True

    SMTP_HOST: str = ""
    SMTP_PORT: int = 465
    SMTP_USER: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM_EMAIL: str = "orders@apexsupply-demo.com"

    @property
    def ghl_live_configured(self) -> bool:
        return bool(self.GHL_ACCESS_TOKEN.strip() and self.GHL_LOCATION_ID.strip())

    @property
    def n8n_configured(self) -> bool:
        return bool(self.N8N_DELIVERY_WEBHOOK_URL.strip())

    @property
    def smtp_configured(self) -> bool:
        return bool(self.SMTP_HOST.strip() and self.SMTP_USER.strip() and self.SMTP_PASS.strip())


def get_settings() -> Settings:
    return Settings()
