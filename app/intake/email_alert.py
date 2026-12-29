from __future__ import annotations

import hashlib
import re
from typing import Any

from app.intake.normalizer import NormalizedLead, normalize_indiamart_payload


_FIELD_PATTERNS = {
    "UNIQUE_QUERY_ID": re.compile(r"(?:Query\s*ID|Lead\s*ID|Ref)\s*[:\-]\s*([A-Za-z0-9_\-]+)", re.I),
    "QUERY_PRODUCT_NAME": re.compile(r"(?:Product|Requirement|Item)\s*[:\-]\s*(.+)", re.I),
    "SENDER_NAME": re.compile(r"(?:Buyer\s*Name|Name|From)\s*[:\-]\s*(.+)", re.I),
    "SENDER_COMPANY": re.compile(r"(?:Company|Firm)\s*[:\-]\s*(.+)", re.I),
    "SENDER_CITY": re.compile(r"(?:City|Location)\s*[:\-]\s*([A-Za-z\s]+?)(?:,|\n|$)", re.I),
    "SENDER_STATE": re.compile(r"(?:State)\s*[:\-]\s*([A-Za-z\s]+?)(?:,|\n|$)", re.I),
    "SENDER_MOBILE": re.compile(r"(?:Mobile|Phone|Contact)\s*[:\-]\s*([+\d\s\-]{8,18})", re.I),
    "QUERY_MESSAGE": re.compile(r"(?:Message|Details|Description)\s*[:\-]\s*(.+)", re.I),
}


def parse_email_alert(
    subject: str,
    body: str,
    *,
    received_at: str = "",
) -> NormalizedLead:
    """Intake Mode #2: Parse an IndiaMART BuyLead/Enquiry email alert into a NormalizedLead.

    Allows sellers without the paid CRM Push API add-on to forward BuyLead alert emails
    directly into Lead Radar.
    """
    text = f"{subject}\n{body}".strip()
    extracted: dict[str, Any] = {
        "QUERY_TYPE": "B" if "buylead" in text.lower() or "buy lead" in text.lower() else "W",
        "QUERY_TIME": received_at,
    }

    for key, pattern in _FIELD_PATTERNS.items():
        match = pattern.search(text)
        if match:
            extracted[key] = match.group(1).strip()

    if not extracted.get("QUERY_PRODUCT_NAME") and subject:
        cleaned_subj = re.sub(r"^(?:Fwd:|Re:|IndiaMART\s*BuyLead\s*[-:]?)\s*", "", subject, flags=re.I).strip()
        if cleaned_subj:
            extracted["QUERY_PRODUCT_NAME"] = cleaned_subj

    if not extracted.get("QUERY_MESSAGE"):
        extracted["QUERY_MESSAGE"] = body.strip()

    if not extracted.get("UNIQUE_QUERY_ID"):
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        extracted["UNIQUE_QUERY_ID"] = f"EML-{digest}"

    return normalize_indiamart_payload(extracted, source_mode="email_alert")
