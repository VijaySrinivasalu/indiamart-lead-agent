from __future__ import annotations

import email
import imaplib
import re
import sqlite3
from email.header import decode_header
from email.message import Message
from typing import Any, Callable

from app.config import Settings
from app.db import utc_now_iso
from app.intake.email_alert import parse_email_alert
from app.intake.normalizer import NormalizedLead


_TAG_RE = re.compile(r"<[^>]+>")


def _decode_mime_str(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_body(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        stripped = _TAG_RE.sub(" ", "\n".join(html_parts))
        return re.sub(r"\s+", " ", stripped).strip()
    return ""


def poll_imap_inbox(
    conn: sqlite3.Connection,
    settings: Settings,
    ingest_fn: Callable[[sqlite3.Connection, Settings, NormalizedLead, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Poll configured IMAP inbox for unseen IndiaMART BuyLead alert emails."""
    if not settings.imap_user or not settings.imap_password:
        return {"enabled": False, "processed": 0, "results": []}

    results: list[dict[str, Any]] = []
    mail: imaplib.IMAP4_SSL | None = None
    try:
        mail = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
        mail.login(settings.imap_user, settings.imap_password)
        mail.select(settings.imap_folder)

        criteria = f'(UNSEEN FROM "{settings.imap_sender_filter}")' if settings.imap_sender_filter else "(UNSEEN)"
        status, data = mail.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return {"enabled": True, "processed": 0, "results": []}

        for msg_num in data[0].split():
            f_status, msg_data = mail.fetch(msg_num, "(RFC822)")
            if f_status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            raw_bytes = msg_data[0][1]
            parsed_msg = email.message_from_bytes(raw_bytes)
            subject = _decode_mime_str(parsed_msg.get("Subject"))
            body = _extract_body(parsed_msg)
            received_at = _decode_mime_str(parsed_msg.get("Date"))

            lead = parse_email_alert(subject, body, received_at=received_at)
            res = ingest_fn(
                conn,
                settings,
                lead,
                {"subject": subject, "body": body, "received_at": received_at},
            )
            results.append(res)
            mail.store(msg_num, "+FLAGS", "\\Seen")

        return {"enabled": True, "processed": len(results), "results": results}
    except Exception as exc:
        conn.execute(
            """
            INSERT INTO error_log (component, error_code, detail, created_at)
            VALUES ('email_poller', 'IMAP_ERROR', ?, ?)
            """,
            (str(exc), utc_now_iso()),
        )
        return {"enabled": True, "processed": len(results), "error": str(exc), "results": results}
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
