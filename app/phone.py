"""Phone number normalisation to E.164 (default region India)."""
import re

import phonenumbers


def normalize_phone(raw: str | int | float | None, region: str = "IN") -> str | None:
    if raw is None:
        return None
    if isinstance(raw, float):
        raw = str(int(raw))  # Excel stores numbers as floats
    text = str(raw).strip()
    if not text:
        return None
    text = re.sub(r"[^\d+]", "", text)
    if text.startswith("00"):
        text = "+" + text[2:]
    # WhatsApp sends numbers like 919876543210 without '+'
    if not text.startswith("+") and len(text) > 10:
        text = "+" + text
    try:
        num = phonenumbers.parse(text, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def wa_id(e164: str) -> str:
    """WhatsApp API expects the number without '+'."""
    return e164.lstrip("+")
