from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_dashboard_basic_auth_protection(tmp_path: Path) -> None:
    cfg = Settings(
        db_path=str(tmp_path / "sec.db"),
        dashboard_password="super-secret-pass",
    )
    with TestClient(create_app(cfg)) as client:
        # Health check stays public for Cloud Run
        assert client.get("/healthz").status_code == 200

        # Dashboard & API require auth
        assert client.get("/dashboard").status_code == 401
        assert client.get("/metrics", auth=("admin", "wrong")).status_code == 401
        assert client.get("/dashboard", auth=("admin", "super-secret-pass")).status_code == 200
        assert client.get("/metrics", auth=("owner", "super-secret-pass")).status_code == 200

        # Browser HTML form login sets session cookie
        html_401 = client.get("/dashboard", headers={"Accept": "text/html"})
        assert html_401.status_code == 401
        assert "Sign In" in html_401.text
        bad_login = client.post("/login", data={"password": "wrong"})
        assert bad_login.status_code == 401
        ok_login = client.post("/login", data={"password": "super-secret-pass"}, follow_redirects=False)
        assert ok_login.status_code == 303
        assert client.get("/dashboard").status_code == 200


def test_meta_webhook_hmac_and_verify_token(tmp_path: Path) -> None:
    secret = "test-meta-app-secret"
    cfg = Settings(
        db_path=str(tmp_path / "hmac.db"),
        meta_app_secret=secret,
        meta_wa_verify_token="my-verify-token",
    )
    with TestClient(create_app(cfg)) as client:
        # GET verify token check
        bad_get = client.get(
            "/whatsapp/webhook",
            params={"hub.mode": "subscribe", "hub.challenge": "123", "hub.verify_token": "wrong"},
        )
        assert bad_get.status_code == 403

        ok_get = client.get(
            "/whatsapp/webhook",
            params={"hub.mode": "subscribe", "hub.challenge": "123", "hub.verify_token": "my-verify-token"},
        )
        assert ok_get.status_code == 200
        assert ok_get.text == "123"

        # POST X-Hub-Signature-256 check
        raw = json.dumps({"object": "whatsapp_business_account", "entry": []}).encode("utf-8")
        assert client.post("/whatsapp/webhook", content=raw).status_code == 403

        sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        ok_post = client.post(
            "/whatsapp/webhook",
            content=raw,
            headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
        )
        assert ok_post.status_code == 200
