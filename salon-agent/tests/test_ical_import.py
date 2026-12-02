"""iPhone/iCloud-Kalender per Link einbinden: belegte Zeiten werden nicht vergeben."""
import json
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.ical_import import ICalError, ICalFetcher, normalize_url, parse_ics
from app.main import create_app
from conftest import TZ, local

ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VTIMEZONE\r
TZID:Europe/Sofia\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:doc-1\r
DTSTART;TZID=Europe/Sofia:20261208T150000\r
DTEND;TZID=Europe/Sofia:20261208T160000\r
SUMMARY:Зъболекар\r
BEGIN:VALARM\r
TRIGGER:-PT15M\r
END:VALARM\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:utc-1\r
DTSTART:20261209T080000Z\r
DURATION:PT30M\r
SUMMARY:Обаждане\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:free-1\r
DTSTART;TZID=Europe/Sofia:20261209T120000\r
DTEND;TZID=Europe/Sofia:20261209T130000\r
TRANSP:TRANSPARENT\r
SUMMARY:Само бележка\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:gone-1\r
DTSTART;TZID=Europe/Sofia:20261210T100000\r
DTEND;TZID=Europe/Sofia:20261210T110000\r
STATUS:CANCELLED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:yoga\r
DTSTART;TZID=Europe/Sofia:20261207T180000\r
DTEND;TZID=Europe/Sofia:20261207T190000\r
RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261231\r
EXDATE;TZID=Europe/Sofia:20261214T180000\r
SUMMARY:Йога\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:yoga\r
RECURRENCE-ID;TZID=Europe/Sofia:20261221T180000\r
DTSTART;TZID=Europe/Sofia:20261221T170000\r
DTEND;TZID=Europe/Sofia:20261221T180000\r
SUMMARY:Йога (по-рано)\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:vac\r
DTSTART;VALUE=DATE:20261224\r
DTEND;VALUE=DATE:20261227\r
SUMMARY:Отпуска\r
END:VEVENT\r
END:VCALENDAR\r
"""

URL = "webcal://p01-caldav.icloud.com/published/2/ABC"


class FakeWeb:
    def __init__(self, body=ICS, status=200):
        self.body, self.status, self.calls = body, status, []

    def __call__(self, url):
        self.calls.append(url)
        if self.status == "redirect" and len(self.calls) == 1:
            return 301, "https://p42-caldav.icloud.com/published/2/ABC", b""
        if self.status == "redirect":
            return 200, "", self.body.encode()
        if isinstance(self.status, Exception):
            raise self.status
        return self.status, "", self.body.encode()


def public(host):
    return ["17.253.1.1"]


def fetcher(web, clock=None):
    return ICalFetcher(web, resolve=public, **({"clock": clock} if clock else {}))


def test_parse_times_repeats_and_all_day():
    evs = parse_ics(ICS, TZ, local(2026, 12, 7, 0), local(2027, 1, 1, 0))
    got = {(e.summary, e.start.astimezone(TZ).strftime("%d %H:%M"), e.end.astimezone(TZ).strftime("%d %H:%M"))
           for e in evs if not e.transparent}
    assert ("Зъболекар", "08 15:00", "08 16:00") in got
    assert ("Обаждане", "09 10:00", "09 10:30") in got  # UTC → Sofia
    yoga = sorted(s for t, s, _ in got if t.startswith("Йога"))
    assert yoga == ["07 18:00", "21 17:00", "28 18:00"]
    assert "14 18:00" not in yoga  # EXDATE
    assert ("Отпуска", "24 00:00", "27 00:00") in got
    assert not any(t == "" for t, *_ in got)
    assert [e for e in evs if e.summary == "Само бележка"][0].transparent
    assert all("gone" not in e.id for e in evs)


def test_yoga_series_exact():
    evs = [e for e in parse_ics(ICS, TZ, local(2026, 12, 1, 0), local(2027, 1, 31, 0)) if e.summary.startswith("Йога")]
    assert sorted(e.start.astimezone(TZ).strftime("%m-%d %H:%M") for e in evs) == [
        "12-07 18:00", "12-21 17:00", "12-28 18:00"]


def test_url_rules_and_private_hosts():
    assert normalize_url(URL) == "https://p01-caldav.icloud.com/published/2/ABC"
    for bad in ("http://x.bg/a.ics", "ftp://x", "file:///etc/passwd", "просто текст"):
        with pytest.raises(ICalError):
            normalize_url(bad)
    f = ICalFetcher(FakeWeb(), resolve=lambda h: ["127.0.0.1"])
    with pytest.raises(ICalError, match="не е позволен"):
        f.download(URL)
    f = ICalFetcher(FakeWeb(), resolve=lambda h: ["10.0.0.5"] if "p42" in h else ["17.0.0.1"])
    web = FakeWeb(status="redirect")
    f.http_get = web
    with pytest.raises(ICalError, match="не е позволен"):  # Umleitung ins interne Netz
        f.download(URL)
    with pytest.raises(ICalError, match="не е намерен"):
        fetcher(FakeWeb(status=404)).download(URL)
    with pytest.raises(ICalError, match="не е линк към календар"):
        fetcher(FakeWeb(body="<html>login</html>")).download(URL)


def test_redirect_cache_and_stale_fallback():
    web, t = FakeWeb(status="redirect"), [0.0]
    f = fetcher(web, clock=lambda: t[0])
    assert "VCALENDAR" in f.text(normalize_url(URL))
    assert web.calls[-1].startswith("https://p42-caldav")
    n = len(web.calls)
    f.text(normalize_url(URL))
    assert len(web.calls) == n  # aus dem Cache
    t[0] += 3600
    web.status = RuntimeError("offline")
    assert "VCALENDAR" in f.text(normalize_url(URL))  # letzter guter Stand
    assert f.errors


@pytest.fixture
def team(db, salon_id):
    st = db.get_salon(salon_id)["settings"]
    st["staff"] = [
        {"id": "ani", "name": "Ани", "services": ["Педикюр"], "days": ["mon", "tue", "wed", "thu", "fri"], "active": True},
        {"id": "pet", "name": "Петя", "services": ["Педикюр"], "days": ["mon", "tue", "wed", "thu", "fri"], "active": True},
    ]
    db.update_salon_settings(salon_id, st)


def link(db, salon_id, staff_id=""):
    db.update_salon_channels(salon_id, {"ext_calendars": [
        {"id": "a1", "url": normalize_url(URL), "staff_id": staff_id, "label": "Моят iPhone"}]})


def test_phone_appointment_blocks_the_assistant(db, registry, salon_id):
    registry.ical = fetcher(FakeWeb())
    link(db, salon_id)
    b = registry.get(salon_id).booking
    ped = b.find_service("Педикюр")
    slots = b.free_slots(ped, date(2026, 12, 8), date(2026, 12, 8), limit=50, max_per_day=None)
    assert local(2026, 12, 8, 15) not in slots and local(2026, 12, 8, 14, 30) not in slots
    assert local(2026, 12, 8, 16) in slots
    c = db.get_or_create_customer(salon_id, "facebook", "x", "Ана")
    db.update_customer(c["id"], salon_id, phone="0888 000 000")
    assert not b.book(db.get_customer(c["id"], salon_id), ped, local(2026, 12, 8, 15, 30)).ok
    assert not b.free_slots(ped, date(2026, 12, 24), date(2026, 12, 24))  # Urlaub ganztägig


def test_staff_calendar_blocks_only_that_person(db, registry, salon_id, team):
    registry.ical = fetcher(FakeWeb())
    link(db, salon_id, "ani")
    b = registry.get(salon_id).booking
    pairs = b.free_slots_staff(b.find_service("Педикюр"), date(2026, 12, 8), date(2026, 12, 8), limit=50, max_per_day=None)
    at_15 = {m["id"] for t, m in pairs if t == local(2026, 12, 8, 15)}
    assert at_15 == {"pet"}


def test_broken_link_never_stops_booking(db, registry, salon_id):
    registry.ical = fetcher(FakeWeb(status=RuntimeError("down")))
    link(db, salon_id)
    b = registry.get(salon_id).booking
    assert b.free_slots(b.find_service("Педикюр"), date(2026, 12, 8), date(2026, 12, 8))


PW = "test-passwort-1"


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("owner@bella.bg", PW, "salon", salon_id)
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
    app.state.registry.ical = fetcher(FakeWeb())
    with TestClient(app) as c:
        tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"csrf": tok, "email": "owner@bella.bg", "password": PW})
        yield c


def csrf(c, url="/admin/channels"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(url).text).group(1)


def test_admin_connects_iphone_calendar(client, db, salon_id):
    page = client.get("/admin/channels").text
    assert "iPhone календар" in page and "Публичен календар" in page
    r = client.post("/admin/channels/ical/add", data={"csrf": csrf(client), "url": "http://evil/x"})
    assert "webcal://" in client.get("/admin/channels").text  # Fehlermeldung zeigt Hinweis
    client.post("/admin/channels/ical/add", data={"csrf": csrf(client), "url": URL, "label": "Моят iPhone"})
    links = db.get_salon(salon_id)["channels"]["ext_calendars"]
    assert len(links) == 1 and links[0]["url"].startswith("https://p01-caldav")
    page = client.get("/admin/channels").text
    assert "Моят iPhone" in page and "за целия салон" in page and "/published/2/ABC" not in page  # Link nicht voll gezeigt
    client.post("/admin/channels/ical/add", data={"csrf": csrf(client), "url": URL})
    assert len(db.get_salon(salon_id)["channels"]["ext_calendars"]) == 1  # doppelt geht nicht
    cal = client.get("/admin/calendar?start=2026-12-07").text
    assert "Зъболекар" in cal and "ev-ext" in cal
    client.post("/admin/channels/ical/remove", data={"csrf": csrf(client), "id": links[0]["id"]})
    assert db.get_salon(salon_id)["channels"]["ext_calendars"] == []


def test_background_sync_refreshes_all_linked_calendars(db, registry, salon_id):
    web = FakeWeb()
    registry.ical = fetcher(web)
    link(db, salon_id)
    assert registry.sync_external_calendars() == 1
    assert registry.sync_external_calendars() == 1
    assert len(web.calls) == 2  # jede Runde holt frisch
    assert registry.ical.synced


def test_iphone_one_tap_subscribe_and_email(client, db, salon_id, sender):
    db.update_salon_channels(salon_id, {"calendar_id": ""}, {})
    page = client.get("/admin/channels").text
    assert 'href="webcal://test.example/ical/' in page and "Добави в iPhone" in page
    sender.sent.clear()
    client.post("/admin/channels/ical/send", data={"csrf": csrf(client), "staff": "all"})
    mail = [m for m in sender.sent if m["channel"] == "email"][0]
    assert mail["to"] == "owner@bella.bg" and "webcal://test.example/ical/" in mail["html"]
    feed = re.search(r'href="webcal://test\.example(/ical/[^"]+)"', page).group(1)
    body = client.get(feed).text
    assert "REFRESH-INTERVAL;VALUE=DURATION:PT5M" in body
