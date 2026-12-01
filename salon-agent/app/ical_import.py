"""Fremde Kalender per Link einbinden (iPhone/iCloud „Öffentlicher Kalender“, Google, Outlook).

Der Salon kopiert nur einen Link (webcal://… oder https://…). Die App liest den Kalender alle
paar Minuten und behandelt die Termine als belegt – die Assistentin vergibt diese Zeiten nicht.
Nur lesen, nichts wird in den fremden Kalender geschrieben.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import socket
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from dateutil.rrule import rruleset, rrulestr

from .calendar_service import Event

log = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
TTL_SECONDS = 5 * 60


class ICalError(Exception):
    """Für die Salon-Oberfläche: Meldung auf Bulgarisch."""


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    elif url.lower().startswith("webcals://"):
        url = "https://" + url[10:]
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ICalError("Поставете линка на календара (започва с webcal:// или https://).")
    return url


def _public_host(host: str, resolve: Callable[[str], list[str]]) -> bool:
    try:
        addrs = resolve(host)
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a).is_global for a in addrs)


def _system_resolve(host: str) -> list[str]:
    return list({info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})


def _default_get(url: str):
    import httpx

    with httpx.Client(timeout=8.0, follow_redirects=False, headers={"User-Agent": "SalonAsistent-Calendar/1.0"}) as c:
        with c.stream("GET", url) as r:
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ICalError("Календарът е твърде голям.")
            return r.status_code, r.headers.get("location", ""), body


# --- ICS lesen -------------------------------------------------------------------

def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _split(line: str) -> tuple[str, dict, str]:
    head, _, value = line.partition(":")
    name, *params = head.split(";")
    p = {}
    for item in params:
        k, _, v = item.partition("=")
        p[k.upper()] = v.strip('"')
    return name.upper(), p, value


def _dt(value: str, params: dict, tz: ZoneInfo) -> tuple[datetime, bool]:
    """(Zeitpunkt, ganztägig)"""
    value = value.strip()
    if params.get("VALUE") == "DATE" or (len(value) == 8 and value.isdigit()):
        d = date(int(value[:4]), int(value[4:6]), int(value[6:8]))
        return datetime(d.year, d.month, d.day, tzinfo=tz), True
    naive = datetime.strptime(value.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return naive.replace(tzinfo=ZoneInfo("UTC")), False
    zone = tz
    if params.get("TZID"):
        try:
            zone = ZoneInfo(params["TZID"])
        except Exception:  # noqa: BLE001 – Windows-Namen o. Ä.: Salon-Zeitzone nehmen
            zone = tz
    return naive.replace(tzinfo=zone), False


def _duration(value: str) -> timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip())
    if not m:
        return timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def parse_ics(text: str, tz: ZoneInfo, start: datetime, end: datetime, prefix: str = "ext") -> list[Event]:
    """Termine im Zeitraum [start, end) inkl. Wiederholungen (RRULE/EXDATE/RECURRENCE-ID)."""
    raw: list[dict] = []
    cur: dict | None = None
    depth = 0
    for line in _unfold(text):
        name, params, value = _split(line)
        if name == "BEGIN" and value.upper() == "VEVENT":
            cur, depth = {"exdate": [], "params": {}}, 0
        elif cur is not None and name == "BEGIN":
            depth += 1  # VALARM o. Ä. überspringen
        elif cur is not None and name == "END" and value.upper() != "VEVENT":
            depth -= 1
        elif cur is not None and name == "END":
            raw.append(cur)
            cur = None
        elif cur is not None and depth == 0:
            if name == "EXDATE":
                cur["exdate"] += [(v, params) for v in value.split(",")]
            else:
                cur[name] = value
                cur["params"][name] = params
    # Einzeln geänderte/abgesagte Termine einer Serie (RECURRENCE-ID) ersetzen das Serien-Vorkommen
    overrides: set[tuple[str, datetime]] = set()
    for ev in raw:
        if ev.get("RECURRENCE-ID") and "UID" in ev:
            try:
                overrides.add((ev["UID"], _dt(ev["RECURRENCE-ID"], ev["params"].get("RECURRENCE-ID", {}), tz)[0]))
            except ValueError:
                pass
    events: list[Event] = []
    for ev in raw:
        if "DTSTART" not in ev or ev.get("STATUS", "").upper() == "CANCELLED":
            continue
        try:
            s, all_day = _dt(ev["DTSTART"], ev["params"].get("DTSTART", {}), tz)
            if "DTEND" in ev:
                e, _ = _dt(ev["DTEND"], ev["params"].get("DTEND", {}), tz)
            elif "DURATION" in ev:
                e = s + _duration(ev["DURATION"])
            else:
                e = s + (timedelta(days=1) if all_day else timedelta(0))
        except (ValueError, KeyError):
            continue
        length = max(e - s, timedelta(0))
        transparent = ev.get("TRANSP", "").upper() == "TRANSPARENT"
        uid = ev.get("UID", "")
        summary = ev.get("SUMMARY", "").replace("\\,", ",").replace("\\;", ";").replace("\\n", " ")
        starts = [s]
        if "RRULE" in ev and not ev.get("RECURRENCE-ID"):
            try:
                rs = rruleset()
                rule = re.sub(r"UNTIL=(\d{8})(?=;|$)", r"UNTIL=\1T235959Z", ev["RRULE"])
                rs.rrule(rrulestr(rule, dtstart=s, ignoretz=False))
                for v, p in ev["exdate"]:
                    rs.exdate(_dt(v, p, tz)[0])
                starts = rs.between(start - length - timedelta(days=1), end, inc=True)
            except (ValueError, TypeError) as exc:
                log.info("RRULE ignoriert: %s", exc)
        for occ in starts:
            if "RRULE" in ev and not ev.get("RECURRENCE-ID") and (uid, occ) in overrides:
                continue
            occ_end = occ + length
            if occ_end <= start or occ >= end or length <= timedelta(0):
                continue
            key = hashlib.sha1(f"{uid}|{occ.isoformat()}".encode()).hexdigest()[:12]
            events.append(Event(f"{prefix}-{key}", occ, occ_end, summary or "Зает", "",
                                {"source": "external", "all_day": all_day}, transparent))
    return events


# --- Abruf mit Zwischenspeicher ---------------------------------------------------

class ICalFetcher:
    """Lädt Kalender-Links mit Cache (10 Min.). Bei Fehlern wird der letzte gute Stand genutzt."""

    def __init__(self, http_get: Callable | None = None, resolve: Callable[[str], list[str]] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.http_get = http_get or _default_get
        self.resolve = resolve or _system_resolve
        self.clock = clock
        self._cache: dict[str, tuple[float, str]] = {}
        self.errors: dict[str, str] = {}
        self.synced: dict[str, float] = {}  # letzte erfolgreiche Abfrage (Unix-Zeit) – für die Anzeige
        self._lock = threading.Lock()

    def download(self, url: str) -> str:
        url = normalize_url(url)
        for _ in range(4):
            host = urlsplit(url).hostname or ""
            if not _public_host(host, self.resolve):
                raise ICalError("Този адрес не е позволен.")
            status, location, body = self.http_get(url)
            if status in (301, 302, 303, 307, 308) and location:
                url = normalize_url(urljoin(url, location))
                continue
            if status == 404:
                raise ICalError("Календарът не е намерен – проверете дали е включен „Публичен календар“ и копирайте линка отново.")
            if status != 200:
                raise ICalError(f"Календарът не отговаря (код {status}).")
            text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
            if "BEGIN:VCALENDAR" not in text[:2000].upper():
                raise ICalError("Това не е линк към календар.")
            return text
        raise ICalError("Твърде много пренасочвания.")

    def text(self, url: str, force: bool = False) -> str | None:
        now = self.clock()
        with self._lock:
            hit = self._cache.get(url)
        if hit and not force and now - hit[0] < TTL_SECONDS:
            return hit[1]
        try:
            body = self.download(url)
        except Exception as exc:  # noqa: BLE001
            self.errors[url] = str(exc) if isinstance(exc, ICalError) else "Календарът не отговаря."
            log.warning("Externer Kalender nicht erreichbar: %s", exc.__class__.__name__)
            return hit[1] if hit else None
        with self._lock:
            self._cache[url] = (now, body)
        self.errors.pop(url, None)
        self.synced[url] = time.time()
        return body

    def events(self, url: str, tz: ZoneInfo, start: datetime, end: datetime) -> list[Event]:
        body = self.text(url)
        if not body:
            return []
        prefix = "ext" + hashlib.sha1(url.encode()).hexdigest()[:6]
        return parse_ics(body, tz, start, end, prefix)
