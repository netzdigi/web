"""Admin-Bereich (Bulgarisch). Mandanten-Trennung über ctx(), CSRF über form_checked()."""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .db import iso, parse_iso, utcnow
from .messaging import normalize_phone_bg
from .slots import WEEKDAY_KEYS, WEEKDAYS_BG, WEEKDAYS_BG_SHORT, format_dt_bg

router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

CHANNEL_LABELS = {"facebook": "Facebook", "instagram": "Instagram", "web": "Онлайн", "test": "Тест", "phone": "Телефон", "email": "Имейл"}
STATUS_LABELS = {"confirmation": "потвърждение", "followup": "следващ час", "notification": "известие",
                 "cancellation": "отказ",
                 "reply": "отговор", "staff": "отговор от салона"}


def _fmt_local(value, tz=None):
    dt = parse_iso(value) if isinstance(value, str) else value
    if not dt:
        return ""
    return format_dt_bg(dt, tz)


templates.env.filters["bgdt"] = _fmt_local
templates.env.globals["CHANNEL_LABELS"] = CHANNEL_LABELS
import math as _math  # noqa: E402

templates.env.globals.update(cos=_math.cos, sin=_math.sin, timedelta=timedelta)
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS


# --- Hilfen -----------------------------------------------------------------

def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _go(url: str) -> HTTPException:
    return HTTPException(status_code=303, headers={"Location": url})


def _db(request: Request):
    return request.app.state.db


def _registry(request: Request):
    return request.app.state.registry


def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    user = _db(request).get_user(uid) if uid else None
    return user if user and user.get("active", 1) else None


def allowed_salons(request: Request, user: dict) -> list[int]:
    """Studios, die ein Benutzer sehen darf (Super-Admin: alle; sonst nur aktive mit Zugriff)."""
    db = _db(request)
    if user["role"] == "superadmin":
        return [s["id"] for s in db.list_salons()]
    return [sid for sid in db.user_salon_ids(user["id"]) if (s := db.get_salon(sid)) and s["active"]]


def current_salon_id(request: Request, user: dict) -> int | None:
    acting = request.session.get("acting_salon")
    allowed = allowed_salons(request, user)
    if acting in allowed:
        return acting
    if user["role"] == "salon" and allowed:
        return allowed[0]
    return None


def ctx(request: Request, need_salon: bool = True) -> tuple[dict, int | None]:
    """(user, salon_id). Benutzer sehen nur Studios, auf die sie Zugriff haben; der Super-Admin alle."""
    user = current_user(request)
    if not user:
        request.session.clear()
        raise _go("/admin/login")
    salon_id = current_salon_id(request, user)
    if need_salon and not salon_id:
        if user["role"] == "superadmin":
            raise _go("/admin/salons")
        request.session.clear()
        raise _go("/admin/login")
    return user, salon_id


def require_superadmin(request: Request) -> dict:
    user, _ = ctx(request, need_salon=False)
    if user["role"] != "superadmin":
        raise HTTPException(status_code=403)
    return user


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def form_checked(request: Request):
    form = await request.form()
    expected = request.session.get("csrf")
    if not expected or not secrets.compare_digest(str(form.get("csrf", "")), expected):
        raise HTTPException(status_code=400, detail="Невалидна форма. Презаредете страницата.")
    return form


def flash(request: Request, text: str, kind: str = "ok") -> None:
    request.session["flash"] = {"text": text, "kind": kind}


def render(request: Request, name: str, active: str = "", **context) -> HTMLResponse:
    user = current_user(request)
    salon, my_salons = None, []
    if user:
        sid = current_salon_id(request, user)
        salon = _db(request).get_salon(sid) if sid else None
        if user["role"] == "salon":
            my_salons = [_db(request).get_salon(i) for i in allowed_salons(request, user)]
    tenant_tz = None
    if salon:
        from zoneinfo import ZoneInfo

        tenant_tz = ZoneInfo(salon["settings"].get("timezone") or "Europe/Sofia")
    notif = None
    if salon:
        latest = _db(request).notifications(salon["id"], limit=1)
        notif = {"unread": _db(request).unread_notifications(salon["id"]), "last_id": latest[0]["id"] if latest else 0}
    return templates.TemplateResponse(request, name, {
        "user": user, "salon": salon, "active": active, "tz": tenant_tz, "notif": notif, "my_salons": my_salons,
        "csrf": csrf_token(request), "flash": request.session.pop("flash", None), **context,
    })


# --- Login ------------------------------------------------------------------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html")


@router.post("/login")
async def login(request: Request):
    form = await form_checked(request)
    user, error = _db(request).authenticate(str(form.get("email", "")), str(form.get("password", "")))
    if not user:
        msg = {"locked": "Твърде много опити. Опитайте отново след 10 минути.",
               "inactive": "Този профил е спрян. Свържете се с администратора."}.get(error, "Грешен имейл или парола.")
        flash(request, msg, "error")
        return _redirect("/admin/login")
    if user["role"] == "salon" and not allowed_salons(request, user):
        flash(request, "Профилът ви още няма достъп до активен салон. Свържете се с нас.", "error")
        return _redirect("/admin/login")
    request.session.clear()
    request.session["uid"] = user["id"]
    return _redirect("/admin" if user["role"] == "salon" else "/admin/salons")


@router.post("/switch-salon")
async def switch_salon(request: Request):
    form = await form_checked(request)
    user, _ = ctx(request, need_salon=False)
    try:
        sid = int(str(form.get("salon_id", "")))
    except ValueError:
        sid = 0
    if sid not in allowed_salons(request, user):
        raise HTTPException(status_code=403)
    request.session["acting_salon"] = sid
    return _redirect("/admin")


@router.post("/logout")
async def logout(request: Request):
    await form_checked(request)
    request.session.clear()
    return _redirect("/admin/login")


# --- Übersicht --------------------------------------------------------------

def _hm(t: str) -> tuple[int, int]:
    h, m = (int(x) for x in t.split(":"))
    return h, m


