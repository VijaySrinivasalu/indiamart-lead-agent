from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


VALID_QUERY_TYPES = {"W", "B", "P", "BIZ", "WA"}

_QTY_RE = re.compile(
    r"(?:qty|quantity|require(?:ment)?|need|order|chahiye|chahie|lagbhag|approx)?\s*[:\-]?\s*"
    r"(\d+(?:\.\d+)?)\s*(kg|kgs|kilogram|ton|tons|mt|pcs|piece|pieces|unit|units|set|sets|box|boxes|mtr|meter|meters|rolls?|bags?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NormalizedLead:
    unique_query_id: str
    query_type: str
    query_time: str
    source_mode: str
    sender_name: str
    sender_mobile: str
    sender_email: str
    company: str
    city: str
    state: str
    pincode: str
    product_name: str
    message: str
    parsed_qty: float | None


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def normalize_phone(raw: Any) -> str:
    digits = re.sub(r"\D+", "", _clean_str(raw))
    if not digits:
        return ""
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    return digits


def extract_qty_from_text(text: str) -> float | None:
    if not text:
        return None
    match = _QTY_RE.search(text)
    if not match:
        return None
    try:
        qty = float(match.group(1))
        unit = match.group(2).lower()
        if unit in {"ton", "tons", "mt"}:
            return qty * 1000.0
        return qty
    except ValueError:
        return None


def normalize_indiamart_payload(
    payload: dict[str, Any],
    *,
    source_mode: str = "push_api",
) -> NormalizedLead:
    """Normalize official IndiaMART Push/Pull API or simulator JSON into a strict structure."""
    data = payload.get("RESPONSE") if isinstance(payload.get("RESPONSE"), dict) else payload

    unique_query_id = _clean_str(
        data.get("UNIQUE_QUERY_ID") or data.get("unique_query_id") or data.get("query_id")
    )
    if not unique_query_id:
        raise ValueError("Missing UNIQUE_QUERY_ID in payload")

    qtype = _clean_str(data.get("QUERY_TYPE") or data.get("query_type") or "W").upper()
    if qtype not in VALID_QUERY_TYPES:
        qtype = "W"

    product_name = _clean_str(
        data.get("QUERY_PRODUCT_NAME") or data.get("product_name") or data.get("SUBJECT")
    )
    message = _clean_str(data.get("QUERY_MESSAGE") or data.get("message"))

    combined_text = f"{product_name} {message}".strip()
    parsed_qty = extract_qty_from_text(combined_text)

    return NormalizedLead(
        unique_query_id=unique_query_id,
        query_type=qtype,
        query_time=_clean_str(data.get("QUERY_TIME") or data.get("query_time")),
        source_mode=source_mode,
        sender_name=_clean_str(data.get("SENDER_NAME") or data.get("sender_name")),
        sender_mobile=normalize_phone(data.get("SENDER_MOBILE") or data.get("sender_mobile")),
        sender_email=_clean_str(data.get("SENDER_EMAIL") or data.get("sender_email")),
        company=_clean_str(data.get("SENDER_COMPANY") or data.get("company")),
        city=_clean_str(data.get("SENDER_CITY") or data.get("city")),
        state=_clean_str(data.get("SENDER_STATE") or data.get("state")),
        pincode=_clean_str(data.get("SENDER_PINCODE") or data.get("pincode")),
        product_name=product_name,
        message=message,
        parsed_qty=parsed_qty,
    )
