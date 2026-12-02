"""App-Fabrik und Webhooks (Viber pro Studio, eine Meta-App für alle Studios)."""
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

    # --- Viber ---------------------------------------------------------------
    @app.post("/webhook/viber/{slug}")
    async def viber_webhook(slug: str, request: Request, background: BackgroundTasks):
        salon = db.get_salon_by_slug(slug)
        if not salon:
            return Response(status_code=404)
        token = salon["secrets"].get("viber_token", "")
        body = await request.body()
        signature = request.headers.get("X-Viber-Content-Signature", "")
        expected = hmac.new(token.encode(), body, hashlib.sha256).hexdigest()
        if not token or not hmac.compare_digest(signature, expected):
            return Response(status_code=403)
        data = json.loads(body or b"{}")
        event = data.get("event")
        if event == "conversation_started":
            welcome = salon["settings"].get("welcome") or (
                f"Здравейте! Аз съм виртуалната рецепционистка на {salon['name']}. "
                "Пишете ми и ще ви запиша час."
            )
            return JSONResponse({"sender": {"name": "Рецепция"}, "type": "text", "text": welcome})
        if event == "message":
            message = data.get("message", {})
            if message.get("type") == "text":
                sender_info = data.get("sender", {})
                background.add_task(registry.handle_inbound, salon["id"], "viber",
                                    sender_info.get("id", ""), message.get("text", ""),
                                    sender_info.get("name", ""))
        return Response(status_code=200)

    # --- Meta (Facebook Messenger + Instagram) ------------------------------
    @app.get("/webhook/meta")
    def meta_verify(request: Request):
        q = request.query_params
        if (q.get("hub.mode") == "subscribe" and settings.meta_verify_token
                and hmac.compare_digest(q.get("hub.verify_token", ""), settings.meta_verify_token)):
            return PlainTextResponse(q.get("hub.challenge", ""))
        return Response(status_code=403)

    @app.post("/webhook/meta")
    async def meta_webhook(request: Request, background: BackgroundTasks):
        body = await request.body()
        signature = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(settings.meta_app_secret.encode(), body, hashlib.sha256).hexdigest()
        if not settings.meta_app_secret or not hmac.compare_digest(signature, expected):
            return Response(status_code=403)
        data = json.loads(body or b"{}")
        channel = "instagram" if data.get("object") == "instagram" else "facebook"
        for entry in data.get("entry", []):
            salon = db.get_salon_by_meta_id(str(entry.get("id", "")))
            if not salon:
                continue
            for ev in entry.get("messaging", []):
                message = ev.get("message") or {}
                sender_id = str(ev.get("sender", {}).get("id", ""))
                if message.get("is_echo") or not message.get("text") or sender_id == str(entry.get("id")):
                    continue
                background.add_task(registry.handle_inbound, salon["id"], channel, sender_id,
                                    message["text"], "")
        return Response(status_code=200)

    return app