def day_board(tenant, by_event: dict, first_day, n: int = 14) -> list[dict]:
    """Tagesübersicht fürs Табло: Öffnungszeit, Auslastung und Zeitleiste pro Mitarbeiterin (n Tage ab first_day)."""
    from .slots import MONTHS_BG

    b = tenant.booking
    tz, st = b.tz, tenant.salon["settings"]
    hours, breaks = st.get("opening_hours", {}) or {}, st.get("breaks", {}) or {}
    closed = st.get("closed_dates", []) or []
    start = datetime(first_day.year, first_day.month, first_day.day, tzinfo=tz)
    end = start + timedelta(days=n)
    events = _all_events(tenant, start, end) + [e for e in b.external_events(start, end) if not e.transparent]
    now = b.now().astimezone(tz)
    names = {m["id"]: m["name"] for m in b.staff}
    days = []
    for i in range(n):
        d = first_day + timedelta(days=i)
        key = WEEKDAY_KEYS[d.weekday()]
        h = hours.get(key)
        is_closed = not h or any(c.get("from", "") <= d.isoformat() <= (c.get("to") or c.get("from", "")) for c in closed)
        day = {"i": i, "date": d, "open": not is_closed, "label": "днес" if i == 0 else WEEKDAYS_BG_SHORT[d.weekday()],
               "long": f"{WEEKDAYS_BG[d.weekday()]}, {d.day} {MONTHS_BG[d.month - 1]} {d.year}",
               "rows": [], "count": 0, "ai": 0, "pct": 0.0, "free_h": 0.0, "next": None, "hours": [], "now": None}
        d0 = datetime(d.year, d.month, d.day, tzinfo=tz)
        todays = [e for e in events if e.start.astimezone(tz).date() <= d <= (e.end - timedelta(seconds=1)).astimezone(tz).date()]
        appts = [e for e in todays if (e.private or {}).get("source") not in ("block", "external")]
        day["count"] = len(appts)
        day["ai"] = sum(1 for e in appts if (by_event.get(e.id) or {}).get("source") == "ai"
                        or (e.private or {}).get("source") == "salon-agent")
        if not is_closed:
            o = d0.replace(hour=_hm(h[0])[0], minute=_hm(h[0])[1])
            c = d0.replace(hour=_hm(h[1])[0], minute=_hm(h[1])[1])
            br = breaks.get(key)
            br_min = ((_hm(br[1])[0] * 60 + _hm(br[1])[1]) - (_hm(br[0])[0] * 60 + _hm(br[0])[1])) if br else 0
            team = [m for m in b.staff if not m.get("days") or key in m["days"]] or [None]
            cap = len(team) * ((c - o).total_seconds() / 60 - br_min)
            used = sum(max(0.0, (min(e.end, c) - max(e.start, o)).total_seconds() / 60) for e in todays)
            day["pct"] = round(min(100.0, used / cap * 100) if cap > 0 else 0.0, 1)
            day["free_h"] = round(max(0.0, cap - used) / 60, 1)
            day["open_from"], day["open_to"] = h[0], h[1]
            h0, h1 = o.hour, c.hour + (1 if c.minute else 0)
            span = (h1 - h0) * 60
            day["hours"] = [{"label": f"{h0 + k:02d}:00", "left": round(k / (h1 - h0) * 100, 2)} for k in range(0, h1 - h0 + 1, 2)]
            day["cols"] = h1 - h0
            x = lambda t: max(0.0, min(100.0, ((t.astimezone(tz) - d0).total_seconds() / 60 - h0 * 60) / span * 100))  # noqa: E731
            if i == 0 and o <= now <= c:
                day["now"] = round(x(now), 2)
            for m in team:
                cells = []
                for e in sorted(todays, key=lambda e: e.start):
                    owner = (e.private or {}).get("staff_id", "")
                    if m and not (owner == m["id"] or (not owner and b._blocks(e, m))):
                        continue
                    src = (e.private or {}).get("source", "")
                    kind = ("ext" if src == "external" else "block" if src == "block"
                            else "ai" if (by_event.get(e.id) or {}).get("source") == "ai" or src == "salon-agent" else "manual")
                    left = x(e.start)
                    cells.append({"left": round(left, 2), "width": round(max(3.0, x(e.end) - left), 2), "kind": kind,
                                  "time": e.start.astimezone(tz).strftime("%H:%M"), "title": e.summary or "Зает"})
                day["rows"].append({"name": m["name"] if m else "Салон", "initial": (m["name"][:1] if m else "С"), "cells": cells})
            day["team"] = len(team) if team != [None] else 0
        nxt = [e for e in appts if e.start > now] if i == 0 else appts
        if nxt:
            e = min(nxt, key=lambda e: e.start)
            day["next"] = {"time": e.start.astimezone(tz).strftime("%H:%M"), "title": e.summary,
                           "staff": names.get((e.private or {}).get("staff_id", ""), "")}
        days.append(day)
    return days


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def overview(request: Request, day: int = 0):
    _, sid = ctx(request)
    db = _db(request)
    tenant = _registry(request).get(sid)
    salon = tenant.salon
    since = utcnow() - timedelta(days=30)
    stats = {
        "chats": db.one("SELECT COUNT(*) AS n FROM customers WHERE salon_id = ? AND last_inbound_at >= ?",
                        (sid, iso(since)))["n"],
        "ai_bookings": db.count_bookings_since(sid, since, "ai"),
        "followups": db.one("SELECT COUNT(*) AS n FROM followups WHERE salon_id = ? AND status IN ('sent','accepted') AND sent_at >= ?",
                            (sid, iso(since)))["n"],
        "accepted": db.one("SELECT COUNT(*) AS n FROM followups WHERE salon_id = ? AND status = 'accepted' AND sent_at >= ?",
                           (sid, iso(since)))["n"],
    }
    ch = salon["channels"]
    checklist = [
        ("Услуги и цени", bool(salon["settings"].get("services")), "/admin/services"),
        ("Работно време", bool(salon["settings"].get("opening_hours")), "/admin/hours"),
        ("Календар", True, "/admin/calendar"),
        ("Имейл за известия", bool(ch.get("notify_email")), "/admin/channels"),
        ("Facebook / Instagram", bool(ch.get("meta_page_id") or ch.get("meta_ig_id")), "/admin/channels"),
        ("SMS подател", bool(ch.get("sms_sender")), "/admin/channels"),
    ]
    days, cal_error = [], ""
    try:
        today = tenant.booking.now().astimezone(tenant.booking.tz).date()
        days = day_board(tenant, db.bookings_by_event(sid), today)
    except Exception as exc:  # noqa: BLE001
        cal_error = f"Календарът не отговаря ({exc.__class__.__name__})."
    sel = max(0, min(day, len(days) - 1)) if days else 0
    return render(request, "overview.html", "overview", stats=stats, checklist=checklist,
                  setup_done=all(done for _, done, _ in checklist), days=days, sel=sel,
                  d=days[sel] if days else None, cal_error=cal_error, handoffs=db.open_handoffs(sid))


# --- Termine ----------------------------------------------------------------

@router.get("/appointments", response_class=HTMLResponse)
def appointments(request: Request, days: int = 7):
    _, sid = ctx(request)
    days = days if days in (1, 7, 14, 30) else 7
    tenant = _registry(request).get(sid)
    events, error = [], ""
    try:
        now_local = tenant.booking.now().astimezone(tenant.booking.tz)
        start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        events = tenant.calendar.list_events(start, start + timedelta(days=days))
    except Exception as exc:  # noqa: BLE001
        error = f"Календарът не отговаря ({exc.__class__.__name__}). Проверете „Канали“."
    by_event = _db(request).bookings_by_event(sid)
    team = {m["id"]: m["name"] for m in tenant.booking.staff}
    rows = [{"event": e, "ai": e.id in by_event or e.private.get("source") == "salon-agent",
             "staff": (by_event.get(e.id) or {}).get("staff") or team.get(e.private.get("staff_id", ""), "")}
            for e in events]
    return render(request, "appointments.html", "appointments", rows=rows, days=days, error=error)


# --- Kalender (eingebaut oder Google) -------------------------------------------

TONES = ["#0a0a0a", "#5a5a5a", "#8c8c8c", "#3a3a3a", "#a8a8a8", "#6f6f6f"]


def _all_events(tenant, start, end) -> list:
    """Termine aus dem Salon-Kalender plus eigene Kalender der Mitarbeiterinnen, ohne Doppelte."""
    seen, out = set(), []
    cals = [tenant.calendar] + [tenant.booking.staff_calendar(m) for m in tenant.booking.staff if m.get("calendar_id")]
    for cal in cals:
        for e in cal.list_events(start, end):
            if e.id not in seen:
                seen.add(e.id)
                out.append(e)
    return out


def _parse_local(tenant, d: str, t: str = "00:00") -> datetime:
    from datetime import date as _date

    y = _date.fromisoformat(d)
    hh, mm = (int(x) for x in t.split(":"))
    return datetime(y.year, y.month, y.day, hh, mm, tzinfo=tenant.booking.tz)


