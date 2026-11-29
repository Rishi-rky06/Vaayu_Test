"""Dashboard pages: inbox, leads, broadcasts, templates, catalogue, bookings, payments, tickets,
dealers, analytics, settings."""
import io
import json
import statistics
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from app import broadcasts as bc
from app import closing, crm, rag
from app.agents import playbook as pbmod
from app.channels import importer, outbound
from app.channels import payments as pay
from app.channels import whatsapp as wa
from app.db import Scoped, get_db
from app.jobs import enqueue
from app.models import (STAGES, Booking, Broadcast, BroadcastRecipient, Contact, Conversation, Dealer, Document,
                        Event, FinanceOffer, KBChunk, Lead, Message, Payment, Product, Quote, Template, Tenant,
                        Ticket, User, utcnow)
from app.phone import normalize_phone, wa_id
from app.security import encrypt, hash_password, login_limiter, sign_private, verify_password

from .auth import current_user, lead_visibility, require_admin, require_staff, require_user

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _fmt_dt(dt: datetime | None, fmt: str = "%d %b %Y, %I:%M %p") -> str:
    if not dt:
        return ""
    return dt.astimezone(closing.TZ).strftime(fmt)


def _money(v: Any) -> str:
    try:
        return f"₹{float(v):,.0f}"
    except (TypeError, ValueError):
        return ""


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["money"] = _money
templates.env.filters["tojson_pretty"] = lambda v: json.dumps(v, ensure_ascii=False, indent=1, default=str)


def render(request: Request, name: str, user: User | None = None, **ctx) -> HTMLResponse:
    tenant = ctx.pop("tenant", None)
    return templates.TemplateResponse(request, name, {"user": user, "tenant": tenant, "stages": STAGES,
                                                      "msg": request.query_params.get("msg"),
                                                      "err": request.query_params.get("err"), **ctx})


def back(url: str, msg: str | None = None, err: bool = False) -> RedirectResponse:
    if msg:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{'err' if err else 'msg'}={urlquote(msg)}"
    return RedirectResponse(url, status_code=303)


def tenant_of(s: Session, user: User) -> Tenant:
    return s.get(Tenant, user.tenant_id)


def lead_for(s: Session, user: User, lead_id: int) -> Lead:
    sc = Scoped(s, user.tenant_id)
    lead = sc.first(Lead, Lead.id == lead_id, *lead_visibility(user))
    if not lead:
        raise HTTPException(404)
    return lead


# ================================================================ auth
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, s: Session = Depends(get_db)):
    if current_user(request, s):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html")


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), s: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    if not login_limiter.allow(ip) or not login_limiter.allow(f"email:{email.lower()}"):
        return render(request, "login.html", error="Too many attempts. Try again in 15 minutes.")
    u = s.scalars(select(User).where(func.lower(User.email) == email.strip().lower(), User.active.is_(True))).first()
    if not u or not verify_password(password, u.password_hash):
        return render(request, "login.html", error="Wrong email or password.")
    login_limiter.reset(ip)
    request.session.clear()
    request.session["uid"] = u.id
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/")
def home(user: User = Depends(require_user)):
    return RedirectResponse("/leads" if user.role == "dealer" else "/inbox", status_code=303)


# ================================================================ inbox
@router.get("/inbox", response_class=HTMLResponse)
def inbox(request: Request, mode: str = "", q: str = "", user: User = Depends(require_user), s: Session = Depends(get_db)):
    return render(request, "inbox.html", user, tenant=tenant_of(s, user), convs=_conversations(s, user, mode, q),
                  mode=mode, q=q, active=None)


def _conversations(s: Session, user: User, mode: str, q: str) -> list[Conversation]:
    sc = Scoped(s, user.tenant_id)
    where: list = []
    if mode in ("ai", "human"):
        where.append(Conversation.mode == mode)
    if q:
        where.append(Conversation.contact.has(or_(Contact.name.ilike(f"%{q}%"), Contact.phone.ilike(f"%{q}%"))))
    if user.role == "dealer":
        where.append(exists(select(Lead.id).where(Lead.contact_id == Conversation.contact_id,
                                                  Lead.dealer_id == (user.dealer_id or -1))))
    return sc.all(Conversation, *where, order_by=Conversation.last_message_at.desc().nullslast(), limit=100)


def _conv_for(s: Session, user: User, conv_id: int) -> Conversation:
    conv = Scoped(s, user.tenant_id).get(Conversation, conv_id)
    if not conv:
        raise HTTPException(404)
    if user.role == "dealer":
        lead = crm.get_open_lead(s, user.tenant_id, conv.contact_id)
        if not lead or lead.dealer_id != user.dealer_id:
            raise HTTPException(404)
    return conv


