"""Unit tests: signatures, phone normalisation, 24-hour rule, scoring rules, calculators, playbooks, guards."""
import hashlib
import hmac
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import calculators
from app.agents import playbook as pb
from app.agents.runner import amounts_in, unsupported_amounts
from app.channels import whatsapp as wa
from app.models import utcnow
from app.phone import normalize_phone
from app.scoring import POINTS, model_score, rule_score
from app.security import (decrypt, encrypt, hash_password, sign_private, unsign_private, verify_meta_signature,
                          verify_password, verify_razorpay_signature)


# ---- webhook signatures
def test_meta_signature_valid_and_invalid():
    body = b'{"entry":[]}'
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_meta_signature("secret", body, sig)
    assert not verify_meta_signature("secret", body + b" ", sig)
    assert not verify_meta_signature("other", body, sig)
    assert not verify_meta_signature("secret", body, None)
    assert not verify_meta_signature("", body, sig)


def test_razorpay_signature():
    body = b'{"event":"payment_link.paid"}'
    sig = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    assert verify_razorpay_signature("whsec", body, sig)
    assert not verify_razorpay_signature("whsec", body, "00")


def test_encryption_and_passwords_and_signed_links():
    assert decrypt(encrypt("token-123")) == "token-123"
    h = hash_password("correct horse battery")
    assert verify_password("correct horse battery", h) and not verify_password("wrong", h)
    assert unsign_private(sign_private(42)) == 42
    assert unsign_private("garbage") is None


