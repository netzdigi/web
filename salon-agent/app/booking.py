"""Buchungen, Bestätigungen und Folgetermine für ein Studio."""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote_plus
from typing import Callable
from zoneinfo import ZoneInfo

from .calendar_service import Calendar, busy_intervals
from .db import Database, parse_iso, utcnow
from .emails import (cancelled_mail, confirmation_mail, moved_mail, reminder_mail, review_mail,
                     salon_notification_mail, waitlist_offer_mail)
from .messaging import Sender, normalize_phone_bg
from .slots import (WEEKDAY_KEYS, closed_ranges, find_free_slots, format_dt_bg, is_closed, is_slot_free,
                    within_opening_hours)

log = logging.getLogger(__name__)

# Ein Lock pro Studio: zwei gleichzeitige Buchungen können sich nicht überholen.
_BOOKING_LOCKS: dict[int, threading.Lock] = defaultdict(threading.Lock)


def cancel_token(secret: str, salon_id: int, booking_id: int) -> str:
    sig = hmac.new(secret.encode(), f"cancel:{salon_id}:{booking_id}".encode(), hashlib.sha256).hexdigest()[:20]
    return f"{salon_id}-{booking_id}-{sig}"


def ical_token(secret: str, salon_id: int, staff_id: str = "all") -> str:
    sig = hmac.new(secret.encode(), f"ical:{salon_id}:{staff_id}".encode(), hashlib.sha256).hexdigest()[:20]
    return f"{salon_id}-{staff_id}-{sig}"


def parse_ical_token(secret: str, token: str) -> tuple[int, str] | None:
    try:
        salon_id, staff_id, _ = token.split("-", 2)
        salon_id = int(salon_id)
    except ValueError:
        return None
    return (salon_id, staff_id) if hmac.compare_digest(ical_token(secret, salon_id, staff_id), token) else None


def visit_token(secret: str, salon_id: int, booking_id: int) -> str:
    """Link „Ще дойда“ aus der Erinnerung."""
    sig = hmac.new(secret.encode(), f"visit:{salon_id}:{booking_id}".encode(), hashlib.sha256).hexdigest()[:20]
    return f"{salon_id}-{booking_id}-{sig}"


def parse_visit_token(secret: str, token: str) -> tuple[int, int] | None:
    try:
        salon_id, booking_id, _ = token.split("-", 2)
        salon_id, booking_id = int(salon_id), int(booking_id)
    except ValueError:
        return None
    return (salon_id, booking_id) if hmac.compare_digest(visit_token(secret, salon_id, booking_id), token) else None


def parse_cancel_token(secret: str, token: str) -> tuple[int, int] | None:
    try:
        salon_id, booking_id, _ = token.split("-", 2)
        salon_id, booking_id = int(salon_id), int(booking_id)
    except ValueError:
        return None
    return (salon_id, booking_id) if hmac.compare_digest(cancel_token(secret, salon_id, booking_id), token) else None

OFFER_VALID_DAYS = 7
META_WINDOW = timedelta(hours=24)


@dataclass
class BookingResult:
    ok: bool
    message: str
    booking_id: int | None = None
    start: datetime | None = None
    staff: dict | None = None
    sent: dict = field(default_factory=dict)  # Bestätigungen: Kanal -> zugestellt?


