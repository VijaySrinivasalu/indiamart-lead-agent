from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import httpx

from app.config import Settings
from app.db import utc_now_iso
from app.deal_desk import calculate_and_store_quote, format_quote_for_buyer
from app.followup import cancel_followups
from app.intake.normalizer import extract_qty_from_text
from app.whatsapp import send_whatsapp_message


_STOP_PHRASES = {"stop", "unsubscribe", "not interested", "wrong number", "dont message", "don't message"}
_PRICE_RE = re.compile(r"(?:rs\.?|inr|₹|@)\s*(\d+(?:\.\d+)?)", re.I)


def _call_llm_if_configured(
    settings: Settings,
    *,
    lead: sqlite3.Row,
    buyer_text: str,
) -> dict[str, Any] | None:
    """Optional OpenAI-compatible LLM call (e.g. Colab Ollama qwen2.5-coder:7b).

    Returns structured intent/reply or None on timeout/429/unconfigured so deterministic fallback always works.
    """
    if not settings.llm_base_url:
        return None

    system_prompt = (
        "You are a concise B2B textile sales qualifier in India. "
        "NEVER invent or quote prices, discounts, GST, or delivery dates. "
        "Ask at most 1-2 short questions per turn. "
        "Return strict JSON with keys: intent (WARM|HOT|UNQUALIFIED|QUOTE_REQUEST), "
        "extracted_qty (number or null), requested_price (number or null), reply (string)."
    )
    user_prompt = (
        f"Lead product: {lead['product_name']}, SKU: {lead['matched_sku']}, "
        f"City: {lead['city']}, Known qty: {lead['parsed_qty']}.\n"
        f"Buyer message: {buyer_text}"
    )

    endpoint = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"

    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(
                endpoint,
                headers=headers,
                json={
                    "model": settings.llm_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.2,
                },
            )
        if resp.status_code >= 400:
            return None
        content = resp.json()["choices"][0]["message"]["content"]
        match = re.search(r"\{.*\}", content, re.S)
        if not match:
            return None
        return json.loads(match.group(0))
    except Exception:
        return None


def trigger_human_handoff(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_id: int,
    reason: str,
) -> None:
    """Mute AI auto-replies permanently and send crisp brief to Rep."""
    now = utc_now_iso()
    conn.execute(
        "UPDATE leads SET handoff_human = 1, status = 'HOT_HANDOFF', updated_at = ? WHERE id = ?",
        (now, lead_id),
    )
    cancel_followups(conn, lead_id, reason="handoff_human")

    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if lead:
        brief = (
            f"[Hot Lead Handoff] Lead #{lead_id} ({lead['sender_name'] or 'Buyer'})\n"
            f"Mobile: {lead['sender_mobile'] or 'N/A'} | City: {lead['city']}\n"
            f"Product: {lead['product_name']} | Qty: {lead['parsed_qty'] or 'TBD'}\n"
            f"Reason: {reason}\n"
            f"AI replies are now MUTED for this lead."
        )
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=settings.rep_wa_number or "910000000001",
            body=brief,
            message_kind="rep_alert",
            idempotency_key=f"handoff_brief_{lead_id}",
        )


