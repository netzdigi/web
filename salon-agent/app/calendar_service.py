"""Kalender-Anbindung: Google Calendar (Service-Account) und ein Test-Kalender im Speicher."""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass
class Event:
    id: str
    start: datetime
    end: datetime
    summary: str = ""
    description: str = ""
    private: dict = field(default_factory=dict)
    transparent: bool = False  # "frei" markierte Termine blockieren nicht


class Calendar(Protocol):
    def list_events(self, start: datetime, end: datetime) -> list[Event]: ...
    def create_event(self, start: datetime, end: datetime, summary: str, description: str = "",
                     private: dict | None = None) -> str: ...
    def delete_event(self, event_id: str) -> None: ...
    def update_event(self, event_id: str, start: datetime, end: datetime, summary: str | None = None) -> None: ...
    def check(self) -> tuple[bool, str]: ...


def busy_intervals(events: list[Event]) -> list[tuple[datetime, datetime]]:
    return [(e.start, e.end) for e in events if not e.transparent]


class MemoryCalendar:
    """Kalender im Speicher für Demo und Tests."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        with self._lock:
            return sorted(
                (e for e in self.events if e.start < end and start < e.end), key=lambda e: e.start
            )

    def create_event(self, start, end, summary, description="", private=None) -> str:
        with self._lock:
            event_id = f"mem-{next(self._ids)}"
            self.events.append(Event(event_id, start, end, summary, description, dict(private or {})))
            return event_id

    def delete_event(self, event_id: str) -> None:
        with self._lock:
            self.events = [e for e in self.events if e.id != event_id]

    def update_event(self, event_id, start, end, summary=None) -> None:
        with self._lock:
            for e in self.events:
                if e.id == event_id:
                    e.start, e.end = start, end
                    if summary is not None:
                        e.summary = summary

    def check(self) -> tuple[bool, str]:
        return True, "Тестов календар (в паметта)"


class GoogleCalendar:
    """Google Calendar über einen Service-Account. Der Studio-Kalender muss mit dessen E-Mail geteilt sein."""

    SCOPES = ["https://www.googleapis.com/auth/calendar"]

    def __init__(self, credentials_file: str, calendar_id: str, credentials=None):
        from googleapiclient.discovery import build

        if credentials is None:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_file(credentials_file, scopes=self.SCOPES)
            self.service_email = credentials.service_account_email
        else:
            self.service_email = ""
        creds = credentials
        self.calendar_id = calendar_id
        self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self._lock = threading.Lock()  # der Google-Client ist nicht threadsicher

    @classmethod
    def from_refresh_token(cls, refresh_token: str, client_id: str, client_secret: str,
                           calendar_id: str) -> "GoogleCalendar":
        """Kalender über „Mit Google verbinden“ (OAuth) statt über einen Service-Account."""
        from google.oauth2.credentials import Credentials

        creds = Credentials(None, refresh_token=refresh_token, token_uri="https://oauth2.googleapis.com/token",
                            client_id=client_id, client_secret=client_secret)
        return cls("", calendar_id, credentials=creds)

    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        events: list[Event] = []
        page_token = None
        with self._lock:
            while True:
                resp = self._service.events().list(
                    calendarId=self.calendar_id,
                    timeMin=start.isoformat(),
                    timeMax=end.isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                    maxResults=250,
                    pageToken=page_token,
                ).execute()
                for item in resp.get("items", []):
                    if item.get("status") == "cancelled":
                        continue
                    s, e = item["start"], item["end"]
                    if "dateTime" in s:
                        ev_start = datetime.fromisoformat(s["dateTime"])
                        ev_end = datetime.fromisoformat(e["dateTime"])
                    else:  # ganztägig: blockiert den ganzen Tag
                        from zoneinfo import ZoneInfo

                        tz = ZoneInfo(resp.get("timeZone") or "Europe/Sofia")
                        ev_start = datetime.fromisoformat(s["date"]).replace(tzinfo=tz)
                        ev_end = datetime.fromisoformat(e["date"]).replace(tzinfo=tz)
                    events.append(Event(
                        id=item["id"],
                        start=ev_start,
                        end=ev_end,
                        summary=item.get("summary", ""),
                        description=item.get("description", ""),
                        private=item.get("extendedProperties", {}).get("private", {}),
                        transparent=item.get("transparency") == "transparent",
                    ))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        return events

    def create_event(self, start, end, summary, description="", private=None) -> str:
        body = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": end.isoformat()},
            "extendedProperties": {"private": {k: str(v) for k, v in (private or {}).items()}},
        }
        with self._lock:
            created = self._service.events().insert(calendarId=self.calendar_id, body=body).execute()
        return created["id"]

    def delete_event(self, event_id: str) -> None:
        from googleapiclient.errors import HttpError

        try:
            with self._lock:
                self._service.events().delete(calendarId=self.calendar_id, eventId=event_id).execute()
        except HttpError as exc:  # schon gelöscht (404/410) ist in Ordnung
            if getattr(exc.resp, "status", None) not in (404, 410):
                raise

    def update_event(self, event_id, start, end, summary=None) -> None:
        body = {"start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()}}
        if summary is not None:
            body["summary"] = summary
        with self._lock:
            self._service.events().patch(calendarId=self.calendar_id, eventId=event_id, body=body).execute()

    def check(self) -> tuple[bool, str]:
        try:
            with self._lock:
                cal = self._service.calendars().get(calendarId=self.calendar_id).execute()
            return True, f"Връзката работи: „{cal.get('summary', self.calendar_id)}“"
        except Exception as exc:  # noqa: BLE001 – Meldung für die Studio-UI
            if not self.service_email:
                return False, f"Няма достъп до календара ({exc.__class__.__name__}). Свържете Google отново."
            return False, (
                f"Няма достъп до календара ({exc.__class__.__name__}). Споделете го с "
                f"{self.service_email} с право „Извършване на промени в събитията“."
            )


class DbCalendar:
    """Eingebauter Kalender: Termine liegen in der eigenen Datenbank (kein Google nötig)."""

    def __init__(self, db, salon_id: int, cal: str = "main"):
        self.db, self.salon_id, self.cal = db, salon_id, cal

    def _event(self, r: dict) -> Event:
        import json

        return Event(id=f"db-{r['id']}", start=datetime.fromisoformat(r["start"]), end=datetime.fromisoformat(r["end"]),
                     summary=r["summary"], description=r["description"], private=json.loads(r["private"] or "{}"))

    @staticmethod
    def _num(event_id: str) -> int:
        try:
            return int(str(event_id).removeprefix("db-"))
        except ValueError:
            return -1

    def list_events(self, start: datetime, end: datetime) -> list[Event]:
        from datetime import timedelta

        # grob in SQL vorfiltern (gespeicherte Zeiten haben lokale Offsets), genau in Python
        rows = self.db.all("SELECT * FROM events WHERE salon_id = ? AND cal = ? AND start < ? AND end > ? ORDER BY start",
                           (self.salon_id, self.cal, (end + timedelta(days=1)).isoformat(),
                            (start - timedelta(days=1)).isoformat()))
        out = [self._event(r) for r in rows]
        return [e for e in out if e.start < end and start < e.end]

    def create_event(self, start, end, summary, description="", private=None) -> str:
        import json

        cur = self.db.execute(
            "INSERT INTO events (salon_id, cal, start, end, summary, description, private, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.salon_id, self.cal, start.isoformat(), end.isoformat(), summary, description,
             json.dumps({k: str(v) for k, v in (private or {}).items()}, ensure_ascii=False),
             datetime.now().astimezone().isoformat(timespec="seconds")))
        return f"db-{cur.lastrowid}"

    def delete_event(self, event_id: str) -> None:
        self.db.execute("DELETE FROM events WHERE id = ? AND salon_id = ?", (self._num(event_id), self.salon_id))

    def update_event(self, event_id, start, end, summary=None) -> None:
        if summary is None:
            self.db.execute("UPDATE events SET start = ?, end = ? WHERE id = ? AND salon_id = ?",
                            (start.isoformat(), end.isoformat(), self._num(event_id), self.salon_id))
        else:
            self.db.execute("UPDATE events SET start = ?, end = ?, summary = ? WHERE id = ? AND salon_id = ?",
                            (start.isoformat(), end.isoformat(), summary, self._num(event_id), self.salon_id))

    def check(self) -> tuple[bool, str]:
        return True, "Вграденият календар работи."
