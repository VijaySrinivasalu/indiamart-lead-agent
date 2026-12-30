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
from app.rules import match_product
from app.whatsapp import send_whatsapp_message


_STOP_PHRASES = {"stop", "unsubscribe", "not interested", "wrong number", "dont message", "don't message"}
_PRICE_RE = re.compile(r"(?:rs\.?|inr|₹|@)\s*(\d+(?:\.\d+)?)", re.I)
_EXPLICIT_QTY_RE = re.compile(r"(?:qty|quantity)\s*[:\-]?\s*(\d+(?:\.\d+)?)", re.I)
_BARE_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")
_AFFIRMATIVE = {"yes", "hi, yes", "hi yes", "y", "yeah", "yup", "haan", "ha", "ok", "okay", "sure", "please", "send"}
_OUT_OF_CATALOG_RE = re.compile(
    r"(?:this is for|looking for|need|want|order for|enquiry for|do you sell|do you have)\s+([a-z][a-z\s]{2,25})",
    re.I,
)
_DISCOUNT_WORDS = ("too high", "expensive", "costly", "discount", "reduce", "kam karo", "less price", "negotiate")
_CATALOG_WORDS = ("catalog", "catalogue", "price list", "what do you sell", "what products", "all products", "items list")
_DISPATCH_WORDS = ("proceed", "bank details", "payment link", "book order", "confirm dispatch", "place order")
_STATUS_WORDS = {"update", "status", "any update", "update?", "status?", "news", "any news?"}
_CALL_PHRASES = ("quick call", "call me", "callback", "call back", "phone call", "speak to")
_QUOTE_WORDS = ("quote", "rate", "price", "quotation", "bhejo", "cost", "pricing")
_SAMPLE_WORDS = ("sample", "swatch", "courier")
_HOT_WORDS = ("urgent", "confirm", "order", "dispatch", "advance", "buy now")
_THANKS_RE = re.compile(r"\b(?:thanks|thank you|thank u|thx|ty)\b", re.I)


def _get_recent_history(conn: Any, lead_id: int, limit: int = 8) -> list[dict[str, str]]:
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


def _get_product_context(conn: Any, sku: str | None) -> dict[str, Any] | None:
    if not sku:
        return None
    row = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
    return dict(row) if row else None


def _set_stage(conn: Any, lead_id: int, stage: str, *, lead_status: str | None = None) -> None:
    now = utc_now_iso()
    if lead_status:
        conn.execute(
            "UPDATE leads SET bot_stage = ?, status = ?, updated_at = ? WHERE id = ?",
            (stage, lead_status, now, lead_id),
        )
    else:
        conn.execute(
            "UPDATE leads SET bot_stage = ?, updated_at = ? WHERE id = ?",
            (stage, now, lead_id),
        )


