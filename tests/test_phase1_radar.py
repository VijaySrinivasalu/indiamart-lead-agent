from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_client(tmp_path: Path, *, daily_cap: int = 10, starting_credits: int = 100) -> TestClient:
    db_file = tmp_path / "test_radar.db"
    cfg = Settings(
        db_path=str(db_file),
        daily_credit_cap=daily_cap,
        credit_starting_balance=starting_credits,
    )
    app = create_app(cfg)
    return TestClient(app)


def test_webhook_intake_dedupe_and_consent(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        payload = {
            "UNIQUE_QUERY_ID": "IM-T-001",
            "QUERY_TYPE": "W",
            "QUERY_TIME": "2026-12-29 10:00:00",
            "SENDER_NAME": "Arun",
            "SENDER_MOBILE": "+91 98765 43210",
            "SENDER_CITY": "Tirupur",
            "SENDER_STATE": "Tamil Nadu",
            "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
            "QUERY_MESSAGE": "Need 400 kg urgently",
        }
        r1 = client.post("/indiamart/webhook", json=payload)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["status"] == "accepted"
        assert d1["lead_status"] == "ELIGIBLE"
        assert d1["matched_sku"] == "YARN-30S-COMBED"
        assert d1["requires_consume"] is False

        # Duplicate UNIQUE_QUERY_ID must be blocked
        r2 = client.post("/indiamart/webhook", json=payload)
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"

        metrics = client.get("/metrics").json()
        assert metrics["total_leads"] == 1
        assert metrics["duplicates_blocked"] == 1


def test_dirty_hinglish_buylead_without_mobile(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        payload = {
            "UNIQUE_QUERY_ID": "IM-B-002",
            "QUERY_TYPE": "B",
            "SENDER_NAME": "Imran",
            "SENDER_MOBILE": "",
            "SENDER_CITY": "Surat",
            "SENDER_STATE": "Gujarat",
            "QUERY_PRODUCT_NAME": "Single Jersey Fabric",
            "QUERY_MESSAGE": "bhaiya 180 gsm cotton jersey tshirt fabric chahiye lagbhag 300 kg",
        }
        resp = client.post("/indiamart/webhook", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["lead_status"] == "ELIGIBLE"
        assert data["matched_sku"] == "FAB-SJ-180GSM"
        assert data["requires_consume"] is True

        # Idempotent consume: calling twice debits only 1 credit
        c1 = client.post(f"/leads/{data['lead_id']}/consume").json()
        c2 = client.post(f"/leads/{data['lead_id']}/consume").json()
        assert c1["debited_now"] is True
        assert c1["balance_after"] == 99
        assert c2["debited_now"] is False
        assert c2["balance_after"] == 99


def test_email_alert_mode_and_exclusions(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        r_email = client.post(
            "/indiamart/email-alert",
            json={
                "subject": "IndiaMART BuyLead: 40s Combed Cotton Yarn",
                "body": "Query ID: EML-901\nBuyer Name: Karthik\nCity: Erode\nState: Tamil Nadu\nDetails: Need 250 kg 40s hosiery yarn",
            },
        )
        assert r_email.status_code == 200
        d = r_email.json()
        assert d["lead_status"] == "ELIGIBLE"
        assert d["matched_sku"] == "YARN-40S-COMBED"

        # Excluded keyword rejected deterministically
        r_excl = client.post(
            "/indiamart/webhook",
            json={
                "UNIQUE_QUERY_ID": "IM-EX-001",
                "QUERY_TYPE": "W",
                "SENDER_STATE": "Tamil Nadu",
                "QUERY_PRODUCT_NAME": "Second hand machine",
                "QUERY_MESSAGE": "used sewing machine 2 pcs",
            },
        )
        assert r_excl.status_code == 200
        assert r_excl.json()["lead_status"] == "REJECTED"


def test_daily_credit_cap_blocks_excess_buyleads(tmp_path: Path) -> None:
    with _make_client(tmp_path, daily_cap=1, starting_credits=50) as client:
        p1 = {
            "UNIQUE_QUERY_ID": "IM-CAP-1",
            "QUERY_TYPE": "B",
            "SENDER_STATE": "Tamil Nadu",
            "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
            "QUERY_MESSAGE": "Need 200 kg",
        }
        r1 = client.post("/indiamart/webhook", json=p1).json()
        assert r1["lead_status"] == "ELIGIBLE"
        client.post(f"/leads/{r1['lead_id']}/consume")

        p2 = {
            "UNIQUE_QUERY_ID": "IM-CAP-2",
            "QUERY_TYPE": "B",
            "SENDER_STATE": "Tamil Nadu",
            "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
            "QUERY_MESSAGE": "Need 250 kg",
        }
        r2 = client.post("/indiamart/webhook", json=p2).json()
        assert r2["lead_status"] == "CAP_EXCEEDED"
