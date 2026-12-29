from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from typing import Any

import httpx


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def build_sample_leads() -> list[dict[str, Any]]:
    """Realistic IndiaMART payloads including dirty Hinglish, missing phone on BuyLead, and edge cases."""
    ts = _now_str()
    return [
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1001",
            "QUERY_TYPE": "W",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Ramesh Kumar",
            "SENDER_MOBILE": "+91-9876543210",
            "SENDER_EMAIL": "ramesh@tirupurknits.example",
            "SENDER_COMPANY": "Sri Murugan Garments",
            "SENDER_CITY": "Tirupur",
            "SENDER_STATE": "Tamil Nadu",
            "SENDER_PINCODE": "641602",
            "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
            "QUERY_MESSAGE": "Need 500 kg 30s combed cotton yarn for hosiery unit. Share best rate and dispatch time.",
        },
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1002",
            "QUERY_TYPE": "B",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Imran Patel",
            "SENDER_MOBILE": "",  # Pre-consume BuyLead: contact hidden until consumed
            "SENDER_COMPANY": "Patel Apparels",
            "SENDER_CITY": "Surat",
            "SENDER_STATE": "Gujarat",
            "QUERY_PRODUCT_NAME": "Single Jersey Knitted Fabric 180 GSM",
            "QUERY_MESSAGE": "bhaiya 180 gsm cotton jersey tshirt fabric chahiye lagbhag 300 kg urgent rate bhejo",
        },
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1003",
            "QUERY_TYPE": "WA",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Priya Nair",
            "SENDER_MOBILE": "9845011223",
            "SENDER_COMPANY": "Coastal Tees",
            "SENDER_CITY": "Bengaluru",
            "SENDER_STATE": "Karnataka",
            "QUERY_PRODUCT_NAME": "Cotton Pique Polo Fabric",
            "QUERY_MESSAGE": "Looking for polo fabric 220 gsm, quantity not yet finalized, please share price range.",
        },
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1004",
            "QUERY_TYPE": "B",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Vikram Singh",
            "SENDER_MOBILE": "",
            "SENDER_CITY": "Jaipur",
            "SENDER_STATE": "Rajasthan",  # Outside default serviceable states
            "QUERY_PRODUCT_NAME": "40s Combed Cotton Yarn",
            "QUERY_MESSAGE": "200 kg 40s cotton yarn required",
        },
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1005",
            "QUERY_TYPE": "BIZ",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Local Buyer",
            "SENDER_MOBILE": "9123456789",
            "SENDER_CITY": "Coimbatore",
            "SENDER_STATE": "Tamil Nadu",
            "QUERY_PRODUCT_NAME": "Second hand machine",
            "QUERY_MESSAGE": "Need used sewing machine 2 pcs",
        },
        # Duplicate of IM-SIM-1001 to verify idempotency
        {
            "UNIQUE_QUERY_ID": "IM-SIM-1001",
            "QUERY_TYPE": "W",
            "QUERY_TIME": ts,
            "SENDER_NAME": "Ramesh Kumar",
            "SENDER_MOBILE": "+91-9876543210",
            "QUERY_PRODUCT_NAME": "30s Combed Cotton Yarn",
            "QUERY_MESSAGE": "Retry delivery",
        },
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Fire simulated IndiaMART leads into Lead Radar.")
    parser.add_argument("--url", default="http://127.0.0.1:8095/indiamart/webhook", help="Webhook URL")
    args = parser.parse_args()

    leads = build_sample_leads()
    with httpx.Client(timeout=10.0) as client:
        for payload in leads:
            resp = client.post(args.url, json=payload)
            print(f"{payload['UNIQUE_QUERY_ID']} ({payload['QUERY_TYPE']}) -> {resp.status_code}: {json.dumps(resp.json())}")


if __name__ == "__main__":
    main()
