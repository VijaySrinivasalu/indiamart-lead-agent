from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.config import Settings
from app.db import utc_now_iso
from app.whatsapp import send_whatsapp_message


def calculate_and_store_quote(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_id: int,
    sku: str,
    qty: float,
    requested_unit_price: float | None = None,
) -> dict[str, Any]:
    """Deterministic Deal Desk: all prices, MOQ, discount bands & GST come strictly from SQLite."""
    product = conn.execute("SELECT * FROM products WHERE sku = ? AND active = 1", (sku,)).fetchone()
    if not product:
        raise ValueError(f"Unknown or inactive SKU: {sku}")

    list_price = float(product["list_price"])
    min_price = float(product["min_price"])
    max_disc = float(product["max_discount_pct"])
    gst_rate = float(product["gst_rate"])
    moq_qty = float(product["moq_qty"])

    unit_price = float(requested_unit_price) if requested_unit_price is not None else list_price
    discount_pct = max(0.0, round(((list_price - unit_price) / list_price) * 100.0, 2))

    taxable = round(qty * unit_price, 2)
    gst_amt = round(taxable * (gst_rate / 100.0), 2)
    total = round(taxable + gst_amt, 2)

    within_policy = unit_price >= min_price and discount_pct <= max_disc and qty >= moq_qty
    status = "APPROVED" if within_policy else "PENDING_APPROVAL"
    now = utc_now_iso()

    cur = conn.execute(
        """
        INSERT INTO quotes (
            lead_id, sku, qty, unit_price, taxable_amount, gst_rate, gst_amount,
            total_amount, discount_pct, status, approved_by, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            lead_id,
            sku,
            qty,
            unit_price,
            taxable,
            gst_rate,
            gst_amt,
            total,
            discount_pct,
            status,
            "auto_policy" if within_policy else None,
            now,
        ),
    )
    quote_id = int(cur.fetchone()["id"])

    conn.execute(
        """
        INSERT INTO audit_log (actor, action, entity_type, entity_id, after_json, created_at)
        VALUES ('deal_desk', 'QUOTE_CREATED', 'quote', ?, ?, ?)
        """,
        (
            str(quote_id),
            json.dumps(
                {
                    "lead_id": lead_id,
                    "sku": sku,
                    "qty": qty,
                    "unit_price": unit_price,
                    "total_amount": total,
                    "status": status,
                }
            ),
            now,
        ),
    )

    if status == "PENDING_APPROVAL":
        alert = (
            f"[Deal Desk Approval] Quote #{quote_id} for Lead #{lead_id}\n"
            f"SKU: {product['name']} | Qty: {qty} {product['unit']}\n"
            f"Requested: ₹{unit_price}/{product['unit']} ({discount_pct}% off; policy min ₹{min_price}, MOQ {moq_qty})\n"
            f"Total incl. {gst_rate}% GST: ₹{total:,.2f}\n"
            f"Reply: APPROVE {quote_id}  or  REJECT {quote_id}"
        )
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=settings.rep_wa_number or "910000000001",
            body=alert,
            message_kind="rep_alert",
            idempotency_key=f"quote_approval_{quote_id}",
        )

    return {
        "quote_id": quote_id,
        "sku": sku,
        "product_name": str(product["name"]),
        "unit": str(product["unit"]),
        "qty": qty,
        "unit_price": unit_price,
        "taxable_amount": taxable,
        "gst_rate": gst_rate,
        "gst_amount": gst_amt,
        "total_amount": total,
        "discount_pct": discount_pct,
        "status": status,
    }


def format_quote_for_buyer(q: dict[str, Any]) -> str:
    return (
        f"Quote #{q['quote_id']} — {q['product_name']}\n"
        f"Qty: {q['qty']:g} {q['unit']} @ ₹{q['unit_price']:,.2f}/{q['unit']}\n"
        f"Taxable: ₹{q['taxable_amount']:,.2f} + GST ({q['gst_rate']:g}%): ₹{q['gst_amount']:,.2f}\n"
        f"Total: ₹{q['total_amount']:,.2f}\n"
        f"Reply if you'd like to confirm dispatch or request a sample."
    )


def decide_quote(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    quote_id: int,
    approve: bool,
    actor: str = "rep",
) -> dict[str, Any]:
    quote = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    if not quote:
        raise ValueError(f"Quote #{quote_id} not found")

    new_status = "APPROVED" if approve else "REJECTED"
    conn.execute(
        "UPDATE quotes SET status = ?, approved_by = ? WHERE id = ?",
        (new_status, actor, quote_id),
    )

    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (int(quote["lead_id"]),)).fetchone()
    product = conn.execute("SELECT name, unit FROM products WHERE sku = ?", (str(quote["sku"]),)).fetchone()

    if approve and lead and product:
        q_dict = {
            "quote_id": quote_id,
            "product_name": str(product["name"]),
            "unit": str(product["unit"]),
            "qty": float(quote["qty"]),
            "unit_price": float(quote["unit_price"]),
            "taxable_amount": float(quote["taxable_amount"]),
            "gst_rate": float(quote["gst_rate"]),
            "gst_amount": float(quote["gst_amount"]),
            "total_amount": float(quote["total_amount"]),
        }
        send_whatsapp_message(
            conn,
            settings,
            lead_id=int(lead["id"]),
            to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
            body=format_quote_for_buyer(q_dict),
            message_kind="freeform",
            idempotency_key=f"approved_quote_send_{quote_id}",
        )
        conn.execute(
            "UPDATE leads SET status = 'QUOTED', updated_at = ? WHERE id = ?",
            (utc_now_iso(), int(lead["id"])),
        )

    return {"quote_id": quote_id, "status": new_status}
