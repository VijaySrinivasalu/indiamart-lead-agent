from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    cfg = Settings(
        db_path=str(tmp_path / "portal.db"),
        daily_credit_cap=10,
        credit_starting_balance=50,
        rep_wa_number="917000000001",
        buyer_test_wa_number="919000000002",
    )
    return TestClient(create_app(cfg))


def test_portal_batch_skip_unlock_and_dashboard_actions(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # 1. Chrome Extension sends a batch of 2 visible BuyLead cards
        batch = client.post(
            "/indiamart/portal-batch",
            json={
                "leads": [
                    {
                        "UNIQUE_QUERY_ID": "IM-PORTAL-1",
                        "QUERY_TYPE": "B",
                        "SENDER_NAME": "Vikram Knits",
                        "SENDER_CITY": "Tirupur",
                        "SENDER_STATE": "Tamil Nadu",
                        "QUERY_PRODUCT_NAME": "40s Combed Cotton Yarn",
                        "QUERY_MESSAGE": "Need 350 kg 40s hosiery yarn urgent",
                    },
                    {
                        "UNIQUE_QUERY_ID": "IM-PORTAL-2",
                        "QUERY_TYPE": "B",
                        "SENDER_NAME": "Raju",
                        "SENDER_CITY": "Jaipur",
                        "SENDER_STATE": "Rajasthan",
                        "QUERY_PRODUCT_NAME": "Second hand machine",
                        "QUERY_MESSAGE": "used sewing machine",
                    },
                ]
            },
        ).json()
        assert batch["count"] == 2
        assert batch["results"][0]["lead_status"] == "ELIGIBLE"
        assert batch["results"][1]["lead_status"] == "REJECTED"
        lead1_id = batch["results"][0]["lead_id"]

        # 2. Dashboard shows Lead #1 in Needs Your Action with Approve & Skip buttons
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "Approve &amp; Message" in dash.text
        assert "Scheduled Follow-Ups" in dash.text
        assert f"consumeLead({lead1_id})" in dash.text
        assert f"skipLead({lead1_id})" in dash.text

        # 3. Unlock contact syncs phone & moves lead to ACK_SENT
        unlock = client.post(
            f"/leads/{lead1_id}/unlock-contact",
            json={"sender_mobile": "9845011223"},
        ).json()
        assert unlock["sender_mobile"] == "919845011223"
        assert unlock["status"] == "ACK_SENT"

        # Timeline page renders WhatsApp messages & scheduled follow-ups
        tl = client.get(f"/leads/{lead1_id}/timeline")
        assert tl.status_code == 200
        assert "WhatsApp Conversation" in tl.text
        assert "F1_2H" in tl.text

        # 4. Another eligible lead can be skipped from Dashboard
        r2 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-PORTAL-3",
                "QUERY_TYPE": "B",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
                "QUERY_MESSAGE": "Need 200 kg",
            },
        ).json()
        skip = client.post(f"/leads/{r2['lead_id']}/skip").json()
        assert skip["status"] == "SKIPPED"

        # 5. Outcome WON sets deal_value, mutes AI, and updates Revenue Won on dashboard
        won = client.post(
            f"/leads/{lead1_id}/outcome",
            json={"status": "WON", "deal_value": 125000},
        ).json()
        assert won["status"] == "WON"
        dash2 = client.get("/dashboard")
        assert "₹125,000" in dash2.text

        # 6. Catalog & Keyword Editor adds a new SKU that immediately matches new leads
        prod = client.post(
            "/products",
            json={
                "sku": "YARN-20S-CARDED",
                "name": "20s Carded Cotton Yarn",
                "synonyms": ["20s carded", "20s yarn"],
                "moq_qty": 100,
                "min_price": 240,
                "list_price": 260,
            },
        ).json()
        assert prod["status"] == "saved"
        r3 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-NEW-SKU",
                "QUERY_TYPE": "W",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "20s carded",
                "QUERY_MESSAGE": "Need 200 kg 20s yarn",
            },
        ).json()
        assert r3["matched_sku"] == "YARN-20S-CARDED"
        assert r3["lead_status"] == "ELIGIBLE"

        # 7. Reset Demo Data clears leads/messages/quotes while keeping custom SKU
        rst = client.post("/admin/reset-demo").json()
        assert rst["status"] == "reset_complete"
        assert client.get("/leads").json() == []
        r4 = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-POST-RESET",
                "QUERY_TYPE": "W",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "20s carded",
                "QUERY_MESSAGE": "Need 150 kg",
            },
        ).json()
        assert r4["matched_sku"] == "YARN-20S-CARDED"
