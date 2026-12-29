from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import db_session
from app.main import create_app


def _make_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    cfg = Settings(
        db_path=str(tmp_path / "multi.db"),
        daily_credit_cap=10,
        credit_starting_balance=50,
        rep_wa_number="917000000001",
        buyer_test_wa_number="919000000002",
    )
    return TestClient(create_app(cfg)), cfg


def test_rep_swipe_reply_without_id(tmp_path: Path) -> None:
    client, cfg = _make_client(tmp_path)
    with client:
        r = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-SWIPE-1",
                "QUERY_TYPE": "B",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 200 kg",
            },
        ).json()
        lead_id = r["lead_id"]

        with db_session(cfg.db_path) as conn:
            conn.execute(
                "UPDATE messages SET external_message_id = 'wamid.rep.alert.1' WHERE lead_id = ? AND message_kind = 'rep_alert'",
                (lead_id,),
            )

        # Rep swipe-replies "CONSUME" without typing the lead ID
        res = client.post(
            "/whatsapp/simulate-inbound",
            json={
                "sender": "917000000001",
                "text": "CONSUME",
                "message_id": "rep-swipe-1",
                "context_wamid": "wamid.rep.alert.1",
            },
        ).json()
        assert res["command"] == "CONSUME"
        assert res["lead_id"] == lead_id
        assert res["debited_now"] is True


def test_buyer_multi_lead_disambiguation_and_swipe_reply(tmp_path: Path) -> None:
    client, cfg = _make_client(tmp_path)
    with client:
        r1 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-MULTI-1",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9811199988",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 200 kg",
            },
        ).json()
        r2 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-MULTI-2",
                "QUERY_TYPE": "W",
                "SENDER_MOBILE": "9811199988",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "Single Jersey Knitted Fabric 180 GSM",
                "QUERY_MESSAGE": "Need 300 kg",
            },
        ).json()
        l1, l2 = r1["lead_id"], r2["lead_id"]

        with db_session(cfg.db_path) as conn:
            conn.execute(
                "UPDATE messages SET external_message_id = 'wamid.opener.1' WHERE lead_id = ? AND message_kind = 'template_opener'",
                (l1,),
            )

        # Plain message with 2 open leads triggers disambiguation
        ask = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919811199988", "text": "Please send quote", "message_id": "m1"},
        ).json()
        assert ask["action"] == "disambiguation_requested"
        assert ask["candidates"] == [l1, l2]

        # Replying "2" selects Lead #2
        pick = client.post(
            "/whatsapp/simulate-inbound",
            json={"sender": "919811199988", "text": "2", "message_id": "m2"},
        ).json()
        assert pick["action"] == "lead_selected"
        assert pick["lead_id"] == l2

        # Swipe-replying to Lead #1's opener jumps directly to Lead #1
        swipe = client.post(
            "/whatsapp/simulate-inbound",
            json={
                "sender": "919811199988",
                "text": "Send quote for this one",
                "message_id": "m3",
                "context_wamid": "wamid.opener.1",
            },
        ).json()
        assert swipe["action"] == "quote_created"
        with db_session(cfg.db_path) as conn:
            q = conn.execute("SELECT lead_id FROM quotes ORDER BY id DESC LIMIT 1").fetchone()
            assert int(q["lead_id"]) == l1
