"""Load industry playbooks (YAML) and evaluate their rules."""
import copy
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DIR = Path(__file__).parent / "playbooks"

DEFAULTS: dict[str, Any] = {
    "industry": "generic",
    "greeting": "Hello! I'm Kavya, an AI assistant from {company}.",
    "questions": [],
    "disqualify_if": [],
    "tools": [],
    "booking_kind": "call_back",
    "handoff_score": 70,
    "fast_timelines": [],
    "budget_key": None,
    "calculator": {},
    "finance": {"lenders": []},
    "kyc_documents": [],
    "recurring_payment": None,
    "faq_hint": "",
}


def available() -> list[str]:
    return sorted(p.stem for p in DIR.glob("*.yaml"))


@lru_cache
def _load_file(name: str) -> dict:
    path = DIR / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"playbook {name!r} not found")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load(name: str, overrides: dict | None = None) -> dict:
    pb = copy.deepcopy(DEFAULTS)
    pb.update(copy.deepcopy(_load_file(name)))
    for k, v in (overrides or {}).items():
        if isinstance(v, dict) and isinstance(pb.get(k), dict):
            pb[k] = {**pb[k], **v}
        else:
            pb[k] = v
    pb["name"] = name
    return pb


def for_tenant(tenant) -> dict:
    return load(tenant.playbook, tenant.setting("playbook_overrides") or {})


def pending_questions(pb: dict, answers: dict) -> list[dict]:
    return [q for q in pb["questions"] if q["key"] not in (answers or {})]


# ---- answer validation -------------------------------------------------------------------------
YES = {"yes", "y", "haan", "ha", "han", "ji", "yes sir", "own", "owned", "true", "1", "हाँ"}
NO = {"no", "n", "nahi", "nahin", "na", "rented", "rent", "false", "0", "नहीं"}


def coerce_answer(q: dict, value: Any) -> tuple[bool, Any, str | None]:
    """Return (ok, normalised_value, error)."""
    t = q.get("type", "text")
    v = str(value).strip() if value is not None else ""
    if not v:
        return False, None, "empty answer"
    if t == "yes_no":
        lv = v.lower()
        if lv in YES or lv.startswith("yes"):
            return True, "yes", None
        if lv in NO or lv.startswith("no"):
            return True, "no", None
        return False, None, "expected yes or no"
    if t == "number":
        m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(k|lakh|lakhs|lac|l)?\b", v.lower())
        if not m:
            return False, None, "expected a number"
        n = float(m.group(1).replace(",", ""))
        mult = {"k": 1e3, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "l": 1e5}.get(m.group(2) or "", 1)
        return True, n * mult, None
    if t == "pincode":
        m = re.search(r"\b([1-9]\d{5})\b", v)
        return (True, m.group(1), None) if m else (False, None, "expected a 6-digit PIN code")
    if t == "choice":
        opts = q.get("options") or []
        for o in opts:
            if v.lower() == str(o).lower() or str(o).lower() in v.lower():
                return True, o, None
        return (True, v, None) if not opts else (False, None, f"expected one of: {', '.join(map(str, opts))}")
    return True, v[:500], None


# ---- disqualify rules: "key == value", "key != value", "key < 5", "key >= 1000" -----------------
_RULE = re.compile(r"^\s*(\w+)\s*(==|!=|<=|>=|<|>)\s*(.+?)\s*$")


def disqualified(pb: dict, answers: dict) -> str | None:
    for rule in pb.get("disqualify_if") or []:
        m = _RULE.match(rule)
        if not m:
            continue
        key, op, raw = m.groups()
        if key not in answers:
            continue
        a, b = answers[key], raw.strip("'\"")
        try:
            a_n, b_n = float(a), float(b)
            hit = {"==": a_n == b_n, "!=": a_n != b_n, "<": a_n < b_n, "<=": a_n <= b_n,
                   ">": a_n > b_n, ">=": a_n >= b_n}[op]
        except (TypeError, ValueError):
            sa, sb = str(a).lower(), b.lower()
            hit = {"==": sa == sb, "!=": sa != sb}.get(op, False)
        if hit:
            return rule
    return None
