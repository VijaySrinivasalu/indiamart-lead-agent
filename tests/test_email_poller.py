from __future__ import annotations

import email.message
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


class _FakeIMAP:
    def __init__(self, raw_email: bytes) -> None:
        self._raw = raw_email
        self.marked_seen: list[bytes] = []

    def login(self, _user: str, _pw: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Logged in"]

    def select(self, _folder: str) -> tuple[str, list[bytes]]:
        return "OK", [b"1"]

    def search(self, _charset: str | None, _criteria: str) -> tuple[str, list[bytes]]:
        if b"1" in self.marked_seen:
            return "OK", [b""]
        return "OK", [b"1"]

    def fetch(self, _num: bytes, _parts: str) -> tuple[str, list[tuple[bytes, bytes]]]:
        return "OK", [(b"1 (RFC822)", self._raw)]

    def store(self, num: bytes, _op: str, _flags: str) -> tuple[str, list[bytes]]:
        self.marked_seen.append(num)
        return "OK", []

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", []


def test_imap_poller_ingests_indiamart_buylead_email(tmp_path: Path) -> None:
    msg = email.message.EmailMessage()
    msg["Subject"] = "IndiaMART BuyLead: 30s Combed Cotton Yarn"
    msg["From"] = "buyleads@indiamart.com"
    msg["Date"] = "Mon, 29 Dec 2026 12:00:00 +0530"
    msg.set_content(
        "Query ID: EML-IMAP-777\n"
        "Buyer Name: Anand Textiles\n"
        "City: Tirupur\n"
        "State: Tamil Nadu\n"
        "Details: Need 400 kg 30s combed cotton yarn urgent\n"
    )
    fake_imap = _FakeIMAP(msg.as_bytes())

    cfg = Settings(
        db_path=str(tmp_path / "imap.db"),
        imap_user="seller@example.com",
        imap_password="app-password",
    )
    with patch("app.intake.email_poller.imaplib.IMAP4_SSL", return_value=fake_imap):
        with TestClient(create_app(cfg)) as client:
            # Startup worker may already ingest UNSEEN mail; verify lead is in DB & endpoint works
            leads = client.get("/leads").json()
            if not leads:
                res = client.post("/indiamart/poll-emails").json()
                assert res["enabled"] is True
                assert res["processed"] == 1
                leads = client.get("/leads").json()
            assert len(leads) == 1
            assert leads[0]["unique_query_id"] == "EML-IMAP-777"
            assert leads[0]["status"] == "ELIGIBLE"
            assert leads[0]["matched_sku"] == "YARN-30S-COMBED"
            assert fake_imap.marked_seen == [b"1"]

            # Re-polling sees no unseen emails
            res2 = client.post("/indiamart/poll-emails").json()
            assert res2["processed"] == 0
