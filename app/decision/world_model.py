"""Small action-conditioned JEPA-style world model (~300k parameters, CPU only).

state x_t --Encoder--> z_t ; (z_t, action) --Predictor--> z_hat_{t+1}
loss = || z_hat_{t+1} - TargetEncoder(x_{t+1}) ||^2  + variance penalty  + outcome-head losses
TargetEncoder is a slow (EMA) copy of the Encoder.
"""
import copy

import torch
from torch import nn

from app.decision.features import ACTIONS, FEATURE_DIM, OUTCOMES

LATENT = 64
HIDDEN = 256


def mlp(i: int, h: int, o: int) -> nn.Sequential:
    return nn.Sequential(nn.Linear(i, h), nn.GELU(), nn.Linear(h, h), nn.GELU(), nn.Linear(h, o))


class WorldModel(nn.Module):
    def __init__(self, in_dim: int = FEATURE_DIM, n_actions: int = len(ACTIONS)):
        super().__init__()
        self.in_dim, self.n_actions = in_dim, n_actions
        self.encoder = mlp(in_dim, HIDDEN, LATENT)
        self.predictor = mlp(LATENT + n_actions, HIDDEN, LATENT)
        self.heads = nn.Sequential(nn.Linear(LATENT, 32), nn.GELU(), nn.Linear(32, len(OUTCOMES)))
        self.target_encoder = copy.deepcopy(self.encoder)
        for p in self.target_encoder.parameters():
            p.requires_grad_(False)

    def encode(self, x: torch.Tensor) -> torch.Tensor:
        return self.encoder(x)

    def predict(self, z: torch.Tensor, action: torch.Tensor) -> torch.Tensor:
        a = nn.functional.one_hot(action, self.n_actions).float()
        return z + self.predictor(torch.cat([z, a], dim=-1))  # residual step

    def outcomes(self, z: torch.Tensor) -> torch.Tensor:
        """Returns logits for convert/churn/default and a value for cash."""
        return self.heads(z)

    @torch.no_grad()
    def update_target(self, tau: float = 0.99) -> None:
        for pt, p in zip(self.target_encoder.parameters(), self.encoder.parameters()):
            pt.mul_(tau).add_(p.detach(), alpha=1 - tau)

    def n_params(self, trainable_only: bool = False) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad or not trainable_only)


def variance_penalty(z: torch.Tensor, eps: float = 1e-4) -> torch.Tensor:
    std = torch.sqrt(z.var(dim=0) + eps)
    return torch.relu(1.0 - std).mean()


def loss_fn(model: WorldModel, x, a, x_next, y) -> tuple[torch.Tensor, dict]:
    z = model.encode(x)
    z_hat = model.predict(z, a)
    with torch.no_grad():
        z_tgt = model.target_encoder(x_next)
    l_pred = nn.functional.mse_loss(z_hat, z_tgt)
    l_var = variance_penalty(z) + variance_penalty(z_hat)
    out = model.outcomes(z_hat)
    l_cls = nn.functional.binary_cross_entropy_with_logits(out[:, :3], y[:, :3])
    l_cash = nn.functional.mse_loss(out[:, 3], y[:, 3])
    total = l_pred + l_var + l_cls + l_cash
    return total, {"pred": l_pred.item(), "var": l_var.item(), "cls": l_cls.item(), "cash": l_cash.item()}
