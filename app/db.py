from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import DEFAULT_PRODUCTS


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unique_query_id TEXT NOT NULL UNIQUE,
    query_type TEXT NOT NULL,
    query_time TEXT,
    source_mode TEXT NOT NULL DEFAULT 'push_api',
    sender_name TEXT,
    sender_mobile TEXT,
    sender_email TEXT,
    company TEXT,
    city TEXT,
    state TEXT,
    pincode TEXT,
    product_name TEXT,
    message TEXT,
    parsed_qty REAL,
    matched_sku TEXT,
    status TEXT NOT NULL DEFAULT 'SEEN',
    score INTEGER NOT NULL DEFAULT 0,
    eligibility_reason TEXT,
    handoff_human INTEGER NOT NULL DEFAULT 0,
    opt_out INTEGER NOT NULL DEFAULT 0,
    deal_value REAL,
    loss_reason TEXT,
    first_response_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unique_query_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT
);

CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    synonyms_json TEXT NOT NULL,
    moq_qty REAL NOT NULL,
    unit TEXT NOT NULL,
    min_price REAL NOT NULL,
    list_price REAL NOT NULL,
    max_discount_pct REAL NOT NULL,
    gst_rate REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS credit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER REFERENCES leads(id),
    action TEXT NOT NULL,
    credits_delta INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    direction TEXT NOT NULL,
    channel TEXT NOT NULL,
    message_kind TEXT NOT NULL DEFAULT 'freeform',
    body TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    external_message_id TEXT,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    error_code TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    sku TEXT NOT NULL,
    qty REAL NOT NULL,
    unit_price REAL NOT NULL,
    taxable_amount REAL NOT NULL,
    gst_rate REAL NOT NULL,
    gst_amount REAL NOT NULL,
    total_amount REAL NOT NULL,
    discount_pct REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'DRAFT',
    approved_by TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    stage TEXT NOT NULL,
    next_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SCHEDULED',
    stop_reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS consents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER REFERENCES leads(id),
    unique_query_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    purpose TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    inquiry_timestamp TEXT,
    opt_out_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS error_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    component TEXT NOT NULL,
    error_code TEXT,
    detail TEXT NOT NULL,
    lead_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sender_sessions (
    phone TEXT PRIMARY KEY,
    candidate_lead_ids_json TEXT,
    selected_lead_id INTEGER,
    updated_at TEXT NOT NULL
);
"""


def get_connection(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def db_session(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str, starting_credits: int = 100) -> None:
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        if "deal_value" not in existing_cols:
            conn.execute("ALTER TABLE leads ADD COLUMN deal_value REAL")
        if "loss_reason" not in existing_cols:
            conn.execute("ALTER TABLE leads ADD COLUMN loss_reason TEXT")
        msg_cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "external_message_id" not in msg_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN external_message_id TEXT")
        for p in DEFAULT_PRODUCTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO products
                (sku, name, synonyms_json, moq_qty, unit, min_price, list_price, max_discount_pct, gst_rate, active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    p["sku"],
                    p["name"],
                    json.dumps(p["synonyms"]),
                    p["moq_qty"],
                    p["unit"],
                    p["min_price"],
                    p["list_price"],
                    p["max_discount_pct"],
                    p["gst_rate"],
                ),
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO credit_ledger
            (lead_id, action, credits_delta, balance_after, idempotency_key, created_at)
            VALUES (NULL, 'SEED', ?, ?, 'seed_initial_credits', ?)
            """,
            (starting_credits, starting_credits, utc_now_iso()),
        )
