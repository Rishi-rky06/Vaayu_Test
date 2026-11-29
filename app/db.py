"""Engine, session, and the tenant-scoped query helper.

Every read of tenant data goes through `Scoped`, which adds the tenant filter,
so one client can never see another's data.
"""
from contextlib import contextmanager
from typing import Any, Iterator, TypeVar

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

T = TypeVar("T")


@contextmanager
def session_scope() -> Iterator[Session]:
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency."""
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


class Scoped:
    """Tenant-scoped access. All tenant data reads should use this."""

    def __init__(self, session: Session, tenant_id: int):
        if tenant_id is None:
            raise ValueError("tenant_id is required")
        self.s = session
        self.tenant_id = tenant_id

    def select(self, model: type[T], *where: Any):
        return select(model).where(model.tenant_id == self.tenant_id, *where)

    def all(self, model: type[T], *where: Any, order_by: Any = None, limit: int | None = None,
            offset: int | None = None) -> list[T]:
        q = self.select(model, *where)
        if order_by is not None:
            q = q.order_by(*order_by) if isinstance(order_by, (list, tuple)) else q.order_by(order_by)
        if limit:
            q = q.limit(limit)
        if offset:
            q = q.offset(offset)
        return list(self.s.scalars(q))

    def first(self, model: type[T], *where: Any, order_by: Any = None) -> T | None:
        r = self.all(model, *where, order_by=order_by, limit=1)
        return r[0] if r else None

    def get(self, model: type[T], id_: Any) -> T | None:
        if id_ is None:
            return None
        try:
            id_ = int(id_)
        except (TypeError, ValueError):
            return None
        return self.s.scalars(self.select(model, model.id == id_)).first()

    def count(self, model: type, *where: Any) -> int:
        q = select(func.count()).select_from(model).where(model.tenant_id == self.tenant_id, *where)
        return int(self.s.scalar(q) or 0)

    def add(self, obj: T) -> T:
        obj.tenant_id = self.tenant_id
        self.s.add(obj)
        self.s.flush()
        return obj
