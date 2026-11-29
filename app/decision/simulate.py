"""Compare candidate actions: roll the world model forward 4 weeks under each, pick the best
expected outcome minus a risk penalty. Writes Lead.suggested_action."""
import logging

import torch
from sqlalchemy.orm import Session

from app.db import Scoped
from app.decision.features import ACTIONS, build_rows, latest_row
from app.decision.train import model_path
from app.decision.world_model import WorldModel
from app.models import Lead, Tenant

log = logging.getLogger("decision.simulate")

HORIZON = 4
DEFAULT_WEIGHTS = {"convert": 1.0, "churn": 0.5, "default": 0.8, "cash": 0.3, "risk": 0.2,
                   "action_cost": {"nothing": 0.0, "reminder": 0.01, "call": 0.05, "discount": 0.1, "finance_offer": 0.03}}


def load_model(tenant_id: int) -> WorldModel | None:
    path = model_path(tenant_id)
    if not path.exists():
        return None
    ck = torch.load(path, map_location="cpu", weights_only=True)
    m = WorldModel(ck["in_dim"], ck["n_actions"])
    m.load_state_dict(ck["state_dict"])
    m.eval()
    return m


@torch.no_grad()
def evaluate_actions(model: WorldModel, x: list[float], weights: dict | None = None) -> dict[str, float]:
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    z0 = model.encode(torch.tensor([x], dtype=torch.float32))
    scores = {}
    for ai, name in enumerate(ACTIONS):
        z = z0
        p_conv_none, churn, default, cash, risk = 1.0, 0.0, 0.0, 0.0, 0.0
        for step in range(HORIZON):
            a = torch.tensor([ai if step == 0 else 0])  # act now, then wait
            z = model.predict(z, a)
            out = model.outcomes(z)[0]
            pc, pch, pd = torch.sigmoid(out[:3]).tolist()
            p_conv_none *= (1 - pc)
            churn = max(churn, pch)
            default = max(default, pd)
            cash += float(out[3])
            risk += pch * pd
        p_conv = 1 - p_conv_none
        scores[name] = (w["convert"] * p_conv - w["churn"] * churn - w["default"] * default
                        + w["cash"] * cash - w["risk"] * risk - w["action_cost"].get(name, 0))
    return scores


def suggest_for_tenant(s: Session, tenant: Tenant) -> int:
    model = load_model(tenant.id)
    if model is None:
        return 0
    rows = build_rows(s, tenant.id)
    weights = tenant.setting("decision_weights") or {}
    n = 0
    for lead in Scoped(s, tenant.id).all(Lead, Lead.stage.notin_(["won", "lost"])):
        r = latest_row(rows, lead.id)
        if r is None:
            continue
        scores = evaluate_actions(model, r.x, weights)
        lead.suggested_action = max(scores, key=scores.get)
        n += 1
    log.info("tenant %s: suggested actions for %d leads", tenant.id, n)
    return n
