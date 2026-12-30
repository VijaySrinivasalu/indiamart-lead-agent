from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import db_session
from app.main import create_app


def _make_client(tmp_path: Path, *, use_live_llm: bool = False) -> tuple[TestClient, Settings]:
    live = get_settings() if use_live_llm else None
    cfg = Settings(
        db_path=str(tmp_path / "eval.db"),
        daily_credit_cap=10,
        credit_starting_balance=50,
        rep_wa_number="917000000001",
        buyer_test_wa_number="919000000002",
        llm_base_url=live.llm_base_url if live else "",
        llm_model=live.llm_model if live else "",
        llm_api_key=live.llm_api_key if live else "",
        meta_wa_token="",
        meta_phone_number_id="",
    )
    return TestClient(create_app(cfg)), cfg


def _last_bot_reply(db_path: str, lead_id: int) -> str:
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT body FROM messages
            WHERE lead_id = ? AND direction = 'outbound' AND message_kind IN ('template_opener', 'freeform')
            ORDER BY id DESC LIMIT 1
            """,
            (lead_id,),
        ).fetchone()
        return str(row["body"]) if row else ""


def test_full_sample_and_address_state_machine_without_looping(tmp_path: Path) -> None:
    """Covers: Quote -> Need sample -> Address ('chennai - 21') -> 'hi' -> 'i didnt provide...'."""
    client, cfg = _make_client(tmp_path, use_live_llm=True)
    with client:
        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "EVAL-SAMPLE-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9800011122",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "40s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 250 kg",
            },
        ).json()
        lid = r["lead_id"]

        # 1. Buyer asks for quote
        r1 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800011122", "text": "need quote", "message_id": "e1"},
        ).json()
        assert r1["action"] == "quote_created"

        # 2. Buyer asks for sample -> MUST ask for address, NOT quote again
        r2 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800011122", "text": "need sample", "message_id": "e2"},
        ).json()
        assert r2["action"] == "sample_requested"
        assert "address" in _last_bot_reply(cfg.db_path, lid).lower()

        # 3. Buyer gives address with pincode 'chennai - 21' -> captures address, NOT 21 kg quote!
        r3 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800011122", "text": "chennai - 21", "message_id": "e3"},
        ).json()
        assert r3["action"] == "sample_address_captured"

        # 4. Next casual message 'hi' MUST NOT loop back into address capture!
        r4 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800011122", "text": "hi", "message_id": "e4"},
        ).json()
        assert r4["action"] == "qualifying_reply"
        assert "noted your sample delivery address" not in _last_bot_reply(cfg.db_path, lid).lower()

        # 5. 'Thanks' gets a warm closing without repeating 250 kg
        r5 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800011122", "text": "Thanks", "message_id": "e5"},
        ).json()
        assert r5["action"] == "closing_reply"
        assert "welcome" in _last_bot_reply(cfg.db_path, lid).lower()


def test_pending_approval_update_and_rejection_explanation(tmp_path: Path) -> None:
    """Covers: below-policy quote -> 'update?' doesn't duplicate -> REJECT -> 'update?' explains range."""
    client, cfg = _make_client(tmp_path, use_live_llm=False)
    with client:
        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "EVAL-PEND-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9800022233",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 200 kg",
            },
        ).json()
        lid = r["lead_id"]

        # Below min price -> PENDING_APPROVAL
        q1 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800022233", "text": "quote @ 250", "message_id": "p1"},
        ).json()
        assert q1["quote_status"] == "PENDING_APPROVAL"

        # Buyer asks 'update?' -> reports pending status, does NOT create Quote #2
        upd1 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800022233", "text": "update?", "message_id": "p2"},
        ).json()
        assert upd1["action"] == "quote_status_reported"

        # Rep rejects Quote #1
        client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "917000000001", "text": "REJECT 1", "message_id": "p3"},
        )

        # Buyer asks 'update?' -> explains rejection & policy price range
        upd2 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800022233", "text": "update?", "message_id": "p4"},
        ).json()
        assert upd2["action"] == "quote_rejected_explained"
        assert "275" in _last_bot_reply(cfg.db_path, lid)


def test_quick_call_and_below_moq_qty_1(tmp_path: Path) -> None:
    """Covers: 'Qty 1' clarifies MOQ without quoting 1 unit; 'quick call' triggers human handoff."""
    client, cfg = _make_client(tmp_path, use_live_llm=False)
    with client:
        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "EVAL-MOQ-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9800033344",
                "SENDER_STATE": "Gujarat",
                "QUERY_PRODUCT_NAME": "Single Jersey Knitted Fabric 180 GSM",
                "QUERY_MESSAGE": "Enquiry for single jersey",
            },
        ).json()
        lid = r["lead_id"]

        r_moq = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800033344", "text": "Qty 1", "message_id": "m1"},
        ).json()
        assert r_moq["action"] == "moq_clarified"
        assert "150 kg" in _last_bot_reply(cfg.db_path, lid)

        r_call = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800033344", "text": "quick call please", "message_id": "m2"},
        ).json()
        assert r_call["action"] == "hot_handoff"


