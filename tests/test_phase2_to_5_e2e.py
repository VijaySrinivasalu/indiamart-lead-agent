from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import db_session
from app.main import create_app


def _make_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    cfg = Settings(
        db_path=str(tmp_path / "e2e.db"),
        daily_credit_cap=10,
        credit_starting_balance=50,
        rep_wa_number="917000000001",
        buyer_test_wa_number="919000000002",
    )
    return TestClient(create_app(cfg)), cfg


def test_buylead_copilot_consume_and_deal_desk_approval(tmp_path: Path) -> None:
    client, _cfg = _make_client(tmp_path)
    with client:
        # 1. Pre-consume BuyLead arrives -> First-5 Copilot alerts Rep
        res = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-E2E-1",
                "QUERY_TYPE": "B",
                "SENDER_NAME": "Suresh",
                "SENDER_MOBILE": "",
                "SENDER_CITY": "Tirupur",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 500 kg urgent",
            },
        ).json()
        lead_id = res["lead_id"]
        assert res["requires_consume"] is True

        # 2. Rep replies CONSUME twice -> idempotently debits only 1 credit & sends 1 opener
        c1 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "917000000001", "text": f"CONSUME {lead_id}", "message_id": "m1"},
        ).json()
        c2 = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "917000000001", "text": f"CONSUME {lead_id}", "message_id": "m2"},
        ).json()
        assert c1["debited_now"] is True
        assert c1["balance_after"] == 49
        assert c2["debited_now"] is False
        assert c2["balance_after"] == 49

        # 3. Buyer requests a below-min-price quote -> held in PENDING_APPROVAL
        q_res = client.post(
            "/whatsapp/simulate-inbound",
            json={
                "sender": "919000000002",
                "lead_id": lead_id,
                "text": "Please send quote for 500 kg @ 250",
                "message_id": "b1",
            },
        ).json()
        assert q_res["action"] == "quote_created"
        assert q_res["quote_status"] == "PENDING_APPROVAL"

        # 4. Rep approves Quote #1 -> quote sent & lead status becomes QUOTED
        app_res = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "917000000001", "text": "APPROVE 1", "message_id": "r3"},
        ).json()
        assert app_res["status"] == "APPROVED"

        leads = client.get("/leads").json()
        assert leads[0]["status"] == "QUOTED"


def test_handoff_human_mutes_ai_permanently(tmp_path: Path) -> None:
    client, _cfg = _make_client(tmp_path)
    with client:
        res = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-HOT-1",
                "QUERY_TYPE": "W",
                "SENDER_NAME": "Meena",
                "SENDER_MOBILE": "9845011223",
                "SENDER_CITY": "Bengaluru",
                "SENDER_STATE": "Karnataka",
                "QUERY_PRODUCT_NAME": "Loopknit Fleece Fabric 260 GSM",
                "QUERY_MESSAGE": "Need 400 kg",
            },
        ).json()
        lead_id = res["lead_id"]

        # Buyer signals urgent order -> HOT_HANDOFF + AI muted
        r_hot = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919845011223", "text": "Urgent order, confirm dispatch today", "message_id": "h1"},
        ).json()
        assert r_hot["action"] == "hot_handoff"

        # Subsequent buyer message must NOT trigger another AI reply
        r_next = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919845011223", "text": "Hello are you there?", "message_id": "h2"},
        ).json()
        assert r_next["action"] == "muted_handoff_human"
        assert r_next["reply_sent"] is False


def test_stop_opt_out_and_seven_day_cap(tmp_path: Path) -> None:
    client, cfg = _make_client(tmp_path)
    with client:
        # Lead 1: Buyer sends STOP -> opt_out=1 & followups cancelled
        r1 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-STOP-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9811122233",
                "SENDER_STATE": "Maharashtra",
                "QUERY_PRODUCT_NAME": "40s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 150 kg",
            },
        ).json()
        l1 = r1["lead_id"]
        opt = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919811122233", "text": "STOP", "message_id": "s1"},
        ).json()
        assert opt["action"] == "opted_out"

        # Lead 2: Silent buyer receives F1 after +3h, but stops after 7-day window
        r2 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-CAP7-1",
                "QUERY_TYPE": "WA",
                "SENDER_MOBILE": "9822233344",
                "SENDER_STATE": "Gujarat",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 200 kg",
            },
        ).json()
        l2 = r2["lead_id"]

        t_plus_3h = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        f1 = client.post("/followups/run", json={"as_of": t_plus_3h}).json()
        assert any(x["lead_id"] == l2 and x["action"] == "sent" for x in f1["results"])

        t_plus_8d = (datetime.now(timezone.utc) + timedelta(days=8)).isoformat()
        f_late = client.post("/followups/run", json={"as_of": t_plus_8d}).json()
        assert any(x["lead_id"] == l2 and x["reason"] == "seven_day_inquiry_cap" for x in f_late["results"])

        with db_session(cfg.db_path) as conn:
            row = conn.execute("SELECT opt_out FROM leads WHERE id = ?", (l1,)).fetchone()
            assert int(row["opt_out"]) == 1

        # Command Center HTML loads cleanly
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "IndiaMART Lead Conversion" in dash.text


def test_affirmative_yes_triggers_quote_and_bare_price_keeps_qty(tmp_path: Path) -> None:
    client, cfg = _make_client(tmp_path)
    with client:
        res = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-CTX-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9833344455",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "Single Jersey Knitted Fabric 180 GSM",
                "QUERY_MESSAGE": "Need 500 kg",
            },
        ).json()
        lead_id = res["lead_id"]

        # Opener asks "would you like the price/quote right here?" -> replying "Yes" triggers quote
        r_yes = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919833344455", "text": "Yes", "message_id": "ctx-1"},
        ).json()
        assert r_yes["action"] == "quote_created"
        assert r_yes["quote_status"] == "APPROVED"

        # If bot previously asked target price, bare "320" is parsed as requested_price (not qty=320)
        with db_session(cfg.db_path) as conn:
            conn.execute(
                """
                INSERT INTO messages (lead_id, direction, channel, message_kind, body, idempotency_key, status, created_at)
                VALUES (?, 'outbound', 'whatsapp', 'freeform', 'Could you share your target price range?', 'ctx-ask-price', 'SIMULATED_SENT', '2026-12-29T00:00:00')
                """,
                (lead_id,),
            )
        r_price = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919833344455", "text": "320", "message_id": "ctx-2"},
        ).json()
        assert r_price["action"] == "quote_created"
        assert r_price["quote_status"] == "PENDING_APPROVAL"
        with db_session(cfg.db_path) as conn:
            q = conn.execute("SELECT qty, unit_price FROM quotes ORDER BY id DESC LIMIT 1").fetchone()
            assert float(q["qty"]) == 500.0
            assert float(q["unit_price"]) == 320.0

        # Replying "Need sample" must NOT create another bulk quote
        r_sample = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919833344455", "text": "Need sample", "message_id": "ctx-3"},
        ).json()
        assert r_sample["action"] == "sample_requested"

        # Replying "chennai - 21" after sample address prompt must NOT parse 21 as qty
        r_addr = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919833344455", "text": "chennai - 21", "message_id": "ctx-4"},
        ).json()
        assert r_addr["action"] == "sample_address_captured"