@router.get("/inbox/{conv_id}", response_class=HTMLResponse)
def inbox_chat(request: Request, conv_id: int, user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    conv.unread = 0
    sc = Scoped(s, user.tenant_id)
    lead = crm.get_open_lead(s, user.tenant_id, conv.contact_id)
    msgs = list(reversed(sc.all(Message, Message.conversation_id == conv.id, order_by=Message.id.desc(), limit=100)))
    tpls = sc.all(Template, Template.approval_status == "APPROVED", order_by=Template.wa_name)
    tenant = tenant_of(s, user)
    return render(request, "inbox.html", user, tenant=tenant, convs=_conversations(s, user, "", ""), active=conv,
                  lead=lead, msgs=msgs, in_window=wa.in_window(conv), tpls=tpls, mode="", q="",
                  pb=pbmod.for_tenant(tenant))


@router.get("/inbox/{conv_id}/messages", response_class=HTMLResponse)
def inbox_messages(request: Request, conv_id: int, user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    msgs = list(reversed(Scoped(s, user.tenant_id).all(Message, Message.conversation_id == conv.id,
                                                       order_by=Message.id.desc(), limit=100)))
    return render(request, "_messages.html", user, msgs=msgs)


@router.post("/inbox/{conv_id}/send")
def inbox_send(conv_id: int, text: str = Form(...), user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    tenant = tenant_of(s, user)
    if conv.mode == "ai":  # a human replying takes over the chat
        conv.mode = "human"
    try:
        wa.send_message(s, tenant, conv.contact, conv, text=text.strip(), sent_by=f"user:{user.id}")
    except wa.OutsideWindowError:
        return back(f"/inbox/{conv_id}", "Outside the 24-hour window: send an approved template instead.", err=True)
    except wa.WhatsAppError as e:
        return back(f"/inbox/{conv_id}", f"Send failed: {e}", err=True)
    return back(f"/inbox/{conv_id}")


@router.post("/inbox/{conv_id}/template")
def inbox_template(conv_id: int, template_id: int = Form(...), params: str = Form(""),
                   user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    tenant = tenant_of(s, user)
    tpl = Scoped(s, user.tenant_id).get(Template, template_id)
    if not tpl:
        raise HTTPException(404)
    plist = [p.strip() for p in params.split("|")] if params.strip() else []
    try:
        wa.send_message(s, tenant, conv.contact, conv, template=tpl,
                        template_params=bc.render_params(plist, conv.contact), sent_by=f"user:{user.id}")
    except (wa.WhatsAppError, wa.NotOptedInError) as e:
        return back(f"/inbox/{conv_id}", f"Send failed: {e}", err=True)
    return back(f"/inbox/{conv_id}", "Template sent")


@router.post("/inbox/{conv_id}/takeover")
def inbox_takeover(conv_id: int, user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    conv.mode = "human"
    lead = crm.get_open_lead(s, user.tenant_id, conv.contact_id)
    if lead:
        lead.owner_user_id = lead.owner_user_id or user.id
        crm.log_event(s, user.tenant_id, lead.id, "taken_over", {"user_id": user.id})
    return back(f"/inbox/{conv_id}")


@router.post("/inbox/{conv_id}/release")
def inbox_release(conv_id: int, user: User = Depends(require_user), s: Session = Depends(get_db)):
    conv = _conv_for(s, user, conv_id)
    conv.mode = "ai"
    st = dict(conv.state or {})
    st["kb_misses"] = 0
    conv.state = st
    lead = crm.get_open_lead(s, user.tenant_id, conv.contact_id)
    if lead:
        if lead.stage == "handed_off":
            crm.set_stage(s, lead, "qualified" if not pbmod.pending_questions(
                pbmod.for_tenant(tenant_of(s, user)), lead.answers or {}) else "engaged", "released to AI")
        crm.log_event(s, user.tenant_id, lead.id, "released", {"user_id": user.id})
    return back(f"/inbox/{conv_id}")


# ================================================================ leads
PAGE = 50


def _lead_query_filters(user: User, stage: str, source: str, dealer: str, city: str, q: str) -> list:
    where = list(lead_visibility(user))
    if stage:
        where.append(Lead.stage == stage)
    if source:
        where.append(Lead.source == source)
    if dealer:
        where.append(Lead.dealer_id == int(dealer))
    if city:
        where.append(Lead.contact.has(Contact.city.ilike(f"%{city}%")))
    if q:
        where.append(Lead.contact.has(or_(Contact.name.ilike(f"%{q}%"), Contact.phone.ilike(f"%{q}%"))))
    return where


@router.get("/leads", response_class=HTMLResponse)
def leads(request: Request, stage: str = "", source: str = "", dealer: str = "", city: str = "", q: str = "",
          page: int = 1, user: User = Depends(require_user), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    where = _lead_query_filters(user, stage, source, dealer, city, q)
    rows = sc.all(Lead, *where, order_by=[Lead.score.desc(), Lead.id.desc()], limit=PAGE, offset=(page - 1) * PAGE)
    total = sc.count(Lead, *where)
    sources = [r for (r,) in s.execute(select(Lead.source).where(Lead.tenant_id == user.tenant_id).distinct()) if r]
    dealers = sc.all(Dealer, order_by=Dealer.name)
    return render(request, "leads.html", user, tenant=tenant_of(s, user), leads=rows, total=total, page=page,
                  pages=max(1, (total + PAGE - 1) // PAGE), sources=sources, dealers=dealers,
                  f={"stage": stage, "source": source, "dealer": dealer, "city": city, "q": q},
                  dealer_names={d.id: d.name for d in dealers})


@router.get("/leads/export.csv")
def leads_export(stage: str = "", source: str = "", dealer: str = "", city: str = "", q: str = "",
                 user: User = Depends(require_user), s: Session = Depends(get_db)):
    rows = Scoped(s, user.tenant_id).all(Lead, *_lead_query_filters(user, stage, source, dealer, city, q),
                                         order_by=Lead.id)
    return Response(outbound.leads_csv(s, user.tenant_id, rows), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=leads.csv"})


@router.post("/leads/export/sheets")
def leads_export_sheets(user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    sid = tenant.setting("google_sheet_id")
    if not sid:
        return back("/leads", "Set a Google Sheet ID in Settings first.", err=True)
    try:
        n = outbound.export_to_google_sheet(s, tenant, sid)
    except Exception as e:  # noqa: BLE001
        return back("/leads", f"Export failed: {e}", err=True)
    return back("/leads", f"Exported {n} leads to Google Sheets")


@router.get("/leads/import", response_class=HTMLResponse)
def import_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    return render(request, "import.html", user, tenant=tenant_of(s, user))


@router.post("/leads/import", response_class=HTMLResponse)
async def import_upload(request: Request, file: UploadFile | None = File(None), sheet_url: str = Form(""),
                        source: str = Form("excel_upload"), opted_in: str = Form(""),
                        opt_in_source: str = Form(""), user: User = Depends(require_staff), s: Session = Depends(get_db)):
    try:
        if file is not None and file.filename:
            data = await file.read()
            rows = importer.read_rows(file.filename, data)
        elif sheet_url.strip():
            rows = importer.read_rows("sheet.csv", importer.fetch_google_sheet(sheet_url.strip()))
        else:
            return render(request, "import.html", user, tenant=tenant_of(s, user), error="Choose a file or paste a sheet URL.")
    except Exception as e:  # noqa: BLE001
        return render(request, "import.html", user, tenant=tenant_of(s, user), error=f"Could not read the file: {e}")
    res = importer.import_rows(s, user.tenant_id, rows, default_source=source.strip() or "excel_upload",
                               opted_in=bool(opted_in), opt_in_source=opt_in_source.strip() or None)
    return render(request, "import.html", user, tenant=tenant_of(s, user), result=res)


@router.get("/leads/{lead_id}", response_class=HTMLResponse)
def lead_detail(request: Request, lead_id: int, user: User = Depends(require_user), s: Session = Depends(get_db)):
    lead = lead_for(s, user, lead_id)
    sc = Scoped(s, user.tenant_id)
    conv = sc.first(Conversation, Conversation.contact_id == lead.contact_id)
    tenant = tenant_of(s, user)
    return render(
        request, "lead_detail.html", user, tenant=tenant, lead=lead, conv=conv,
        events=sc.all(Event, Event.lead_id == lead.id, order_by=Event.at.desc(), limit=200),
        quotes=sc.all(Quote, Quote.lead_id == lead.id, order_by=Quote.id.desc()),
        bookings=sc.all(Booking, Booking.lead_id == lead.id, order_by=Booking.slot_at.desc()),
        payments=sc.all(Payment, Payment.lead_id == lead.id, order_by=Payment.id.desc()),
        offers=sc.all(FinanceOffer, FinanceOffer.lead_id == lead.id, order_by=FinanceOffer.id.desc(), limit=12),
        docs=sc.all(Document, Document.contact_id == lead.contact_id, order_by=Document.id.desc()),
        tickets=sc.all(Ticket, Ticket.contact_id == lead.contact_id, order_by=Ticket.id.desc()),
        dealers=sc.all(Dealer, order_by=Dealer.name), team=sc.all(User, User.role != "dealer", order_by=User.email),
        pb=pbmod.for_tenant(tenant))


@router.post("/leads/{lead_id}/stage")
def lead_stage(lead_id: int, stage: str = Form(...), reason: str = Form(""), user: User = Depends(require_user),
               s: Session = Depends(get_db)):
    lead = lead_for(s, user, lead_id)
    crm.set_stage(s, lead, stage, reason or f"set by {user.email}")
    return back(f"/leads/{lead_id}", "Stage updated")


@router.post("/leads/{lead_id}/assign")
def lead_assign(lead_id: int, dealer_id: str = Form(""), owner_user_id: str = Form(""),
                user: User = Depends(require_staff), s: Session = Depends(get_db)):
    lead = lead_for(s, user, lead_id)
    sc = Scoped(s, user.tenant_id)
    lead.dealer_id = sc.get(Dealer, dealer_id).id if dealer_id and sc.get(Dealer, dealer_id) else None
    lead.owner_user_id = sc.get(User, owner_user_id).id if owner_user_id and sc.get(User, owner_user_id) else None
    crm.log_event(s, user.tenant_id, lead.id, "assigned", {"dealer_id": lead.dealer_id, "owner": lead.owner_user_id})
    return back(f"/leads/{lead_id}", "Assignment saved")


@router.post("/leads/{lead_id}/action")
def lead_action(lead_id: int, action: str = Form(...), note: str = Form(""), user: User = Depends(require_user),
                s: Session = Depends(get_db)):
    """Log a manual action (call, discount, ...) so analytics and the decision model see it."""
    lead = lead_for(s, user, lead_id)
    if action not in ("call", "discount", "reminder", "note"):
        raise HTTPException(400)
    crm.log_event(s, user.tenant_id, lead.id, "note" if action == "note" else f"action_{action}",
                  {"note": note, "user_id": user.id})
    lead.last_activity_at = utcnow()
    return back(f"/leads/{lead_id}", "Logged")


# ================================================================ broadcasts and templates
@router.get("/broadcasts", response_class=HTMLResponse)
def broadcasts_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    items = sc.all(Broadcast, order_by=Broadcast.id.desc(), limit=50)
    sources = [r for (r,) in s.execute(select(Lead.source).where(Lead.tenant_id == user.tenant_id).distinct()) if r]
    cities = [r for (r,) in s.execute(select(Contact.city).where(Contact.tenant_id == user.tenant_id).distinct()) if r]
    return render(request, "broadcasts.html", user, tenant=tenant_of(s, user), items=items,
                  stats={b.id: bc.stats(s, b) for b in items},
                  tpls=sc.all(Template, Template.approval_status == "APPROVED", order_by=Template.wa_name),
                  sources=sources, cities=sorted(cities), dealers=sc.all(Dealer, order_by=Dealer.name))


def _segment_from_form(form) -> dict:
    return {"stages": form.getlist("stages"), "sources": form.getlist("sources"), "cities": form.getlist("cities"),
            "min_score": form.get("min_score") or None, "max_score": form.get("max_score") or None,
            "dealer_id": form.get("dealer_id") or None}


@router.post("/broadcasts/preview", response_class=HTMLResponse)
async def broadcast_preview(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    form = await request.form()
    n = len(bc.segment_contacts(s, user.tenant_id, _segment_from_form(form)))
    return HTMLResponse(f"<strong>{n}</strong> opted-in contacts match this segment.")


@router.post("/broadcasts")
async def broadcast_create(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    form = await request.form()
    sc = Scoped(s, user.tenant_id)
    tpl = sc.get(Template, form.get("template_id"))
    if not tpl or tpl.approval_status != "APPROVED":
        return back("/broadcasts", "Pick an approved template.", err=True)
    when = form.get("scheduled_at")
    try:
        sched = datetime.fromisoformat(when).replace(tzinfo=closing.TZ) if when else utcnow()
    except ValueError:
        return back("/broadcasts", "Invalid date.", err=True)
    params = [p.strip() for p in (form.get("params") or "").split("|") if p.strip()]
    sc.add(Broadcast(name=form.get("name") or tpl.wa_name, template_id=tpl.id, params=params,
                     segment=_segment_from_form(form), scheduled_at=sched, status="scheduled"))
    return back("/broadcasts", "Broadcast scheduled")


@router.post("/broadcasts/{bid}/cancel")
def broadcast_cancel(bid: int, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    b = Scoped(s, user.tenant_id).get(Broadcast, bid)
    if b and b.status in ("scheduled", "sending"):
        b.status = "cancelled"
    return back("/broadcasts", "Cancelled")


@router.get("/templates", response_class=HTMLResponse)
def templates_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    return render(request, "templates.html", user, tenant=tenant_of(s, user),
                  tpls=Scoped(s, user.tenant_id).all(Template, order_by=Template.wa_name))


@router.post("/templates")
def template_create(wa_name: str = Form(...), language: str = Form("en"), category: str = Form("MARKETING"),
                    body: str = Form(...), buttons: str = Form(""), header_url: str = Form(""),
                    user: User = Depends(require_admin), s: Session = Depends(get_db)):
    name = "".join(ch for ch in wa_name.lower().replace(" ", "_") if ch.isalnum() or ch == "_")
    btns = [b.strip()[:20] for b in buttons.split("|") if b.strip()][:3]
    Scoped(s, user.tenant_id).add(Template(wa_name=name, language=language, category=category, body=body,
                                           buttons=btns, header_url=header_url or None, approval_status="draft"))
    return back("/templates", "Template saved as draft. Submit it to Meta for approval.")


@router.post("/templates/{tid}/submit")
def template_submit(tid: int, user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    t = Scoped(s, user.tenant_id).get(Template, tid)
    client = wa.client_for(tenant)
    if not t or not client or not tenant.wa_business_account_id:
        return back("/templates", "Configure WhatsApp (token and business account ID) first.", err=True)
    try:
        client.submit_template(tenant.wa_business_account_id, t)
        t.approval_status = "PENDING"
    except wa.WhatsAppError as e:
        return back("/templates", f"Meta rejected the submission: {e}", err=True)
    return back("/templates", "Submitted to Meta")


@router.post("/templates/sync")
def template_sync(user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    client = wa.client_for(tenant)
    if not client or not tenant.wa_business_account_id:
        return back("/templates", "Configure WhatsApp first.", err=True)
    sc = Scoped(s, user.tenant_id)
    n = 0
    for remote in client.list_templates(tenant.wa_business_account_id):
        t = sc.first(Template, Template.wa_name == remote["name"], Template.language == remote.get("language", "en"))
        body = next((c.get("text", "") for c in remote.get("components", []) if c.get("type") == "BODY"), "")
        btns = [b.get("text") for c in remote.get("components", []) if c.get("type") == "BUTTONS"
                for b in c.get("buttons", []) if b.get("type") == "QUICK_REPLY"]
        if not t:
            t = sc.add(Template(wa_name=remote["name"], language=remote.get("language", "en"), body=body,
                                buttons=btns, category=remote.get("category", "MARKETING")))
        t.approval_status = remote.get("status", t.approval_status)
        t.body = body or t.body
        n += 1
    return back("/templates", f"Synced {n} templates from Meta")


@router.post("/templates/{tid}/status")
def template_status(tid: int, status: str = Form(...), user: User = Depends(require_admin), s: Session = Depends(get_db)):
    t = Scoped(s, user.tenant_id).get(Template, tid)
    if t and status in ("draft", "PENDING", "APPROVED", "REJECTED"):
        t.approval_status = status
    return back("/templates")


# ================================================================ catalogue
@router.get("/catalogue", response_class=HTMLResponse)
def catalogue(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    sources = s.execute(select(KBChunk.source, func.count()).where(KBChunk.tenant_id == user.tenant_id)
                        .group_by(KBChunk.source).order_by(KBChunk.source)).all()
    return render(request, "catalogue.html", user, tenant=tenant_of(s, user),
                  products=sc.all(Product, order_by=[Product.active.desc(), Product.category, Product.price]),
                  kb_sources=sources)


@router.post("/catalogue/products")
async def product_save(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    form = await request.form()
    sc = Scoped(s, user.tenant_id)
    try:
        specs = json.loads(form.get("specs") or "{}")
        price = float(form.get("price"))
    except (ValueError, TypeError):
        return back("/catalogue", "Price must be a number and specs valid JSON.", err=True)
    p = sc.get(Product, form.get("id")) if form.get("id") else None
    if p is None:
        p = sc.add(Product(name=form.get("name"), price=price, specs=specs))
    p.name, p.category, p.price, p.specs = form.get("name"), form.get("category") or None, price, specs
    p.active = form.get("active", "on") == "on"
    if form.get("brochure_url"):
        p.brochure_url = form.get("brochure_url")
    upload = form.get("brochure")
    if upload is not None and getattr(upload, "filename", ""):
        data = await upload.read()
        rel = closing.save_media(data, "pdf", f"t{user.tenant_id}/brochures")
        p.brochure_url = closing.media_url(rel)
        try:
            rag.index_document(s, user.tenant_id, f"brochure:{p.name}", rag.extract_text(upload.filename, data))
        except Exception:  # noqa: BLE001 - brochure is still usable for sending
            pass
    return back("/catalogue", "Product saved")


@router.post("/catalogue/kb")
async def kb_upload(file: UploadFile = File(...), user: User = Depends(require_staff), s: Session = Depends(get_db)):
    data = await file.read()
    text = rag.extract_text(file.filename, data)
    if not text.strip():
        return back("/catalogue", "No text found in that file.", err=True)
    n = rag.index_document(s, user.tenant_id, file.filename, text)
    return back("/catalogue", f"Indexed {n} passages from {file.filename}")


@router.post("/catalogue/kb/text")
def kb_text(title: str = Form(...), text: str = Form(...), user: User = Depends(require_staff), s: Session = Depends(get_db)):
    n = rag.index_document(s, user.tenant_id, title.strip(), text)
    return back("/catalogue", f"Indexed {n} passages")


@router.post("/catalogue/kb/delete")
def kb_delete(source: str = Form(...), user: User = Depends(require_staff), s: Session = Depends(get_db)):
    from sqlalchemy import delete
    s.execute(delete(KBChunk).where(KBChunk.tenant_id == user.tenant_id, KBChunk.source == source))
    return back("/catalogue", "Removed")


# ================================================================ bookings, payments, tickets
@router.get("/bookings", response_class=HTMLResponse)
def bookings_page(request: Request, past: int = 0, user: User = Depends(require_user), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    cutoff = utcnow() - timedelta(days=30 if past else 0, hours=2)
    where = [Booking.slot_at >= cutoff]
    if user.role == "dealer":
        where.append(Booking.lead.has(Lead.dealer_id == (user.dealer_id or -1)))
    rows = sc.all(Booking, *where, order_by=Booking.slot_at, limit=300)
    days: dict[str, list] = {}
    for b in rows:
        days.setdefault(_fmt_dt(b.slot_at, "%A %d %b"), []).append(b)
    return render(request, "bookings.html", user, tenant=tenant_of(s, user), days=days, past=past)


@router.post("/bookings/{bid}/status")
def booking_status(bid: int, status: str = Form(...), user: User = Depends(require_user), s: Session = Depends(get_db)):
    b = Scoped(s, user.tenant_id).get(Booking, bid)
    if not b or status not in ("confirmed", "done", "cancelled", "no_show"):
        raise HTTPException(404)
    lead_for(s, user, b.lead_id)
    b.status = status
    crm.log_event(s, user.tenant_id, b.lead_id, f"booking_{status}", {"booking_id": b.id})
    return back("/bookings", "Updated")


@router.get("/payments", response_class=HTMLResponse)
def payments_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    now = utcnow()
    pays = sc.all(Payment, order_by=Payment.id.desc(), limit=200)
    return render(request, "payments.html", user, tenant=tenant_of(s, user),
                  pending_quotes=sc.all(Quote, Quote.status == "pending_approval", order_by=Quote.id),
                  pending_payments=[p for p in pays if p.status == "pending_approval"],
                  payments=[p for p in pays if p.status != "pending_approval"], now=now,
                  razorpay=pay.razorpay_enabled(), upi=closing.upi_details(tenant_of(s, user)))


@router.post("/quotes/{qid}/{decision}")
def quote_decide(qid: int, decision: str, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    q = Scoped(s, user.tenant_id).get(Quote, qid)
    if not q or q.status != "pending_approval":
        raise HTTPException(404)
    if decision == "approve":
        try:
            closing.deliver_quote(s, tenant_of(s, user), q)
        except (wa.WhatsAppError, wa.OutsideWindowError) as e:
            return back("/payments", f"Could not send: {e}", err=True)
        return back("/payments", f"Quote #{q.id} sent")
    q.status = "rejected"
    crm.log_event(s, user.tenant_id, q.lead_id, "quote_rejected", {"quote_id": q.id, "user_id": user.id})
    return back("/payments", "Quote rejected")


@router.post("/payments/{pid}/{decision}")
def payment_decide(pid: int, decision: str, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    p = Scoped(s, user.tenant_id).get(Payment, pid)
    if not p:
        raise HTTPException(404)
    if decision == "approve" and p.status == "pending_approval":
        try:
            closing.deliver_payment(s, tenant_of(s, user), p)
        except (pay.PaymentError, wa.WhatsAppError, wa.OutsideWindowError) as e:
            return back("/payments", f"Could not send: {e}", err=True)
        return back("/payments", "Payment link sent")
    if decision == "cancel" and p.status in ("pending_approval", "created"):
        p.status = "cancelled"
        return back("/payments", "Cancelled")
    if decision == "mark_paid" and p.status in ("created", "pending_approval"):
        p.status, p.paid_at = "paid", utcnow()
        crm.log_event(s, user.tenant_id, p.lead_id, "payment_paid", {"amount": float(p.amount), "manual": True})
        if p.lead.stage != "won":
            crm.set_stage(s, p.lead, "won", "payment confirmed by staff")
        return back("/payments", "Marked as paid")
    raise HTTPException(400)


@router.get("/tickets", response_class=HTMLResponse)
def tickets_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    return render(request, "tickets.html", user, tenant=tenant_of(s, user),
                  tickets=Scoped(s, user.tenant_id).all(Ticket, order_by=[Ticket.status.desc(), Ticket.id.desc()], limit=200))


@router.post("/tickets/{tid}/status")
def ticket_status(tid: int, status: str = Form(...), notes: str = Form(""), user: User = Depends(require_staff),
                  s: Session = Depends(get_db)):
    t = Scoped(s, user.tenant_id).get(Ticket, tid)
    if not t or status not in ("open", "in_progress", "closed"):
        raise HTTPException(404)
    t.status = status
    if notes:
        t.notes = (t.notes or "") + f"\n[{user.email}] {notes}"
    return back("/tickets", "Updated")


# ================================================================ documents (KYC) and QR codes
@router.get("/documents/{doc_id}")
def document_link(doc_id: int, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    d = Scoped(s, user.tenant_id).get(Document, doc_id)
    if not d:
        raise HTTPException(404)
    return RedirectResponse(f"/private/{sign_private(d.id)}", status_code=303)


@router.post("/documents/{doc_id}/status")
def document_status(doc_id: int, status: str = Form(...), user: User = Depends(require_staff), s: Session = Depends(get_db)):
    d = Scoped(s, user.tenant_id).get(Document, doc_id)
    if not d or status not in ("verified", "rejected"):
        raise HTTPException(404)
    d.status = status
    lead = crm.get_open_lead(s, user.tenant_id, d.contact_id)
    return back(f"/leads/{lead.id}" if lead else "/leads", f"Document marked {status}")


@router.get("/campaigns/qr.png")
def campaign_qr(code: str, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    import qrcode
    tenant = tenant_of(s, user)
    if not tenant.wa_display_phone:
        raise HTTPException(400, "Set the WhatsApp display number in Settings")
    url = f"https://wa.me/{wa_id(tenant.wa_display_phone)}?text={urlquote(code)}"
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png")


# ================================================================ dealers
@router.get("/dealers", response_class=HTMLResponse)
def dealers_page(request: Request, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    rows = []
    for d in sc.all(Dealer, order_by=Dealer.name):
        total = sc.count(Lead, Lead.dealer_id == d.id)
        won = sc.count(Lead, Lead.dealer_id == d.id, Lead.stage == "won")
        rows.append({"d": d, "total": total, "won": won, "rate": (won / total * 100) if total else 0})
    return render(request, "dealers.html", user, tenant=tenant_of(s, user), rows=rows)


@router.post("/dealers")
def dealer_save(name: str = Form(...), region: str = Form(""), phone: str = Form(""), id: str = Form(""),
                user: User = Depends(require_admin), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    d = sc.get(Dealer, id) if id else None
    if d is None:
        d = sc.add(Dealer(name=name))
    d.name, d.region, d.phone = name, region or None, normalize_phone(phone) if phone else None
    return back("/dealers", "Dealer saved")


@router.post("/dealers/{did}/delete")
def dealer_delete(did: int, user: User = Depends(require_admin), s: Session = Depends(get_db)):
    d = Scoped(s, user.tenant_id).get(Dealer, did)
    if d:
        s.delete(d)
    return back("/dealers", "Dealer removed")


# ================================================================ analytics
@router.get("/analytics", response_class=HTMLResponse)
def analytics(request: Request, days: int = 30, user: User = Depends(require_staff), s: Session = Depends(get_db)):
    sc = Scoped(s, user.tenant_id)
    tenant = tenant_of(s, user)
    since = utcnow() - timedelta(days=days)
    funnel = dict(s.execute(select(Lead.stage, func.count()).where(Lead.tenant_id == user.tenant_id)
                            .group_by(Lead.stage)).all())
    funnel = [(st, funnel.get(st, 0)) for st in STAGES]

    # median first-response time over recent conversations
    convs = sc.all(Conversation, Conversation.created_at >= since, limit=500)
    deltas = []
    for c in convs:
        first_in = sc.first(Message, Message.conversation_id == c.id, Message.direction == "in", order_by=Message.id)
        if not first_in:
            continue
        first_out = sc.first(Message, Message.conversation_id == c.id, Message.direction == "out",
                             Message.id > first_in.id, order_by=Message.id)
        if first_out:
            deltas.append((first_out.created_at - first_in.created_at).total_seconds())
    median_frt = statistics.median(deltas) if deltas else None

    by_source = []
    for src, total, won in s.execute(
            select(Lead.source, func.count(), func.count().filter(Lead.stage == "won"))
            .where(Lead.tenant_id == user.tenant_id, Lead.created_at >= since).group_by(Lead.source)
            .order_by(func.count().desc())).all():
        by_source.append({"source": src or "unknown", "total": total, "won": won,
                          "rate": (won / total * 100) if total else 0})

    handled = s.scalar(select(func.count(func.distinct(Event.lead_id))).where(
        Event.tenant_id == user.tenant_id, Event.at >= since, Event.type.in_(["replied", "ai_replied", "broadcast_sent"]))) or 0
    monthly_cost = float(tenant.setting("monthly_cost", 200000 / 12))
    cost_per_lead = monthly_cost * days / 30 / handled if handled else None

    daily = s.execute(select(func.date_trunc("day", Lead.created_at), func.count())
                      .where(Lead.tenant_id == user.tenant_id, Lead.created_at >= utcnow() - timedelta(days=14))
                      .group_by(1).order_by(1)).all()
    ai_msgs = sc.count(Message, Message.direction == "out", Message.sent_by == "ai", Message.created_at >= since)
    human_msgs = sc.count(Message, Message.direction == "out", Message.sent_by.like("user:%"), Message.created_at >= since)
    handoffs = sc.count(Event, Event.type == "handoff", Event.at >= since)
    revenue = s.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.tenant_id == user.tenant_id, Payment.status == "paid", Payment.paid_at >= since)) or 0
    return render(request, "analytics.html", user, tenant=tenant, days=days, funnel=funnel,
                  max_funnel=max([n for _, n in funnel] + [1]), median_frt=median_frt, by_source=by_source,
                  handled=handled, cost_per_lead=cost_per_lead, daily=daily, ai_msgs=ai_msgs, human_msgs=human_msgs,
                  handoffs=handoffs, revenue=revenue, score_model=tenant.setting("score_model_candidate"),
                  decision=tenant.setting("decision_metrics"))


# ================================================================ settings
@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    sc = Scoped(s, user.tenant_id)
    from app.config import settings as cfg
    return render(request, "settings.html", user, tenant=tenant, playbooks=pbmod.available(),
                  team=sc.all(User, order_by=User.email), dealers=sc.all(Dealer, order_by=Dealer.name),
                  tpls=sc.all(Template, order_by=Template.wa_name),
                  webhook_url=f"{cfg.public_url.rstrip('/')}/webhooks/whatsapp",
                  razorpay_webhook=f"{cfg.public_url.rstrip('/')}/webhooks/razorpay",
                  has_token=bool(tenant.wa_token_enc), has_indiamart=bool(tenant.setting("indiamart_key_enc")),
                  slots=json.dumps(tenant.setting("slots") or closing.DEFAULT_SLOTS),
                  campaigns=tenant.setting("campaigns") or {},
                  overrides=json.dumps(tenant.setting("playbook_overrides") or {}, indent=1))


@router.post("/settings/general")
async def settings_general(request: Request, user: User = Depends(require_admin), s: Session = Depends(get_db)):
    form = await request.form()
    tenant = tenant_of(s, user)
    tenant.name = form.get("name") or tenant.name
    if form.get("playbook") in pbmod.available():
        tenant.playbook = form.get("playbook")
        tenant.industry = pbmod.load(tenant.playbook)["industry"]
    tenant.set_setting("autonomy", "full" if form.get("autonomy") == "full" else "semi")
    for key in ("handoff_score", "kyc_retention_days", "monthly_cost"):
        if form.get(key):
            try:
                tenant.set_setting(key, float(form.get(key)) if key == "monthly_cost" else int(form.get(key)))
            except ValueError:
                return back("/settings", f"{key} must be a number", err=True)
    for key in ("welcome_template", "nudge_template", "nurture_template", "quote_template", "payment_template",
                "booking_template", "team_alert_template", "quote_terms", "nudge_text", "upi_id", "upi_name"):
        tenant.set_setting(key, (form.get(key) or "").strip() or None)
    tenant.set_setting("indiamart_opt_in", form.get("indiamart_opt_in") == "on")
    try:
        tenant.set_setting("slots", json.loads(form.get("slots") or "{}") or None)
        tenant.set_setting("playbook_overrides", json.loads(form.get("overrides") or "{}"))
    except json.JSONDecodeError:
        return back("/settings", "Slots and playbook overrides must be valid JSON", err=True)
    camps = {}
    for line in (form.get("campaigns") or "").splitlines():
        if "=" in line:
            code, src = line.split("=", 1)
            camps[code.strip()] = src.strip()
    tenant.set_setting("campaigns", camps)
    return back("/settings", "Settings saved")


@router.post("/settings/whatsapp")
def settings_whatsapp(phone_number_id: str = Form(""), business_account_id: str = Form(""), display_phone: str = Form(""),
                      token: str = Form(""), user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    pnid = phone_number_id.strip() or None
    if pnid and s.scalars(select(Tenant).where(Tenant.wa_phone_number_id == pnid, Tenant.id != tenant.id)).first():
        return back("/settings", "That phone number ID belongs to another client.", err=True)
    tenant.wa_phone_number_id = pnid
    tenant.wa_business_account_id = business_account_id.strip() or None
    tenant.wa_display_phone = normalize_phone(display_phone) if display_phone else None
    if token.strip():
        tenant.wa_token = token.strip()
    return back("/settings", "WhatsApp settings saved")


@router.post("/settings/integrations")
def settings_integrations(indiamart_key: str = Form(""), outbound_webhook_url: str = Form(""),
                          outbound_webhook_secret: str = Form(""), google_sheet_id: str = Form(""),
                          user: User = Depends(require_admin), s: Session = Depends(get_db)):
    tenant = tenant_of(s, user)
    if indiamart_key.strip():
        tenant.set_setting("indiamart_key_enc", encrypt(indiamart_key.strip()))
    tenant.set_setting("outbound_webhook_url", outbound_webhook_url.strip() or None)
    if outbound_webhook_secret.strip():
        tenant.set_setting("outbound_webhook_secret", outbound_webhook_secret.strip())
    tenant.set_setting("google_sheet_id", google_sheet_id.strip() or None)
    return back("/settings", "Integrations saved")


@router.post("/settings/indiamart/poll")
def settings_indiamart_poll(user: User = Depends(require_admin), s: Session = Depends(get_db)):
    enqueue(s, "indiamart_poll", {}, dedupe_key="periodic:indiamart_poll", max_attempts=1)
    return back("/settings", "IndiaMART pull queued")


@router.post("/settings/team")
def team_add(email: str = Form(...), name: str = Form(""), password: str = Form(...), role: str = Form("agent"),
             phone: str = Form(""), dealer_id: str = Form(""), user: User = Depends(require_admin), s: Session = Depends(get_db)):
    if role not in ("admin", "agent", "dealer"):
        return back("/settings", "Invalid role", err=True)
    if len(password) < 10:
        return back("/settings", "Password must be at least 10 characters", err=True)
    if s.scalars(select(User).where(func.lower(User.email) == email.strip().lower())).first():
        return back("/settings", "A user with that email already exists", err=True)
    sc = Scoped(s, user.tenant_id)
    d = sc.get(Dealer, dealer_id) if dealer_id else None
    if role == "dealer" and not d:
        return back("/settings", "Pick a dealer for a dealer login", err=True)
    sc.add(User(email=email.strip().lower(), name=name or None, password_hash=hash_password(password), role=role,
                phone=normalize_phone(phone) if phone else None, dealer_id=d.id if d else None, notify=bool(phone)))
    return back("/settings", "Team member added")


@router.post("/settings/team/{uid}/toggle")
def team_toggle(uid: int, user: User = Depends(require_admin), s: Session = Depends(get_db)):
    u = Scoped(s, user.tenant_id).get(User, uid)
    if u and u.id != user.id:
        u.active = not u.active
    return back("/settings", "Updated")


@router.post("/settings/password")
def change_password(current: str = Form(...), new: str = Form(...), user: User = Depends(require_user),
                    s: Session = Depends(get_db)):
    if not verify_password(current, user.password_hash):
        return back("/settings", "Current password is wrong", err=True)
    if len(new) < 10:
        return back("/settings", "New password must be at least 10 characters", err=True)
    user.password_hash = hash_password(new)
    return back("/settings", "Password changed")
