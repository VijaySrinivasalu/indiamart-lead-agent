from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.dashboard import render_dashboard_html, render_lead_timeline_html
from app.db import db_session, init_db, utc_now_iso
from app.deal_desk import decide_quote
from app.followup import cancel_followups, process_due_followups, schedule_followups
from app.intake.email_alert import parse_email_alert
from app.intake.email_poller import poll_imap_inbox
from app.intake.normalizer import NormalizedLead, normalize_indiamart_payload, normalize_phone
from app.rules import (
    consume_lead_credit,
    evaluate_eligibility,
    get_credit_balance,
    get_daily_credits_spent,
)
from app.sdr import handle_buyer_message, trigger_human_handoff
from app.whatsapp import notify_rep_buylead, send_template_opener, send_whatsapp_message


class EmailAlertPayload(BaseModel):
    subject: str
    body: str
    received_at: str = ""


class InboundWhatsAppSim(BaseModel):
    sender: str
    text: str
    message_id: str = ""
    lead_id: int | None = None
    context_wamid: str = ""


class FollowupRunRequest(BaseModel):
    as_of: str | None = None


class UnlockContactRequest(BaseModel):
    sender_mobile: str


class PortalBatchRequest(BaseModel):
    leads: list[dict[str, Any]]


class QuoteDecisionRequest(BaseModel):
    approve: bool


class LeadOutcomeRequest(BaseModel):
    status: str  # WON | LOST | CANCELLED
    deal_value: float | None = None
    loss_reason: str | None = None


class ProductUpsertRequest(BaseModel):
    sku: str
    name: str
    synonyms: list[str] = []
    moq_qty: float = 100.0
    unit: str = "kg"
    min_price: float
    list_price: float
    max_discount_pct: float = 5.0
    gst_rate: float = 5.0


_CMD_RE = re.compile(r"^(CONSUME|SKIP|APPROVE|REJECT|TAKEOVER)(?:\s+(\d+))?$", re.I)