def handle_buyer_message(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lead_id: int,
    text: str,
    inbound_msg_id: str,
) -> dict[str, Any]:
    """Process inbound buyer WhatsApp message with opt-out, handoff mute, and Deal Desk lock."""
    now = utc_now_iso()
    conn.execute(
        """
        INSERT OR IGNORE INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, status, created_at)
        VALUES (?, 'inbound', 'whatsapp', 'freeform', ?, ?, 'RECEIVED', ?)
        """,
        (lead_id, text, f"in_{inbound_msg_id}", now),
    )

    # Cancel any pending automated follow-ups immediately on buyer reply
    cancel_followups(conn, lead_id, reason="buyer_replied")

    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead:
        raise ValueError(f"Lead #{lead_id} not found")

    cleaned = text.strip().lower()
    if any(phrase in cleaned for phrase in _STOP_PHRASES):
        conn.execute(
            "UPDATE leads SET opt_out = 1, status = 'OPTED_OUT', updated_at = ? WHERE id = ?",
            (now, lead_id),
        )
        conn.execute(
            "UPDATE consents SET opt_out_at = ? WHERE lead_id = ?",
            (now, lead_id),
        )
        cancel_followups(conn, lead_id, reason="opt_out")
        return {"action": "opted_out", "reply_sent": False}

    # Pre-mortem B3: Never talk over a human rep once handed off
    if int(lead["handoff_human"]) == 1:
        return {"action": "muted_handoff_human", "reply_sent": False}

    llm_out = _call_llm_if_configured(settings, lead=lead, buyer_text=text)
    qty = extract_qty_from_text(text) or (llm_out.get("extracted_qty") if llm_out else None) or lead["parsed_qty"]
    if qty and not lead["parsed_qty"]:
        conn.execute("UPDATE leads SET parsed_qty = ?, updated_at = ? WHERE id = ?", (float(qty), now, lead_id))

    price_match = _PRICE_RE.search(text)
    req_price = float(price_match.group(1)) if price_match else (llm_out.get("requested_price") if llm_out else None)

    wants_quote = any(w in cleaned for w in ("quote", "rate", "price", "quotation", "bhejo")) or (
        llm_out and llm_out.get("intent") == "QUOTE_REQUEST"
    )
    is_hot = any(w in cleaned for w in ("urgent", "confirm", "order", "call me", "dispatch", "advance")) or (
        llm_out and llm_out.get("intent") == "HOT"
    )

    if is_hot and qty:
        trigger_human_handoff(conn, settings, lead_id=lead_id, reason="Buyer signaled urgent/order intent")
        reply = "Thank you! I'm connecting our senior sales specialist with your exact requirement right now—they will reach out shortly."
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
            body=reply,
            message_kind="freeform",
            idempotency_key=f"sdr_reply_{inbound_msg_id}",
        )
        return {"action": "hot_handoff", "reply_sent": True}

    if wants_quote and lead["matched_sku"] and qty:
        quote = calculate_and_store_quote(
            conn,
            settings,
            lead_id=lead_id,
            sku=str(lead["matched_sku"]),
            qty=float(qty),
            requested_unit_price=float(req_price) if req_price else None,
        )
        if quote["status"] == "APPROVED":
            reply = format_quote_for_buyer(quote)
            conn.execute("UPDATE leads SET status = 'QUOTED', updated_at = ? WHERE id = ?", (now, lead_id))
        else:
            reply = (
                f"Thanks! We've prepared Quote #{quote['quote_id']} for {qty:g} {quote['unit']} "
                f"and sent your requested rate for quick manager approval—we'll confirm shortly."
            )
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
            body=reply,
            message_kind="freeform",
            idempotency_key=f"sdr_reply_{inbound_msg_id}",
        )
        return {"action": "quote_created", "quote_status": quote["status"], "reply_sent": True}

    # Progressive discovery (max 1-2 short questions)
    if llm_out and llm_out.get("reply"):
        reply = str(llm_out["reply"])
    elif not qty:
        reply = (
            f"Sure, we have {lead['product_name']} ready in stock. "
            f"Roughly how many kg do you need and by when?"
        )
    else:
        reply = (
            f"Got it—{float(qty):g} kg of {lead['product_name']}. "
            f"Should I share an official GST quote here right now?"
        )

    conn.execute("UPDATE leads SET status = 'QUALIFYING', updated_at = ? WHERE id = ?", (now, lead_id))
    send_whatsapp_message(
        conn,
        settings,
        lead_id=lead_id,
        to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
        body=reply,
        message_kind="freeform",
        idempotency_key=f"sdr_reply_{inbound_msg_id}",
    )
    return {"action": "qualifying_reply", "reply_sent": True}