class BookingService:
    def __init__(self, db: Database, salon: dict, calendar: Calendar, sender: Sender,
                 now: Callable[[], datetime] = utcnow, base_url: str = "",
                 calendar_resolver: Callable[[str], Calendar] | None = None, link_secret: str = "",
                 external: Callable[[datetime, datetime], list] | None = None, gmail: Callable | None = None):
        self.db = db
        self.salon = salon
        self.salon_id = salon["id"]
        self.settings = salon["settings"]
        self.channels = salon["channels"]
        self.secrets = salon["secrets"]
        self.calendar = calendar
        self.sender = sender
        self.now = now
        self.base_url = base_url.rstrip("/")
        self.tz = ZoneInfo(self.settings.get("timezone") or "Europe/Sofia")
        self._resolve_calendar = calendar_resolver or (lambda cal_id: self.calendar)
        self.link_secret = link_secret
        # Termine aus eingebundenen Kalendern (iPhone/iCloud-Link …), nur lesen
        self._external = external or (lambda start, end: [])
        self.gmail = gmail  # E-Mails über das Gmail des Salons (sonst über den Plattform-Versand)

    # --- Leistungen ---------------------------------------------------------
    @property
    def services(self) -> list[dict]:
        """Nur aktive Leistungen (ausgeschaltete bietet die Assistentin nicht an)."""
        return [x for x in self.settings.get("services", []) if x.get("active", True)]

    def find_service(self, name: str) -> dict | None:
        needle = (name or "").strip().lower()
        if not needle:
            return None
        for s in self.services:
            if s["name"].lower() == needle:
                return s
        matches = [s for s in self.services if needle in s["name"].lower() or s["name"].lower() in needle]
        return matches[0] if len(matches) == 1 else None

    # --- Team ---------------------------------------------------------------
    @property
    def staff(self) -> list[dict]:
        """Aktive Mitarbeiterinnen. Leer = das Studio arbeitet wie eine Person (wie früher)."""
        return [m for m in self.settings.get("staff", []) or [] if m.get("active", True) and m.get("name")]

    def find_staff(self, name: str) -> dict | None:
        needle = (name or "").strip().lower()
        if not needle:
            return None
        for m in self.staff:
            if m["name"].lower() == needle or needle in m["name"].lower().split():
                return m
        matches = [m for m in self.staff if needle in m["name"].lower()]
        return matches[0] if len(matches) == 1 else None

    def staff_for(self, service: dict, preferred: dict | None = None) -> list[dict | None]:
        """Wer diese Leistung macht. [None] heißt: kein Team eingetragen."""
        team = self.staff
        if not team:
            return [None]
        able = [m for m in team if service["name"] in (m.get("services") or [])]
        if preferred is not None:
            return [m for m in able if m["id"] == preferred["id"]]
        return able

    def staff_calendar(self, member: dict | None) -> Calendar:
        if member and member.get("calendar_id"):
            return self._resolve_calendar(member["calendar_id"])
        return self.calendar

    def _blocks(self, event, member: dict | None) -> bool:
        """Blockiert ein Termin im gemeinsamen Kalender diese Mitarbeiterin?"""
        if member is None:
            return True
        owner = (event.private or {}).get("staff_id")
        if owner:
            return owner == member["id"]
        title = (event.summary or "").lower()
        named = [m for m in self.staff if m["name"].lower() in title]
        return not named or any(m["id"] == member["id"] for m in named)

    def external_events(self, start: datetime, end: datetime, member: dict | None = None) -> list:
        """Eingebundene Kalender: ohne Zuordnung blockieren sie alle, sonst nur diese Mitarbeiterin."""
        try:
            events = self._external(start, end)
        except Exception:  # noqa: BLE001 – ein fremder Kalender darf das Buchen nie verhindern
            log.exception("Externer Kalender")
            return []
        return [e for e in events if member is None or not e.private.get("staff_id")
                or e.private["staff_id"] == member["id"]]

    def _busy(self, start: datetime, end: datetime, member: dict | None = None) -> list[tuple[datetime, datetime]]:
        ext = busy_intervals(self.external_events(start, end, member))
        if member and member.get("calendar_id"):
            return busy_intervals(self.staff_calendar(member).list_events(start, end)) + ext
        events = [e for e in self.calendar.list_events(start, end) if self._blocks(e, member)]
        return busy_intervals(events) + ext

    def _hours_for(self, member: dict | None) -> dict:
        hours = self.settings.get("opening_hours", {})
        if not member or not member.get("days"):
            return hours
        return {k: (v if k in member["days"] else None) for k, v in hours.items()}

    # --- freie Termine ------------------------------------------------------
    def free_slots(self, service: dict, date_from, date_to, time_of_day: str = "any",
                   limit: int = 8, max_per_day: int | None = 4, member: dict | None = None) -> list[datetime]:
        return [t for t, _ in self.free_slots_staff(service, date_from, date_to, time_of_day, limit, max_per_day, member)]

    def free_slots_staff(self, service: dict, date_from, date_to, time_of_day: str = "any",
                         limit: int = 8, max_per_day: int | None = 4,
                         member: dict | None = None) -> list[tuple[datetime, dict | None]]:
        """Freie Startzeiten mit der Mitarbeiterin, die dann frei ist (erste passende in Team-Reihenfolge)."""
        candidates = self.staff_for(service, member)
        by_time: dict[datetime, dict | None] = {}
        for m in candidates:
            for t in self._free_for(service, date_from, date_to, time_of_day, m):
                by_time.setdefault(t, m)
        result: list[tuple[datetime, dict | None]] = []
        per_day: dict = {}
        for t in sorted(by_time):
            if max_per_day is not None and per_day.get(t.date(), 0) >= max_per_day:
                continue
            per_day[t.date()] = per_day.get(t.date(), 0) + 1
            result.append((t, by_time[t]))
            if len(result) >= limit:
                break
        return result

    def _free_for(self, service: dict, date_from, date_to, time_of_day: str, member: dict | None) -> list[datetime]:
        s = self.settings
        range_start = datetime.combine(date_from, datetime.min.time(), self.tz)
        range_end = datetime.combine(date_to, datetime.max.time(), self.tz)
        return find_free_slots(
            busy=self._busy(range_start, range_end, member),
            opening_hours=self._hours_for(member),
            tz=self.tz,
            date_from=date_from,
            date_to=date_to,
            duration_min=int(service["duration"]),
            now=self.now(),
            step_min=int(s.get("slot_step_minutes", 30)),
            min_notice_min=int(s.get("min_notice_minutes", 120)),
            buffer_min=int(s.get("buffer_minutes", 0)),
            max_days_ahead=int(s.get("max_days_ahead", 45)),
            time_of_day=time_of_day,
            limit=200,
            max_per_day=None,
            breaks=s.get("breaks", {}),
            closed=[(a, b) for a, b, _ in closed_ranges(s)],
        )

    # --- Buchen -------------------------------------------------------------
    def book(self, customer: dict, service: dict, start: datetime, source: str = "ai",
             member: dict | None = None) -> BookingResult:
        s = self.settings
        start = start.astimezone(self.tz)
        duration = int(service["duration"])
        end = start + timedelta(minutes=duration)
        now = self.now()
        if start < now + timedelta(minutes=int(s.get("min_notice_minutes", 120))):
            return BookingResult(False, "Часът е твърде скоро или вече е минал.")
        if start > now + timedelta(days=int(s.get("max_days_ahead", 45)) + 1):
            return BookingResult(False, "Не записваме толкова напред във времето.")
        if is_closed(start.date(), [(a, b) for a, b, _ in closed_ranges(s)]):
            return BookingResult(False, "Салонът е затворен на тази дата.")
        if not within_opening_hours(start, duration, s.get("opening_hours", {}), self.tz, s.get("breaks", {})):
            return BookingResult(False, "Часът е извън работното време или в почивката.")

        candidates = self.staff_for(service, member)
        if not candidates:
            who = ", ".join(m["name"] for m in self.staff_for(service)) or "никой в екипа"
            return BookingResult(False, f"Тази услуга се прави от: {who}.")
        buffer = int(s.get("buffer_minutes", 0))
        with _BOOKING_LOCKS[self.salon_id]:
            # Erneut prüfen: zwischen Vorschlag und Zusage kann jemand anderes gebucht haben.
            chosen, found = None, False
            for m in candidates:
                if m is not None and m.get("days") and WEEKDAY_KEYS[start.weekday()] not in m["days"]:
                    continue
                busy = self._busy(start - timedelta(minutes=buffer + 1), end + timedelta(minutes=buffer + 1), m)
                if is_slot_free(start, duration, busy, buffer):
                    chosen, found = m, True
                    break
            if not found:
                return BookingResult(False, "Този час току-що беше зает.")
            summary = f"{service['name']} – {customer.get('name') or 'клиент'}" + (f" ({chosen['name']})" if chosen else "")
            description = "\n".join(filter(None, [
                f"Телефон: {customer.get('phone')}" if customer.get("phone") else "",
                f"Имейл: {customer.get('email')}" if customer.get("email") else "",
                f"Канал: {customer.get('channel')}",
                "Записано от Салон Асистент",
            ]))
            private = {"source": "salon-agent", "customer_id": customer["id"]}
            if chosen:
                private["staff_id"] = chosen["id"]
            event_id = self.staff_calendar(chosen).create_event(start, end, summary, description, private=private)
            booking_id = self.db.add_booking(self.salon_id, customer["id"], service["name"],
                                             start, end, event_id, source, staff=chosen["name"] if chosen else "",
                                             created=now)

        self._schedule_followup(customer["id"], booking_id, end)
        self.send_confirmations(customer, service, start, end, booking_id, staff=chosen["name"] if chosen else "")
        self._notify_salon_new_booking(customer, service, start, end, chosen)
        return BookingResult(True, "Записано", booking_id, start, chosen)

    def _schedule_followup(self, customer_id: int, booking_id: int, end: datetime) -> None:
        s = self.settings
        if not s.get("followup_enabled", True):
            return
        hour = int(s.get("followup_send_hour", 19))
        local_end = end.astimezone(self.tz)
        due = local_end.replace(hour=hour, minute=0, second=0, microsecond=0)
        if due < local_end:
            due += timedelta(days=1)
        self.db.add_followup(self.salon_id, customer_id, booking_id, due)

    # --- Bestätigungen ------------------------------------------------------
    def _salon_line(self) -> str:
        s = self.settings
        parts = [s.get("name", self.salon["name"]), s.get("address", ""),
                 f"тел. {s['phone']}" if s.get("phone") else ""]
        return ", ".join(p for p in parts if p)

    def send_confirmations(self, customer: dict, service: dict, start: datetime, end: datetime,
                           booking_id: int | None = None, staff: str = "") -> dict[str, bool]:
        conf = self.settings.get("confirm_channels", {})
        service_name = service["name"]
        start, end = start.astimezone(self.tz), end.astimezone(self.tz)
        when = format_dt_bg(start, self.tz)
        text = f"Потвърждение: {service_name}, {when}. {self._salon_line()}"
        short = f"Записан час: {when}, {service_name}. {self.settings.get('name', '')}".strip()

        sent: dict[str, bool] = {}
        if conf.get("sms", True) and customer.get("phone"):
            sent["sms"] = self._deliver(customer, "sms", "confirmation", customer["phone"], short)
        if conf.get("email", True) and customer.get("email"):
            mail = confirmation_mail(self.salon, customer, service, start, end, booking_id,
                                     cancel_url=self.cancel_link(booking_id) if booking_id else "", staff=staff,
                                     logo_url=self.logo_url)
            sent["email"] = self._deliver(customer, "email", "confirmation", customer["email"], mail.text,
                                          subject=mail.subject, html=mail.html, ics=mail.ics)
        return sent

    def _deliver(self, customer: dict | None, channel: str, kind: str, recipient: str,
                 text: str, subject: str = "", html: str | None = None, ics: str | None = None) -> bool:
        if channel == "meta":
            ok, err = self.sender.send_meta(self.secrets.get("meta_page_token", ""), recipient, text)
        elif channel == "sms":
            sender_name = self.channels.get("sms_sender", "")
            if not sender_name:
                ok, err = False, "няма SMS подател"
            else:
                ok, err = self.sender.send_sms(sender_name, recipient, text)
        elif channel == "email":
            args = dict(to=recipient, subject=subject or self.settings.get("name", ""), text=text, html=html, ics=ics,
                        reply_to=self.channels.get("notify_email") or None,
                        from_name=self.settings.get("name") or self.salon["name"])
            ok, err = self.gmail(**args) if self.gmail else (False, "")
            if not ok:  # ohne Gmail oder wenn Gmail scheitert: Plattform-Versand (SMTP)
                gerr = err
                ok, err = self.sender.send_email(**args)
                if not ok and gerr:
                    err = f"{gerr}; {err}"
        else:
            ok, err = False, f"непознат канал {channel}"
        if not ok and err:
            log.warning("Salon %s: Versand %s/%s fehlgeschlagen: %s", self.salon_id, channel, kind, err[:300])
        self.db.log_delivery(self.salon_id, customer["id"] if customer else None, channel, kind,
                             recipient, ok, err)
        return ok

    def send_to_customer(self, customer: dict, text: str, kind: str = "reply") -> bool:
        """Antwort im Kanal der Kundin (Facebook/Instagram). 'test' = Testchat im Admin, kein Versand."""
        if customer["channel"] in ("facebook", "instagram"):
            return self._deliver(customer, "meta", kind, customer["channel_user_id"], text)
        return True

    def notify_salon(self, kind: str, title: str, rows: list[tuple[str, str]], link: str = "",
                     sms: str = "", *, when: datetime | None = None, end: datetime | None = None,
                     service: str = "", intro: str = "") -> None:
        """Benachrichtigt das Studio.

        - im Admin: immer
        - E-Mail: bei neuem Termin und Absage IMMER (kurze Bestätigung); bei Übergabe je nach Einstellung
        - SMS an die Inhaberin: optional, je nach Einstellung
        kind: 'booking' (neuer Termin), 'cancel' (Absage) oder 'handoff' (Kundin wartet auf Antwort)."""
        ch = self.channels
        body = " · ".join(v for _, v in rows if v)
        self.db.add_notification(self.salon_id, kind, title, body, link)
        wanted = ch.get(f"notify_on_{kind}", True)
        always_email = kind in ("booking", "cancel")
        url = f"{self.base_url}{link}" if link and self.base_url else ""
        button = "Отвори разговора" if kind == "handoff" else "Виж в админ панела"
        if always_email or (wanted and ch.get("notify_email_on", True)):
            text, html = salon_notification_mail(self.settings.get("name") or self.salon["name"], title, rows, url, button,
                                                 kind=kind, when=when, end=end, service=service, intro=intro,
                                                 logo_url=self.logo_url)
            for to in self.owner_emails():
                self._deliver(None, "email", "notification", to, text, subject=title, html=html)
        if wanted and ch.get("notify_phone") and ch.get("notify_sms", False) and sms:
            self._deliver(None, "sms", "notification", ch["notify_phone"], sms)

    def owner_emails(self) -> list[str]:
        """Empfänger der Salon-E-Mails: eingetragene Adresse, sonst die Logins mit Zugriff auf den Salon."""
        if self.channels.get("notify_email"):
            return [self.channels["notify_email"]]
        return [u["email"] for u in self.db.users_for_salon(self.salon_id) if u.get("active", 1)]

    def _notify_salon_new_booking(self, customer: dict | None, service: dict, start: datetime, end: datetime,
                                  member: dict | None = None, by_salon: bool = False, name: str = "") -> None:
        start, end = start.astimezone(self.tz), end.astimezone(self.tz)
        customer = customer or {}
        who = customer.get("name") or name or "Клиентка"
        when = format_dt_bg(start, self.tz)
        channel = ("въведен в панела" if by_salon else
                   {"facebook": "Facebook", "instagram": "Instagram", "web": "онлайн страница"}.get(
                       customer.get("channel", ""), customer.get("channel", "")))
        monday = (start.date() - timedelta(days=start.weekday())).isoformat()
        self.notify_salon(
            "booking", f"Нов час: {who} · {when}",
            [("Услуга", service["name"]), ("Кога", f"{when} – {end:%H:%M}"),
             ("При", member["name"] if member else ""), ("Клиентка", who), ("Телефон", customer.get("phone", "")),
             ("Записан", "от салона" if by_salon else "онлайн от клиентката" if customer.get("channel") == "web"
              else "от асистентката"),
             ("Канал", channel if not by_salon else "")],
            link=f"/admin/calendar?start={monday}" if by_salon or not customer.get("id") else f"/admin/chats/{customer['id']}",
            sms=f"Нов час: {who}, {service['name']}, {when}. Салон Асистент",
            when=start, end=end, service=service["name"],
            intro=("Записахте нов час в календара." if by_salon else
                   "Клиентката се записа сама през онлайн страницата." if customer.get("channel") == "web"
                   else "Асистентката записа нов час."),
        )

    def ical_link(self, staff_id: str = "all") -> str:
        if not (self.base_url and self.link_secret):
            return ""
        return f"{self.base_url}/ical/{ical_token(self.link_secret, self.salon_id, staff_id)}.ics"

    def feed_events(self, staff_id: str = "all") -> list:
        now = self.now()
        start, end = now - timedelta(days=14), now + timedelta(days=120)
        if staff_id == "all":
            return self.calendar.list_events(start, end)
        member = next((m for m in self.staff if m["id"] == staff_id), None)
        if not member:
            return []
        return [e for e in self.staff_calendar(member).list_events(start, end)
                if member.get("calendar_id") or (e.private or {}).get("staff_id") == member["id"]
                or (not (e.private or {}).get("staff_id") and self._blocks(e, member))]

    # --- Aktionen des Salons im Kalender ------------------------------------------
    def salon_create(self, service: dict, start: datetime, member: dict | None, name: str, phone: str = "",
                     note: str = "", email: str = "", confirm: bool = True) -> BookingResult:
        """Termin, den der Salon selbst einträgt (z. B. Anruf am Empfang). Prüft Kollisionen, keine Fristen."""
        start = start.astimezone(self.tz)
        end = start + timedelta(minutes=int(service["duration"]))
        candidates = self.staff_for(service, member)
        if not candidates:
            return BookingResult(False, "Този служител не прави тази услуга.")
        with _BOOKING_LOCKS[self.salon_id]:
            chosen = next((m for m in candidates
                           if is_slot_free(start, int(service["duration"]), self._busy(start, end, m))), "none")
            if chosen == "none":
                return BookingResult(False, "По това време вече има час.")
            title = f"{service['name']} – {name or 'клиент'}" + (f" ({chosen['name']})" if chosen else "")
            private = {"source": "salon"}
            if chosen:
                private["staff_id"] = chosen["id"]
            desc = "\n".join(filter(None, [f"Телефон: {phone}" if phone else "", note, "Въведено от салона"]))
            event_id = self.staff_calendar(chosen).create_event(start, end, title, desc, private=private)
            customer_id = None
            email = (email or "").strip().lower()
            if phone or email:
                key = ("phone", normalize_phone_bg(phone) or phone) if phone else ("email", email)
                c = self.db.get_or_create_customer(self.salon_id, key[0], key[1], name)
                fields = {"phone": phone} if phone else {}
                if email:
                    fields["email"] = email
                if not c.get("name") and name:
                    fields["name"] = name
                self.db.update_customer(c["id"], self.salon_id, **fields)
                customer_id = c["id"]
            booking_id = self.db.add_booking(self.salon_id, customer_id, service["name"], start, end, event_id,
                                             "manual", staff=chosen["name"] if chosen else "", created=self.now())
        self._notify_salon_new_booking(self.db.get_customer(customer_id, self.salon_id) if customer_id else None,
                                       service, start, end, chosen or None, by_salon=True, name=name)
        sent: dict[str, bool] = {}
        if confirm and customer_id:
            # Bestätigung wie bei Buchungen der Assistentin (E-Mail mit Kalenderdatei und Absage-Link, SMS)
            sent = self.send_confirmations(self.db.get_customer(customer_id, self.salon_id), service, start, end,
                                           booking_id, staff=chosen["name"] if chosen else "")
        return BookingResult(True, "Записано", booking_id, start, chosen, sent=sent)

    def block_time(self, start: datetime, end: datetime, member: dict | None, title: str = "") -> str:
        """Blockiert Zeit (Pause, Arzttermin …) – für eine Mitarbeiterin oder alle."""
        label = (title or "Блокирано").strip()[:60] + (f" ({member['name']})" if member else "")
        private = {"source": "block"}
        if member:
            private["staff_id"] = member["id"]
        return self.staff_calendar(member).create_event(start.astimezone(self.tz), end.astimezone(self.tz),
                                                        label, "", private=private)

    def move(self, event_id: str, new_start: datetime, notify: bool = True) -> BookingResult:
        """Verschiebt einen Termin (gleiche Dauer). Prüft Kollisionen bei derselben Mitarbeiterin."""
        events = [e for e in self.calendar.list_events(new_start - timedelta(days=400), new_start + timedelta(days=400))
                  if e.id == event_id]
        b = self.db.booking_by_event(self.salon_id, event_id)
        member = self.find_staff(b["staff"]) if b and b.get("staff") else None
        cal = self.staff_calendar(member)
        if not events and cal is not self.calendar:
            events = [e for e in cal.list_events(new_start - timedelta(days=400), new_start + timedelta(days=400))
                      if e.id == event_id]
        if not events:
            return BookingResult(False, "Не намерих този час.")
        ev = events[0]
        new_start = new_start.astimezone(self.tz)
        new_end = new_start + (ev.end - ev.start)
        if member is None and ev.private.get("staff_id"):
            member = next((m for m in self.staff if m["id"] == ev.private["staff_id"]), None)
        with _BOOKING_LOCKS[self.salon_id]:
            busy = [(e.start, e.end) for e in cal.list_events(new_start - timedelta(hours=12), new_end + timedelta(hours=12))
                    if e.id != event_id and not e.transparent and self._blocks(e, member)]
            busy += busy_intervals(self.external_events(new_start - timedelta(hours=12), new_end + timedelta(hours=12), member))
            if not is_slot_free(new_start, int((new_end - new_start).total_seconds() // 60), busy):
                return BookingResult(False, "По това време вече има час.")
            cal.update_event(event_id, new_start, new_end)
            if b:
                self.db.move_booking(b["id"], self.salon_id, new_start, new_end)
        if b and notify and b["status"] == "booked" and b.get("customer_id"):
            customer = self.db.get_customer(b["customer_id"], self.salon_id)
            if customer:
                when = format_dt_bg(new_start, self.tz)
                name = self.settings.get("name", "")
                if customer.get("phone"):
                    self._deliver(customer, "sms", "moved", customer["phone"], f"Часът ви е преместен: {b['service']}, {when}. {name}")
                if customer.get("email"):
                    mail = moved_mail(self.salon, customer, b["service"], new_start, new_end, self.cancel_link(b["id"]),
                                      logo_url=self.logo_url)
                    self._deliver(customer, "email", "moved", customer["email"], mail.text, subject=mail.subject,
                                  html=mail.html, ics=mail.ics)
        return BookingResult(True, "Преместен", b["id"] if b else None, new_start, member)

    # --- Absagen -------------------------------------------------------------
    @property
    def logo_url(self) -> str:
        from .logo import logo_url

        return logo_url(self.base_url, self.salon)

    def cancel_link(self, booking_id: int) -> str:
        """Persönlicher Absage-Link für die Bestätigungs-E-Mail (ohne Login, signiert)."""
        if not (self.base_url and self.link_secret and booking_id):
            return ""
        return f"{self.base_url}/cancel/{cancel_token(self.link_secret, self.salon_id, booking_id)}"

    def cancel(self, booking_id: int, customer_id: int | None = None, by: str = "customer",
               reason: str = "") -> BookingResult:
        """Sagt einen Termin ab. customer_id: nur eigene Termine (None = Studio darf alles).
        Kundinnen müssen einen Grund angeben."""
        reason = " ".join((reason or "").split())[:300]
        if by == "customer" and not reason:
            return BookingResult(False, "Моля, напишете причина за отказа.")
        b = self.db.get_booking(booking_id, self.salon_id)
        if not b or (customer_id is not None and b["customer_id"] != customer_id):
            return BookingResult(False, "Не намерих такъв час.")
        if b["status"] != "booked":
            return BookingResult(False, "Този час вече е отказан.")
        start = parse_iso(b["start"]).astimezone(self.tz)
        now = self.now()
        if start <= now:
            return BookingResult(False, "Този час вече е минал.")
        notice = int(self.settings.get("cancel_notice_hours", 12))
        if by == "customer" and start - now < timedelta(hours=notice):
            return BookingResult(False, f"Часът може да се откаже онлайн до {notice} ч. преди началото. "
                                        "Свържете се със салона.")
        member = self.find_staff(b.get("staff", "")) if b.get("staff") else None
        if b.get("event_id"):
            try:
                self.staff_calendar(member).delete_event(b["event_id"])
            except Exception:  # noqa: BLE001 – Kalender-Fehler darf die Absage nicht blockieren
                log.exception("Termin %s konnte nicht aus dem Kalender gelöscht werden", b["event_id"])
        self.db.cancel_booking(booking_id, self.salon_id, by, reason)
        customer = self.db.get_customer(b["customer_id"], self.salon_id) if b["customer_id"] else None
        when = format_dt_bg(start, self.tz)
        if customer and by == "customer":
            self._send_cancel_confirmation(customer, b["service"], when, start)
        elif customer and by == "salon":
            name = self.settings.get("name", "")
            phone = self.settings.get("phone", "")
            msg = (f"За съжаление салонът отказа часа ви за {b['service']} на {when}"
                   + (f" ({reason})" if reason else "") + f". Пишете ни или се обадете на {phone} за нов час. {name}")
            if customer.get("phone"):
                self._deliver(customer, "sms", "cancellation", customer["phone"], f"Отказан час: {b['service']}, {when}. {name}")
            if customer.get("email"):
                mail = cancelled_mail(self.salon, customer, b["service"], start, by="salon", reason=reason,
                                      logo_url=self.logo_url)
                self._deliver(customer, "email", "cancellation", customer["email"], mail.text, subject=mail.subject,
                              html=mail.html)
        who = (customer or {}).get("name") or "Клиентка"
        if by == "customer":
            self.notify_salon(
                "cancel", f"Отказан час: {who} · {when}",
                [("Причина", reason), ("Услуга", b["service"]), ("Кога", when), ("При", b.get("staff", "")),
                 ("Клиентка", who), ("Телефон", (customer or {}).get("phone", ""))],
                link=f"/admin/chats/{customer['id']}" if customer else "",
                sms=f"Отказан час: {who}, {b['service']}, {when}. Причина: {reason[:60]}",
            )
        try:
            self.offer_waitlist(start.date())
        except Exception:  # noqa: BLE001 – Warteliste darf die Absage nie blockieren
            log.exception("Warteliste")
        return BookingResult(True, "Отказан", booking_id, start, member)

    def _send_cancel_confirmation(self, customer: dict, service_name: str, when: str, start: datetime) -> None:
        name = self.settings.get("name", "")
        text = f"Часът ви за {service_name} на {when} е отказан. Ще се радваме да ви видим отново! {name}".strip()
        if customer.get("phone"):
            self._deliver(customer, "sms", "cancellation", customer["phone"], f"Отказан час: {service_name}, {when}. {name}")
        if customer.get("email"):
            mail = cancelled_mail(self.salon, customer, service_name, start, by="customer", logo_url=self.logo_url)
            self._deliver(customer, "email", "cancellation", customer["email"], mail.text, subject=mail.subject,
                          html=mail.html)

    # --- Online-Buchungsseite --------------------------------------------------
    def booking_page_url(self) -> str:
        return f"{self.base_url}/b/{self.salon['slug']}" if self.base_url else ""

    def book_online(self, service: dict, start: datetime, member: dict | None, name: str, phone: str,
                    email: str = "") -> BookingResult:
        """Buchung über die öffentliche Seite: Kundin anlegen (Kanal „web“) und normal buchen."""
        key = normalize_phone_bg(phone) or phone or email
        c = self.db.get_or_create_customer(self.salon_id, "web", key, name)
        fields = {"phone": phone} if phone else {}
        if email:
            fields["email"] = email
        if name and not c.get("name"):
            fields["name"] = name
        self.db.update_customer(c["id"], self.salon_id, **fields)
        c = self.db.get_customer(c["id"], self.salon_id)
        if len(self.db.future_bookings(self.salon_id, c["id"], self.now())) >= 3:
            return BookingResult(False, "Вече имате 3 предстоящи часа. Свържете се със салона за още.")
        return self.book(c, service, start, source="online", member=member)

    # --- Erinnerung 24 h vorher ---------------------------------------------------
    def visit_link(self, booking_id: int) -> str:
        if not (self.base_url and self.link_secret):
            return ""
        return f"{self.base_url}/visit/{visit_token(self.link_secret, self.salon_id, booking_id)}"

    def due_reminders(self) -> list[dict]:
        s = self.settings
        if not s.get("reminder_enabled", True):
            return []
        hours = int(s.get("reminder_hours", 24))
        now = self.now()
        out = []
        for b in self.db.bookings_between(self.salon_id, now, now + timedelta(hours=hours + 1)):
            if b.get("reminder_sent_at") or not b.get("customer_id"):
                continue
            start = parse_iso(b["start"])
            created = parse_iso(b["created_at"])
            # nur wenn der Termin im Fenster liegt, nicht gleich beginnt und nicht erst kurzfristig gebucht wurde
            if now + timedelta(hours=1) < start <= now + timedelta(hours=hours) and created <= start - timedelta(hours=hours):
                out.append(b)
        return out

    def send_reminder(self, b: dict) -> bool:
        customer = self.db.get_customer(b["customer_id"], self.salon_id)
        self.db.mark_booking(b["id"], self.salon_id, "reminder_sent_at", at=self.now())
        if not customer:
            return False
        start, end = parse_iso(b["start"]).astimezone(self.tz), parse_iso(b["end"]).astimezone(self.tz)
        sent = False
        if customer.get("email"):
            mail = reminder_mail(self.salon, customer, b["service"], start, end, self.visit_link(b["id"]),
                                 self.cancel_link(b["id"]), b.get("staff", ""), self.logo_url)
            sent |= self._deliver(customer, "email", "reminder", customer["email"], mail.text, subject=mail.subject,
                                  html=mail.html)
        if customer.get("phone") and self.settings.get("reminder_sms", True):
            link = self.visit_link(b["id"])
            sent |= self._deliver(customer, "sms", "reminder", customer["phone"],
                                  f"Напомняне: утре {start:%H:%M} – {b['service']}, {self.settings.get('name', '')}."
                                  + (f" Потвърди: {link}" if link else ""))
        return sent

    def confirm_visit(self, booking_id: int) -> dict | None:
        b = self.db.get_booking(booking_id, self.salon_id)
        if not b or b["status"] != "booked":
            return b
        if not b.get("confirmed_at"):
            self.db.mark_booking(booking_id, self.salon_id, "confirmed_at", at=self.now())
            customer = self.db.get_customer(b["customer_id"], self.salon_id) if b.get("customer_id") else None
            when = format_dt_bg(parse_iso(b["start"]), self.tz)
            self.db.add_notification(self.salon_id, "confirm", f"Ще дойде: {(customer or {}).get('name') or 'клиентка'} · {when}",
                                     b["service"], "/admin/calendar")
        return self.db.get_booking(booking_id, self.salon_id)

    # --- Bitte um Google-Bewertung --------------------------------------------------
    def due_reviews(self) -> list[dict]:
        s = self.settings
        url = (s.get("review_url") or "").strip()
        if not (url and s.get("review_enabled", True)):
            return []
        now = self.now()
        delay = timedelta(hours=int(s.get("review_delay_hours", 2)))
        out, seen = [], set()
        for b in self.db.bookings_between(self.salon_id, now - timedelta(days=2), now):
            if b.get("review_sent_at") or not b.get("customer_id") or b["customer_id"] in seen:
                continue
            if not (parse_iso(b["end"]) + delay <= now <= parse_iso(b["end"]) + timedelta(days=1)):
                continue
            last = parse_iso(self.db.last_review_request(self.salon_id, b["customer_id"]))
            if last and now - last < timedelta(days=90):  # höchstens alle 3 Monate fragen
                continue
            seen.add(b["customer_id"])
            out.append(b)
        return out

    def send_review_request(self, b: dict) -> bool:
        customer = self.db.get_customer(b["customer_id"], self.salon_id)
        self.db.mark_booking(b["id"], self.salon_id, "review_sent_at", at=self.now())
        url = (self.settings.get("review_url") or "").strip()
        if not customer or not url:
            return False
        if customer.get("email"):
            mail = review_mail(self.salon, customer, url, self.logo_url)
            return self._deliver(customer, "email", "review", customer["email"], mail.text, subject=mail.subject,
                                 html=mail.html)
        if customer.get("phone") and self.settings.get("review_sms", False):
            return self._deliver(customer, "sms", "review", customer["phone"],
                                 f"Благодарим за посещението в {self.settings.get('name', '')}! Отзив: {url}")
        return False

    # --- Warteliste -------------------------------------------------------------
    def join_waitlist(self, service: dict, member: dict | None, day, name: str, phone: str, email: str) -> int:
        return self.db.add_waitlist(self.salon_id, service["name"], member["id"] if member else "", day.isoformat(),
                                    name, phone, email)

    def offer_waitlist(self, day) -> int:
        """Nach einer Absage: alle Wartenden für diesen Tag informieren, wenn für ihre Leistung etwas frei ist."""
        n = 0
        for w in self.db.waiting_for_day(self.salon_id, day.isoformat()):
            service = self.find_service(w["service"])
            member = next((m for m in self.staff if m["id"] == w["staff_id"]), None) if w["staff_id"] else None
            if not service:
                continue
            slots = self.free_slots(service, day, day, limit=4, max_per_day=4, member=member)
            if not slots:
                continue
            times = [f"{t.astimezone(self.tz):%H:%M}" for t in slots]
            url = (f"{self.booking_page_url()}?service={quote_plus(service['name'])}&date={day.isoformat()}"
                   + (f"&staff={member['id']}" if member else ""))
            when = datetime(day.year, day.month, day.day, tzinfo=self.tz)
            ok = False
            if w.get("email"):
                mail = waitlist_offer_mail(self.salon, w, when, times, url, self.logo_url)
                ok |= self._deliver(None, "email", "waitlist", w["email"], mail.text, subject=mail.subject, html=mail.html)
            if w.get("phone") and self.channels.get("sms_sender"):
                ok |= self._deliver(None, "sms", "waitlist", w["phone"],
                                    f"Освободи се час за {service['name']} на {day:%d.%m} ({', '.join(times)}). "
                                    f"Запазете: {url} – {self.settings.get('name', '')}")
            if ok:
                self.db.update_waitlist(w["id"], self.salon_id, "offered", slots[0].isoformat())
                n += 1
        return n

    # --- Folgetermine -------------------------------------------------------
    def _offer_channel(self, customer: dict) -> str | None:
        now = self.now()
        last_in = parse_iso(customer.get("last_inbound_at"))
        if customer["channel"] in ("facebook", "instagram") and last_in and now - last_in < META_WINDOW:
            return "meta"
        if customer.get("phone") and normalize_phone_bg(customer["phone"]) and self.channels.get("sms_sender"):
            return "sms"
        if customer.get("email"):
            return "email"
        return None

    def process_followup(self, fu: dict) -> str:
        """Bearbeitet einen fälligen Folgetermin. Gibt den neuen Status zurück."""
        customer = self.db.get_customer(fu["customer_id"], self.salon_id)
        visit = self.db.get_booking(fu["booking_id"], self.salon_id)
        if not customer or not visit or visit["status"] != "booked":
            self.db.update_followup(fu["id"], self.salon_id, "cancelled")
            return "cancelled"
        visit_start = parse_iso(visit["start"]).astimezone(self.tz)
        if self.db.future_bookings(self.salon_id, customer["id"], visit_start):
            self.db.update_followup(fu["id"], self.salon_id, "skipped")
            return "skipped"
        service = self.find_service(visit["service"])
        channel = self._offer_channel(customer)
        if not service or not channel:
            self.db.update_followup(fu["id"], self.salon_id, "skipped")
            return "skipped"

        s = self.settings
        d_from = (visit_start + timedelta(days=int(s.get("followup_days_min", 25)))).date()
        d_to = (visit_start + timedelta(days=int(s.get("followup_days_max", 30)))).date()
        hour = visit_start.hour
        window = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
        # Wenn möglich wieder bei derselben Mitarbeiterin
        same = self._same_staff(visit, service)
        options = self.free_slots(service, d_from, d_to, window, limit=3, max_per_day=1, member=same) if same else []
        if len(options) < 3:
            more = self.free_slots(service, d_from, d_to, window, limit=3, max_per_day=1)
            options += [o for o in more if o not in options][: 3 - len(options)]
        if len(options) < 3:
            extra = self.free_slots(service, d_from, d_to, "any", limit=6, max_per_day=1)
            options += [o for o in extra if o not in options][: 3 - len(options)]
        if not options:
            self.db.update_followup(fu["id"], self.salon_id, "no_slots")
            return "no_slots"

        name = (customer.get("name") or "").split(" ")[0]
        lines = [f"{i}) {format_dt_bg(o, self.tz)}" for i, o in enumerate(options, 1)]
        nums = ", ".join(str(i) for i in range(1, len(options) + 1))
        greeting = f"Здравейте, {name}!" if name else "Здравейте!"
        if channel == "meta":
            how = f"Отговорете с номера ({nums}) и ще ви запишем."
        else:
            how = f"Пишете ни номера ({nums}) в Instagram или Facebook или се обадете на {s.get('phone', '')}."
        text = (f"{greeting} Благодарим ви за посещението в {s.get('name', '')}. "
                f"Да ви запазим ли следващ час за „{service['name']}“?\n" + "\n".join(lines) + f"\n{how}")
        recipient = {"meta": customer["channel_user_id"],
                     "sms": customer.get("phone", ""), "email": customer.get("email", "")}[channel]
        ok = self._deliver(customer, channel, "followup", recipient, text,
                           subject=f"Следващ час – {s.get('name', '')}")
        if not ok:
            self.db.update_followup(fu["id"], self.salon_id, "failed")
            return "failed"
        self.db.update_followup(fu["id"], self.salon_id, "sent",
                                options=[o.isoformat() for o in options], channel=channel)
        if channel == "meta":
            self.db.add_message(self.salon_id, customer["id"], "out", "system", text)
        return "sent"

    def _same_staff(self, visit: dict | None, service: dict) -> dict | None:
        member = self.find_staff((visit or {}).get("staff", "")) if self.staff else None
        return member if member and service["name"] in (member.get("services") or []) else None

    def try_accept_offer(self, customer: dict, text: str) -> str | None:
        """Antwortet die Kundin mit '1', '2' oder '3' auf ein Angebot, wird direkt gebucht.

        Gibt die Antwort an die Kundin zurück oder None, wenn die Nachricht keine Auswahl ist.
        """
        m = re.fullmatch(r"\s*([1-9])[\s.)!]*", text or "")
        if not m:
            return None
        offer = self.db.open_offer(self.salon_id, customer["id"])
        if not offer:
            return None
        sent_at = parse_iso(offer["sent_at"])
        if sent_at and self.now() - sent_at > timedelta(days=OFFER_VALID_DAYS):
            self.db.update_followup(offer["id"], self.salon_id, "expired")
            return None
        idx = int(m.group(1)) - 1
        if idx >= len(offer["options"]):
            return None
        visit = self.db.get_booking(offer["booking_id"], self.salon_id)
        service = self.find_service(visit["service"]) if visit else None
        if not service:
            return None
        start = datetime.fromisoformat(offer["options"][idx])
        same = self._same_staff(visit, service)
        result = self.book(customer, service, start, member=same) if same else None
        if result is None or not result.ok:
            result = self.book(customer, service, start)
        if result.ok:
            self.db.update_followup(offer["id"], self.salon_id, "accepted")
            return (f"Готово! Записахме ви за {service['name']} на {format_dt_bg(start, self.tz)}. "
                    "Изпратихме ви и потвърждение.")
        self.db.update_followup(offer["id"], self.salon_id, "expired")
        return "За съжаление този час вече е зает. Кажете ми кой ден ви е удобен и ще ви предложа други часове."