@router.get("/calendar", response_class=HTMLResponse)
def calendar_page(request: Request, start: str = "", staff: str = "all"):
    from datetime import date as _date

    _, sid = ctx(request)
    tenant = _registry(request).get(sid)
    tz = tenant.booking.tz
    try:
        base = _date.fromisoformat(start) if start else tenant.booking.now().astimezone(tz).date()
    except ValueError:
        base = tenant.booking.now().astimezone(tz).date()
    monday = base - timedelta(days=base.weekday())
    w_start = datetime(monday.year, monday.month, monday.day, tzinfo=tz)
    w_end = w_start + timedelta(days=7)
    team = tenant.booking.staff
    colors = {m["id"]: TONES[i % len(TONES)] for i, m in enumerate(team)}
    names = {m["id"]: m["name"] for m in team}
    error = ""
    try:
        events = _all_events(tenant, w_start, w_end) + [e for e in tenant.booking.external_events(w_start, w_end) if not e.transparent]
    except Exception as exc:  # noqa: BLE001
        events, error = [], f"Календарът не отговаря ({exc.__class__.__name__})."
    member = next((m for m in team if m["id"] == staff), None)
    if member:
        events = [e for e in events if (e.private or {}).get("staff_id") == member["id"]
                  or ((e.private or {}).get("source") == "external" and not e.private.get("staff_id"))
                  or (not (e.private or {}).get("staff_id") and tenant.booking._blocks(e, member))]
    hours = tenant.salon["settings"].get("opening_hours", {})
    opens = [int(h[0][:2]) for h in hours.values() if h] or [9]
    closes = [int(h[1][:2]) + (1 if h[1][3:] != "00" else 0) for h in hours.values() if h] or [19]
    first, last = min(opens), max(closes)
    for e in events:
        if (e.private or {}).get("all_day"):
            continue
        ls, le = e.start.astimezone(tz), e.end.astimezone(tz)
        first, last = min(first, ls.hour), max(last, le.hour + (1 if le.minute else 0))
    span = max(1, last - first) * 60
    by_event = _db(request).bookings_by_event(sid)
    cells = []
    for e in events:
        ls, le = e.start.astimezone(tz), e.end.astimezone(tz)
        day = (ls.date() - monday).days
        if not 0 <= day < 7:
            continue
        if (e.private or {}).get("all_day") or le.date() > ls.date():
            # ganztägig/mehrtägig (z. B. Urlaub im iPhone): ganze Spalte pro Tag
            d0 = max(ls.date(), monday)
            while d0 < min(le.date() + (timedelta(days=1) if le.time() > datetime.min.time() else timedelta(0)), monday + timedelta(days=7)):
                cells.append({"id": e.id, "day": (d0 - monday).days, "top": 0, "height": 100, "title": e.summary,
                              "time": "цял ден", "staff": names.get((e.private or {}).get("staff_id", ""), ""),
                              "color": "#8c8c8c", "kind": "ext" if (e.private or {}).get("source") == "external" else "block"})
                d0 += timedelta(days=1)
            continue
        top = ((ls.hour - first) * 60 + ls.minute) / span * 100
        height = max(2.5, (le - ls).total_seconds() / 60 / span * 100)
        sid_ = (e.private or {}).get("staff_id", "")
        src = (e.private or {}).get("source", "")
        kind = "ext" if src == "external" else "block" if src == "block" else "ai" if (e.id in by_event and by_event[e.id]["source"] == "ai") or src == "salon-agent" else "manual"
        cells.append({"id": e.id, "day": day, "top": round(top, 2), "height": round(height, 2), "title": e.summary,
                      "time": f"{ls:%H:%M}–{le:%H:%M}", "staff": names.get(sid_, ""), "color": colors.get(sid_, "#0a0a0a"),
                      "kind": kind, "cid": (by_event.get(e.id) or {}).get("customer_id") or "",
                      "ok": bool((by_event.get(e.id) or {}).get("confirmed_at"))})
    for d in range(7):  # überlappende Termine nebeneinander
        group, g_end = [], -1.0

        def flush(group):
            ends: list[float] = []
            for c in group:
                i = next((k for k, t in enumerate(ends) if t <= c["top"]), None)
                if i is None:
                    i = len(ends)
                    ends.append(0)
                ends[i] = c["top"] + c["height"]
                c["lane"] = i
            for c in group:
                c["lanes"] = len(ends)

        for c in sorted((c for c in cells if c["day"] == d), key=lambda c: c["top"]):
            if group and c["top"] >= g_end:
                flush(group)
                group = []
            group.append(c)
            g_end = max(g_end, c["top"] + c["height"])
        if group:
            flush(group)
    days = [{"date": monday + timedelta(days=i), "label": f"{WEEKDAYS_BG[i][:3]} {(monday + timedelta(days=i)).day}",
             "today": monday + timedelta(days=i) == tenant.booking.now().astimezone(tz).date(),
             "closed": not hours.get(WEEKDAY_KEYS[i])} for i in range(7)]
    waitlist = _db(request).waitlist_upcoming(sid, tenant.booking.now().astimezone(tz).date().isoformat())
    return render(request, "calendar.html", "calendar", waitlist=waitlist, cells=cells, days=days, first=first, last=last,
                  monday=monday, prev=(monday - timedelta(days=7)).isoformat(), next=(monday + timedelta(days=7)).isoformat(),
                  team=team, colors=colors, staff=staff, error=error,
                  has_ext=any(c["kind"] == "ext" for c in cells),
                  services=tenant.booking.services, internal=not tenant.salon["channels"].get("calendar_id")
                  or tenant.salon["channels"].get("calendar_id", "").startswith("internal"))


def _back(form) -> str:
    start, staff = str(form.get("back_start", "")), str(form.get("back_staff", "all"))
    return f"/admin/calendar?start={start}&staff={staff}" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start) else "/admin/calendar"


