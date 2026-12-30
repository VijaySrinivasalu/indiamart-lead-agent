from __future__ import annotations

import json
import sqlite3
from typing import Any

import httpx

from app.config import Settings
from app.db import utc_now_iso
from app.intake.normalizer import normalize_phone


def _log_error(
    conn: sqlite3.Connection,
    *,
    component: str,
    error_code: str,
    detail: str,
    lead_id: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO error_log (component, error_code, detail, lead_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (component, error_code, detail, lead_id, utc_now_iso()),
    )


def send_whatsapp_message(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_id: int,
    to_number: str,
    body: str,
    message_kind: str,  # 'template_opener' | 'freeform' | 'rep_alert'
    idempotency_key: str,
    quick_replies: list[str] | None = None,
) -> dict[str, Any]:
    """Send (or dry-run log) a WhatsApp message with strict idempotency."""
    existing = conn.execute(
        "SELECT id, status FROM messages WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    if existing:
        return {"sent_now": False, "status": str(existing["status"]), "message_id": int(existing["id"])}

    phone = normalize_phone(to_number)
    now = utc_now_iso()

    if not phone:
        cur = conn.execute(
            """
            INSERT INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, status, error_code, created_at)
            VALUES (?, 'outbound', 'whatsapp', ?, ?, ?, 'SKIPPED_NO_PHONE', 'NO_PHONE', ?)
            RETURNING id
            """,
            (lead_id, message_kind, body, idempotency_key, now),
        )
        return {"sent_now": False, "status": "SKIPPED_NO_PHONE", "message_id": int(cur.fetchone()["id"])}

    # Dry-run mode when Meta credentials are not configured (₹0 local simulation)
    if not settings.meta_wa_token or not settings.meta_phone_number_id:
        cur = conn.execute(
            """
            INSERT INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, status, created_at)
            VALUES (?, 'outbound', 'whatsapp', ?, ?, ?, 'SIMULATED_SENT', ?)
            RETURNING id
            """,
            (lead_id, message_kind, body, idempotency_key, now),
        )
        return {"sent_now": True, "status": "SIMULATED_SENT", "message_id": int(cur.fetchone()["id"])}

    url = f"https://graph.facebook.com/v21.0/{settings.meta_phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {settings.meta_wa_token}",
        "Content-Type": "application/json",
    }
    if quick_replies:
        payload = {
            "messaging_product": "whatsapp",
            "to": phone,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body[:1024]},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {"id": f"qr_{idx}", "title": title[:20]},
                        }
                        for idx, title in enumerate(quick_replies[:3])
                    ]
                },
            },
        }
    else:
        payload = {
            "messaging_product": "whatsapp",
            "to": phone,
            "type": "text",
            "text": {"body": body},
        }

    status = "SENT"
    error_code = ""
    external_msg_id = ""
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            status = "FAILED"
            try:
                err_obj = resp.json().get("error", {})
                error_code = str(err_obj.get("code") or resp.status_code)
                detail = str(err_obj.get("message") or resp.text)
            except Exception:
                error_code = str(resp.status_code)
                detail = resp.text
            _log_error(
                conn,
                component="whatsapp",
                error_code=error_code,
                detail=detail,
                lead_id=lead_id,
            )
        else:
            try:
                msgs_arr = resp.json().get("messages") or []
                if msgs_arr:
                    external_msg_id = str(msgs_arr[0].get("id") or "")
            except Exception:
                pass
    except Exception as exc:
        status = "FAILED"
        error_code = "NETWORK_ERROR"
        _log_error(
            conn,
            component="whatsapp",
            error_code=error_code,
            detail=str(exc),
            lead_id=lead_id,
        )

    cur = conn.execute(
        """
        INSERT INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, external_message_id, status, error_code, created_at)
        VALUES (?, 'outbound', 'whatsapp', ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (lead_id, message_kind, body, idempotency_key, external_msg_id or None, status, error_code or None, now),
    )
    return {
        "sent_now": status == "SENT",
        "status": status,
        "error_code": error_code,
        "message_id": int(cur.fetchone()["id"]),
    }


def send_template_opener(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_row: sqlite3.Row,
    company_display: str | None = None,
) -> dict[str, Any]:
    """Send high-converting structured enquiry opener with trust signals and quick-reply buttons."""
    lead_id = int(lead_row["id"])
    name = lead_row["sender_name"] or "Sir/Madam"
    product = lead_row["product_name"] or "your requirement"
    company = company_display or settings.company_name
    location = lead_row["city"] or lead_row["state"] or "India"

    unit = "units"
    if lead_row["matched_sku"]:
        p_row = conn.execute("SELECT unit FROM products WHERE sku = ?", (lead_row["matched_sku"],)).fetchone()
        if p_row:
            unit = str(p_row["unit"])
    qty_str = f"{lead_row['parsed_qty']:g} {unit}" if lead_row["parsed_qty"] else "To be confirmed"

    lines = [
        f"Hi {name},",
        f"We received your enquiry on IndiaMART for *{product}*.",
        f"Enquiry Details: Location: {location} | Quantity: {qty_str}",
    ]
    if settings.company_catalog_url:
        lines.append(f"Catalog: {settings.company_catalog_url}")
    supplier_line = f"Supplier: {company} ({settings.company_city})"
    if settings.company_gst:
        supplier_line += f" | GST {settings.company_gst}"
    lines.append(supplier_line)
    if settings.company_trust_badge:
        lines.append(settings.company_trust_badge)
    lines.append('To stop receiving messages, type "STOP".')
    body = "\n".join(lines)

    res = send_whatsapp_message(
        conn,
        settings,
        lead_id=lead_id,
        to_number=str(lead_row["sender_mobile"] or settings.buyer_test_wa_number),
        body=body,
        message_kind="template_opener",
        idempotency_key=f"opener_lead_{lead_id}",
        quick_replies=["Hi, Yes", "What's best price?"],
    )

    if res["status"] in {"SENT", "SIMULATED_SENT"} and not lead_row["first_response_at"]:
        now = utc_now_iso()
        conn.execute(
            "UPDATE leads SET first_response_at = ?, status = 'ACK_SENT', updated_at = ? WHERE id = ?",
            (now, now, lead_id),
        )
    return res


def notify_rep_buylead(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_row: sqlite3.Row,
    remaining_credits: int,
) -> dict[str, Any]:
    """First-5 Copilot: instant alert to Rep WhatsApp with 1-tap CONSUME / SKIP."""
    lead_id = int(lead_row["id"])
    body = (
        f"[First-5 Copilot] New BuyLead #{lead_id}\n"
        f"Product: {lead_row['product_name']}\n"
        f"City/State: {lead_row['city']}, {lead_row['state']}\n"
        f"Score: {lead_row['score']}/100 | Credits left: {remaining_credits}\n"
        f"Msg: {str(lead_row['message'] or '')[:140]}\n\n"
        f"Reply: CONSUME {lead_id}  or  SKIP {lead_id}"
    )
    return send_whatsapp_message(
        conn,
        settings,
        lead_id=lead_id,
        to_number=settings.rep_wa_number or "910000000001",
        body=body,
        message_kind="rep_alert",
        idempotency_key=f"copilot_alert_lead_{lead_id}",
    )
