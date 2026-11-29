"""FastAPI app: webhooks, media, private files, dashboard."""
import json
import logging
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.channels import payments as pay
from app.channels import whatsapp as wa
from app.config import settings
from app.dashboard.auth import Forbidden, LoginRequired, current_user
from app.dashboard.routes import router as dashboard_router
from app.db import get_db
from app.models import Document
from app.security import unsign_private, verify_meta_signature, verify_razorpay_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

for d in (settings.media_dir, settings.private_dir):
    Path(d).mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Kavya", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=settings.session_max_age,
                   same_site="lax", https_only=settings.public_url.startswith("https"), session_cookie="kavya_session")
app.mount("/media", StaticFiles(directory=settings.media_dir, check_dir=False), name="media")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "dashboard" / "static")), name="static")
app.include_router(dashboard_router)


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    if request.headers.get("HX-Request"):
        return PlainTextResponse("", headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(Forbidden)
async def _forbidden(request: Request, exc: Forbidden):
    return PlainTextResponse("You do not have access to this page.", status_code=403)


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- WhatsApp webhook
@app.get("/webhooks/whatsapp")
def wa_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and settings.wa_verify_token and q.get("hub.verify_token") == settings.wa_verify_token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhooks/whatsapp")
async def wa_webhook(request: Request, s: Session = Depends(get_db)):
    body = await request.body()
    if not verify_meta_signature(settings.wa_app_secret, body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "bad signature")
    payload = json.loads(body or b"{}")
    msgs, statuses = wa.parse_webhook(payload)
    # Only store and enqueue here; AI work happens in the worker so Meta gets 200 quickly.
    for m in msgs:
        with s.begin_nested():
            wa.handle_inbound(s, m)
    for st in statuses:
        with s.begin_nested():
            wa.handle_status(s, st)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- Razorpay webhook
@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, s: Session = Depends(get_db)):
    body = await request.body()
    if not verify_razorpay_signature(settings.razorpay_webhook_secret, body, request.headers.get("X-Razorpay-Signature")):
        raise HTTPException(401, "bad signature")
    pay.handle_webhook(s, json.loads(body or b"{}"))
    return {"ok": True}


# ---------------------------------------------------------------- private files (short-lived signed links)
@app.get("/private/{token}")
def private_file(token: str, request: Request, s: Session = Depends(get_db)):
    user = current_user(request, s)
    doc_id = unsign_private(token, max_age=300)
    if user is None or doc_id is None:
        raise HTTPException(403)
    d = s.get(Document, doc_id)
    if not d or d.tenant_id != user.tenant_id or user.role == "dealer":
        raise HTTPException(404)
    path = Path(d.path).resolve()
    if not str(path).startswith(str(Path(settings.private_dir).resolve())) or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type=d.mime or "application/octet-stream",
                        headers={"Cache-Control": "no-store"})
