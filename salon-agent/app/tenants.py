"""Mandanten: baut pro Studio Kalender, Versand, Buchung und Agent und verarbeitet eingehende Nachrichten."""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .agent import LLM, SalonAgent
from .booking import BookingService
from .calendar_service import Calendar, DbCalendar, GoogleCalendar, MemoryCalendar
from .config import Settings
from .db import Database, utcnow
from .ical_import import ICalFetcher
from .messaging import Sender

log = logging.getLogger(__name__)

CalendarFactory = Callable[[dict], Calendar]


@dataclass
class Tenant:
    salon: dict
    calendar: Calendar
    booking: BookingService
    agent: SalonAgent

    @property
    def id(self) -> int:
        return self.salon["id"]


class Registry:
    def __init__(self, db: Database, settings: Settings, sender: Sender, llm: LLM | None,
                 calendar_factory: CalendarFactory | None = None,
                 now: Callable[[], datetime] = utcnow):
        self.db = db
        self.settings = settings
        self.sender = sender
        self.llm = llm
        self.now = now
        self.calendar_factory = calendar_factory or self._default_calendar
        self._calendars: dict[tuple[int, str], Calendar] = {}
        self.ical = ICalFetcher()  # eingebundene Kalender-Links (iPhone/iCloud …)
        self.oauth = None  # wird von create_app gesetzt (Gmail-Versand über das Google-Konto des Salons)
        self._lock = threading.Lock()
        # Pro Kundin nur eine KI-Antwort gleichzeitig (Facebook/Instagram schicken manchmal schnell hintereinander)
        self._customer_locks: dict[tuple[int, int], threading.Lock] = {}

    def _default_calendar(self, salon: dict) -> Calendar:
        cal_id = salon["channels"].get("calendar_id", "")
        if self.settings.demo_mode:
            return MemoryCalendar()
        if not cal_id or cal_id == "internal" or cal_id.startswith("internal:"):
            # Eingebauter Kalender (Standard, wenn kein Google verbunden ist)
            return DbCalendar(self.db, salon["id"], cal_id.split(":", 1)[1] if ":" in cal_id else "main")
        refresh = salon["secrets"].get("google_refresh_token")
        if refresh and self.settings.google_client_id:
            return GoogleCalendar.from_refresh_token(refresh, self.settings.google_client_id,
                                                     self.settings.google_client_secret, cal_id)
        return GoogleCalendar(self.settings.google_credentials_file, cal_id)

    def calendar_for(self, salon: dict) -> Calendar:
        key = (salon["id"], salon["channels"].get("calendar_id", ""))
        with self._lock:
            if key not in self._calendars:
                self._calendars[key] = self.calendar_factory(salon)
            return self._calendars[key]

    def reset_calendar(self, salon_id: int) -> None:
        with self._lock:
            for key in [k for k in self._calendars if k[0] == salon_id]:
                del self._calendars[key]

    def get(self, salon_id: int) -> Tenant | None:
        salon = self.db.get_salon(salon_id)
        if not salon:
            return None
        calendar = self.calendar_for(salon)

        def resolve(cal_id: str, _salon=salon) -> Calendar:
            return self.calendar_for({**_salon, "channels": {**_salon["channels"], "calendar_id": cal_id}})

        booking = BookingService(self.db, salon, calendar, self.sender, now=self.now,
                                 base_url=self.settings.base_url, calendar_resolver=resolve,
                                 link_secret=self.settings.app_secret_key,
                                 external=lambda start, end: self.external_events(salon, start, end),
                                 gmail=self.gmail_for(salon))
        agent = SalonAgent(self.db, salon, booking, self.llm)
        return Tenant(salon, calendar, booking, agent)

    def gmail_for(self, salon: dict):
        """E-Mails über das eigene Gmail des Salons, wenn er das Recht „E-Mails senden“ erteilt hat."""
        from .messaging import build_email
        from .oauth import GMAIL_SEND_SCOPE

        refresh = salon["secrets"].get("google_refresh_token")
        if not (self.oauth and refresh and self.oauth.google_ready
                and GMAIL_SEND_SCOPE in salon["channels"].get("google_scopes", "")):
            return None
        address = salon["channels"].get("google_email", "")

        def send(to, subject, text, html=None, ics=None, reply_to=None, from_name=None):
            msg = build_email(address, to, subject, text, html, ics, reply_to, from_name)
            return self.oauth.gmail_send(refresh, msg)
        return send

    def external_events(self, salon: dict, start: datetime, end: datetime) -> list:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(salon["settings"].get("timezone") or "Europe/Sofia")
        out = []
        for link in salon["channels"].get("ext_calendars", []) or []:
            for e in self.ical.events(link["url"], tz, start, end):
                e.private.update(staff_id=link.get("staff_id", ""), label=link.get("label", ""))
                out.append(e)
        return out

    def sync_external_calendars(self) -> int:
        """Läuft alle 5 Min. im Hintergrund: holt alle eingebundenen Kalender neu,
        damit die Assistentin immer den aktuellen Stand hat (und Fehler sichtbar werden)."""
        n = 0
        for salon in self.db.list_salons():
            if not salon["active"]:
                continue
            for link in salon["channels"].get("ext_calendars", []) or []:
                if self.ical.text(link["url"], force=True) is not None:
                    n += 1
        return n

    def _customer_lock(self, salon_id: int, customer_id: int) -> threading.Lock:
        with self._lock:
            return self._customer_locks.setdefault((salon_id, customer_id), threading.Lock())

    # --- eingehende Nachrichten -------------------------------------------
    def handle_inbound(self, salon_id: int, channel: str, channel_user_id: str, text: str,
                       profile_name: str = "") -> str | None:
        """Speichert die Nachricht, antwortet (KI oder Angebot) und verschickt die Antwort.

        Gibt die Antwort zurück oder None, wenn nicht automatisch geantwortet wird.
        """
        tenant = self.get(salon_id)
        if not tenant:
            return None
        text = (text or "").strip()
        if not text:
            return None
        customer = self.db.get_or_create_customer(salon_id, channel, channel_user_id, profile_name)
        self.db.add_message(salon_id, customer["id"], "in", "customer", text)
        customer = self.db.get_customer(customer["id"], salon_id)

        if not tenant.salon["active"] or customer["ai_paused"]:
            return None

        with self._customer_lock(salon_id, customer["id"]):
            reply = tenant.booking.try_accept_offer(customer, text)
            if reply is None:
                reply = tenant.agent.reply(customer)
            if not reply:
                log.warning("Salon %s: keine KI-Antwort für Kundin %s (ANTHROPIC_API_KEY prüfen)", salon_id, customer["id"])
                return None
            self.db.add_message(salon_id, customer["id"], "out", "ai", reply)
            tenant.booking.send_to_customer(self.db.get_customer(customer["id"], salon_id), reply)
            return reply

    def staff_reply(self, salon_id: int, customer_id: int, text: str) -> bool:
        """Antwort des Studios aus dem Admin. Pausiert die KI für diese Kundin."""
        tenant = self.get(salon_id)
        customer = self.db.get_customer(customer_id, salon_id)
        if not tenant or not customer or not text.strip():
            return False
        self.db.add_message(salon_id, customer_id, "out", "staff", text.strip())
        self.db.update_customer(customer_id, salon_id, ai_paused=1)
        return tenant.booking.send_to_customer(customer, text.strip(), kind="staff")

    # --- Folgetermine (läuft alle 5 Minuten) ------------------------------
    def run_due_messages(self) -> dict[str, int]:
        """Läuft alle 5 Min.: Erinnerungen 24 h vorher und Bitten um eine Google-Bewertung."""
        stats: dict[str, int] = {}
        for salon in self.db.list_salons():
            if not salon["active"]:
                continue
            tenant = self.get(salon["id"])
            jobs = [("reminder", tenant.booking.due_reminders, tenant.booking.send_reminder),
                    ("review", tenant.booking.due_reviews, tenant.booking.send_review_request)]
            for name, due, send in jobs:
                try:
                    items = due()
                except Exception:  # noqa: BLE001
                    log.exception("%s: Suche fehlgeschlagen", name)
                    continue
                for b in items:
                    try:
                        ok = send(b)
                    except Exception:  # noqa: BLE001
                        log.exception("%s für Termin %s fehlgeschlagen", name, b["id"])
                        ok = False
                    key = f"{name}_{'sent' if ok else 'failed'}"
                    stats[key] = stats.get(key, 0) + 1
        return stats

    def run_due_followups(self) -> dict[str, int]:
        stats: dict[str, int] = {}
        now = self.now()
        for salon in self.db.list_salons():
            if not salon["active"]:
                continue
            due = self.db.due_followups(salon["id"], now)
            if not due:
                continue
            tenant = self.get(salon["id"])
            for fu in due:
                try:
                    status = tenant.booking.process_followup(fu)
                except Exception:  # noqa: BLE001
                    log.exception("Folgetermin %s fehlgeschlagen", fu["id"])
                    self.db.update_followup(fu["id"], salon["id"], "failed")
                    status = "failed"
                stats[status] = stats.get(status, 0) + 1
        return stats
