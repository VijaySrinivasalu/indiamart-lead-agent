from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from app.config import DEFAULT_MIN_QTY, EXCLUDED_KEYWORDS, SERVICEABLE_STATES
from app.db import utc_now_iso
from app.intake.normalizer import NormalizedLead


@dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    status: str  # ELIGIBLE | REJECTED | CAP_EXCEEDED
    score: int
    matched_sku: str | None
    reason: str
    requires_consume: bool


def get_credit_balance(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(SUM(credits_delta), 0) AS bal FROM credit_ledger").fetchone()
    return int(row["bal"]) if row else 0


def get_daily_credits_spent(conn: sqlite3.Connection, day_prefix: str | None = None) -> int:
    day = day_prefix or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        """
        SELECT COALESCE(SUM(-credits_delta), 0) AS spent
        FROM credit_ledger
        WHERE action = 'CONSUME' AND created_at LIKE ?
        """,
        (f"{day}%",),
    ).fetchone()
    return int(row["spent"]) if row else 0


def match_product(conn: sqlite3.Connection, text: str) -> tuple[str | None, float | None, int]:
    """Match normalized lead text against SQLite products/synonyms deterministically."""
    haystack = text.lower()
    rows = conn.execute("SELECT sku, name, synonyms_json, moq_qty FROM products WHERE active = 1").fetchall()
    best_sku: str | None = None
    best_moq: float | None = None
    best_score = 0

    for row in rows:
        name = str(row["name"]).lower()
        synonyms = json.loads(row["synonyms_json"])
        if name in haystack:
            return str(row["sku"]), float(row["moq_qty"]), 45
        for syn in synonyms:
            syn_l = str(syn).lower()
            if syn_l in haystack:
                score = 40
                if score > best_score:
                    best_score = score
                    best_sku = str(row["sku"])
                    best_moq = float(row["moq_qty"])

        # Token overlap fallback
        tokens = {t for t in name.split() if len(t) > 2}
        overlap = sum(1 for t in tokens if t in haystack)
        if overlap >= 2:
            score = min(35, overlap * 12)
            if score > best_score:
                best_score = score
                best_sku = str(row["sku"])
                best_moq = float(row["moq_qty"])

    return best_sku, best_moq, best_score


def evaluate_eligibility(
    conn: sqlite3.Connection,
    lead: NormalizedLead,
    *,
    daily_credit_cap: int,
) -> EligibilityResult:
    """Deterministic Lead Engine gate: zero LLM calls on acceptance/credit decisions."""
    combined = f"{lead.product_name} {lead.message}".lower()

    for kw in EXCLUDED_KEYWORDS:
        if kw in combined:
            return EligibilityResult(
                eligible=False,
                status="REJECTED",
                score=0,
                matched_sku=None,
                reason=f"Excluded keyword matched: {kw}",
                requires_consume=False,
            )

    matched_sku, sku_moq, product_score = match_product(conn, combined)
    if not matched_sku:
        return EligibilityResult(
            eligible=False,
            status="REJECTED",
            score=10,
            matched_sku=None,
            reason="No matching catalog product/synonym",
            requires_consume=False,
        )

    score = product_score

    # Geography check (blank state is allowed for discovery; explicit non-serviceable state is rejected)
    state_norm = lead.state.strip().lower()
    if state_norm:
        if state_norm in SERVICEABLE_STATES:
            score += 20
        else:
            return EligibilityResult(
                eligible=False,
                status="REJECTED",
                score=score,
                matched_sku=matched_sku,
                reason=f"Non-serviceable state: {lead.state}",
                requires_consume=False,
            )
    else:
        score += 5

    # Quantity check (missing qty is NOT rejected — SDR will qualify it; explicit below-MOQ is rejected)
    min_qty = sku_moq or DEFAULT_MIN_QTY
    if lead.parsed_qty is not None:
        if lead.parsed_qty < min_qty * 0.5:
            return EligibilityResult(
                eligible=False,
                status="REJECTED",
                score=score,
                matched_sku=matched_sku,
                reason=f"Quantity {lead.parsed_qty} below minimum threshold ({min_qty})",
                requires_consume=False,
            )
        score += 25 if lead.parsed_qty >= min_qty else 10
    else:
        score += 5

    if lead.sender_mobile:
        score += 10

    requires_consume = lead.query_type == "B" and not lead.sender_mobile
    if lead.query_type == "B":
        spent_today = get_daily_credits_spent(conn)
        balance = get_credit_balance(conn)
        if spent_today >= daily_credit_cap:
            return EligibilityResult(
                eligible=False,
                status="CAP_EXCEEDED",
                score=score,
                matched_sku=matched_sku,
                reason=f"Daily credit cap reached ({spent_today}/{daily_credit_cap})",
                requires_consume=requires_consume,
            )
        if balance <= 0:
            return EligibilityResult(
                eligible=False,
                status="CAP_EXCEEDED",
                score=score,
                matched_sku=matched_sku,
                reason="Insufficient credit balance (0)",
                requires_consume=requires_consume,
            )

    return EligibilityResult(
        eligible=True,
        status="ELIGIBLE",
        score=min(100, score),
        matched_sku=matched_sku,
        reason="Matched product & eligibility rules",
        requires_consume=requires_consume,
    )


def consume_lead_credit(conn: sqlite3.Connection, lead_id: int) -> tuple[bool, int]:
    """Idempotently debit 1 credit for consuming a BuyLead. Returns (debited_now, balance_after)."""
    idem_key = f"consume_lead_{lead_id}"
    existing = conn.execute(
        "SELECT balance_after FROM credit_ledger WHERE idempotency_key = ?",
        (idem_key,),
    ).fetchone()
    if existing:
        return False, int(existing["balance_after"])

    bal = get_credit_balance(conn)
    if bal <= 0:
        raise ValueError("Insufficient credit balance")

    new_bal = bal - 1
    conn.execute(
        """
        INSERT INTO credit_ledger (lead_id, action, credits_delta, balance_after, idempotency_key, created_at)
        VALUES (?, 'CONSUME', -1, ?, ?, ?)
        """,
        (lead_id, new_bal, idem_key, utc_now_iso()),
    )
    conn.execute(
        "UPDATE leads SET status = 'CONSUMED', updated_at = ? WHERE id = ?",
        (utc_now_iso(), lead_id),
    )
    return True, new_bal
