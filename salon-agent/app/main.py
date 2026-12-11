"""App-Fabrik und Webhooks (eine Meta-App für alle Studios: Facebook Messenger und Instagram)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable

from fastapi import BackgroundTasks, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from .agent import LLM, AnthropicLLM
from .config import Settings
from .db import Database, utcnow
from .messaging import RealSender, Sender
from .oauth import OAuth
from .tenants import CalendarFactory, Registry

log = logging.getLogger(__name__)


def ensure_superadmin(db: Database, settings: Settings) -> None:
    if not (settings.admin_email and settings.admin_password):
        return
    if db.one("SELECT id FROM users WHERE role = 'superadmin'"):
        return
    if db.get_user_by_email(settings.admin_email):
        return
    db.create_user(settings.admin_email, settings.admin_password, "superadmin")
    log.info("Super-Admin %s angelegt", settings.admin_email)


def create_app(settings: Settings | None = None, db: Database | None = None,
               sender: Sender | None = None, llm: LLM | None | str = "auto",
               calendar_factory: CalendarFactory | None = None, start_scheduler: bool = True,
               now: Callable[[], datetime] = utcnow, oauth_http=None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    db = db or Database(settings.database_path, settings.app_secret_key)
    sender = sender or RealSender(settings)
    if llm == "auto":
        llm = AnthropicLLM(settings.anthropic_api_key, settings.anthropic_model) if settings.anthropic_api_key else None
    registry = Registry(db, settings, sender, llm, calendar_factory, now=now)
    ensure_superadmin(db, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        scheduler = None
        if start_scheduler:
            from apscheduler.schedulers.background import BackgroundScheduler

            scheduler = BackgroundScheduler(timezone="UTC")
            scheduler.add_job(registry.sync_external_calendars, "interval", minutes=5,
                              id="ical-sync", max_instances=1, coalesce=True)
            scheduler.add_job(registry.run_due_messages, "interval", minutes=5,
                              id="reminders", max_instances=1, coalesce=True)
            scheduler.add_job(registry.run_due_followups, "interval", minutes=5,
                              id="followups", max_instances=1, coalesce=True)
            scheduler.start()
        yield
        if scheduler:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Салон Асистент", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.db = db
    app.state.registry = registry
    app.state.oauth = OAuth(settings, oauth_http)
    registry.oauth = app.state.oauth
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.app_secret_key,
        session_cookie="salon_session",
        max_age=14 * 24 * 3600,
        same_site="lax",
        https_only=settings.secure_cookies,
    )

    from .admin import router as admin_router

    app.include_router(admin_router)

    # --- Website (Landingpage) und Anfragen für eine Demonstration -------------
    landing = (Path(__file__).parent / "static" / "landing.html").read_text(encoding="utf-8")
    lead_hits: dict[str, list[float]] = {}

    @app.get("/", response_class=HTMLResponse)
    def root():
        return HTMLResponse(landing)

    @app.post("/demo-request")
    async def demo_request(request: Request):
        import time

        from .messaging import normalize_phone_bg

        try:
            data = await request.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if str(data.get("website", "")).strip():  # Falle für Bots: Feld ist für Menschen unsichtbar
            return JSONResponse({"ok": True})
        ip = request.client.host if request.client else "?"
        now_s = time.monotonic()
        hits = [t for t in lead_hits.get(ip, []) if now_s - t < 3600]
        if len(hits) >= 5:
            return JSONResponse({"error": "Твърде много заявки. Опитайте по-късно или се обадете."}, status_code=429)
        name = str(data.get("name", "")).strip()[:80]
        salon = str(data.get("salon", "")).strip()[:120]
        phone = str(data.get("phone", "")).strip()[:40]
        if not name or not salon or not phone:
            return JSONResponse({"error": "Попълнете име, салон и телефон."}, status_code=400)
        if not normalize_phone_bg(phone) and len(re.sub(r"\D", "", phone)) < 6:
            return JSONResponse({"error": "Невалиден телефон."}, status_code=400)
        lead_hits[ip] = hits + [now_s]
        db.add_lead(name, salon, phone)
        if settings.admin_email:
            sender.send_email(settings.admin_email, f"Нова заявка за демонстрация: {salon}",
                              f"Име: {name}\nСалон: {salon}\nТелефон: {phone}\n\nВсички заявки: {settings.base_url}/admin/salons")
        return JSONResponse({"ok": True, "name": name.split(" ")[0]})

    # --- Absage per Link aus der Bestätigungs-E-Mail (ohne Login) ---------------
    from fastapi.templating import Jinja2Templates

    from .booking import parse_cancel_token
    from .slots import format_dt_bg as _fmt

    pages = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    def _cancel_ctx(token: str):
        ids = parse_cancel_token(settings.app_secret_key, token)
        if not ids:
            return None, None
        tenant = registry.get(ids[0])
        b = db.get_booking(ids[1], ids[0]) if tenant else None
        return (tenant, b) if b else (None, None)

    @app.get("/cancel/{token}")
    def cancel_page(request: Request, token: str):
        tenant, b = _cancel_ctx(token)
        if not b:
            return pages.TemplateResponse(request, "cancel.html", {"state": "invalid"}, status_code=404)
        start = datetime.fromisoformat(b["start"])
        state = "done" if b["status"] != "booked" else "past" if start <= tenant.booking.now() else "ask"
        return pages.TemplateResponse(request, "cancel.html", {
            "state": state, "token": token, "salon": tenant.salon, "b": b, "when": _fmt(start, tenant.booking.tz),
            "notice": int(tenant.salon["settings"].get("cancel_notice_hours", 12))})

    @app.post("/cancel/{token}")
    async def cancel_do(request: Request, token: str):
        tenant, b = _cancel_ctx(token)
        if not b:
            return pages.TemplateResponse(request, "cancel.html", {"state": "invalid"}, status_code=404)
        form = await request.form()
        reason = str(form.get("reason", "")).strip()
        other = str(form.get("reason_text", "")).strip()
        if reason == "Друго" or (other and not reason):
            reason = other
        elif other:
            reason = f"{reason}: {other}"
        when = _fmt(datetime.fromisoformat(b["start"]), tenant.booking.tz)
        if not reason:
            return pages.TemplateResponse(request, "cancel.html", {
                "state": "ask", "token": token, "salon": tenant.salon, "b": b, "when": when, "need_reason": True,
                "notice": int(tenant.salon["settings"].get("cancel_notice_hours", 12))}, status_code=400)
        result = tenant.booking.cancel(b["id"], customer_id=b["customer_id"], reason=reason)
        return pages.TemplateResponse(request, "cancel.html", {
            "state": "cancelled" if result.ok else "error", "message": result.message, "salon": tenant.salon,
            "b": b, "when": when, "token": token})

    # --- Online-Buchungsseite pro Salon (/b/<kurzname>) -----------------------
    book_hits: dict[str, list[float]] = {}

    def _book_tenant(slug: str):
        salon = db.get_salon_by_slug(slug)
        if not salon or not salon["active"] or not salon["settings"].get("online_booking", True):
            return None
        return registry.get(salon["id"])

    def _limited(request: Request, limit: int = 20) -> bool:
        import time

        ip = request.client.host if request.client else "?"
        now_s = time.monotonic()
        hits = [t for t in book_hits.get(ip, []) if now_s - t < 3600]
        book_hits[ip] = hits + [now_s]
        return len(hits) >= limit

    @app.get("/b/{slug}", response_class=HTMLResponse)
    def booking_page(request: Request, slug: str):
        from .logo import logo_url

        tenant = _book_tenant(slug)
        if not tenant:
            return pages.TemplateResponse(request, "booking_off.html", {}, status_code=404)
        b, st = tenant.booking, tenant.salon["settings"]
        services = [{"name": x["name"], "duration": int(x["duration"]), "price": x.get("price", ""),
                     "note": x.get("note", "")} for x in b.services]
        team = [{"id": m["id"], "name": m["name"], "title": m.get("title", ""), "services": m.get("services") or []}
                for m in b.staff]
        today = b.now().astimezone(b.tz).date()
        return pages.TemplateResponse(request, "booking.html", {
            "salon": tenant.salon, "s": st, "services": services, "team": team, "logo": logo_url(settings.base_url, tenant.salon),
            "days_ahead": min(int(st.get("max_days_ahead", 45)), 60), "today": today.isoformat(),
            "pre": {k: request.query_params.get(k, "") for k in ("service", "staff", "date")}})

    def _svc_member(tenant, service_name: str, staff_id: str):
        b = tenant.booking
        service = b.find_service(service_name)
        member = next((m for m in b.staff if m["id"] == staff_id), None) if staff_id else None
        return service, member

    @app.get("/b/{slug}/days")
    def booking_days(slug: str, service: str = "", staff: str = ""):
        from datetime import timedelta as _td

        tenant = _book_tenant(slug)
        if not tenant:
            return JSONResponse({"error": "not found"}, status_code=404)
        svc, member = _svc_member(tenant, service, staff)
        if not svc:
            return JSONResponse({"error": "Изберете услуга."}, status_code=400)
        b = tenant.booking
        today = b.now().astimezone(b.tz).date()
        n = min(int(tenant.salon["settings"].get("max_days_ahead", 45)), 60)
        counts: dict[str, int] = {}
        for t, _ in b.free_slots_staff(svc, today, today + _td(days=n), "any", limit=2000, max_per_day=None, member=member):
            k = t.astimezone(b.tz).date().isoformat()
            counts[k] = counts.get(k, 0) + 1
        return {"days": counts}

    @app.get("/b/{slug}/slots")
    def booking_slots(slug: str, service: str = "", staff: str = "", date: str = ""):
        from datetime import date as _date

        tenant = _book_tenant(slug)
        if not tenant:
            return JSONResponse({"error": "not found"}, status_code=404)
        svc, member = _svc_member(tenant, service, staff)
        try:
            d = _date.fromisoformat(date)
        except ValueError:
            return JSONResponse({"error": "Невалидна дата."}, status_code=400)
        if not svc:
            return JSONResponse({"error": "Изберете услуга."}, status_code=400)
        b = tenant.booking
        slots = b.free_slots_staff(svc, d, d, "any", limit=60, max_per_day=None, member=member)
        return {"slots": [{"start": t.isoformat(), "time": f"{t.astimezone(b.tz):%H:%M}",
                           "staff": (m or {}).get("name", ""), "staff_id": (m or {}).get("id", "")} for t, m in slots]}

    def _contact(data: dict) -> tuple[str, str, str, str]:
        from .messaging import normalize_phone_bg

        name = str(data.get("name", "")).strip()[:80]
        phone = str(data.get("phone", "")).strip()[:40]
        email = str(data.get("email", "")).strip().lower()[:120]
        if not name or not phone:
            return name, phone, email, "Попълнете име и телефон."
        if not normalize_phone_bg(phone) and len(re.sub(r"\D", "", phone)) < 6:
            return name, phone, email, "Невалиден телефон."
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return name, phone, email, "Невалиден имейл."
        return name, phone, email, ""

    @app.post("/b/{slug}/book")
    async def booking_book(request: Request, slug: str):
        tenant = _book_tenant(slug)
        if not tenant:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            data = await request.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        if str(data.get("website", "")).strip():  # Spam-Falle
            return JSONResponse({"ok": True, "when": ""})
        if _limited(request):
            return JSONResponse({"error": "Твърде много опити. Опитайте по-късно или се обадете."}, status_code=429)
        name, phone, email, err = _contact(data)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        svc, member = _svc_member(tenant, str(data.get("service", "")), str(data.get("staff", "")))
        try:
            start = datetime.fromisoformat(str(data.get("start", "")))
            if start.tzinfo is None:
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "Изберете час."}, status_code=400)
        if not svc:
            return JSONResponse({"error": "Изберете услуга."}, status_code=400)
        r = tenant.booking.book_online(svc, start, member, name, phone, email)
        if not r.ok:
            return JSONResponse({"error": r.message}, status_code=409)
        b = tenant.booking
        return {"ok": True, "when": _fmt(r.start, b.tz), "service": svc["name"],
                "staff": (r.staff or {}).get("name", ""), "email": bool(email),
                "cancel_url": b.cancel_link(r.booking_id)}

    @app.post("/b/{slug}/waitlist")
    async def booking_waitlist(request: Request, slug: str):
        from datetime import date as _date

        tenant = _book_tenant(slug)
        if not tenant:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            data = await request.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        if str(data.get("website", "")).strip():
            return JSONResponse({"ok": True})
        if _limited(request):
            return JSONResponse({"error": "Твърде много опити. Опитайте по-късно."}, status_code=429)
        name, phone, email, err = _contact(data)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        svc, member = _svc_member(tenant, str(data.get("service", "")), str(data.get("staff", "")))
        try:
            day = _date.fromisoformat(str(data.get("date", "")))
        except ValueError:
            return JSONResponse({"error": "Изберете ден."}, status_code=400)
        if not svc:
            return JSONResponse({"error": "Изберете услуга."}, status_code=400)
        tenant.booking.join_waitlist(svc, member, day, name, phone, email)
        db.add_notification(tenant.id, "waitlist", f"Лист на чакащите: {name} · {day:%d.%m}",
                            f"{svc['name']}" + (f" при {member['name']}" if member else "") + f" · {phone}", "/admin/calendar")
        return {"ok": True}

    # --- „Ще дойда“ aus der Erinnerung -----------------------------------------
    @app.get("/visit/{token}", response_class=HTMLResponse)
    def visit_confirm(request: Request, token: str):
        from .booking import parse_visit_token

        ids = parse_visit_token(settings.app_secret_key, token)
        tenant = registry.get(ids[0]) if ids else None
        b = tenant.booking.confirm_visit(ids[1]) if tenant else None
        if not b:
            return pages.TemplateResponse(request, "visit.html", {"state": "invalid"}, status_code=404)
        start = datetime.fromisoformat(b["start"])
        return pages.TemplateResponse(request, "visit.html", {
            "state": "ok" if b["status"] == "booked" else "cancelled", "salon": tenant.salon, "b": b,
            "when": _fmt(start, tenant.booking.tz), "cancel_url": tenant.booking.cancel_link(b["id"])})

    @app.get("/ical/{token}.ics")
    def ical_feed(token: str):
        from .booking import parse_ical_token
        from .emails import make_ics_feed

        ids = parse_ical_token(settings.app_secret_key, token)
        tenant = registry.get(ids[0]) if ids else None
        if not tenant:
            return Response(status_code=404)
        member = next((m for m in tenant.booking.staff if m["id"] == ids[1]), None)
        name = tenant.salon["name"] + (f" – {member['name']}" if member else "")
        body = make_ics_feed(name, tenant.booking.feed_events(ids[1]), tenant.booking.tz.key)
        return Response(body, media_type="text/calendar; charset=utf-8",
                        headers={"Content-Disposition": 'inline; filename="salon.ics"', "Cache-Control": "no-store"})

    @app.get("/logo/{salon_id}.png")
    def salon_logo(salon_id: int):
        png = db.get_logo(salon_id)
        if not png:
            return Response(status_code=404)
        return Response(png, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})

    @app.get("/health")
    def health():
        return {"ok": True}

    # --- Meta (Facebook Messenger + Instagram) ------------------------------
    @app.get("/webhook/meta")
    def meta_verify(request: Request):
        q = request.query_params
        # "+" im Token kommt je nach Kodierung als Leerzeichen an
        token = q.get("hub.verify_token", "").replace(" ", "+")
        if (q.get("hub.mode") == "subscribe" and settings.meta_verify_token
                and hmac.compare_digest(token.encode(), settings.meta_verify_token.encode())):
            return PlainTextResponse(q.get("hub.challenge", ""))
        return Response(status_code=403)

    @app.post("/webhook/meta")
    async def meta_webhook(request: Request, background: BackgroundTasks):
        body = await request.body()
        signature = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(settings.meta_app_secret.encode(), body, hashlib.sha256).hexdigest()
        if not settings.meta_app_secret or not hmac.compare_digest(signature, expected):
            log.warning("Meta-Webhook abgelehnt: Signatur passt nicht (META_APP_SECRET prüfen)%s",
                        "" if settings.meta_app_secret else " – META_APP_SECRET fehlt")
            return Response(status_code=403)
        data = json.loads(body or b"{}")
        channel = "instagram" if data.get("object") == "instagram" else "facebook"
        for entry in data.get("entry", []):
            salon = db.get_salon_by_meta_id(str(entry.get("id", "")))
            if not salon:
                log.warning("Meta-Webhook (%s) für unbekannte Seite/Konto %s – mit keinem Salon verbunden",
                            channel, entry.get("id"))
                continue
            log.warning("Meta-Webhook: %s-Ereignis für Salon %s (%d Nachricht(en))", channel, salon["id"],
                        len(entry.get("messaging", [])))
            for ev in entry.get("messaging", []):
                message = ev.get("message") or {}
                sender_id = str(ev.get("sender", {}).get("id", ""))
                if message.get("is_echo") or not message.get("text") or sender_id == str(entry.get("id")):
                    continue
                background.add_task(registry.handle_inbound, salon["id"], channel, sender_id,
                                    message["text"], "")
        return Response(status_code=200)

    return app
