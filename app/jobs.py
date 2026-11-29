"""Postgres-backed job queue: enqueue() and the worker loop (FOR UPDATE SKIP LOCKED)."""
import logging
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import Job, utcnow

log = logging.getLogger("jobs")

Handler = Callable[[Session, Job], None]
HANDLERS: dict[str, Handler] = {}


def handler(kind: str):
    def deco(fn: Handler) -> Handler:
        HANDLERS[kind] = fn
        return fn
    return deco


def enqueue(s: Session, kind: str, payload: dict[str, Any] | None = None, *, tenant_id: int | None = None,
            run_at: datetime | None = None, delay: float | None = None, dedupe_key: str | None = None,
            max_attempts: int = 5) -> Job | None:
    """Add a job. With dedupe_key, skip if an identical queued job already exists."""
    if dedupe_key:
        existing = s.scalars(select(Job).where(Job.dedupe_key == dedupe_key, Job.status == "queued")).first()
        if existing:
            return None
    if run_at is None:
        run_at = utcnow() + timedelta(seconds=delay or 0)
    job = Job(kind=kind, payload=payload or {}, tenant_id=tenant_id, run_at=run_at,
              dedupe_key=dedupe_key, max_attempts=max_attempts)
    s.add(job)
    s.flush()
    return job


def claim_one(s: Session) -> Job | None:
    q = (select(Job).where(Job.status == "queued", Job.run_at <= utcnow())
         .order_by(Job.run_at).limit(1).with_for_update(skip_locked=True))
    job = s.scalars(q).first()
    if job:
        job.status = "running"
        job.attempts += 1
        job.run_at = utcnow()  # doubles as start time, used by recover_stuck()
        s.flush()
    return job


def run_one() -> bool:
    """Claim and run one job. Returns True if a job was run."""
    s = SessionLocal()
    try:
        job = claim_one(s)
        if not job:
            s.commit()
            return False
        s.commit()  # release lock; status=running marks ownership
        job_id = job.id
        fn = HANDLERS.get(job.kind)
        try:
            if fn is None:
                raise RuntimeError(f"no handler for job kind {job.kind!r}")
            fn(s, job)
            job.status = "done"
            job.finished_at = utcnow()
            s.commit()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            log.error("job %s (%s) failed: %s", job_id, job.kind, e)
            job = s.get(Job, job_id)
            job.last_error = "".join(traceback.format_exception(e))[-4000:]
            if job.attempts >= job.max_attempts:
                job.status = "failed"
                job.finished_at = utcnow()
            else:
                job.status = "queued"
                job.run_at = utcnow() + timedelta(seconds=min(3600, 10 * 2 ** job.attempts))
            s.commit()
        return True
    finally:
        s.close()


def recover_stuck(max_age_minutes: int = 15) -> None:
    """Requeue jobs left 'running' by a crashed worker."""
    with SessionLocal() as s:
        cutoff = utcnow() - timedelta(minutes=max_age_minutes)
        s.execute(update(Job).where(Job.status == "running", Job.run_at < cutoff)
                  .values(status="queued", run_at=utcnow()))
        s.commit()


# Periodic tasks: kind -> interval seconds. Registered by app.handlers.
PERIODIC: dict[str, int] = {}


def run_forever() -> None:
    import app.handlers  # noqa: F401  registers handlers and periodic tasks

    log.info("worker started with %d handlers", len(HANDLERS))
    last_periodic: dict[str, float] = {}
    last_recover = 0.0
    while True:
        now = time.monotonic()
        if now - last_recover > 300:
            recover_stuck()
            last_recover = now
        for kind, every in PERIODIC.items():
            if now - last_periodic.get(kind, 0) >= every:
                with SessionLocal() as s:
                    enqueue(s, kind, {}, dedupe_key=f"periodic:{kind}", max_attempts=1)
                    s.commit()
                last_periodic[kind] = now
        did = run_one()
        if not did:
            time.sleep(settings.worker_poll_seconds)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