def test_multi_product_switch_out_of_catalog_and_interactive_button(tmp_path: Path) -> None:
    """Covers: out-of-catalog 'candles' rejection, adding Stainless Steel Tumbler (Piece), switching SKU, and button tap."""
    client, cfg = _make_client(tmp_path, use_live_llm=False)
    with client:
        # 1. Add a non-textile SKU in Piece unit (like Liviya International example)
        client.post(
            "/products",
            json={
                "sku": "SS-TUMBLER-350",
                "name": "Stainless Steel Tumbler 350ml",
                "synonyms": ["stainless steel tumbler", "stanley lookalike", "tumbler 350ml"],
                "moq_qty": 50,
                "unit": "Piece",
                "min_price": 280,
                "list_price": 320,
                "gst_rate": 18,
            },
        )

        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "EVAL-MULTI-1",
                "QUERY_TYPE": "W",
                "SENDER_NAME": "VIJAY",
                "SENDER_MOBILE": "9800044455",
                "SENDER_CITY": "Bengaluru",
                "SENDER_STATE": "Karnataka",
                "QUERY_PRODUCT_NAME": "40s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 250 kg",
            },
        ).json()
        lid = r["lead_id"]

        # Opener uses structured Liviya-style format with Enquiry Details & STOP notice
        opener = _last_bot_reply(cfg.db_path, lid)
        assert "Enquiry Details:" in opener
        assert 'type "STOP"' in opener

        # 2. Asking for 'candles' (not in catalog) must NOT repeat 40s Combed Cotton Yarn
        ooc = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800044455", "text": "This is for candles i need 120", "message_id": "o1"},
        ).json()
        assert ooc["action"] == "out_of_catalog_clarified"
        assert "candles" in _last_bot_reply(cfg.db_path, lid).lower()

        # 3. Switching to Stainless Steel Tumbler + tapping 'What's best price?' interactive button
        wh = client.post(
            "/whatsapp/webhook",
            json={
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "from": "919800044455",
                                            "id": "btn-1",
                                            "type": "interactive",
                                            "interactive": {
                                                "type": "button_reply",
                                                "button_reply": {"id": "qr_1", "title": "What's best price?"},
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
        ).json()
        assert wh["results"][0]["action"] == "quote_created"

        # Now switch SKU mid-chat to Stainless Steel Tumbler 100 Piece
        sw = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800044455", "text": "Quote for 100 Piece Stainless Steel Tumbler", "message_id": "sw1"},
        ).json()
        assert sw["action"] == "quote_created"
        reply = _last_bot_reply(cfg.db_path, lid)
        assert "Stainless Steel Tumbler 350ml" in reply
        assert "100 Piece" in reply


def test_postmortem_edge_cases_catalog_negotiation_emoji_media_and_dedupe(tmp_path: Path) -> None:
    """Covers: catalog, emoji, audio attachment, duplicate webhook, price objection -> bare price, and dispatch handoff."""
    client, cfg = _make_client(tmp_path, use_live_llm=False)
    with client:
        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "EVAL-PM-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9800055566",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 300 kg",
            },
        ).json()
        lid = r["lead_id"]

        # 1. Emoji-only reply -> clean prompt, never repeats 300 kg
        emo = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "👍", "message_id": "pm-1"},
        ).json()
        assert emo["action"] == "non_text_prompted"
        assert "300 kg" not in _last_bot_reply(cfg.db_path, lid)

        # 2. Catalog request
        cat = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "send catalog", "message_id": "pm-2"},
        ).json()
        assert cat["action"] == "catalog_shared"
        assert "30s Combed Cotton Yarn" in _last_bot_reply(cfg.db_path, lid)

        # 3. Audio attachment + duplicate Meta retry
        aud_payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {"from": "919800055566", "id": "wamid.aud.1", "type": "audio", "audio": {"id": "a1"}}
                                ]
                            }
                        }
                    ]
                }
            ]
        }
        a1 = client.post("/whatsapp/webhook", json=aud_payload).json()
        a2 = client.post("/whatsapp/webhook", json=aud_payload).json()
        assert a1["processed"] == 1
        assert a1["results"][0]["action"] == "attachment_acknowledged"
        assert a2["processed"] == 0  # duplicate Meta delivery skipped

        # 4. Price objection ("too high") -> AWAITING_PRICE -> bare "260" creates PENDING_APPROVAL quote
        neg = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "price is too high", "message_id": "pm-3"},
        ).json()
        assert neg["action"] == "asked_target_price"
        q_neg = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "260", "message_id": "pm-4"},
        ).json()
        assert q_neg["action"] == "quote_created"
        assert q_neg["quote_status"] == "PENDING_APPROVAL"

        # 5. Standard quote -> "send bank details" -> HOT_HANDOFF
        q_std = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "send quote", "message_id": "pm-5"},
        ).json()
        assert q_std["quote_status"] == "APPROVED"
        disp = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919800055566", "text": "ok send bank details", "message_id": "pm-6"},
        ).json()
        assert disp["action"] == "hot_handoff"
