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
