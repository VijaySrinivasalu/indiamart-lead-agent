from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import Settings
from app.db import utc_now_iso
from app.whatsapp import send_whatsapp_message


FOLLOWUP_CADENCE = [
    ("F1_2H", timedelta(hours=2)),
    ("F2_1D", timedelta(days=1)),
    ("F3_3D", timedelta(days=3)),
    ("F4_6D", timedelta(days=6)),
]


def schedule_followups(conn: sqlite3.Connection, lead_id: int, *, base_time: datetime | None = None) -> int:
    now_dt = base_time or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    created = 0
    for stage, delta in FOLLOWUP_CADENCE:
        next_at = (now_dt + delta).isoformat()
        conn.execute(
            """
            INSERT INTO followups (lead_id, stage, next_at, status, created_at)
            VALUES (?, ?, ?, 'SCHEDULED', ?)
            """,
            (lead_id, stage, next_at, now_iso),
        )
        created += 1
    return created


def cancel_followups(conn: sqlite3.Connection, lead_id: int, *, reason: str) -> int:
    cur = conn.execute(
        """
        UPDATE followups
        SET status = 'CANCELLED', stop_reason = ?
        WHERE lead_id = ? AND status = 'SCHEDULED'
        """,
        (reason, lead_id),
    )
    return cur.rowcount


def process_due_followups(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    now_dt = as_of or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    rows = conn.execute(
        """
        SELECT f.id AS fid, f.lead_id, f.stage, f.next_at,
               l.sender_name, l.sender_mobile, l.product_name, l.opt_out, l.handoff_human, l.status AS lead_status, l.created_at
        FROM followups f
        JOIN leads l ON l.id = f.lead_id
        WHERE f.status = 'SCHEDULED' AND f.next_at <= ?
        ORDER BY f.next_at ASC
        """,
        (now_iso,),
    ).fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        lead_id = int(row["lead_id"])
        fid = int(row["fid"])

        # Hard stop checks: opt-out, human handoff, won/lost, or 7-day inquiry cap
        created_dt = datetime.fromisoformat(str(row["created_at"]))
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)

        stop_reason = ""
        if int(row["opt_out"]) == 1:
            stop_reason = "opt_out"
        elif int(row["handoff_human"]) == 1:
            stop_reason = "handoff_human"
        elif str(row["lead_status"]) in {"WON", "LOST", "OPTED_OUT", "REJECTED"}:
            stop_reason = f"terminal_status_{row['lead_status']}"
        elif (now_dt - created_dt) > timedelta(days=7):
            stop_reason = "seven_day_inquiry_cap"

        if stop_reason:
            cancel_followups(conn, lead_id, reason=stop_reason)
            results.append({"followup_id": fid, "lead_id": lead_id, "action": "cancelled", "reason": stop_reason})
            continue

        msg = (
            f"Hi {row['sender_name'] or 'Sir/Madam'}, following up on your IndiaMART enquiry for "
            f"{row['product_name']}. Would you like our latest rate card or a sample dispatch? "
            f"(Reply STOP to opt out)"
        )
        send_res = send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=str(row["sender_mobile"] or settings.buyer_test_wa_number),
            body=msg,
            message_kind="template_opener",
            idempotency_key=f"followup_{fid}",
        )
        conn.execute("UPDATE followups SET status = 'SENT' WHERE id = ?", (fid,))
        results.append({"followup_id": fid, "lead_id": lead_id, "action": "sent", "delivery": send_res["status"]})

    return results