def _call_llm_if_configured(
    settings: Settings,
    *,
    lead: Any,
    product: dict[str, Any] | None,
    history: list[dict[str, str]],
    stage: str,
    buyer_text: str,
) -> dict[str, Any] | None:
    """OpenAI-compatible LLM call with conversation history, explicit stage, and catalog bounds."""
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
        f"You are a helpful, natural B2B sales assistant for {settings.company_name} on WhatsApp.\n"
        f"Product catalog info: {prod_desc}.\n"
        f"Current conversation stage: {stage}.\n"
        "Rules:\n"
        "1. Read the conversation history carefully. Never repeat questions already answered.\n"
        "2. Never interrogate the buyer (if they say 'I don't know' or 'why do you need this', answer politely and offer the price/MOQ or sample).\n"
        "3. You may mention the catalog price band (list_price to min_price) ONLY from catalog info above, never invent prices.\n"
        "4. Keep replies to 1-2 short, friendly sentences.\n"
        "Return strict JSON with keys: intent (CHAT|WARM|HOT|UNQUALIFIED|QUOTE_REQUEST), "
        "extracted_qty (number or null — ONLY if buyer states a quantity), "
        "requested_price (number or null — ONLY if buyer states a per-unit price), reply (string)."
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.extend(history[-6:])
    messages.append(
        {
            "role": "user",
            "content": (
                f"[Lead context: city={lead['city']}, known_qty={lead['parsed_qty']}, stage={stage}]\n"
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
    conn: Any,
    settings: Settings,
    *,
    lead_id: int,
    reason: str,
) -> None:
    """Mute AI auto-replies permanently and send crisp brief to Rep."""
    now = utc_now_iso()
    conn.execute(
        "UPDATE leads SET handoff_human = 1, bot_stage = 'HOT_HANDOFF', status = 'HOT_HANDOFF', updated_at = ? WHERE id = ?",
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
    conn: Any,
    settings: Settings,
    *,
    lead_id: int,
    text: str,
    inbound_msg_id: str,
) -> dict[str, Any]:
    """Deterministic state-machine SDR: explicit bot_stage drives every transition."""
    now = utc_now_iso()
    history_before = _get_recent_history(conn, lead_id)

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

    stage = str(lead["bot_stage"] or "IDLE")
    cleaned = text.strip().lower()
    product = _get_product_context(conn, lead["matched_sku"])

    def _reply(body: str) -> None:
        send_whatsapp_message(
            conn,
            settings,
            lead_id=lead_id,
            to_number=str(lead["sender_mobile"] or settings.buyer_test_wa_number),
            body=body,
            message_kind="freeform",
            idempotency_key=f"sdr_reply_{inbound_msg_id}",
        )

    # 1. Opt-out (highest priority)
    if any(phrase in cleaned for phrase in _STOP_PHRASES):
        conn.execute(
            "UPDATE leads SET opt_out = 1, bot_stage = 'OPTED_OUT', status = 'OPTED_OUT', updated_at = ? WHERE id = ?",
            (now, lead_id),
        )
        conn.execute("UPDATE consents SET opt_out_at = ? WHERE lead_id = ?", (now, lead_id))
        cancel_followups(conn, lead_id, reason="opt_out")
        return {"action": "opted_out", "reply_sent": False}

    # 2. Permanent mute after human handoff
    if int(lead["handoff_human"]) == 1 or stage == "HOT_HANDOFF":
        return {"action": "muted_handoff_human", "reply_sent": False}

    explicit_quote = any(w in cleaned for w in _QUOTE_WORDS)
    explicit_sample = any(w in cleaned for w in _SAMPLE_WORDS) and not explicit_quote
    wants_call = any(p in cleaned for p in _CALL_PHRASES)
    unit_qty = extract_qty_from_text(text)
    explicit_qty_match = _EXPLICIT_QTY_RE.search(text)
    bare_num_match = _BARE_NUM_RE.match(text)
    price_match = _PRICE_RE.search(text)

    # 3. Call request -> Hot handoff to human specialist
    if wants_call:
        trigger_human_handoff(conn, settings, lead_id=lead_id, reason="Buyer requested a call")
        _reply("Sure! I'm connecting our senior sales specialist right now—they will call you shortly.")
        return {"action": "hot_handoff", "reply_sent": True}

    # 4. Sample request -> transition cleanly to AWAITING_SAMPLE_ADDRESS
    if explicit_sample:
        _set_stage(conn, lead_id, "AWAITING_SAMPLE_ADDRESS")
        _reply(
            f"Sure! We can arrange a sample of {lead['product_name']}. "
            f"Please share your full delivery address and pin code so our team can dispatch it."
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

    # 5. Address capture ONLY when explicitly in AWAITING_SAMPLE_ADDRESS (never loops!)
    if stage == "AWAITING_SAMPLE_ADDRESS" and not explicit_quote and unit_qty is None and not explicit_qty_match:
        _set_stage(conn, lead_id, "IDLE")
        _reply(
            f"Got it—we've noted your sample delivery address ({text.strip()}). "
            f"Our team will arrange the dispatch and share tracking shortly!"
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

    # 5b. Polite closing / thanks (never re-pitch quote/qty)
    if len(cleaned) <= 30 and _THANKS_RE.search(cleaned) and not explicit_quote and not explicit_sample:
        _set_stage(conn, lead_id, "IDLE")
        _reply("You're welcome! Let us know whenever you'd like to confirm dispatch or need anything else.")
        return {"action": "closing_reply", "reply_sent": True}

    # 5c. Non-text attachment or emoji-only / punctuation-only message
    if cleaned in {"[audio attachment]", "[image attachment]", "[document attachment]", "[video attachment]"}:
        _reply(f"Got your {cleaned.strip('[]')}! Could you type a quick 1-line note (product/quantity) or reply 'call me' to speak with our team?")
        return {"action": "attachment_acknowledged", "reply_sent": True}
    if not re.search(r"[a-z0-9]", cleaned):
        _reply("Let me know if you'd like a GST quote, a sample, or a quick call with our team!")
        return {"action": "non_text_prompted", "reply_sent": True}

    # 5d. Catalog / product list request
    if any(w in cleaned for w in _CATALOG_WORDS):
        rows = conn.execute("SELECT name, moq_qty, unit, min_price, list_price FROM products WHERE active = 1 ORDER BY sku").fetchall()
        lines = [f"- {r['name']} (MOQ {r['moq_qty']:g} {r['unit']}, ₹{r['min_price']:g}–₹{r['list_price']:g}/{r['unit']})" for r in rows[:8]]
        _reply("Here is our current catalog:\n" + "\n".join(lines) + "\nReply with any product & quantity for an instant GST quote.")
        return {"action": "catalog_shared", "reply_sent": True}

    # 5e. Dispatch / payment / order confirmation after quote
    if stage == "QUOTED" and any(w in cleaned for w in _DISPATCH_WORDS):
        trigger_human_handoff(conn, settings, lead_id=lead_id, reason="Buyer ready to proceed / requested dispatch or payment")
        _reply("Great! Connecting our sales specialist right now with bank/dispatch details to finalize your order.")
        return {"action": "hot_handoff", "reply_sent": True}

    # 5f. Negotiation / price objection -> ask target price cleanly
    if any(w in cleaned for w in _DISCOUNT_WORDS) and not price_match:
        _set_stage(conn, lead_id, "AWAITING_PRICE")
        unit_lbl = product["unit"] if product else "unit"
        _reply(f"We can check a special rate with our manager—what target price per {unit_lbl} works for you?")
        return {"action": "asked_target_price", "reply_sent": True}

    # 6. Status/update check while awaiting manager approval -> never duplicate quote!
    if stage == "PENDING_QUOTE_APPROVAL" and (cleaned in _STATUS_WORDS or "update" in cleaned or "status" in cleaned):
        pending_q = conn.execute(
            "SELECT id, status FROM quotes WHERE lead_id = ? ORDER BY id DESC LIMIT 1",
            (lead_id,),
        ).fetchone()
        if pending_q and pending_q["status"] == "PENDING_APPROVAL":
            _reply(f"Quote #{pending_q['id']} is still awaiting quick manager approval—we'll confirm right here shortly.")
            return {"action": "quote_status_reported", "reply_sent": True}
        if pending_q and pending_q["status"] == "REJECTED":
            _set_stage(conn, lead_id, "AWAITING_PRICE")
            _reply(
                f"Our manager couldn't approve the requested rate on Quote #{pending_q['id']}. "
                f"Our policy range is ₹{product['min_price']:g}–₹{product['list_price']:g}/{product['unit']}. Would you like a quote in that range?"
                if product
                else f"Quote #{pending_q['id']} was declined. Let us know if you'd like to revise your target price."
            )
            return {"action": "quote_rejected_explained", "reply_sent": True}

    # 7. Check if buyer named a different product mid-conversation (multi-SKU switch or out-of-catalog)
    switched_sku, _sw_moq, _sw_score = match_product(conn, text)
    if switched_sku and switched_sku != lead["matched_sku"]:
        new_prod = _get_product_context(conn, switched_sku)
        if new_prod:
            conn.execute(
                "UPDATE leads SET matched_sku = ?, product_name = ?, parsed_qty = ?, bot_stage = 'IDLE', updated_at = ? WHERE id = ?",
                (switched_sku, new_prod["name"], unit_qty, now, lead_id),
            )
            lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            product = new_prod
            stage = "IDLE"
    elif not switched_sku and not explicit_quote and not bare_num_match and cleaned not in _AFFIRMATIVE:
        ooc_match = _OUT_OF_CATALOG_RE.search(text)
        if ooc_match:
            candidate_phrase = ooc_match.group(1).strip()
            ignore_phrases = {"sample", "more", "one more", "order", "quote", "quotation", "delivery", "dispatch", "this", "that"}
            if candidate_phrase.lower() not in ignore_phrases and not any(w in candidate_phrase.lower() for w in ("quote", "sample", "order", "call")):
                active_names = [str(r["name"]) for r in conn.execute("SELECT name FROM products WHERE active = 1 LIMIT 5").fetchall()]
                _set_stage(conn, lead_id, "IDLE")
                _reply(
                    f"We currently supply {', '.join(active_names)} and don't have '{candidate_phrase}' in our catalog yet. "
                    f"Would you like me to connect you with our team or quote one of our listed items?"
                )
                return {"action": "out_of_catalog_clarified", "reply_sent": True}

    # 8. Extract qty / price deterministically first, then LLM if needed
    llm_out = _call_llm_if_configured(
        settings,
        lead=lead,
        product=product,
        history=history_before,
        stage=stage,
        buyer_text=text,
    )

    new_qty: float | None = unit_qty
    if new_qty is None and explicit_qty_match:
        new_qty = float(explicit_qty_match.group(1))
    elif new_qty is None and stage == "AWAITING_QTY" and bare_num_match:
        new_qty = float(bare_num_match.group(1))

    req_price: float | None = float(price_match.group(1)) if price_match else None
    if req_price is None and stage == "AWAITING_PRICE" and bare_num_match:
        req_price = float(bare_num_match.group(1))

    # Never let LLM hallucinate qty/price on short non-numeric greetings/affirmatives
    if cleaned not in _AFFIRMATIVE and len(cleaned) > 2:
        if new_qty is None and llm_out and llm_out.get("extracted_qty") and stage != "AWAITING_PRICE":
            new_qty = float(llm_out["extracted_qty"])
        if req_price is None and llm_out and llm_out.get("requested_price"):
            req_price = float(llm_out["requested_price"])

    qty = new_qty if new_qty is not None else lead["parsed_qty"]
    if new_qty is not None and new_qty != lead["parsed_qty"]:
        conn.execute("UPDATE leads SET parsed_qty = ?, updated_at = ? WHERE id = ?", (float(new_qty), now, lead_id))

    # 8. Hot order intent
    is_hot = any(w in cleaned for w in _HOT_WORDS) or (llm_out and llm_out.get("intent") == "HOT")
    if is_hot and qty:
        trigger_human_handoff(conn, settings, lead_id=lead_id, reason="Buyer signaled urgent/order intent")
        _reply("Thank you! I'm connecting our senior sales specialist with your exact requirement right now—they will reach out shortly.")
        return {"action": "hot_handoff", "reply_sent": True}

    # 9. Below-MOQ small quantity check (e.g. "Qty 1") when buyer didn't ask for a quote
    if new_qty is not None and product and float(new_qty) < float(product["moq_qty"]) and not explicit_quote and req_price is None:
        _set_stage(conn, lead_id, "IDLE")
        _reply(
            f"Our standard MOQ for {product['name']} is {int(product['moq_qty'])} {product['unit']} "
            f"(₹{product['min_price']:g}–₹{product['list_price']:g}/{product['unit']} + {product['gst_rate']:g}% GST). "
            f"Would you like a sample, or a manager-approved quote for {float(new_qty):g} {product['unit']}?"
        )
        return {"action": "moq_clarified", "reply_sent": True}

    # 10. Quote creation (strictly intentional: explicit quote/price OR "Yes" when stage is IDLE/AWAITING_PRICE)
    wants_quote = (
        explicit_quote
        or (req_price is not None and qty is not None)
        or (cleaned in _AFFIRMATIVE and stage in {"IDLE", "AWAITING_PRICE", "AWAITING_QTY"})
        or (llm_out and llm_out.get("intent") == "QUOTE_REQUEST" and stage not in {"QUOTED", "PENDING_QUOTE_APPROVAL"})
    )

    unit_label = product["unit"] if product else "units"
    if wants_quote and lead["matched_sku"]:
        if not qty:
            _set_stage(conn, lead_id, "AWAITING_QTY", lead_status="QUALIFYING")
            moq_hint = f" (MOQ {int(product['moq_qty'])} {unit_label})" if product else ""
            _reply(f"Sure, I can share a GST quote for {lead['product_name']}{moq_hint}. How many {unit_label} do you need?")
            return {"action": "asked_qty", "reply_sent": True}

        quote = calculate_and_store_quote(
            conn,
            settings,
            lead_id=lead_id,
            sku=str(lead["matched_sku"]),
            qty=float(qty),
            requested_unit_price=float(req_price) if req_price else None,
        )
        if quote["status"] == "APPROVED":
            _set_stage(conn, lead_id, "QUOTED", lead_status="QUOTED")
            _reply(format_quote_for_buyer(quote))
        else:
            _set_stage(conn, lead_id, "PENDING_QUOTE_APPROVAL", lead_status="QUALIFYING")
            moq_note = (
                f" (note: standard MOQ is {int(product['moq_qty'])} {product['unit']})"
                if product and float(qty) < float(product["moq_qty"])
                else ""
            )
            _reply(
                f"Thanks! We've prepared Quote #{quote['quote_id']} for {float(qty):g} {quote['unit']}{moq_note} "
                f"and sent it for quick manager approval—we'll confirm shortly."
            )
        return {"action": "quote_created", "quote_status": quote["status"], "reply_sent": True}

    # 11. Natural conversational reply (never loops, never interrogates)
    _set_stage(conn, lead_id, "IDLE", lead_status="QUALIFYING" if stage == "IDLE" else None)
    if llm_out and llm_out.get("reply"):
        reply = str(llm_out["reply"])
    elif not qty:
        moq_hint = f" (MOQ {int(product['moq_qty'])} {unit_label})" if product else ""
        reply = f"Sure, we have {lead['product_name']} ready in stock{moq_hint}. How many {unit_label} do you need?"
    else:
        reply = (
            f"Got it—{float(qty):g} {unit_label} of {lead['product_name']}. "
            f"Would you like me to send an official GST quotation or arrange a sample?"
        )

    _reply(reply)
    return {"action": "qualifying_reply", "reply_sent": True}