@router.post("/calendar/new")
async def calendar_new(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    tenant = _registry(request).get(sid)
    service = tenant.booking.find_service(str(form.get("service", "")))
    member = tenant.booking.find_staff(str(form.get("staff", ""))) if form.get("staff") else None
    try:
        start = _parse_local(tenant, str(form.get("date", "")), str(form.get("time", "")))
    except ValueError:
        start = None
    name = str(form.get("name", "")).strip()[:80]
    email = str(form.get("email", "")).strip().lower()[:120]
    if not service or not start or not name:
        flash(request, "Изберете услуга, дата, час и име на клиентката.", "error")
        return _redirect(_back(form))
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        flash(request, "Невалиден имейл на клиентката.", "error")
        return _redirect(_back(form))
    r = tenant.booking.salon_create(service, start, member, name, str(form.get("phone", "")).strip(),
                                    str(form.get("note", "")).strip()[:200], email=email,
                                    confirm=form.get("confirm") == "1")
    if not r.ok:
        flash(request, r.message, "error")
        return _redirect(_back(form))
    msg = f"Записано: {name}, {format_dt_bg(start, tenant.booking.tz)}" + (f" при {r.staff['name']}" if r.staff else "") + "."
    if "email" in r.sent:
        msg += (f" Потвърждението е изпратено на {email}." if r.sent["email"]
                else " Имейлът НЕ е изпратен – изпращането на имейли още не е настроено.")
    if r.sent.get("sms"):
        msg += " SMS е изпратен."
    flash(request, msg, "ok" if r.sent.get("email", True) else "error")
    return _redirect(_back(form))


@router.post("/calendar/block")
async def calendar_block(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    tenant = _registry(request).get(sid)
    member = tenant.booking.find_staff(str(form.get("staff", ""))) if form.get("staff") else None
    try:
        d = str(form.get("date", ""))
        start, end = _parse_local(tenant, d, str(form.get("from", ""))), _parse_local(tenant, d, str(form.get("to", "")))
    except ValueError:
        start = end = None
    if not start or end <= start:
        flash(request, "Изберете дата и време от–до.", "error")
        return _redirect(_back(form))
    tenant.booking.block_time(start, end, member, str(form.get("title", "")))
    flash(request, "Времето е блокирано." + (f" ({member['name']})" if member else " (за всички)"))
    return _redirect(_back(form))


@router.post("/calendar/move")
async def calendar_move(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    tenant = _registry(request).get(sid)
    try:
        start = _parse_local(tenant, str(form.get("date", "")), str(form.get("time", "")))
    except ValueError:
        flash(request, "Изберете нова дата и час.", "error")
        return _redirect(_back(form))
    r = tenant.booking.move(str(form.get("event_id", "")), start, notify=form.get("notify") == "1")
    flash(request, f"Преместено за {format_dt_bg(start, tenant.booking.tz)}." if r.ok else r.message, "ok" if r.ok else "error")
    return _redirect(_back(form))


@router.post("/calendar/remove")
async def calendar_remove(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    tenant = _registry(request).get(sid)
    event_id = str(form.get("event_id", ""))
    b = _db(request).booking_by_event(sid, event_id)
    if b and b["status"] == "booked":
        r = tenant.booking.cancel(b["id"], by="salon", reason=str(form.get("reason", "")).strip()[:200])
        flash(request, "Часът е отказан. Клиентката е уведомена." if r.ok else r.message, "ok" if r.ok else "error")
    else:
        member = None
        for m in tenant.booking.staff:
            if m.get("calendar_id"):
                cal = tenant.booking.staff_calendar(m)
                if any(e.id == event_id for e in cal.list_events(datetime(2000, 1, 1, tzinfo=tenant.booking.tz),
                                                                  datetime(2100, 1, 1, tzinfo=tenant.booking.tz))):
                    member = m
        tenant.booking.staff_calendar(member).delete_event(event_id)
        flash(request, "Изтрито.")
    return _redirect(_back(form))


@router.post("/calendar/waitlist/remove")
async def waitlist_remove(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    try:
        wid = int(form.get("id", 0))
    except ValueError:
        wid = 0
    if _db(request).get_waitlist(wid, sid):
        _db(request).update_waitlist(wid, sid, "removed")
        flash(request, "Премахнато от листа на чакащите.")
    return _redirect(_back(form))


# --- Chats ------------------------------------------------------------------

@router.get("/chats", response_class=HTMLResponse)
def chats(request: Request, waiting: int = 0):
    _, sid = ctx(request)
    return render(request, "chats.html", "chats", chats=_db(request).conversations(sid, bool(waiting)),
                  waiting=bool(waiting))


def _customer_or_404(request: Request, sid: int, cid: int) -> dict:
    customer = _db(request).get_customer(cid, sid)
    if not customer:
        raise HTTPException(status_code=404)
    return customer


@router.get("/chats/{cid}", response_class=HTMLResponse)
def chat(request: Request, cid: int):
    _, sid = ctx(request)
    db = _db(request)
    customer = _customer_or_404(request, sid, cid)
    meta_closed = False
    if customer["channel"] in ("facebook", "instagram"):
        last_in = parse_iso(customer["last_inbound_at"])
        meta_closed = not last_in or utcnow() - last_in > timedelta(hours=24)
    return render(request, "chat.html", "chats", customer=customer,
                  messages=db.recent_messages(sid, cid, 200),
                  handoffs=db.open_handoffs(sid, cid), meta_closed=meta_closed)


@router.post("/chats/{cid}/reply")
async def chat_reply(request: Request, cid: int):
    form = await form_checked(request)
    _, sid = ctx(request)
    _customer_or_404(request, sid, cid)
    text = str(form.get("text", "")).strip()
    if text:
        ok = _registry(request).staff_reply(sid, cid, text)
        flash(request, "Изпратено. Асистентката е на пауза за тази клиентка." if ok
              else "Съобщението е запазено, но не можа да бъде изпратено.", "ok" if ok else "error")
    return _redirect(f"/admin/chats/{cid}")


@router.post("/chats/{cid}/ai")
async def chat_toggle_ai(request: Request, cid: int):
    form = await form_checked(request)
    _, sid = ctx(request)
    _customer_or_404(request, sid, cid)
    paused = form.get("paused") == "1"
    _db(request).update_customer(cid, sid, ai_paused=int(paused))
    flash(request, "Асистентката е на пауза." if paused else "Асистентката отговаря отново.")
    return _redirect(f"/admin/chats/{cid}")


@router.post("/chats/{cid}/resolve")
async def chat_resolve(request: Request, cid: int):
    await form_checked(request)
    _, sid = ctx(request)
    _customer_or_404(request, sid, cid)
    _db(request).resolve_handoffs(sid, cid)
    flash(request, "Отбелязано като решено.")
    return _redirect(f"/admin/chats/{cid}")


@router.post("/test-chat")
async def test_chat(request: Request):
    """Тест чат: салонът пише като клиентка; нищо не се изпраща навън."""
    form = await form_checked(request)
    user, sid = ctx(request)
    db = _db(request)
    customer = db.get_or_create_customer(sid, "test", f"admin-{user['id']}", "Тест клиент")
    text = str(form.get("text", "")).strip()
    if form.get("reset") == "1":
        db.execute("DELETE FROM messages WHERE salon_id = ? AND customer_id = ?", (sid, customer["id"]))
        db.update_customer(customer["id"], sid, ai_paused=0)
    elif text:
        _registry(request).handle_inbound(sid, "test", f"admin-{user['id']}", text)
    return _redirect(f"/admin/chats/{customer['id']}")


# --- Benachrichtigungen --------------------------------------------------------

@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    _, sid = ctx(request)
    items = _db(request).notifications(sid, limit=100)
    page = render(request, "notifications.html", "notifications", items=items)
    _db(request).mark_notifications_read(sid)
    return page


@router.post("/notifications/read")
async def notifications_read(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    _db(request).mark_notifications_read(sid)
    return _redirect(str(request.headers.get("referer") or "/admin"))


@router.get("/api/notifications")
def notifications_api(request: Request, after: int = 0):
    """Für das Live-Pop-up im Admin: neue Meldungen seit `after` und Zahl der ungelesenen."""
    _, sid = ctx(request)
    db = _db(request)
    items = [{"id": n["id"], "kind": n["kind"], "title": n["title"], "body": n["body"], "link": n["link"]}
             for n in reversed(db.notifications(sid, after_id=after, limit=20))]
    return {"unread": db.unread_notifications(sid), "items": items}


# --- Kundinnen --------------------------------------------------------------

def tel_href(phone: str) -> str:
    """Telefonnummer als anklickbarer Link (tel:+359…) – auf dem Handy wird direkt gewählt."""
    n = normalize_phone_bg(phone)
    if not n:
        digits = re.sub(r"[^\d+]", "", phone or "")
        n = digits if len(re.sub(r"\D", "", digits)) >= 6 else ""
    return f"tel:{n}" if n else ""


templates.env.globals["tel_href"] = tel_href


def _visits(bookings: list[dict], now: datetime) -> tuple[dict | None, dict | None, int]:
    """(letzter Besuch, nächster Termin, Anzahl Besuche) – nur nicht abgesagte Termine."""
    past, future = [], []
    for b in bookings:
        if b["status"] != "booked":
            continue
        (past if datetime.fromisoformat(b["start"]) <= now else future).append(b)
    key = lambda b: datetime.fromisoformat(b["start"])  # noqa: E731
    return (max(past, key=key) if past else None, min(future, key=key) if future else None, len(past))


@router.get("/customers", response_class=HTMLResponse)
def customers(request: Request, q: str = ""):
    _, sid = ctx(request)
    db = _db(request)
    now = _registry(request).get(sid).booking.now()
    by_customer: dict[int, list] = {}
    for b in db.bookings_with_customer(sid):
        by_customer.setdefault(b["customer_id"], []).append(b)
    rows = []
    for c in db.search_customers(sid, q):
        if c["channel"] == "test":
            continue
        last, nxt, visits = _visits(by_customer.get(c["id"], []), now)
        rows.append({**c, "last": last, "next": nxt, "visits": visits})
    return render(request, "customers.html", "customers", customers=rows, q=q)


@router.get("/customers/{cid}", response_class=HTMLResponse)
def customer_detail(request: Request, cid: int):
    _, sid = ctx(request)
    db = _db(request)
    c = db.get_customer(cid, sid)
    if not c:
        raise HTTPException(404)
    now = _registry(request).get(sid).booking.now()
    history = db.customer_bookings(sid, cid)
    last, nxt, visits = _visits(history, now)
    cancelled = sum(1 for b in history if b["status"].startswith("cancelled"))
    services: dict[str, int] = {}
    for b in history:
        if b["status"] == "booked" and datetime.fromisoformat(b["start"]) <= now:
            services[b["service"]] = services.get(b["service"], 0) + 1
    favorite = max(services, key=services.get) if services else ""
    days_since = (now.date() - datetime.fromisoformat(last["start"]).date()).days if last else None
    for b in history:
        b["past"] = datetime.fromisoformat(b["start"]) <= now
    return render(request, "customer.html", "customers", c=c, history=history, last=last, nxt=nxt,
                  visits=visits, cancelled=cancelled, favorite=favorite, days_since=days_since,
                  messages=len(db.recent_messages(sid, cid, limit=500)))


@router.post("/customers/{cid}")
async def customer_save(request: Request, cid: int):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    if not db.get_customer(cid, sid):
        raise HTTPException(404)
    phone = str(form.get("phone", "")).strip()[:40]
    email = str(form.get("email", "")).strip()[:120]
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        flash(request, "Невалиден имейл.", "error")
        return _redirect(f"/admin/customers/{cid}")
    db.update_customer(cid, sid, name=str(form.get("name", "")).strip()[:80], phone=phone, email=email)
    flash(request, "Запазено.")
    return _redirect(f"/admin/customers/{cid}")


# --- Einstellungen ----------------------------------------------------------

def parse_service_rows(form) -> tuple[list[dict], list[str], list[dict]]:
    """Liest die Zeilen des Leistungs-Editors. Leere Zeilen werden ignoriert.

    Gibt (gültige Leistungen, Fehler, alle eingegebenen Zeilen zum erneuten Anzeigen) zurück."""
    names, durations = form.getlist("svc_name"), form.getlist("svc_duration")
    prices, notes, active = form.getlist("svc_price"), form.getlist("svc_note"), form.getlist("svc_active")
    services, errors, seen, entered = [], [], set(), []
    for i, raw in enumerate(names):
        name = str(raw).strip()[:80]
        dur = str(durations[i] if i < len(durations) else "").strip()
        price = str(prices[i] if i < len(prices) else "").strip()[:40]
        note = str(notes[i] if i < len(notes) else "").strip()[:300]
        is_active = str(active[i] if i < len(active) else "1") == "1"
        if not (name or dur or price or note):
            continue
        row = i + 1
        entered.append({"name": name, "duration": dur, "price": price, "note": note, "active": is_active})
        if not name:
            errors.append(f"Ред {row}: липсва име на услугата")
            continue
        try:
            duration = int(dur)
            if not 5 <= duration <= 600:
                raise ValueError
        except ValueError:
            errors.append(f"„{name}“: продължителността трябва да е между 5 и 600 минути")
            continue
        if name.lower() in seen:
            errors.append(f"„{name}“ е въведена два пъти")
            continue
        seen.add(name.lower())
        services.append({"name": name, "duration": duration, "price": price, "note": note, "active": is_active})
    if not errors and not any(s["active"] for s in services):
        errors.append("Нужна е поне една активна услуга.")
    return services, errors, entered


def _int(form, key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(str(form.get(key, default)))))
    except ValueError:
        return default


HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    ctx(request)
    return render(request, "settings.html", "settings", weekdays=list(zip(WEEKDAY_KEYS, WEEKDAYS_BG)),
                  base_url=request.app.state.settings.base_url)


@router.post("/settings")
async def settings_save(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    salon = db.get_salon(sid)
    s = dict(salon["settings"])
    errors = []
    for key in ("info", "address", "phone"):
        s[key] = str(form.get(key, "")).strip()
    s["slot_step_minutes"] = _int(form, "slot_step_minutes", 30, 5, 120)
    s["min_notice_minutes"] = _int(form, "min_notice_minutes", 120, 0, 7 * 24 * 60)
    s["cancel_notice_hours"] = _int(form, "cancel_notice_hours", 12, 0, 168)
    s["max_days_ahead"] = _int(form, "max_days_ahead", 45, 1, 180)
    s["buffer_minutes"] = _int(form, "buffer_minutes", 0, 0, 120)
    s["followup_enabled"] = form.get("followup_enabled") == "1"
    s["followup_days_min"] = _int(form, "followup_days_min", 25, 1, 120)
    s["followup_days_max"] = max(s["followup_days_min"], _int(form, "followup_days_max", 30, 1, 120))
    s["followup_send_hour"] = _int(form, "followup_send_hour", 19, 8, 21)
    s["confirm_channels"] = {k: form.get(f"confirm_{k}") == "1" for k in ("sms", "email")}
    s["online_booking"] = form.get("online_booking") == "1"
    s["reminder_enabled"] = form.get("reminder_enabled") == "1"
    s["reminder_sms"] = form.get("reminder_sms") == "1"
    s["reminder_hours"] = _int(form, "reminder_hours", 24, 2, 72)
    s["review_enabled"] = form.get("review_enabled") == "1"
    review = str(form.get("review_url", "")).strip()[:300]
    if review and not review.startswith("https://"):
        errors.append("Линкът за отзиви трябва да започва с https://")
        review = s.get("review_url", "")
    s["review_url"] = review
    name = str(form.get("name", "")).strip() or salon["name"]
    db.update_salon_settings(sid, s, name=name)
    flash(request, "Запазено." if not errors else "Запазено с грешки: " + "; ".join(errors),
          "ok" if not errors else "error")
    return _redirect("/admin/settings")


@router.post("/settings/logo")
async def logo_upload(request: Request):
    from .logo import LogoError, logo_version, process_logo

    form = await form_checked(request)
    _, sid = ctx(request)
    up = form.get("logo")
    data = await up.read(6 * 1024 * 1024) if hasattr(up, "read") else b""
    try:
        png = process_logo(data)
    except LogoError as exc:
        flash(request, str(exc), "error")
        return _redirect("/admin/settings#logo")
    db = _db(request)
    db.set_logo(sid, png)
    s = dict(db.get_salon(sid)["settings"])
    s["logo_version"] = logo_version(png)
    db.update_salon_settings(sid, s)
    flash(request, "Логото е запазено. Ще се вижда в имейлите до клиентките и в панела.")
    return _redirect("/admin/settings#logo")


@router.post("/settings/logo/delete")
async def logo_delete(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    db.delete_logo(sid)
    s = dict(db.get_salon(sid)["settings"])
    s.pop("logo_version", None)
    db.update_salon_settings(sid, s)
    flash(request, "Логото е премахнато.")
    return _redirect("/admin/settings#logo")


# --- Öffnungszeiten, Pausen, Schließtage ---------------------------------------

def parse_hours_form(form) -> tuple[dict, list[str]]:
    """Liest Öffnungszeiten, Pausen und Schließtage. Gibt (Werte, Fehler) zurück."""
    from datetime import date as _date

    hours, breaks, errors = {}, {}, []
    for key, label in zip(WEEKDAY_KEYS, WEEKDAYS_BG):
        is_open = form.get(f"open_{key}") == "1"
        o, c = str(form.get(f"from_{key}", "")).strip(), str(form.get(f"to_{key}", "")).strip()
        bo, bc = str(form.get(f"bfrom_{key}", "")).strip(), str(form.get(f"bto_{key}", "")).strip()
        if not is_open:
            hours[key] = None
            continue
        if not (HHMM.match(o) and HHMM.match(c)) or o >= c:
            errors.append(f"{label}: началото трябва да е преди края")
            hours[key] = [o, c]
            continue
        hours[key] = [o, c]
        if bo or bc:
            if not (HHMM.match(bo) and HHMM.match(bc)) or bo >= bc or bo < o or bc > c:
                errors.append(f"{label}: почивката трябва да е в работното време")
            breaks[key] = [bo, bc]
    if not any(hours.values()):
        errors.append("Поне един ден трябва да е работен.")
    closed = []
    froms, tos, notes = form.getlist("cl_from"), form.getlist("cl_to"), form.getlist("cl_note")
    for i, f in enumerate(froms):
        f = str(f).strip()
        t = str(tos[i] if i < len(tos) else "").strip() or f
        n = str(notes[i] if i < len(notes) else "").strip()[:80]
        if not f and not n:
            continue
        try:
            a, b = _date.fromisoformat(f), _date.fromisoformat(t)
        except ValueError:
            errors.append(f"Неработни дни, ред {i + 1}: невалидна дата")
            closed.append({"from": f, "to": t, "note": n})
            continue
        if b < a:
            errors.append(f"Неработни дни, ред {i + 1}: „до“ е преди „от“")
        closed.append({"from": a.isoformat(), "to": b.isoformat(), "note": n})
    closed.sort(key=lambda x: x["from"])
    return {"opening_hours": hours, "breaks": breaks, "closed_dates": closed}, errors


@router.get("/hours", response_class=HTMLResponse)
def hours_page(request: Request):
    _, sid = ctx(request)
    s = _db(request).get_salon(sid)["settings"]
    data = {"opening_hours": s.get("opening_hours", {}), "breaks": s.get("breaks", {}),
            "closed_dates": s.get("closed_dates", [])}
    return render(request, "hours.html", "hours", weekdays=list(zip(WEEKDAY_KEYS, WEEKDAYS_BG)), data=data, errors=[])


@router.post("/hours")
async def hours_save(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    data, errors = parse_hours_form(form)
    if errors:
        return render(request, "hours.html", "hours", weekdays=list(zip(WEEKDAY_KEYS, WEEKDAYS_BG)),
                      data=data, errors=errors)
    db = _db(request)
    s = dict(db.get_salon(sid)["settings"])
    s.update(data)
    db.update_salon_settings(sid, s)
    flash(request, "Работното време е запазено. Асистентката вече записва по новия график.")
    return _redirect("/admin/hours")


# --- Team ---------------------------------------------------------------------

def parse_team(form, service_names: list[str]) -> tuple[list[dict], list[str]]:
    team, errors, seen = [], [], set()
    for key in form.getlist("row"):
        key = str(key)
        if not re.fullmatch(r"[a-z0-9]{1,16}", key):
            continue
        name = str(form.get(f"{key}_name", "")).strip()[:60]
        if not name:
            continue
        if name.lower() in seen:
            errors.append(f"„{name}“ е въведена два пъти")
            continue
        seen.add(name.lower())
        services = [str(v) for v in form.getlist(f"{key}_svc") if str(v) in service_names]
        days = [str(v) for v in form.getlist(f"{key}_day") if str(v) in WEEKDAY_KEYS]
        member = {"id": key, "name": name, "title": str(form.get(f"{key}_title", "")).strip()[:60],
                  "services": services, "days": days, "calendar_id": str(form.get(f"{key}_cal", "")).strip()[:200],
                  "active": form.get(f"{key}_active") == "1"}
        if member["active"] and not services:
            errors.append(f"{name}: изберете поне една услуга")
        if member["active"] and not days:
            errors.append(f"{name}: изберете поне един работен ден")
        team.append(member)
    return team, errors


@router.get("/team", response_class=HTMLResponse)
def team_page(request: Request):
    _, sid = ctx(request)
    s = _db(request).get_salon(sid)["settings"]
    return render(request, "team.html", "team", team=s.get("staff", []), services=s.get("services", []),
                  weekdays=list(zip(WEEKDAY_KEYS, WEEKDAYS_BG)), errors=[], new_key=secrets.token_hex(4))


@router.post("/team")
async def team_save(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    s = dict(db.get_salon(sid)["settings"])
    team, errors = parse_team(form, [x["name"] for x in s.get("services", [])])
    if errors:
        return render(request, "team.html", "team", team=team, services=s.get("services", []),
                      weekdays=list(zip(WEEKDAY_KEYS, WEEKDAYS_BG)), errors=errors, new_key=secrets.token_hex(4))
    s["staff"] = team
    db.update_salon_settings(sid, s)
    _registry(request).reset_calendar(sid)
    active = [m for m in team if m["active"]]
    flash(request, f"Екипът е запазен: {len(active)} активни. Асистентката вече записва при всеки поотделно."
          if active else "Екипът е изчистен. Салонът работи като един график.")
    return _redirect("/admin/team")


# --- Leistungen und Preise --------------------------------------------------

@router.get("/services", response_class=HTMLResponse)
def services_page(request: Request):
    _, sid = ctx(request)
    rows = _db(request).get_salon(sid)["settings"].get("services", [])
    return render(request, "services.html", "services", rows=rows, errors=[])


@router.post("/services")
async def services_save(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    services, errors, entered = parse_service_rows(form)
    if errors:  # nichts speichern, Eingaben mit Fehlern wieder anzeigen
        return render(request, "services.html", "services", rows=entered, errors=errors)
    salon = db.get_salon(sid)
    s = dict(salon["settings"])
    s["services"] = services
    db.update_salon_settings(sid, s)
    flash(request, f"Запазено: {len(services)} услуги. Асистентката вече използва новите цени.")
    return _redirect("/admin/services")


# --- Kanäle -----------------------------------------------------------------

@router.get("/channels", response_class=HTMLResponse)
def channels_page(request: Request):
    _, sid = ctx(request)
    base = request.app.state.settings.base_url
    salon = _db(request).get_salon(sid)
    from .booking import ical_token

    key = request.app.state.settings.app_secret_key
    team = [m for m in salon["settings"].get("staff", []) if m.get("active", True)]
    feeds = [(label, f"{base}/ical/{ical_token(key, sid, staff_id)}.ics") for label, staff_id in
             [("Всички часове", "all")] + [(m["name"], m["id"]) for m in team]] if base else []
    reg = _registry(request)
    import time as _time

    def _ago(url):
        t = reg.ical.synced.get(normalize_ical(url))
        if not t:
            return ""
        mins = int((_time.time() - t) // 60)
        return "синхронизиран току-що" if mins < 1 else f"синхронизиран преди {mins} мин."

    links = [{**l, "error": reg.ical.errors.get(normalize_ical(l["url"]), ""), "ago": _ago(l["url"]),
              "short": _short_url(l["url"]), "staff_name": next((m["name"] for m in team if m["id"] == l.get("staff_id")), "")}
             for l in salon["channels"].get("ext_calendars", []) or []]
    feeds = [(label, url, "webcal://" + url.split("://", 1)[1]) for label, url in feeds]
    booking_url = f"{base}/b/{salon['slug']}" if base else ""
    return render(request, "channels.html", "channels", feeds=feeds, links=links, team=team, booking_url=booking_url,
                  meta_webhook=f"{base}/webhook/meta", oauth=_oauth(request),
                  deliveries=_db(request).deliveries(sid))


@router.post("/channels")
async def channels_save(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    # Nur Felder speichern, die das Formular wirklich enthält (Karten speichern einzeln)
    channels = {k: str(form.get(k, "")).strip() for k in
                ("calendar_id", "meta_page_id", "meta_ig_id", "notify_email", "sms_sender") if k in form}
    if len(channels.get("sms_sender", "")) > 11:
        flash(request, "SMS подателят може да е най-много 11 знака.", "error")
        return _redirect("/admin/channels")
    if "calendar_id" in channels:
        channels["calendar_via"] = "service" if channels["calendar_id"] else ""
    if form.get("notify_prefs") == "1":
        phone = str(form.get("notify_phone", "")).strip()
        if phone and not normalize_phone_bg(phone):
            flash(request, "Невалиден телефон за SMS известия.", "error")
            return _redirect("/admin/channels")
        channels["notify_phone"] = phone
        for key in ("notify_on_booking", "notify_on_handoff", "notify_on_cancel", "notify_email_on", "notify_sms"):
            channels[key] = form.get(key) == "1"
    secrets_in = {k: str(form.get(k, "")).strip() for k in ("meta_page_token",) if k in form}
    db = _db(request)
    if channels.get("meta_page_id") or channels.get("meta_ig_id"):
        for meta_id in filter(None, (channels.get("meta_page_id"), channels.get("meta_ig_id"))):
            other = db.get_salon_by_meta_id(meta_id)
            if other and other["id"] != sid:
                flash(request, f"ID {meta_id} вече се използва от друг салон.", "error")
                return _redirect("/admin/channels")
    db.update_salon_channels(sid, channels, secrets_in)
    _registry(request).reset_calendar(sid)
    flash(request, "Запазено.")
    return _redirect("/admin/channels")


# --- Verbinden mit einem Klick (OAuth) ---------------------------------------

def _oauth(request: Request):
    return request.app.state.oauth


def _new_state(request: Request, provider: str, sid: int) -> str:
    state = secrets.token_urlsafe(24)
    request.session["oauth"] = {"p": provider, "s": state, "sid": sid}
    return state


def _state_ok(request: Request, provider: str, sid: int, state: str | None) -> bool:
    saved = request.session.pop("oauth", None)
    return bool(saved) and saved.get("p") == provider and saved.get("sid") == sid \
        and secrets.compare_digest(str(saved.get("s", "")), str(state or ""))


@router.post("/channels/check-calendar")
async def channels_check_calendar(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    try:
        ok, msg = _registry(request).get(sid).calendar.check()
    except Exception as exc:  # noqa: BLE001
        ok, msg = False, f"Грешка: {exc.__class__.__name__}. Проверете ID на календара и файла на service account."
    flash(request, msg, "ok" if ok else "error")
    return _redirect("/admin/channels")


@router.post("/channels/google/start")
async def google_start(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    if not _oauth(request).google_ready:
        flash(request, "Връзката с Google не е настроена на сървъра (GOOGLE_CLIENT_ID).", "error")
        return _redirect("/admin/channels")
    return _redirect(_oauth(request).google_url(_new_state(request, "google", sid)))


@router.get("/oauth/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    _, sid = ctx(request)
    if not _state_ok(request, "google", sid, state):
        flash(request, "Връзката беше прекъсната. Опитайте отново.", "error")
        return _redirect("/admin/channels")
    if error or not code:
        flash(request, "Достъпът до Google не беше разрешен.", "error")
        return _redirect("/admin/channels")
    from .oauth import OAuthError

    try:
        got = _oauth(request).google_exchange(code)
    except OAuthError as exc:
        flash(request, str(exc), "error")
        return _redirect("/admin/channels")
    _db(request).update_salon_channels(sid, {"google_scopes": got["scopes"], "google_email": got["email"]},
                                       {"google_refresh_token": got["refresh_token"]})
    _registry(request).reset_calendar(sid)
    return _redirect("/admin/channels/google")


@router.get("/channels/google", response_class=HTMLResponse)
def google_pick(request: Request):
    _, sid = ctx(request)
    salon = _db(request).get_salon(sid)
    refresh = salon["secrets"].get("google_refresh_token")
    if not refresh:
        return _redirect("/admin/channels")
    from .oauth import OAuthError

    try:
        cals = _oauth(request).google_calendars(refresh)
    except OAuthError as exc:
        flash(request, f"{exc} Свържете Google отново.", "error")
        return _redirect("/admin/channels")
    return render(request, "google_pick.html", "channels", calendars=cals,
                  current=salon["channels"].get("calendar_id", ""))


@router.post("/channels/google")
async def google_choose(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    salon = _db(request).get_salon(sid)
    from .oauth import OAuthError

    try:
        cals = {c["id"]: c for c in _oauth(request).google_calendars(salon["secrets"].get("google_refresh_token", ""))}
    except OAuthError as exc:
        flash(request, str(exc), "error")
        return _redirect("/admin/channels")
    chosen = cals.get(str(form.get("calendar_id", "")))
    if not chosen:
        flash(request, "Изберете календар от списъка.", "error")
        return _redirect("/admin/channels/google")
    _db(request).update_salon_channels(sid, {"calendar_id": chosen["id"], "calendar_name": chosen["name"],
                                             "calendar_via": "oauth"})
    _registry(request).reset_calendar(sid)
    flash(request, f"Google Calendar е свързан: „{chosen['name']}“.")
    return _redirect("/admin/channels")


@router.post("/channels/google/disconnect")
async def google_disconnect(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    db.clear_secrets(sid, "google_refresh_token")
    db.update_salon_channels(sid, {"calendar_id": "", "calendar_name": "", "calendar_via": "",
                                   "google_scopes": "", "google_email": ""})
    _registry(request).reset_calendar(sid)
    flash(request, "Google Calendar е прекъснат. Часовете вече се записват във вградения календар.")
    return _redirect("/admin/channels")


def normalize_ical(url: str) -> str:
    from .ical_import import ICalError, normalize_url

    try:
        return normalize_url(url)
    except ICalError:
        return url


def _short_url(url: str) -> str:
    from urllib.parse import urlsplit

    p = urlsplit(url)
    return f"{p.hostname or ''}/…{p.path[-6:]}"


@router.post("/channels/ical/add")
async def ical_add(request: Request):
    """Fremden Kalender per Link einbinden (iPhone „Публичен календар“, Google, Outlook)."""
    from datetime import timedelta as _td

    from .ical_import import ICalError, normalize_url, parse_ics

    form = await form_checked(request)
    _, sid = ctx(request)
    db, reg = _db(request), _registry(request)
    salon = db.get_salon(sid)
    links = list(salon["channels"].get("ext_calendars", []) or [])
    if len(links) >= 10:
        flash(request, "Най-много 10 свързани календара.", "error")
        return _redirect("/admin/channels#ical")
    try:
        url = normalize_url(str(form.get("url", "")))
        if any(normalize_ical(l["url"]) == url for l in links):
            raise ICalError("Този календар вече е свързан.")
        text = reg.ical.download(url)
    except ICalError as exc:
        flash(request, str(exc), "error")
        return _redirect("/admin/channels#ical")
    staff_ids = {m["id"] for m in salon["settings"].get("staff", [])}
    staff_id = str(form.get("staff_id", ""))
    staff_id = staff_id if staff_id in staff_ids else ""
    label = str(form.get("label", "")).strip()[:40] or "iPhone календар"
    tenant = reg.get(sid)
    now = tenant.booking.now()
    upcoming = [e for e in parse_ics(text, tenant.booking.tz, now, now + _td(days=60)) if not e.transparent]
    links.append({"id": secrets.token_hex(4), "url": url, "staff_id": staff_id, "label": label})
    db.update_salon_channels(sid, {"ext_calendars": links})
    reg.ical.text(url, force=True)
    flash(request, f"„{label}“ е свързан. Асистентката няма да предлага часовете, в които сте заети "
                   f"({len(upcoming)} събития в следващите 60 дни).")
    return _redirect("/admin/channels#ical")


@router.post("/channels/ical/send")
async def ical_send(request: Request):
    """Schickt den Abo-Link an die eigene E-Mail – auf dem iPhone antippen, fertig."""
    from .booking import ical_token
    from .emails import salon_notification_mail

    form = await form_checked(request)
    user, sid = ctx(request)
    salon = _db(request).get_salon(sid)
    settings = request.app.state.settings
    team = {m["id"]: m["name"] for m in salon["settings"].get("staff", []) if m.get("active", True)}
    staff_id = str(form.get("staff", "all"))
    staff_id = staff_id if staff_id in team else "all"
    https = f"{settings.base_url}/ical/{ical_token(settings.app_secret_key, sid, staff_id)}.ics"
    webcal = "webcal://" + https.split("://", 1)[1]
    who = team.get(staff_id, "всички часове")
    subject = f"Календар за iPhone – {who}"
    text, html_body = salon_notification_mail(salon["name"], subject,
                                   [("Как", "Отворете този имейл на iPhone и докоснете бутона. После „Абониране“ → „Добави“."),
                                    ("Android / Outlook", https)], webcal, "Добави в календара на iPhone")
    booking = _registry(request).get(sid).booking
    ok, _ = booking.gmail(user["email"], subject, text, html_body) if booking.gmail else (False, "")
    if not ok:
        booking.sender.send_email(user["email"], subject, text, html_body)
    flash(request, f"Изпратихме линка на {user['email']}. Отворете имейла на iPhone и докоснете бутона.")
    return _redirect("/admin/channels#ical")


@router.post("/channels/ical/remove")
async def ical_remove(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    links = [l for l in db.get_salon(sid)["channels"].get("ext_calendars", []) or [] if l["id"] != form.get("id")]
    db.update_salon_channels(sid, {"ext_calendars": links})
    flash(request, "Календарът е премахнат.")
    return _redirect("/admin/channels#ical")


@router.post("/channels/calendar/internal")
async def use_internal_calendar(request: Request):
    """Zurück zum eingebauten Kalender (Google bleibt unberührt, nur nicht mehr genutzt)."""
    await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    db.clear_secrets(sid, "google_refresh_token")
    db.update_salon_channels(sid, {"calendar_id": "", "calendar_name": "", "calendar_via": ""})
    _registry(request).reset_calendar(sid)
    flash(request, "Вграденият календар е включен. Новите часове се записват в него.")
    return _redirect("/admin/channels")


@router.post("/channels/meta/start")
async def meta_start(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    if not _oauth(request).meta_ready:
        flash(request, "Връзката с Facebook не е настроена на сървъра (META_APP_ID).", "error")
        return _redirect("/admin/channels")
    return _redirect(_oauth(request).meta_url(_new_state(request, "meta", sid)))


@router.get("/oauth/meta/callback")
def meta_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    _, sid = ctx(request)
    if not _state_ok(request, "meta", sid, state):
        flash(request, "Връзката беше прекъсната. Опитайте отново.", "error")
        return _redirect("/admin/channels")
    if error or not code:
        flash(request, "Достъпът до Facebook не беше разрешен.", "error")
        return _redirect("/admin/channels")
    from .oauth import OAuthError

    try:
        user_token = _oauth(request).meta_exchange(code)
    except OAuthError as exc:
        flash(request, str(exc), "error")
        return _redirect("/admin/channels")
    _db(request).update_salon_channels(sid, {}, {"meta_user_token": user_token})
    return _redirect("/admin/channels/meta")


def _meta_pages(request: Request, sid: int) -> list[dict] | None:
    from .oauth import OAuthError

    token = _db(request).get_salon(sid)["secrets"].get("meta_user_token")
    if not token:
        return None
    try:
        return _oauth(request).meta_pages(token)
    except OAuthError as exc:
        flash(request, f"{exc} Свържете Facebook отново.", "error")
        return None


@router.get("/channels/meta", response_class=HTMLResponse)
def meta_pick(request: Request):
    _, sid = ctx(request)
    pages = _meta_pages(request, sid)
    if pages is None:
        return _redirect("/admin/channels")
    return render(request, "meta_pick.html", "channels", pages=pages,
                  current=_db(request).get_salon(sid)["channels"].get("meta_page_id", ""))


@router.post("/channels/meta")
async def meta_choose(request: Request):
    form = await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    pages = _meta_pages(request, sid)
    if pages is None:
        return _redirect("/admin/channels")
    page = next((p for p in pages if p["id"] == str(form.get("page_id", ""))), None)
    if not page or not page["token"]:
        flash(request, "Изберете страница от списъка.", "error")
        return _redirect("/admin/channels/meta")
    for meta_id in filter(None, (page["id"], page["ig_id"])):
        other = db.get_salon_by_meta_id(meta_id)
        if other and other["id"] != sid:
            flash(request, f"„{page['name']}“ вече е свързана с друг салон.", "error")
            return _redirect("/admin/channels/meta")
    db.update_salon_channels(sid, {"meta_page_id": page["id"], "meta_page_name": page["name"],
                                   "meta_ig_id": page["ig_id"], "meta_ig_name": page["ig_name"]},
                             {"meta_page_token": page["token"]})
    db.clear_secrets(sid, "meta_user_token")
    ok, err = _registry(request).sender.subscribe_meta_page(page["id"], page["token"])
    ig = f" и Instagram @{page['ig_name']}" if page["ig_name"] else " (няма свързан Instagram бизнес профил)"
    flash(request, f"Свързани: Facebook „{page['name']}“{ig}." if ok else
          f"Страницата е запазена, но абонаментът не успя: {err}", "ok" if ok else "error")
    return _redirect("/admin/channels")


@router.post("/channels/meta/disconnect")
async def meta_disconnect(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    db = _db(request)
    db.clear_secrets(sid, "meta_page_token", "meta_user_token")
    db.update_salon_channels(sid, {"meta_page_id": "", "meta_page_name": "", "meta_ig_id": "", "meta_ig_name": ""})
    flash(request, "Facebook и Instagram са прекъснати.")
    return _redirect("/admin/channels")


@router.post("/channels/meta-connect")
async def channels_meta_connect(request: Request):
    await form_checked(request)
    _, sid = ctx(request)
    salon = _db(request).get_salon(sid)
    page_id = salon["channels"].get("meta_page_id", "")
    token = salon["secrets"].get("meta_page_token", "")
    if not (page_id and token):
        flash(request, "Първо въведете Facebook Page ID и Page Access Token.", "error")
        return _redirect("/admin/channels")
    ok, err = _registry(request).sender.subscribe_meta_page(page_id, token)
    flash(request, "Facebook и Instagram са свързани. Пишете на страницата, за да проверите." if ok
          else f"Неуспешно свързване: {err}", "ok" if ok else "error")
    return _redirect("/admin/channels")


# --- Profil -----------------------------------------------------------------

@router.get("/profile", response_class=HTMLResponse)
def profile(request: Request):
    ctx(request, need_salon=False)
    return render(request, "profile.html", "profile")


@router.post("/profile")
async def profile_save(request: Request):
    form = await form_checked(request)
    user, _ = ctx(request, need_salon=False)
    db = _db(request)
    from .db import verify_password

    old, new, again = (str(form.get(k, "")) for k in ("old", "new", "again"))
    if not verify_password(old, user["password_hash"]):
        flash(request, "Грешна текуща парола.", "error")
    elif len(new) < 10:
        flash(request, "Новата парола трябва да е поне 10 знака.", "error")
    elif new != again:
        flash(request, "Паролите не съвпадат.", "error")
    else:
        db.set_password(user["id"], new)
        flash(request, "Паролата е сменена.")
    return _redirect("/admin/profile")


# --- Super-Admin ------------------------------------------------------------

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_BG_LATIN = dict(zip("абвгдежзийклмнопрстуфхцчшщъьюяѝ",
                     ["a", "b", "v", "g", "d", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                      "u", "f", "h", "ts", "ch", "sh", "sht", "a", "y", "yu", "ya", "i"]))


def slugify(name: str) -> str:
    """„Студио Белла“ -> „studio-bella“ (offizielle bulgarische Umschrift)."""
    text = "".join(_BG_LATIN.get(ch, ch) for ch in name.lower())
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:40].strip("-") or "salon"


@router.get("/salons", response_class=HTMLResponse)
def salons(request: Request):
    require_superadmin(request)
    db = _db(request)
    rows = []
    for s in db.list_salons():
        owner = db.users_for_salon(s["id"])
        rows.append({**s, "owners": ", ".join(u["email"] for u in owner) or "–"})
    return render(request, "salons.html", "salons", salons=rows, leads=_db(request).leads())


@router.post("/salons")
async def salons_create(request: Request):
    form = await form_checked(request)
    require_superadmin(request)
    db = _db(request)
    name = str(form.get("name", "")).strip()[:80]
    slug = str(form.get("slug", "")).strip().lower()
    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", ""))
    existing = db.get_user_by_email(email) if "@" in email else None
    auto = not slug
    if auto and name:
        base = slugify(name)
        slug, n = base, 2
        while db.get_salon_by_slug(slug):
            slug, n = f"{base[:37]}-{n}", n + 1
    if not name or not SLUG.match(slug) or "@" not in email or (not existing and len(password) < 10):
        flash(request, "Попълнете име, имейл и парола (мин. 10 знака). Краткото име е само с малки латински букви, цифри и тире.", "error")
        return _redirect("/admin/salons")
    if db.get_salon_by_slug(slug):
        flash(request, "Това кратко име вече се използва от друг салон.", "error")
        return _redirect("/admin/salons")
    from .cli import default_salon_settings

    settings = default_salon_settings()
    settings["name"] = name
    settings["address"] = str(form.get("address", "")).strip()[:200]
    settings["phone"] = str(form.get("phone", "")).strip()[:40]
    sid = db.create_salon(slug, name, settings)
    if existing:
        db.add_membership(existing["id"], sid)
        flash(request, f"Салонът „{name}“ е създаден. {email} получи достъп.")
    else:
        db.create_user(email, password, "salon", sid)
        flash(request, f"Салонът „{name}“ е създаден заедно с профил {email}.")
    return _redirect("/admin/salons")


# --- Profile (nur Super-Admin) -------------------------------------------------

def _new_password() -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


def _salon_ids_from(form, db) -> list[int]:
    valid = {s["id"] for s in db.list_salons()}
    out = []
    for v in form.getlist("salon_ids"):
        try:
            if int(v) in valid:
                out.append(int(v))
        except ValueError:
            pass
    return out


@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request):
    require_superadmin(request)
    db = _db(request)
    return render(request, "users.html", "users", users=db.list_users(), salons=db.list_salons(),
                  new_secret=request.session.pop("new_secret", None))


@router.post("/users")
async def users_create(request: Request):
    form = await form_checked(request)
    me = require_superadmin(request)
    db = _db(request)
    email = str(form.get("email", "")).strip().lower()
    name = str(form.get("name", "")).strip()[:80]
    role = "superadmin" if form.get("role") == "superadmin" else "salon"
    salon_ids = _salon_ids_from(form, db)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", email):
        flash(request, "Въведете валиден имейл.", "error")
        return _redirect("/admin/users")
    if db.get_user_by_email(email):
        flash(request, "Профил с този имейл вече съществува.", "error")
        return _redirect("/admin/users")
    if role == "salon" and not salon_ids:
        flash(request, "Изберете поне един салон за този профил.", "error")
        return _redirect("/admin/users")
    password = _new_password()
    db.create_user(email, password, role, name=name, salon_ids=salon_ids if role == "salon" else [])
    request.session["new_secret"] = {"email": email, "password": password}
    flash(request, f"Профилът {email} е създаден.")
    return _redirect("/admin/users")


@router.post("/users/{uid}")
async def users_update(request: Request, uid: int):
    form = await form_checked(request)
    me = require_superadmin(request)
    db = _db(request)
    user = db.get_user(uid)
    if not user:
        raise HTTPException(status_code=404)
    action = str(form.get("action", "save"))
    if action == "reset":
        password = _new_password()
        db.set_password(uid, password)
        db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = ?", (uid,))
        request.session["new_secret"] = {"email": user["email"], "password": password}
        flash(request, f"Нова парола за {user['email']}.")
        return _redirect("/admin/users")
    if action in ("deactivate", "activate"):
        active = action == "activate"
        if not active and uid == me["id"]:
            flash(request, "Не можете да спрете собствения си профил.", "error")
            return _redirect("/admin/users")
        if not active and user["role"] == "superadmin" and db.count_active_superadmins() <= 1:
            flash(request, "Трябва да остане поне един активен главен администратор.", "error")
            return _redirect("/admin/users")
        db.update_user(uid, active=int(active))
        flash(request, f"{user['email']} е {'активиран' if active else 'спрян'}.")
        return _redirect("/admin/users")
    role = "superadmin" if form.get("role") == "superadmin" else "salon"
    salon_ids = _salon_ids_from(form, db)
    if user["role"] == "superadmin" and role != "superadmin" and \
            (uid == me["id"] or db.count_active_superadmins() <= 1):
        flash(request, "Не можете да премахнете правата на този главен администратор.", "error")
        return _redirect("/admin/users")
    if role == "salon" and not salon_ids:
        flash(request, "Изберете поне един салон.", "error")
        return _redirect("/admin/users")
    db.update_user(uid, name=str(form.get("name", "")).strip()[:80], role=role)
    db.set_memberships(uid, salon_ids if role == "salon" else [])
    flash(request, f"Профилът {user['email']} е запазен.")
    return _redirect("/admin/users")


@router.post("/salons/{sid}/active")
async def salons_toggle(request: Request, sid: int):
    form = await form_checked(request)
    require_superadmin(request)
    _db(request).set_salon_active(sid, form.get("active") == "1")
    return _redirect("/admin/salons")


@router.post("/salons/{sid}/enter")
async def salons_enter(request: Request, sid: int):
    await form_checked(request)
    require_superadmin(request)
    if not _db(request).get_salon(sid):
        raise HTTPException(status_code=404)
    request.session["acting_salon"] = sid
    return _redirect("/admin")


@router.post("/salons/leave")
async def salons_leave(request: Request):
    await form_checked(request)
    require_superadmin(request)
    request.session.pop("acting_salon", None)
    return _redirect("/admin/salons")
