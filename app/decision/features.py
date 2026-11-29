"""Weekly feature builder: one row per lead per week, from the events table."""
import math
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import STAGES, Event, Lead, Quote

ACTIONS = ["nothing", "reminder", "call", "discount", "finance_offer"]
OUTCOMES = ["convert", "churn", "default", "cash"]
ACTION_EVENTS = {"action_finance_offer": "finance_offer", "action_discount": "discount",
                 "handoff": "call", "action_call": "call", "action_reminder": "reminder"}
ACTION_PRIORITY = ["finance_offer", "discount", "call", "reminder"]
N_SOURCE_BUCKETS = 4
N_REGION_BUCKETS = 4
FEATURE_DIM = 9 + len(STAGES) + N_SOURCE_BUCKETS + N_REGION_BUCKETS


@dataclass
class Row:
    lead_id: int
    week: datetime
    x: list[float]
    action: int
    next_x: list[float] | None
    outcomes: list[float] | None  # convert, churn, default, cash (next week)


def _bucket(text: str | None, n: int) -> list[float]:
    v = [0.0] * n
    if text:
        v[zlib.crc32(text.lower().encode()) % n] = 1.0
    return v


def _week_start(dt: datetime) -> datetime:
    dt = dt.astimezone(timezone.utc)
    d = dt - timedelta(days=dt.weekday())
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def featurize(lead: Lead, stage: str, score: float, counts: dict, days_since_reply: float, price: float) -> list[float]:
    stage_vec = [1.0 if stage == s_ else 0.0 for s_ in STAGES]
    return [
        math.log1p(counts.get("replied", 0)),
        math.log1p(counts.get("ai_replied", 0)),
        float(counts.get("clicks", 0) > 0),
        float(counts.get("asked_price", 0) > 0),
        float(counts.get("booking_created", 0) > 0),
        float(counts.get("quote_sent", 0) > 0),
        min(days_since_reply, 60) / 60,
        score / 100,
        math.log1p(price) / 15,
        *stage_vec,
        *_bucket(lead.source, N_SOURCE_BUCKETS),
        *_bucket(lead.contact.city or lead.contact.pincode, N_REGION_BUCKETS),
    ]


def build_rows(s: Session, tenant_id: int, since: datetime | None = None) -> list[Row]:
    leads = list(s.scalars(select(Lead).where(Lead.tenant_id == tenant_id)))
    q = select(Event).where(Event.tenant_id == tenant_id, Event.lead_id.is_not(None))
    if since:
        q = q.where(Event.at >= since)
    by_lead: dict[int, list[Event]] = defaultdict(list)
    for ev in s.scalars(q.order_by(Event.at)):
        by_lead[ev.lead_id].append(ev)
    prices = {}
    for qt in s.scalars(select(Quote).where(Quote.tenant_id == tenant_id)):
        prices[qt.lead_id] = float(qt.total)

    rows: list[Row] = []
    now_week = _week_start(datetime.now(timezone.utc))
    for lead in leads:
        evs = by_lead.get(lead.id, [])
        if not evs:
            continue
        price = prices.get(lead.id) or float((lead.answers or {}).get("budget", 0) or 0)
        weeks: dict[datetime, list[Event]] = defaultdict(list)
        for ev in evs:
            weeks[_week_start(ev.at)].append(ev)
        start = _week_start(evs[0].at)
        stage, score, last_reply = "new", 0.0, evs[0].at
        week = start
        series: list[tuple[datetime, list[float], int, list[float]]] = []
        while week <= now_week:
            w_evs = weeks.get(week, [])
            counts: dict[str, int] = defaultdict(int)
            action = "nothing"
            out = [0.0, 0.0, 0.0, 0.0]
            for ev in w_evs:
                counts[ev.type] += 1
                if ev.type.startswith("button_"):
                    counts["clicks"] += 1
                if ev.type == "replied":
                    last_reply = ev.at
                if ev.type == "stage_changed":
                    stage = ev.data.get("to", stage)
                    if stage == "won":
                        out[0] = 1.0
                    if stage == "lost":
                        out[1] = 1.0
                if ev.type == "payment_overdue":
                    out[2] = 1.0
                if ev.type == "payment_paid":
                    out[3] += math.log1p(float(ev.data.get("amount", 0))) / 15
                a = ACTION_EVENTS.get(ev.type)
                if a and (action == "nothing" or ACTION_PRIORITY.index(a) < ACTION_PRIORITY.index(action)):
                    action = a
            score = min(100.0, score + 10 * counts.get("replied", 0) + 15 * counts.get("clicks", 0))
            days = (week + timedelta(days=7) - last_reply).total_seconds() / 86400
            x = featurize(lead, stage, score, counts, max(0.0, days), price)
            series.append((week, x, ACTIONS.index(action), out))
            if stage in ("won", "lost"):
                break
            week += timedelta(days=7)
        for i, (wk, x, a, _) in enumerate(series):
            nxt = series[i + 1] if i + 1 < len(series) else None
            rows.append(Row(lead.id, wk, x, a, nxt[1] if nxt else None, nxt[3] if nxt else None))
    return rows


def latest_row(rows: list[Row], lead_id: int) -> Row | None:
    mine = [r for r in rows if r.lead_id == lead_id]
    return mine[-1] if mine else None
