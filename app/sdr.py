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
_EXPLICIT_QTY_RE = re.compile(r"(?:qty|quantity)\s*[:\-]?\s*(\d+(?:\.\d+)?)", re.I)
_BARE_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")
_AFFIRMATIVE = {"yes", "y", "yeah", "yup", "haan", "ha", "ok", "okay", "sure", "please", "send"}


def _get_recent_history(conn: sqlite3.Connection, lead_id: int, limit: int = 8) -> list[dict[str, str]]:
    rows = conn.execute(
        """
        SELECT direction, body FROM messages
        WHERE lead_id = ? AND message_kind IN ('template_opener', 'freeform')
        ORDER BY id DESC LIMIT ?
        """,
        (lead_id, limit),
    ).fetchall()
    history: list[dict[str, str]] = []
    for r in reversed(rows):
        role = "assistant" if r["direction"] == "outbound" else "user"
        history.append({"role": role, "content": str(r["body"])})
    return history


def _get_product_context(conn: sqlite3.Connection, sku: str | None) -> dict[str, Any] | None:
    if not sku:
        return None
    row = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
    return dict(row) if row else None


def _call_llm_if_configured(
    settings: Settings,
    *,
    lead: sqlite3.Row,
    product: dict[str, Any] | None,
    history: list[dict[str, str]],
    buyer_text: str,
) -> dict[str, Any] | None:
    """OpenAI-compatible LLM call with conversation history and catalog bounds."""
    if not settings.llm_base_url:
        return None

    prod_desc = (
        f"{product['name']} (SKU {product['sku']}, MOQ {product['moq_qty']} {product['unit']}, "
        f"list price ₹{product['list_price']}/{product['unit']}, min ₹{product['min_price']}/{product['unit']}, "
        f"GST {product['gst_rate']}%)"
        if product
        else str(lead["product_name"] or "Textile product")
    )

    system_prompt = (
        "You are a helpful, natural B2B textile sales assistant for Tirupur Textiles on WhatsApp.\n"
        f"Product catalog info: {prod_desc}.\n"
        "Rules:\n"
        "1. Read the conversation history carefully. Never repeat questions already answered or ask why the buyer said something.\n"
        "2. If the buyer asks for less than MOQ (e.g. 1 unit/sample), politely mention the MOQ and offer to check sample/quote approval.\n"
        "3. Never interrogate the buyer (no 'intended use' questions if they don't know or ask why). Answer buyer questions directly.\n"
        "4. You may mention the catalog price band (list_price to min_price) ONLY from the catalog info above, never invent prices.\n"
        "5. Keep replies to 1-2 short, friendly sentences in the buyer's language.\n"
        "Return strict JSON with keys: intent (WARM|HOT|UNQUALIFIED|QUOTE_REQUEST), "
        "extracted_qty (number or null — ONLY if buyer states a quantity), "
        "requested_price (number or null — ONLY if buyer states a per-unit price), reply (string)."
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.extend(history[-6:])
    messages.append(
        {
            "role": "user",
            "content": (
                f"[Lead context: city={lead['city']}, known_qty={lead['parsed_qty']}]\n"
                f"Latest buyer message: {buyer_text}"
            ),
        }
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
                    "messages": messages,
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
    """Process inbound buyer WhatsApp message with history, opt-out, handoff mute, and Deal Desk lock."""
    now = utc_now_iso()
    history_before = _get_recent_history(conn, lead_id)
    last_bot_msg = next(
        (m["content"].lower() for m in reversed(history_before) if m["role"] == "assistant"),
        "",
    )

    conn.execute(
        """
        INSERT INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, status, created_at)
        VALUES (?, 'inbound', 'whatsapp', 'freeform', ?, ?, 'RECEIVED', ?)
        ON CONFLICT(idempotency_key) DO NOTHING
        """,
        (lead_id, text, f"in_{inbound_msg_id}", now),
    )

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
        conn.execute("UPDATE consents SET opt_out_at = ? WHERE lead_id = ?", (now, lead_id))
        cancel_followups(conn, lead_id, reason="opt_out")
        return {"action": "opted_out", "reply_sent": False}

    if int(lead["handoff_human"]) == 1:
        return {"action": "muted_handoff_human", "reply_sent": False}

    product = _get_product_context(conn, lead["matched_sku"])
    llm_out = _call_llm_if_configured(
        settings,
        lead=lead,
        product=product,
        history=history_before,
        buyer_text=text,
    )

    # Context-aware extraction: bare numbers answer price questions if bot just asked for price
    bare_num_match = _BARE_NUM_RE.match(text)
    explicit_qty_match = _EXPLICIT_QTY_RE.search(text)
    unit_qty = extract_qty_from_text(text)

    bot_asked_price = any(k in last_bot_msg for k in ("price", "rate", "target"))
    bot_offered_quote = any(k in last_bot_msg for k in ("quote", "quotation"))
    bot_asked_address = (
        "noted your sample delivery address" not in last_bot_msg
        and "request a sample" not in last_bot_msg
        and any(
            k in last_bot_msg
            for k in ("address", "pin code", "pincode", "postal", "shipping")
        )
    )

    explicit_quote_words = any(w in cleaned for w in ("quote", "rate", "price", "quotation", "bhejo"))
    is_sample = any(w in cleaned for w in ("sample", "swatch", "courier")) and not explicit_quote_words

    if is_sample:
        product = _get_product_context(conn, lead["matched_sku"])
        llm_out = _call_llm_if_configured(
            settings,
            lead=lead,
            product=product,
            history=history_before,
            buyer_text=text,
        )
        reply = (
            str(llm_out["reply"])
            if (
                llm_out
                and llm_out.get("reply")
                and "quote" not in str(llm_out["reply"]).lower()
                and any(k in str(llm_out["reply"]).lower() for k in ("address", "pin code", "pincode", "postal", "shipping"))
            )
            else f"Sure! We can arrange a sample of {lead['product_name']}. Please share your full delivery address and pin code so our team can dispatch it."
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
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=settings.rep_wa_number or "910000000001",
            body=f"[Sample Request] Lead #{lead_id} ({lead['sender_name'] or 'Buyer'}) requested a sample of {lead['product_name']}.",
            message_kind="rep_alert",
            idempotency_key=f"sample_alert_{lead_id}_{inbound_msg_id}",
        )
        return {"action": "sample_requested", "reply_sent": True}

    if bot_asked_address and not explicit_quote_words and unit_qty is None and not explicit_qty_match:
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
            body=f"Got it—we've noted your sample delivery address ({text.strip()}). Our team will arrange the dispatch and update you shortly!",
            message_kind="freeform",
            idempotency_key=f"sdr_reply_{inbound_msg_id}",
        )
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=settings.rep_wa_number or "910000000001",
            body=f"[Sample Address] Lead #{lead_id} ({lead['sender_name'] or 'Buyer'}): {text.strip()}",
            message_kind="rep_alert",
            idempotency_key=f"sample_addr_{lead_id}_{inbound_msg_id}",
        )
        return {"action": "sample_address_captured", "reply_sent": True}

    new_qty: float | None = unit_qty
    if new_qty is None and explicit_qty_match:
        new_qty = float(explicit_qty_match.group(1))
    elif new_qty is None and llm_out and llm_out.get("extracted_qty") and not (bare_num_match and bot_asked_price):
        new_qty = float(llm_out["extracted_qty"])

    if cleaned in _AFFIRMATIVE:
        new_qty = None
        req_price = None

    qty = new_qty if new_qty is not None else lead["parsed_qty"]
    if new_qty is not None and new_qty != lead["parsed_qty"]:
        conn.execute("UPDATE leads SET parsed_qty = ?, updated_at = ? WHERE id = ?", (float(new_qty), now, lead_id))

    price_match = _PRICE_RE.search(text)
    req_price: float | None = float(price_match.group(1)) if price_match else None
    if req_price is None and bare_num_match and bot_asked_price:
        req_price = float(bare_num_match.group(1))
    elif req_price is None and llm_out and llm_out.get("requested_price"):
        req_price = float(llm_out["requested_price"])

    wants_quote = (not is_sample) and (
        any(w in cleaned for w in ("quote", "rate", "price", "quotation", "bhejo"))
        or (cleaned in _AFFIRMATIVE and bot_offered_quote)
        or (req_price is not None and qty is not None)
        or (llm_out and llm_out.get("intent") == "QUOTE_REQUEST")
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
            moq_note = (
                f" (note: standard MOQ is {int(product['moq_qty'])} {product['unit']})"
                if product and float(qty) < float(product["moq_qty"])
                else ""
            )
            reply = (
                f"Thanks! We've prepared Quote #{quote['quote_id']} for {float(qty):g} {quote['unit']}{moq_note} "
                f"and sent it for quick manager approval—we'll confirm shortly."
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

    if llm_out and llm_out.get("reply"):
        reply = str(llm_out["reply"])
    elif not qty:
        moq_hint = f" (MOQ {int(product['moq_qty'])} {product['unit']})" if product else ""
        reply = f"Sure, we have {lead['product_name']} ready in stock{moq_hint}. How many kg do you need?"
    else:
        reply = (
            f"Got it—{float(qty):g} kg of {lead['product_name']}. "
            f"Would you like me to send an official GST quotation here?"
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