# ---- phone normalisation
@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "+919876543210"),
    ("+91 98765 43210", "+919876543210"),
    ("919876543210", "+919876543210"),
    ("09876543210", "+919876543210"),
    (9876543210.0, "+919876543210"),
    ("0091-98765-43210", "+919876543210"),
    ("12345", None),
    ("", None),
    (None, None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


# ---- 24-hour rule
def test_in_window():
    now = utcnow()
    assert wa.in_window(SimpleNamespace(last_inbound_at=now - timedelta(hours=23)), now)
    assert not wa.in_window(SimpleNamespace(last_inbound_at=now - timedelta(hours=25)), now)
    assert not wa.in_window(SimpleNamespace(last_inbound_at=None), now)
    assert not wa.in_window(None, now)


def test_send_message_refuses_freeform_outside_window():
    conv = SimpleNamespace(last_inbound_at=utcnow() - timedelta(days=2))
    with pytest.raises(wa.OutsideWindowError):
        wa.send_message(None, SimpleNamespace(), SimpleNamespace(), conv, text="hello")


# ---- scoring rules
def test_rule_score_caps_and_floors():
    all_on = {k: 1 for k in POINTS}
    assert rule_score(all_on) == 100
    assert rule_score({k: 0 for k in POINTS} | {"no_reply_7d": 1}) == 0
    assert rule_score({k: 0 for k in POINTS} | {"replied": 1, "button_interested": 1}) == 25
    assert rule_score({k: 0 for k in POINTS} | {"button_buy_now": 1, "asked_price": 1}) == 50


def test_model_score():
    m = {"features": ["replied"], "coef": [0.0], "intercept": 0.0}
    assert model_score(m, {"replied": 1}) == 50


# ---- calculators
def test_emi():
    assert calculators.emi(100000, 12, 12) == pytest.approx(8884.88, abs=0.01)
    assert calculators.emi(12000, 0, 12) == 1000
    with pytest.raises(ValueError):
        calculators.emi(0, 10, 12)


def test_solar_subsidy_slabs():
    assert calculators.solar_subsidy(1) == 30000
    assert calculators.solar_subsidy(2) == 60000
    assert calculators.solar_subsidy(3) == 78000
    assert calculators.solar_subsidy(10) == 78000
    assert calculators.solar_subsidy(3, residential=False) == 0


def test_solar_savings():
    r = calculators.solar_savings(3000, roof_sqft=400)
    assert r["system_kw"] == 3.0  # 375 units / 120 = 3.1 kW -> 3.0
    assert r["subsidy"] == 78000
    assert r["net_cost"] == r["gross_cost"] - r["subsidy"]
    small_roof = calculators.solar_savings(3000, roof_sqft=150)
    assert small_roof["roof_limited"] and small_roof["system_kw"] == 1.5
    assert calculators.solar_savings(3000, owns_property=False)["subsidy"] == 0


# ---- playbooks
def test_all_playbooks_load():
    for name in pb.available():
        p = pb.load(name)
        assert p["questions"], name
        assert "{company}" in p["greeting"] and "AI" in p["greeting"]


@pytest.mark.parametrize("q,value,ok,expected", [
    ({"type": "yes_no"}, "Haan", True, "yes"),
    ({"type": "yes_no"}, "no, rented", True, "no"),
    ({"type": "yes_no"}, "maybe", False, None),
    ({"type": "number"}, "around 3,500 rs", True, 3500.0),
    ({"type": "number"}, "1.5 lakh", True, 150000.0),
    ({"type": "number"}, "20k", True, 20000.0),
    ({"type": "pincode"}, "my pin is 411001", True, "411001"),
    ({"type": "pincode"}, "41100", False, None),
    ({"type": "choice", "options": ["Within a month", "Just exploring"]}, "within a month", True, "Within a month"),
])
def test_coerce_answer(q, value, ok, expected):
    r_ok, v, _ = pb.coerce_answer(q, value)
    assert r_ok == ok and v == expected


def test_disqualify_rules():
    p = {"disqualify_if": ["owns_property == no", "monthly_income < 10000"]}
    assert pb.disqualified(p, {"owns_property": "no"}) == "owns_property == no"
    assert pb.disqualified(p, {"owns_property": "yes"}) is None
    assert pb.disqualified(p, {"monthly_income": 8000}) == "monthly_income < 10000"
    assert pb.disqualified(p, {}) is None


# ---- price guard rail
def test_amounts_and_guard():
    found = dict(amounts_in("Total ₹1,85,000 or Rs. 5000 booking, EMI 3.2 lakh"))
    assert 185000.0 in found.values() and 5000.0 in found.values() and 320000.0 in found.values()
    assert unsupported_amounts("Your EMI is ₹4,350 per month", {4350.0}) == []
    assert unsupported_amounts("Your EMI is ₹4,999 per month", {4350.0}) == ["₹4,999"]
    assert unsupported_amounts("We have 3 kW systems", set()) == []


# ---- webhook parsing
def test_parse_webhook():
    payload = {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "PN1"},
        "contacts": [{"wa_id": "919876543210", "profile": {"name": "Ravi"}}],
        "messages": [
            {"from": "919876543210", "id": "wamid.1", "timestamp": "1700000000", "type": "text", "text": {"body": "Hi"}},
            {"from": "919876543210", "id": "wamid.2", "type": "button", "button": {"text": "Interested", "payload": "Interested"}},
            {"from": "919876543210", "id": "wamid.3", "type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": "b0", "title": "Yes"}}},
            {"from": "919876543210", "id": "wamid.4", "type": "image", "image": {"id": "MEDIA1", "mime_type": "image/jpeg"}},
        ],
        "statuses": [{"id": "wamid.out", "status": "delivered"}],
    }}]}]}
    msgs, statuses = wa.parse_webhook(payload)
    assert [m.wa_message_id for m in msgs] == ["wamid.1", "wamid.2", "wamid.3", "wamid.4"]
    assert msgs[0].text == "Hi" and msgs[0].profile_name == "Ravi" and msgs[0].phone_number_id == "PN1"
    assert msgs[1].button == "Interested"
    assert msgs[2].button == "Yes"
    assert msgs[3].media_id == "MEDIA1"
    assert statuses[0].status == "delivered"


def test_campaign_match():
    t = SimpleNamespace(setting=lambda k, d=None: {"EXPO24": "tradeshow"} if k == "campaigns" else d)
    assert wa.match_campaign(t, "Hi, code expo24") == "tradeshow"
    assert wa.match_campaign(t, "hello") is None
