"""Train the world model for one tenant and compare it with a logistic-regression baseline.

python -m app.decision.train --tenant 1 [--epochs 60]

Train/test split is by time. The model is enabled for "suggested next step" only if it beats the
baseline's AUC on held-out weeks.
"""
import argparse
import json
import logging
from pathlib import Path

import numpy as np
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score

from app.config import settings
from app.db import SessionLocal
from app.decision.features import ACTIONS, FEATURE_DIM, build_rows
from app.decision.world_model import WorldModel, loss_fn
from app.models import Tenant, utcnow

log = logging.getLogger("decision.train")


def model_path(tenant_id: int) -> Path:
    return Path(settings.private_dir) / "models" / f"world_model_t{tenant_id}.pt"


def train(tenant_id: int, epochs: int = 60, lr: float = 1e-3, min_rows: int = 200) -> dict:
    with SessionLocal() as s:
        tenant = s.get(Tenant, tenant_id)
        rows = [r for r in build_rows(s, tenant_id) if r.next_x is not None]
        if len(rows) < min_rows:
            return {"ok": False, "reason": f"only {len(rows)} transitions; need {min_rows}"}
        rows.sort(key=lambda r: r.week)
        cut = int(len(rows) * 0.8)
        tr, te = rows[:cut], rows[cut:]

        def tensors(rs):
            return (torch.tensor([r.x for r in rs], dtype=torch.float32),
                    torch.tensor([r.action for r in rs], dtype=torch.long),
                    torch.tensor([r.next_x for r in rs], dtype=torch.float32),
                    torch.tensor([r.outcomes for r in rs], dtype=torch.float32))

        Xtr, Atr, Ntr, Ytr = tensors(tr)
        Xte, Ate, Nte, Yte = tensors(te)

        torch.manual_seed(0)
        model = WorldModel(FEATURE_DIM, len(ACTIONS))
        opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=lr, weight_decay=1e-4)
        bs = 256
        for ep in range(epochs):
            model.train()
            perm = torch.randperm(len(Xtr))
            for i in range(0, len(perm), bs):
                idx = perm[i:i + bs]
                if len(idx) < 2:
                    continue
                loss, parts = loss_fn(model, Xtr[idx], Atr[idx], Ntr[idx], Ytr[idx])
                opt.zero_grad()
                loss.backward()
                opt.step()
                model.update_target()
            if ep % 10 == 0:
                log.info("epoch %d loss %.4f %s", ep, loss.item(), parts)

        model.eval()
        with torch.no_grad():
            p_wm = torch.sigmoid(model.outcomes(model.predict(model.encode(Xte), Ate))[:, 0]).numpy()
        y_te = Yte[:, 0].numpy()

        def onehot(a):
            return np.eye(len(ACTIONS))[a.numpy()]

        base = LogisticRegression(max_iter=2000).fit(np.hstack([Xtr.numpy(), onehot(Atr)]), Ytr[:, 0].numpy())
        p_lr = base.predict_proba(np.hstack([Xte.numpy(), onehot(Ate)]))[:, 1]

        if y_te.min() == y_te.max():
            return {"ok": False, "reason": "held-out weeks have only one outcome class"}
        auc_wm, auc_lr = float(roc_auc_score(y_te, p_wm)), float(roc_auc_score(y_te, p_lr))
        enabled = auc_wm > auc_lr
        metrics = {"ok": True, "n_train": len(tr), "n_test": len(te), "auc_world_model": round(auc_wm, 4),
                   "auc_logistic": round(auc_lr, 4), "params": model.n_params(trainable_only=True),
                   "enabled": enabled, "trained_at": utcnow().isoformat()}
        path = model_path(tenant_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save({"state_dict": model.state_dict(), "in_dim": FEATURE_DIM, "n_actions": len(ACTIONS)}, path)
        tenant.set_setting("decision_metrics", metrics)
        tenant.set_setting("decision_enabled", enabled)
        s.commit()
        return metrics


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", type=int, required=True)
    ap.add_argument("--epochs", type=int, default=60)
    args = ap.parse_args()
    print(json.dumps(train(args.tenant, args.epochs), indent=2))