def ingest_normalized_lead(
    conn: sqlite3.Connection,
    settings: Settings,
    lead: NormalizedLead,
    raw_payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist raw event + consent evidence first, dedupe on UNIQUE_QUERY_ID, then run rules & dispatch."""
    now = utc_now_iso()
    raw_json = json.dumps(raw_payload, ensure_ascii=False)

    conn.execute(
        """
        INSERT INTO lead_events (unique_query_id, event_type, raw_payload_json, received_at)
        VALUES (?, ?, ?, ?)
        """,
        (lead.unique_query_id, f"intake_{lead.source_mode}", raw_json, now),
    )

    existing = conn.execute(
        "SELECT id, status, sender_mobile, sender_name FROM leads WHERE unique_query_id = ?",
        (lead.unique_query_id,),
    ).fetchone()
    if existing:
        existing_mobile = str(existing["sender_mobile"] or "").strip()
        if not existing_mobile and lead.sender_mobile:
            conn.execute(
                """
                UPDATE leads
                SET sender_mobile = ?,
                    sender_name = CASE WHEN COALESCE(sender_name, '') = '' THEN ? ELSE sender_name END,
                    updated_at = ?
                WHERE id = ?
                """,
                (lead.sender_mobile, lead.sender_name, now, existing["id"]),
            )
            conn.execute(
                """
                INSERT INTO audit_log (actor, action, entity_type, entity_id, after_json, created_at)
                VALUES ('lead_radar', 'CONTACT_ENRICHED', 'lead', ?, ?, ?)
                """,
                (
                    str(existing["id"]),
                    json.dumps({"unique_query_id": lead.unique_query_id, "sender_mobile": lead.sender_mobile}),
                    now,
                ),
            )
            return {
                "status": "enriched",
                "lead_id": int(existing["id"]),
                "unique_query_id": lead.unique_query_id,
                "lead_status": str(existing["status"]),
            }
        conn.execute(
            """
            INSERT INTO audit_log (actor, action, entity_type, entity_id, after_json, created_at)
            VALUES ('lead_radar', 'DUPLICATE_DROPPED', 'lead', ?, ?, ?)
            """,
            (str(existing["id"]), json.dumps({"unique_query_id": lead.unique_query_id}), now),
        )
        return {
            "status": "duplicate",
            "lead_id": int(existing["id"]),
            "unique_query_id": lead.unique_query_id,
            "lead_status": str(existing["status"]),
        }

    cur = conn.execute(
        """
        INSERT INTO leads (
            unique_query_id, query_type, query_time, source_mode,
            sender_name, sender_mobile, sender_email, company,
            city, state, pincode, product_name, message, parsed_qty,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SEEN', ?, ?)
        RETURNING id
        """,
        (
            lead.unique_query_id,
            lead.query_type,
            lead.query_time,
            lead.source_mode,
            lead.sender_name,
            lead.sender_mobile,
            lead.sender_email,
            lead.company,
            lead.city,
            lead.state,
            lead.pincode,
            lead.product_name,
            lead.message,
            lead.parsed_qty,
            now,
            now,
        ),
    )
    lead_id = int(cur.fetchone()["id"])

    conn.execute(
        """
        INSERT INTO consents (lead_id, unique_query_id, channel, purpose, evidence_json, inquiry_timestamp, created_at)
        VALUES (?, ?, 'indiamart', 'commercial_inquiry_response', ?, ?, ?)
        """,
        (lead_id, lead.unique_query_id, raw_json, lead.query_time or now, now),
    )

    result = evaluate_eligibility(conn, lead, daily_credit_cap=settings.daily_credit_cap)
    conn.execute(
        """
        UPDATE leads
        SET status = ?, score = ?, matched_sku = ?, eligibility_reason = ?, updated_at = ?
        WHERE id = ?
        """,
        (result.status, result.score, result.matched_sku, result.reason, utc_now_iso(), lead_id),
    )
    conn.execute(
        """
        UPDATE lead_events SET processed_at = ?
        WHERE id = (SELECT MAX(id) FROM lead_events WHERE unique_query_id = ?)
        """,
        (utc_now_iso(), lead.unique_query_id),
    )
    conn.execute(
        """
        INSERT INTO audit_log (actor, action, entity_type, entity_id, after_json, created_at)
        VALUES ('lead_radar', 'EVALUATED', 'lead', ?, ?, ?)
        """,
        (
            str(lead_id),
            json.dumps(
                {
                    "status": result.status,
                    "score": result.score,
                    "matched_sku": result.matched_sku,
                    "reason": result.reason,
                    "requires_consume": result.requires_consume,
                }
            ),
            utc_now_iso(),
        ),
    )

    # Phase 2 dispatch: First-5 Copilot alert OR immediate contextual buyer opener
    lead_row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if result.eligible and lead_row:
        if result.requires_consume:
            notify_rep_buylead(
                conn,
                settings,
                lead_row=lead_row,
                remaining_credits=get_credit_balance(conn),
            )
        else:
            send_template_opener(conn, settings, lead_row=lead_row)
            schedule_followups(conn, lead_id)

    return {
        "status": "accepted",
        "lead_id": lead_id,
        "unique_query_id": lead.unique_query_id,
        "lead_status": result.status,
        "score": result.score,
        "matched_sku": result.matched_sku,
        "requires_consume": result.requires_consume,
        "reason": result.reason,
    }


def _handle_inbound_whatsapp(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    sender: str,
    text: str,
    message_id: str,
    lead_id: int | None = None,
    context_wamid: str = "",
) -> dict[str, Any]:
    sender_norm = normalize_phone(sender)
    rep_norm = normalize_phone(settings.rep_wa_number)
    cmd_match = _CMD_RE.match(text.strip())

    # Operator / Rep command handling (supports explicit ID or swipe-reply context_wamid)
    if cmd_match and (not rep_norm or sender_norm == rep_norm):
        cmd = cmd_match.group(1).upper()
        target_id_str = cmd_match.group(2)
        target_id: int | None = int(target_id_str) if target_id_str else None
        if target_id is None and context_wamid:
            ctx_row = conn.execute(
                "SELECT lead_id, idempotency_key FROM messages WHERE external_message_id = ? LIMIT 1",
                (context_wamid,),
            ).fetchone()
            if ctx_row:
                idem = str(ctx_row["idempotency_key"] or "")
                if cmd in {"APPROVE", "REJECT"} and idem.startswith("quote_approval_"):
                    target_id = int(idem.split("quote_approval_", 1)[1])
                else:
                    target_id = int(ctx_row["lead_id"])
        if target_id is None:
            return {"action": "missing_target_id", "command": cmd}
        if cmd == "CONSUME":
            debited_now, bal = consume_lead_credit(conn, target_id)
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (target_id,)).fetchone()
            if row and not row["sender_mobile"] and settings.buyer_test_wa_number:
                buyer_phone = normalize_phone(settings.buyer_test_wa_number)
                conn.execute(
                    "UPDATE leads SET sender_mobile = ?, updated_at = ? WHERE id = ?",
                    (buyer_phone, utc_now_iso(), target_id),
                )
                row = conn.execute("SELECT * FROM leads WHERE id = ?", (target_id,)).fetchone()
            if row and (row["sender_mobile"] or settings.buyer_test_wa_number):
                send_template_opener(conn, settings, lead_row=row)
                schedule_followups(conn, target_id)
            return {"command": "CONSUME", "lead_id": target_id, "debited_now": debited_now, "balance_after": bal}
        if cmd == "SKIP":
            conn.execute(
                "UPDATE leads SET status = 'SKIPPED', updated_at = ? WHERE id = ?",
                (utc_now_iso(), target_id),
            )
            cancel_followups(conn, target_id, reason="rep_skipped")
            return {"command": "SKIP", "lead_id": target_id}
        if cmd == "APPROVE":
            return decide_quote(conn, settings, quote_id=target_id, approve=True, actor="rep_whatsapp")
        if cmd == "REJECT":
            return decide_quote(conn, settings, quote_id=target_id, approve=False, actor="rep_whatsapp")
        if cmd == "TAKEOVER":
            trigger_human_handoff(conn, settings, lead_id=target_id, reason="Manual rep TAKEOVER command")
            return {"command": "TAKEOVER", "lead_id": target_id, "handoff_human": True}

    # Buyer reply routing (1. explicit lead_id, 2. swipe-reply context_wamid, 3. open leads disambiguation)
    resolved_lead_id = lead_id
    if resolved_lead_id is None and context_wamid:
        ctx_row = conn.execute(
            "SELECT lead_id FROM messages WHERE external_message_id = ? LIMIT 1",
            (context_wamid,),
        ).fetchone()
        if ctx_row:
            resolved_lead_id = int(ctx_row["lead_id"])
            conn.execute(
                """
                INSERT INTO sender_sessions (phone, candidate_lead_ids_json, selected_lead_id, updated_at)
                VALUES (?, NULL, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET selected_lead_id = excluded.selected_lead_id, updated_at = excluded.updated_at
                """,
                (sender_norm, resolved_lead_id, utc_now_iso()),
            )

    if resolved_lead_id is None:
        open_rows = conn.execute(
            """
            SELECT id, product_name FROM leads
            WHERE sender_mobile = ? AND status NOT IN ('REJECTED', 'SKIPPED', 'CAP_EXCEEDED', 'WON', 'LOST', 'OPTED_OUT')
            ORDER BY id ASC
            """,
            (sender_norm,),
        ).fetchall()
        if len(open_rows) == 1:
            resolved_lead_id = int(open_rows[0]["id"])
        elif len(open_rows) >= 2:
            sess = conn.execute(
                "SELECT candidate_lead_ids_json, selected_lead_id FROM sender_sessions WHERE phone = ?",
                (sender_norm,),
            ).fetchone()
            open_ids = [int(r["id"]) for r in open_rows]
            stripped = text.strip()
            if stripped.isdigit() and sess and sess["candidate_lead_ids_json"]:
                cand_ids = json.loads(sess["candidate_lead_ids_json"])
                idx = int(stripped) - 1
                if 0 <= idx < len(cand_ids):
                    picked_id = int(cand_ids[idx])
                    picked_row = next((r for r in open_rows if int(r["id"]) == picked_id), None)
                    conn.execute(
                        "UPDATE sender_sessions SET selected_lead_id = ?, candidate_lead_ids_json = NULL, updated_at = ? WHERE phone = ?",
                        (picked_id, utc_now_iso(), sender_norm),
                    )
                    prod = str(picked_row["product_name"]) if picked_row else f"Lead #{picked_id}"
                    send_whatsapp_message(
                        conn,
                        settings,
                        lead_id=picked_id,
                        to_number=sender_norm,
                        body=f"Got it—continuing with #{picked_id} ({prod}). How can I help?",
                        message_kind="freeform",
                        idempotency_key=f"disambig_pick_{message_id or utc_now_iso()}",
                    )
                    return {"action": "lead_selected", "lead_id": picked_id}
            if sess and sess["selected_lead_id"] and int(sess["selected_lead_id"]) in open_ids:
                resolved_lead_id = int(sess["selected_lead_id"])
            else:
                conn.execute(
                    """
                    INSERT INTO sender_sessions (phone, candidate_lead_ids_json, selected_lead_id, updated_at)
                    VALUES (?, ?, NULL, ?)
                    ON CONFLICT(phone) DO UPDATE SET candidate_lead_ids_json = excluded.candidate_lead_ids_json, selected_lead_id = NULL, updated_at = excluded.updated_at
                    """,
                    (sender_norm, json.dumps(open_ids), utc_now_iso()),
                )
                lines = [f"{i + 1}) {r['product_name']} (#{r['id']})" for i, r in enumerate(open_rows)]
                prompt_txt = "You have multiple open enquiries:\n" + "\n".join(lines) + "\nReply with a number (e.g. 1) or swipe-reply to a specific message."
                send_whatsapp_message(
                    conn,
                    settings,
                    lead_id=open_ids[0],
                    to_number=sender_norm,
                    body=prompt_txt,
                    message_kind="freeform",
                    idempotency_key=f"disambig_ask_{message_id or utc_now_iso()}",
                )
                return {"action": "disambiguation_requested", "candidates": open_ids}
        else:
            row = conn.execute(
                "SELECT id FROM leads WHERE sender_mobile = ? ORDER BY id DESC LIMIT 1",
                (sender_norm,),
            ).fetchone()
            if row:
                resolved_lead_id = int(row["id"])
    if resolved_lead_id is None:
        return {"action": "unknown_sender", "sender": sender_norm}

    return handle_buyer_message(
        conn,
        settings,
        lead_id=resolved_lead_id,
        text=text,
        inbound_msg_id=message_id or f"msg_{utc_now_iso()}",
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    db_target = cfg.database_url or cfg.db_path

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(db_target, cfg.credit_starting_balance)

        async def _followup_worker() -> None:
            while True:
                try:
                    with db_session(db_target) as conn:
                        poll_imap_inbox(conn, cfg, ingest_normalized_lead)
                        process_due_followups(conn, cfg)
                except Exception:
                    pass
                await asyncio.sleep(60)

        worker_task = asyncio.create_task(_followup_worker())
        try:
            yield
        finally:
            worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await worker_task

    app = FastAPI(title="IndiaMART Lead Radar PoC", version="0.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.settings = cfg
    basic_auth = HTTPBasic(auto_error=False)

    def _session_token() -> str:
        return hmac.new(
            cfg.dashboard_password.encode("utf-8"),
            b"aaas-dashboard-session",
            hashlib.sha256,
        ).hexdigest()

    def _login_page_html(error: str = "") -> str:
        err_html = f"<p style='color:#f87171;font-size:13px;'>{error}</p>" if error else ""
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>Sign In — Command Center</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  form {{ background: #1e293b; padding: 28px; border-radius: 10px; border: 1px solid #334155; width: 320px; }}
  h2 {{ margin: 0 0 8px; font-size: 18px; }}
  p {{ color: #94a3b8; font-size: 13px; margin: 0 0 16px; }}
  input {{ width: 100%; box-sizing: border-box; padding: 10px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #fff; margin-bottom: 12px; }}
  button {{ width: 100%; padding: 10px; border-radius: 6px; border: none; background: #16a34a; color: #fff; font-weight: 600; cursor: pointer; }}
</style></head>
<body>
  <form method="post" action="/login">
    <h2>Command Center</h2>
    <p>Enter your dashboard password to continue.</p>
    {err_html}
    <input type="password" name="password" placeholder="Dashboard password" autofocus required />
    <button type="submit">Sign In</button>
  </form>
</body></html>"""

    def require_dashboard_auth(
        request: Request,
        credentials: HTTPBasicCredentials | None = Depends(basic_auth),
    ) -> None:
        if not cfg.dashboard_password:
            return
        cookie_val = request.cookies.get("aaas_session", "")
        cookie_ok = bool(cookie_val) and secrets.compare_digest(cookie_val, _session_token())
        basic_ok = bool(credentials) and secrets.compare_digest(
            credentials.password, cfg.dashboard_password
        )
        if cookie_ok or basic_ok:
            return
        if "text/html" in request.headers.get("accept", ""):
            raise HTTPException(status_code=401, detail="Login required")
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )

    def verify_meta_signature(raw_body: bytes, signature_header: str) -> None:
        if not cfg.meta_app_secret:
            return
        if not signature_header or not signature_header.startswith("sha256="):
            raise HTTPException(status_code=403, detail="Missing X-Hub-Signature-256")
        expected = hmac.new(
            cfg.meta_app_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        provided = signature_header.split("=", 1)[1].strip()
        if not secrets.compare_digest(expected, provided):
            raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256")

    @app.exception_handler(HTTPException)
    async def auth_html_handler(request: Request, exc: HTTPException):
        if exc.status_code == 401 and "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(_login_page_html(), status_code=401)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
    def login_get() -> HTMLResponse:
        return HTMLResponse(_login_page_html())

    @app.post("/login", include_in_schema=False)
    def login_post(password: str = Form(...)):
        if cfg.dashboard_password and not secrets.compare_digest(password, cfg.dashboard_password):
            return HTMLResponse(_login_page_html("Incorrect password"), status_code=401)
        resp = RedirectResponse(url="/dashboard", status_code=303)
        resp.set_cookie("aaas_session", _session_token(), httponly=True, samesite="lax")
        return resp

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/dashboard")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        with db_session(db_target) as conn:
            bal = get_credit_balance(conn)
        return {"status": "ok", "credit_balance": bal}

    @app.post("/indiamart/webhook")
    async def indiamart_webhook(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        try:
            lead = normalize_indiamart_payload(payload, source_mode="push_api")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with db_session(db_target) as conn:
            return ingest_normalized_lead(conn, cfg, lead, payload)

    @app.post("/indiamart/email-alert")
    def indiamart_email_alert(body: EmailAlertPayload) -> dict[str, Any]:
        lead = parse_email_alert(body.subject, body.body, received_at=body.received_at)
        with db_session(db_target) as conn:
            return ingest_normalized_lead(conn, cfg, lead, body.model_dump())

    @app.post("/indiamart/poll-emails", dependencies=[Depends(require_dashboard_auth)])
    def indiamart_poll_emails() -> dict[str, Any]:
        with db_session(db_target) as conn:
            return poll_imap_inbox(conn, cfg, ingest_normalized_lead)

    @app.post("/leads/{lead_id}/consume", dependencies=[Depends(require_dashboard_auth)])
    def consume_lead(lead_id: int) -> dict[str, Any]:
        with db_session(db_target) as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Lead not found")
            try:
                debited_now, balance_after = consume_lead_credit(conn, lead_id)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not row["sender_mobile"] and cfg.buyer_test_wa_number:
                buyer_phone = normalize_phone(cfg.buyer_test_wa_number)
                conn.execute(
                    "UPDATE leads SET sender_mobile = ?, updated_at = ? WHERE id = ?",
                    (buyer_phone, utc_now_iso(), lead_id),
                )
                row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if debited_now and row and (row["sender_mobile"] or cfg.buyer_test_wa_number):
                send_template_opener(conn, cfg, lead_row=row)
                schedule_followups(conn, lead_id)
            return {"lead_id": lead_id, "debited_now": debited_now, "balance_after": balance_after}

    @app.post("/leads/{lead_id}/skip", dependencies=[Depends(require_dashboard_auth)])
    def skip_lead(lead_id: int) -> dict[str, Any]:
        with db_session(db_target) as conn:
            row = conn.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Lead not found")
            conn.execute(
                "UPDATE leads SET status = 'SKIPPED', updated_at = ? WHERE id = ?",
                (utc_now_iso(), lead_id),
            )
            cancel_followups(conn, lead_id, reason="dashboard_skipped")
            return {"lead_id": lead_id, "status": "SKIPPED"}

    @app.post("/leads/{lead_id}/unlock-contact", dependencies=[Depends(require_dashboard_auth)])
    def unlock_contact(lead_id: int, body: UnlockContactRequest) -> dict[str, Any]:
        phone = normalize_phone(body.sender_mobile)
        if not phone:
            raise HTTPException(status_code=400, detail="Valid sender_mobile is required")
        with db_session(db_target) as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Lead not found")
            conn.execute(
                "UPDATE leads SET sender_mobile = ?, updated_at = ? WHERE id = ?",
                (phone, utc_now_iso(), lead_id),
            )
            consume_lead_credit(conn, lead_id)
            updated = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if updated:
                send_template_opener(conn, cfg, lead_row=updated)
                schedule_followups(conn, lead_id)
            return {"lead_id": lead_id, "sender_mobile": phone, "status": "ACK_SENT"}

    @app.post("/indiamart/portal-batch", dependencies=[Depends(require_dashboard_auth)])
    def indiamart_portal_batch(body: PortalBatchRequest) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        with db_session(db_target) as conn:
            for item in body.leads:
                try:
                    lead = normalize_indiamart_payload(item, source_mode="portal_copilot")
                    res = ingest_normalized_lead(conn, cfg, lead, item)
                    results.append(res)
                except ValueError as exc:
                    results.append({"status": "error", "reason": str(exc)})
        return {"count": len(results), "results": results}

    @app.post("/quotes/{quote_id}/decide", dependencies=[Depends(require_dashboard_auth)])
    def decide_quote_endpoint(quote_id: int, body: QuoteDecisionRequest) -> dict[str, Any]:
        with db_session(db_target) as conn:
            try:
                return decide_quote(
                    conn, cfg, quote_id=quote_id, approve=body.approve, actor="dashboard"
                )
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/leads/{lead_id}/outcome", dependencies=[Depends(require_dashboard_auth)])
    def set_lead_outcome(lead_id: int, body: LeadOutcomeRequest) -> dict[str, Any]:
        target_status = body.status.strip().upper()
        if target_status not in {"WON", "LOST", "CANCELLED"}:
            raise HTTPException(status_code=400, detail="status must be WON, LOST, or CANCELLED")
        with db_session(db_target) as conn:
            row = conn.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Lead not found")
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE leads
                SET status = ?, deal_value = ?, loss_reason = ?, handoff_human = 1, updated_at = ?
                WHERE id = ?
                """,
                (target_status, body.deal_value, body.loss_reason, now, lead_id),
            )
            cancel_followups(conn, lead_id, reason=f"terminal_status_{target_status}")
            conn.execute(
                """
                INSERT INTO audit_log (actor, action, entity_type, entity_id, after_json, created_at)
                VALUES ('dashboard', 'OUTCOME_SET', 'lead', ?, ?, ?)
                """,
                (
                    str(lead_id),
                    json.dumps({"status": target_status, "deal_value": body.deal_value, "loss_reason": body.loss_reason}),
                    now,
                ),
            )
            return {"lead_id": lead_id, "status": target_status, "deal_value": body.deal_value}

    @app.post("/products", dependencies=[Depends(require_dashboard_auth)])
    def upsert_product(body: ProductUpsertRequest) -> dict[str, Any]:
        with db_session(db_target) as conn:
            conn.execute(
                """
                INSERT INTO products (sku, name, synonyms_json, moq_qty, unit, min_price, list_price, max_discount_pct, gst_rate, active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(sku) DO UPDATE SET
                    name = excluded.name,
                    synonyms_json = excluded.synonyms_json,
                    moq_qty = excluded.moq_qty,
                    unit = excluded.unit,
                    min_price = excluded.min_price,
                    list_price = excluded.list_price,
                    max_discount_pct = excluded.max_discount_pct,
                    gst_rate = excluded.gst_rate,
                    active = 1
                """,
                (
                    body.sku.strip().upper(),
                    body.name.strip(),
                    json.dumps([s.strip() for s in body.synonyms if s.strip()]),
                    body.moq_qty,
                    body.unit.strip(),
                    body.min_price,
                    body.list_price,
                    body.max_discount_pct,
                    body.gst_rate,
                ),
            )
            return {"sku": body.sku.strip().upper(), "status": "saved"}

    @app.post("/admin/reset-demo", dependencies=[Depends(require_dashboard_auth)])
    def reset_demo_data() -> dict[str, Any]:
        """Clear all test leads/messages/quotes/followups while keeping products catalog intact."""
        with db_session(db_target) as conn:
            for tbl in (
                "followups",
                "quotes",
                "messages",
                "consents",
                "lead_events",
                "credit_ledger",
                "error_log",
                "audit_log",
                "sender_sessions",
                "leads",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.execute(
                """
                INSERT INTO credit_ledger (lead_id, action, credits_delta, balance_after, idempotency_key, created_at)
                VALUES (NULL, 'SEED', ?, ?, 'seed_initial_credits', ?)
                """,
                (cfg.credit_starting_balance, cfg.credit_starting_balance, utc_now_iso()),
            )
        return {"status": "reset_complete", "credit_balance": cfg.credit_starting_balance}

    @app.get("/whatsapp/webhook")
    def verify_whatsapp_webhook(
        hub_mode: str = Query(default="", alias="hub.mode"),
        hub_challenge: str = Query(default="", alias="hub.challenge"),
        hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    ) -> PlainTextResponse:
        if cfg.meta_wa_verify_token and not secrets.compare_digest(
            hub_verify_token, cfg.meta_wa_verify_token
        ):
            raise HTTPException(status_code=403, detail="Invalid verify token")
        if hub_mode == "subscribe" and hub_challenge:
            return PlainTextResponse(hub_challenge)
        return PlainTextResponse("ok")

    @app.post("/whatsapp/webhook")
    async def receive_whatsapp_webhook(request: Request) -> dict[str, Any]:
        raw_body = await request.body()
        verify_meta_signature(raw_body, request.headers.get("X-Hub-Signature-256", ""))
        payload = json.loads(raw_body.decode("utf-8"))
        results: list[dict[str, Any]] = []
        with db_session(db_target) as conn:
            for entry in payload.get("entry", []):
                for change in entry.get("changes", []):
                    val = change.get("value", {})
                    for st in val.get("statuses", []):
                        if st.get("status") == "failed":
                            for err in st.get("errors", []):
                                conn.execute(
                                    """
                                    INSERT INTO error_log (component, error_code, detail, created_at)
                                    VALUES ('whatsapp_status', ?, ?, ?)
                                    """,
                                    (
                                        str(err.get("code", "")),
                                        f"recipient={st.get('recipient_id')} msg={err.get('message')}",
                                        utc_now_iso(),
                                    ),
                                )
                    for msg in val.get("messages", []):
                        mtype = msg.get("type")
                        msg_id = str(msg.get("id", ""))
                        sender = str(msg.get("from", ""))
                        if msg_id:
                            dup = conn.execute(
                                "SELECT 1 FROM messages WHERE idempotency_key = ? LIMIT 1",
                                (f"in_{msg_id}",),
                            ).fetchone()
                            if dup:
                                continue

                        msg_text = ""
                        if mtype == "text":
                            msg_text = str(msg.get("text", {}).get("body", ""))
                        elif mtype == "interactive":
                            btn = msg.get("interactive", {}).get("button_reply") or msg.get("interactive", {}).get("list_reply") or {}
                            msg_text = str(btn.get("title", ""))
                        elif mtype == "button":
                            msg_text = str(msg.get("button", {}).get("text", ""))
                        elif mtype == "location":
                            loc = msg.get("location", {})
                            addr = loc.get("address") or loc.get("name") or f"{loc.get('latitude')},{loc.get('longitude')}"
                            msg_text = f"Location pin: {addr}"
                        elif mtype in {"audio", "image", "document", "video"}:
                            msg_text = f"[{mtype} attachment]"
                        if not msg_text:
                            continue
                        res = _handle_inbound_whatsapp(
                            conn,
                            cfg,
                            sender=sender,
                            text=msg_text,
                            message_id=msg_id,
                            context_wamid=str(msg.get("context", {}).get("id", "")),
                        )
                        results.append(res)
        return {"processed": len(results), "results": results}

    @app.post("/whatsapp/simulate-inbound")
    def simulate_inbound_whatsapp(body: InboundWhatsAppSim) -> dict[str, Any]:
        with db_session(db_target) as conn:
            return _handle_inbound_whatsapp(
                conn,
                cfg,
                sender=body.sender,
                text=body.text,
                message_id=body.message_id,
                lead_id=body.lead_id,
                context_wamid=body.context_wamid,
            )

    @app.post("/followups/run")
    def run_followups(body: FollowupRunRequest | None = None) -> dict[str, Any]:
        as_of_dt = datetime.fromisoformat(body.as_of) if (body and body.as_of) else None
        with db_session(db_target) as conn:
            res = process_due_followups(conn, cfg, as_of=as_of_dt)
        return {"count": len(res), "results": res}

    @app.get("/leads", dependencies=[Depends(require_dashboard_auth)])
    def list_leads(limit: int = 50) -> list[dict[str, Any]]:
        with db_session(db_target) as conn:
            rows = conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    @app.get("/metrics", dependencies=[Depends(require_dashboard_auth)])
    def metrics() -> dict[str, Any]:
        with db_session(db_target) as conn:
            counts = {
                r["status"]: int(r["cnt"])
                for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM leads GROUP BY status").fetchall()
            }
            dup_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM audit_log WHERE action = 'DUPLICATE_DROPPED'"
            ).fetchone()
            return {
                "total_leads": sum(counts.values()),
                "by_status": counts,
                "duplicates_blocked": int(dup_row["cnt"]) if dup_row else 0,
                "credits_remaining": get_credit_balance(conn),
                "credits_spent_today": get_daily_credits_spent(conn),
                "daily_credit_cap": cfg.daily_credit_cap,
            }

    @app.get("/dashboard", response_class=HTMLResponse, dependencies=[Depends(require_dashboard_auth)])
    def dashboard() -> HTMLResponse:
        with db_session(db_target) as conn:
            return HTMLResponse(render_dashboard_html(conn, cfg))

    @app.get("/leads/{lead_id}/timeline", response_class=HTMLResponse, dependencies=[Depends(require_dashboard_auth)])
    def lead_timeline(lead_id: int) -> HTMLResponse:
        with db_session(db_target) as conn:
            page = render_lead_timeline_html(conn, lead_id)
            if page is None:
                raise HTTPException(status_code=404, detail="Lead not found")
            return HTMLResponse(page)

    @app.get("/mock-portal", response_class=HTMLResponse)
    def mock_portal() -> HTMLResponse:
        return HTMLResponse(
            """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Mock IndiaMART BuyLeads Portal</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 780px; margin: 28px auto; background: #0f172a; color: #e2e8f0; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 16px; margin-bottom: 14px; }
    .meta { font-size: 12px; color: #94a3b8; margin-bottom: 8px; }
    .btn { background: #16a34a; color: #fff; border: none; padding: 8px 14px; border-radius: 6px; font-weight: 600; cursor: pointer; }
    .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; }
    a { color: #38bdf8; }
    #out { margin-top: 14px; font-size: 13px; color: #86efac; }
  </style>
</head>
<body>
  <div class="top">
    <h2>Simulated IndiaMART BuyLeads Page</h2>
    <a href="/dashboard">Go to Command Center &rarr;</a>
  </div>
  <div class="card">
    <h3>40s Combed Cotton Yarn</h3>
    <div class="meta">Vikram Knits &middot; Tirupur, Tamil Nadu</div>
    <p>Need 350 kg 40s hosiery yarn urgent delivery this week.</p>
  </div>
  <div class="card">
    <h3>Second hand machine</h3>
    <div class="meta">Raju &middot; Jaipur, Rajasthan</div>
    <p>Looking for used sewing machine 1 pc.</p>
  </div>
  <button class="btn" onclick="syncAll()">Sync Visible BuyLeads to Command Center</button>
  <div id="out"></div>
  <script>
    async function syncAll() {
      const r = await fetch('/indiamart/portal-batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          leads: [
            { UNIQUE_QUERY_ID: 'IM-PORTAL-501', QUERY_TYPE: 'B', SENDER_NAME: 'Vikram Knits', SENDER_CITY: 'Tirupur', SENDER_STATE: 'Tamil Nadu', QUERY_PRODUCT_NAME: '40s Combed Cotton Yarn', QUERY_MESSAGE: 'Need 350 kg 40s hosiery yarn urgent delivery this week.' },
            { UNIQUE_QUERY_ID: 'IM-PORTAL-502', QUERY_TYPE: 'B', SENDER_NAME: 'Raju', SENDER_CITY: 'Jaipur', SENDER_STATE: 'Rajasthan', QUERY_PRODUCT_NAME: 'Second hand machine', QUERY_MESSAGE: 'Looking for used sewing machine 1 pc.' }
          ]
        })
      });
      const d = await r.json();
      document.getElementById('out').textContent = 'Synced ' + d.count + ' leads! Click "Go to Command Center" to Approve or Skip.';
    }
  </script>
</body>
</html>"""
        )

    return app


app = create_app()
