"""Buchungen, Bestätigungen und Folgetermine für ein Studio."""
from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .calendar_service import Calendar, busy_intervals
from .db import Database, parse_iso, utcnow
from .emails import confirmation_mail, salon_notification_mail
from .messaging import Sender, normalize_phone_bg
from .slots import (closed_ranges, find_free_slots, format_dt_bg, is_closed, is_slot_free,
                    within_opening_hours)

log = logging.getLogger(__name__)

# Ein Lock pro Studio: zwei gleichzeitige Buchungen können sich nicht überholen.
_BOOKING_LOCKS: dict[int, threading.Lock] = defaultdict(threading.Lock)

OFFER_VALID_DAYS = 7
META_WINDOW = timedelta(hours=24)


@dataclass
class BookingResult:
    ok: bool
    message: str
    booking_id: int | None = None
    start: datetime | None = None


class BookingService:
    def __init__(self, db: Database, salon: dict, calendar: Calendar, sender: Sender,
                 now: Callable[[], datetime] = utcnow, base_url: str = ""):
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

    # --- freie Termine ------------------------------------------------------
    def _busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        return busy_intervals(self.calendar.list_events(start, end))

    def free_slots(self, service: dict, date_from, date_to, time_of_day: str = "any",
                   limit: int = 8, max_per_day: int | None = 4) -> list[datetime]:
        s = self.settings
        range_start = datetime.combine(date_from, datetime.min.time(), self.tz)
        range_end = datetime.combine(date_to, datetime.max.time(), self.tz)
        return find_free_slots(
            busy=self._busy(range_start, range_end),
            opening_hours=s.get("opening_hours", {}),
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
            limit=limit,
            max_per_day=max_per_day,
            breaks=s.get("breaks", {}),
            closed=[(a, b) for a, b, _ in closed_ranges(s)],
        )

    # --- Buchen -------------------------------------------------------------
    def book(self, customer: dict, service: dict, start: datetime, source: str = "ai") -> BookingResult:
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

        buffer = int(s.get("buffer_minutes", 0))
        with _BOOKING_LOCKS[self.salon_id]:
            # Erneut prüfen: zwischen Vorschlag und Zusage kann jemand anderes gebucht haben.
            busy = self._busy(start - timedelta(minutes=buffer + 1), end + timedelta(minutes=buffer + 1))
            if not is_slot_free(start, duration, busy, buffer):
                return BookingResult(False, "Този час току-що беше зает.")
            summary = f"{service['name']} – {customer.get('name') or 'клиент'}"
            description = "\n".join(filter(None, [
                f"Телефон: {customer.get('phone')}" if customer.get("phone") else "",
                f"Имейл: {customer.get('email')}" if customer.get("email") else "",
                f"Канал: {customer.get('channel')}",
                "Записано от Салон Асистент",
            ]))
            event_id = self.calendar.create_event(
                start, end, summary, description,
                private={"source": "salon-agent", "customer_id": customer["id"]},
            )
            booking_id = self.db.add_booking(self.salon_id, customer["id"], service["name"],
                                             start, end, event_id, source)

        self._schedule_followup(customer["id"], booking_id, end)
        self.send_confirmations(customer, service, start, end, booking_id)
        self._notify_salon_new_booking(customer, service, start, end)
        return BookingResult(True, "Записано", booking_id, start)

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
                           booking_id: int | None = None) -> None:
        conf = self.settings.get("confirm_channels", {})
        service_name = service["name"]
        start, end = start.astimezone(self.tz), end.astimezone(self.tz)
        when = format_dt_bg(start, self.tz)
        text = f"Потвърждение: {service_name}, {when}. {self._salon_line()}"
        short = f"Записан час: {when}, {service_name}. {self.settings.get('name', '')}".strip()

        if conf.get("viber", True) and customer["channel"] == "viber":
            self._deliver(customer, "viber", "confirmation", customer["channel_user_id"], text)
        if conf.get("sms", True) and customer.get("phone"):
            self._deliver(customer, "sms", "confirmation", customer["phone"], short)
        if conf.get("email", True) and customer.get("email"):
            mail = confirmation_mail(self.salon, customer, service, start, end, booking_id)
            self._deliver(customer, "email", "confirmation", customer["email"], mail.text, subject=mail.subject,
                          html=mail.html, ics=mail.ics)

    def _deliver(self, customer: dict | None, channel: str, kind: str, recipient: str,
                 text: str, subject: str = "", html: str | None = None, ics: str | None = None) -> bool:
        if channel == "viber":
            ok, err = self.sender.send_viber(self.secrets.get("viber_token", ""), recipient, text)
        elif channel == "meta":
            ok, err = self.sender.send_meta(self.secrets.get("meta_page_token", ""), recipient, text)
        elif channel == "sms":
            sender_name = self.channels.get("sms_sender", "")
            if not sender_name:
                ok, err = False, "няма SMS подател"
            else:
                ok, err = self.sender.send_sms(sender_name, recipient, text)
        elif channel == "email":
            ok, err = self.sender.send_email(
                recipient, subject or self.settings.get("name", ""), text, html=html, ics=ics,
                reply_to=self.channels.get("notify_email") or None,
                from_name=self.settings.get("name") or self.salon["name"])
        else:
            ok, err = False, f"непознат канал {channel}"
        self.db.log_delivery(self.salon_id, customer["id"] if customer else None, channel, kind,
                             recipient, ok, err)
        return ok

    def send_to_customer(self, customer: dict, text: str, kind: str = "reply") -> bool:
        """Antwort im Kanal der Kundin (Viber/Meta). 'test' = Testchat im Admin, kein Versand."""
        if customer["channel"] == "viber":
            return self._deliver(customer, "viber", kind, customer["channel_user_id"], text)
        if customer["channel"] in ("facebook", "instagram"):
            return self._deliver(customer, "meta", kind, customer["channel_user_id"], text)
        return True

    def notify_salon(self, kind: str, title: str, rows: list[tuple[str, str]], link: str = "",
                     sms: str = "") -> None:
        """Benachrichtigt das Studio: immer im Admin, dazu E-Mail und/oder SMS je nach Einstellung.

        kind: 'booking' (neuer Termin) oder 'handoff' (Kundin wartet auf Antwort)."""
        ch = self.channels
        body = " · ".join(v for _, v in rows if v)
        self.db.add_notification(self.salon_id, kind, title, body, link)
        if not ch.get(f"notify_on_{kind}", True):
            return
        url = f"{self.base_url}{link}" if link and self.base_url else ""
        button = "Отвори разговора" if kind == "handoff" else "Виж в админ панела"
        if ch.get("notify_email") and ch.get("notify_email_on", True):
            text, html = salon_notification_mail(self.settings.get("name") or self.salon["name"], title, rows, url, button)
            self._deliver(None, "email", "notification", ch["notify_email"], text, subject=title, html=html)
        if ch.get("notify_phone") and ch.get("notify_sms", False) and sms:
            self._deliver(None, "sms", "notification", ch["notify_phone"], sms)

    def _notify_salon_new_booking(self, customer: dict, service: dict, start: datetime, end: datetime) -> None:
        start, end = start.astimezone(self.tz), end.astimezone(self.tz)
        who = customer.get("name") or "Клиентка"
        when = format_dt_bg(start, self.tz)
        channel = {"viber": "Viber", "facebook": "Facebook", "instagram": "Instagram"}.get(customer["channel"],
                                                                                         customer["channel"])
        self.notify_salon(
            "booking", f"Нов час: {who} · {when}",
            [("Услуга", service["name"]), ("Кога", f"{when} – {end:%H:%M}"), ("Цена", service.get("price", "")),
             ("Клиентка", who), ("Телефон", customer.get("phone", "")), ("Имейл", customer.get("email", "")),
             ("Канал", channel)],
            link=f"/admin/chats/{customer['id']}",
            sms=f"Нов час: {who}, {service['name']}, {when}. Салон Асистент",
        )

    # --- Folgetermine -------------------------------------------------------
    def _offer_channel(self, customer: dict) -> str | None:
        now = self.now()
        if customer["channel"] == "viber" and self.secrets.get("viber_token"):
            return "viber"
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
        options = self.free_slots(service, d_from, d_to, window, limit=3, max_per_day=1)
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
        if channel in ("viber", "meta"):
            how = f"Отговорете с номера ({nums}) и ще ви запишем."
        else:
            how = f"Пишете ни номера ({nums}) във Viber, Instagram или Facebook или се обадете на {s.get('phone', '')}."
        text = (f"{greeting} Благодарим ви за посещението в {s.get('name', '')}. "
                f"Да ви запазим ли следващ час за „{service['name']}“?\n" + "\n".join(lines) + f"\n{how}")
        recipient = {"viber": customer["channel_user_id"], "meta": customer["channel_user_id"],
                     "sms": customer.get("phone", ""), "email": customer.get("email", "")}[channel]
        ok = self._deliver(customer, channel, "followup", recipient, text,
                           subject=f"Следващ час – {s.get('name', '')}")
        if not ok:
            self.db.update_followup(fu["id"], self.salon_id, "failed")
            return "failed"
        self.db.update_followup(fu["id"], self.salon_id, "sent",
                                options=[o.isoformat() for o in options], channel=channel)
        if channel in ("viber", "meta"):
            self.db.add_message(self.salon_id, customer["id"], "out", "system", text)
        return "sent"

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
        result = self.book(customer, service, start)
        if result.ok:
            self.db.update_followup(offer["id"], self.salon_id, "accepted")
            return (f"Готово! Записахме ви за {service['name']} на {format_dt_bg(start, self.tz)}. "
                    "Изпратихме ви и потвърждение.")
        self.db.update_followup(offer["id"], self.salon_id, "expired")
        return "За съжаление този час вече е зает. Кажете ми кой ден ви е удобен и ще ви предложа други часове."
