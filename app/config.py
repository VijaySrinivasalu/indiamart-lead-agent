from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("INDIAMART_DB_PATH", str(BASE_DIR / "data" / "indiamart_poc.db"))
    database_url: str = os.getenv("DATABASE_URL", "")
    daily_credit_cap: int = int(os.getenv("DAILY_CREDIT_CAP", "10"))
    credit_starting_balance: int = int(os.getenv("CREDIT_STARTING_BALANCE", "100"))
    llm_base_url: str = os.getenv("LLM_BASE_URL", "")
    llm_model: str = os.getenv("LLM_MODEL", "qwen2.5-coder:7b")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    meta_wa_token: str = os.getenv("META_WA_TOKEN", "")
    meta_phone_number_id: str = os.getenv("META_PHONE_NUMBER_ID", "")
    rep_wa_number: str = os.getenv("REP_WA_NUMBER", "")
    buyer_test_wa_number: str = os.getenv("BUYER_TEST_WA_NUMBER", "")
    imap_host: str = os.getenv("IMAP_HOST", "imap.gmail.com")
    imap_port: int = int(os.getenv("IMAP_PORT", "993"))
    imap_user: str = os.getenv("IMAP_USER", "")
    imap_password: str = os.getenv("IMAP_PASSWORD", "")
    imap_folder: str = os.getenv("IMAP_FOLDER", "INBOX")
    imap_sender_filter: str = os.getenv("IMAP_SENDER_FILTER", "indiamart.com")
    dashboard_password: str = os.getenv("DASHBOARD_PASSWORD", "")
    meta_app_secret: str = os.getenv("META_APP_SECRET", "")
    meta_wa_verify_token: str = os.getenv("META_WA_VERIFY_TOKEN", "")
    company_name: str = os.getenv("COMPANY_NAME", "Tirupur Textiles")
    company_city: str = os.getenv("COMPANY_CITY", "Tirupur")
    company_gst: str = os.getenv("COMPANY_GST", "")
    company_catalog_url: str = os.getenv("COMPANY_CATALOG_URL", "")
    company_trust_badge: str = os.getenv("COMPANY_TRUST_BADGE", "GST Verified ✅ | IndiaMART Verified Supplier")


# Pilot Tirupur textile/yarn catalog & deterministic rules (editable without touching prompts)
DEFAULT_PRODUCTS = [
    {
        "sku": "YARN-30S-COMBED",
        "name": "30s Combed Cotton Yarn",
        "synonyms": ["30s cotton yarn", "30s combed", "cotton yarn 30", "30s hosiery yarn", "yarn 30s"],
        "moq_qty": 100,
        "unit": "kg",
        "min_price": 275.0,
        "list_price": 295.0,
        "max_discount_pct": 5.0,
        "gst_rate": 5.0,
    },
    {
        "sku": "YARN-40S-COMBED",
        "name": "40s Combed Cotton Yarn",
        "synonyms": ["40s cotton yarn", "40s combed", "cotton yarn 40", "40s hosiery yarn"],
        "moq_qty": 100,
        "unit": "kg",
        "min_price": 310.0,
        "list_price": 330.0,
        "max_discount_pct": 5.0,
        "gst_rate": 5.0,
    },
    {
        "sku": "FAB-SJ-180GSM",
        "name": "Single Jersey Knitted Fabric 180 GSM",
        "synonyms": ["single jersey", "knitted fabric", "180 gsm", "tshirt fabric", "cotton jersey"],
        "moq_qty": 150,
        "unit": "kg",
        "min_price": 340.0,
        "list_price": 365.0,
        "max_discount_pct": 6.0,
        "gst_rate": 5.0,
    },
    {
        "sku": "FAB-LOOP-260GSM",
        "name": "Loopknit Fleece Fabric 260 GSM",
        "synonyms": ["loopknit", "fleece fabric", "hoodie fabric", "260 gsm", "french terry"],
        "moq_qty": 200,
        "unit": "kg",
        "min_price": 380.0,
        "list_price": 410.0,
        "max_discount_pct": 6.0,
        "gst_rate": 5.0,
    },
    {
        "sku": "FAB-PIQUE-220GSM",
        "name": "Cotton Pique Polo Fabric 220 GSM",
        "synonyms": ["pique fabric", "polo fabric", "220 gsm", "matty fabric"],
        "moq_qty": 150,
        "unit": "kg",
        "min_price": 360.0,
        "list_price": 385.0,
        "max_discount_pct": 5.0,
        "gst_rate": 5.0,
    },
]

EXCLUDED_KEYWORDS = [
    "second hand machine",
    "used sewing",
    "polyester waste",
    "retail 1 piece",
    "single piece",
    "job work only",
]

SERVICEABLE_STATES = {
    "tamil nadu",
    "karnataka",
    "kerala",
    "andhra pradesh",
    "telangana",
    "maharashtra",
    "gujarat",
    "delhi",
    "ncr",
    "haryana",
    "uttar pradesh",
    "west bengal",
}

DEFAULT_MIN_QTY = 50


def get_settings() -> Settings:
    return Settings()
