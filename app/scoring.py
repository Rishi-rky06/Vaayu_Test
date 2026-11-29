"""Lead score: hand-set rules first; logistic regression once a tenant has ~500 won/lost leads."""
import logging
import math
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import playbook as pbmod
from app.db import Scoped
from app.models import Event, Lead, Product, Tenant, utcnow

log = logging.getLogger("scoring")

POINTS = {
    "replied": 10,
    "button_interested": 15,
    "button_callback_or_quote": 25,
    "button_buy_now": 40,
    "all_answered": 20,
    "budget_fits": 15,
    "timeline_30d": 15,
    "asked_price": 10,
    "no_reply_7d": -20,
}
FEATURES = list(POINTS.keys())
MIN_TRAINING_LEADS = 500


def compute_signals(s: Session, lead: Lead, pb: dict) -> dict[str, int]:
    types = {t for (t,) in s.execute(select(Event.type).where(Event.tenant_id == lead.tenant_id,
                                                               Event.lead_id == lead.id).distinct())}
    last_reply = s.scalar(select(Event.at).where(Event.tenant_id == lead.tenant_id, Event.lead_id == lead.id,
                                                 Event.type == "replied").order_by(Event.at.desc()).limit(1))
    answers = lead.answers or {}
    sig = {k: 0 for k in FEATURES}
    sig["replied"] = int("replied" in types)
    sig["button_interested"] = int("button_interested" in types)
    sig["button_callback_or_quote"] = int(bool({"button_callback", "button_share_quote"} & types))
    sig["button_buy_now"] = int("button_buy_now" in types)
    sig["all_answered"] = int(bool(pb["questions"]) and not pbmod.pending_questions(pb, answers))
    sig["asked_price"] = int("asked_price" in types)

    # budget fits a product
    bkey = pb.get("budget_key")
    if bkey and bkey in answers:
        try:
            budget = float(answers[bkey])
            cheapest = s.scalar(select(Product.price).where(Product.tenant_id == lead.tenant_id,
                                                            Product.active.is_(True)).order_by(Product.price).limit(1))
            sig["budget_fits"] = int(cheapest is not None and float(cheapest) <= budget * 1.1)
        except (TypeError, ValueError):
            pass
    elif pb["industry"] == "solar" and "roof_sqft" in answers:
        try:
            sqft_per_kw = (pb.get("calculator") or {}).get("sqft_per_kw", 100)
            sig["budget_fits"] = int(float(answers["roof_sqft"]) >= sqft_per_kw)
        except (TypeError, ValueError):
            pass

    tl = str(answers.get("timeline", "")).lower()
    sig["timeline_30d"] = int(bool(tl) and any(f.lower() == tl or f.lower() in tl for f in pb.get("fast_timelines") or []))

    ref = last_reply or lead.created_at
    sig["no_reply_7d"] = int(ref is not None and utcnow() - ref > timedelta(days=7))
    return sig


def rule_score(sig: dict[str, int]) -> int:
    return max(0, min(100, sum(POINTS[k] * v for k, v in sig.items())))


def model_score(model: dict, sig: dict[str, int]) -> int:
    z = model["intercept"] + sum(c * sig.get(f, 0) for f, c in zip(model["features"], model["coef"]))
    return int(round(100 / (1 + math.exp(-z))))


def score_lead(s: Session, lead: Lead, tenant: Tenant | None = None, pb: dict | None = None) -> int:
    tenant = tenant or s.get(Tenant, lead.tenant_id)
    pb = pb or pbmod.for_tenant(tenant)
    if (lead.answers or {}).get("_disqualified"):
        lead.score = 0
        return 0
    sig = compute_signals(s, lead, pb)
    model = tenant.setting("score_model")
    lead.score = model_score(model, sig) if model else rule_score(sig)
    return lead.score


def train_tenant_model(s: Session, tenant: Tenant) -> dict | None:
    """Fit logistic regression on won/lost leads. Stored as plain JSON coefficients in tenant settings."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import train_test_split

    pb = pbmod.for_tenant(tenant)
    leads = Scoped(s, tenant.id).all(Lead, Lead.stage.in_(["won", "lost"]))
    if len(leads) < MIN_TRAINING_LEADS:
        return None
    X = np.array([[compute_signals(s, l, pb)[f] for f in FEATURES] for l in leads], dtype=float)
    y = np.array([1 if l.stage == "won" else 0 for l in leads])
    if y.min() == y.max():
        return None
    Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.25, random_state=0, stratify=y)
    clf = LogisticRegression(max_iter=1000).fit(Xtr, ytr)
    auc_model = roc_auc_score(yte, clf.predict_proba(Xte)[:, 1])
    auc_rules = roc_auc_score(yte, [rule_score(dict(zip(FEATURES, row.astype(int)))) for row in Xte])
    result = {"features": FEATURES, "coef": clf.coef_[0].tolist(), "intercept": float(clf.intercept_[0]),
              "n": len(leads), "auc": round(float(auc_model), 4), "auc_rules": round(float(auc_rules), 4),
              "trained_at": utcnow().isoformat()}
    tenant.set_setting("score_model_candidate", result)
    if auc_model > auc_rules:
        clf = LogisticRegression(max_iter=1000).fit(X, y)  # refit on all data
        result.update(coef=clf.coef_[0].tolist(), intercept=float(clf.intercept_[0]))
        tenant.set_setting("score_model", result)
        log.info("tenant %s: logistic model enabled (AUC %.3f vs rules %.3f)", tenant.id, auc_model, auc_rules)
    return result
