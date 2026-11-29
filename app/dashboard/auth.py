"""Session-cookie login and role checks."""
from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.db import Scoped, get_db
from app.models import Lead, User


class LoginRequired(Exception):
    pass


class Forbidden(Exception):
    pass


def current_user(request: Request, s: Session) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    u = s.get(User, uid)
    if not u or not u.active:
        request.session.clear()
        return None
    return u


def require_user(request: Request, s: Session = Depends(get_db)) -> User:
    u = current_user(request, s)
    if u is None:
        raise LoginRequired()
    request.state.user = u
    return u


def require_staff(user: User = Depends(require_user)) -> User:
    if user.role not in ("admin", "agent"):
        raise Forbidden()
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if user.role != "admin":
        raise Forbidden()
    return user


def scoped(user: User, s: Session) -> Scoped:
    return Scoped(s, user.tenant_id)


def lead_visibility(user: User) -> list:
    """Dealers see only their own leads."""
    if user.role == "dealer":
        return [Lead.dealer_id == (user.dealer_id or -1)]
    return []
