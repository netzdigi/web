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
