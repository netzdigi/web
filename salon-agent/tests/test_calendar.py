"""Eingebauter Kalender: Termine in der eigenen DB, Bearbeiten im Admin, iCal-Abo für Handy/Outlook."""
import re

import pytest
from fastapi.testclient import TestClient

from app.booking import ical_token, parse_ical_token
from app.calendar_service import DbCalendar
from app.main import create_app
from app.tenants import Registry
from conftest import SECRET, local

PW = "test-passwort-1"


@pytest.fixture
def internal(db, salon_id):
    """Salon ohne Google – nutzt den eingebauten Kalender."""
    db.update_salon_channels(salon_id, {"calendar_id": ""}, {})
    return salon_id


@pytest.fixture
def reg(db, settings, sender, llm, clock, internal):
    return Registry(db, settings, sender, llm, now=clock)


@pytest.fixture
def client(db, settings, sender, llm, clock, internal):
    db.create_user("owner@bella.bg", PW, "salon", internal)
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock)
    with TestClient(app) as c:
        tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"csrf": tok, "email": "owner@bella.bg", "password": PW})
        yield c


def token(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/calendar?start=2026-12-07").text).group(1)


def test_db_calendar_crud_and_salon_isolation(db, salon_id):
    cal, other = DbCalendar(db, salon_id), DbCalendar(db, salon_id + 1)
    eid = cal.create_event(local(2026, 12, 10, 10), local(2026, 12, 10, 11), "Педикюр – Ана", "", private={"staff_id": "s1"})
    assert eid.startswith("db-")
    evs = cal.list_events(local(2026, 12, 10, 0), local(2026, 12, 11, 0))
    assert [e.summary for e in evs] == ["Педикюр – Ана"] and evs[0].private["staff_id"] == "s1"
    assert other.list_events(local(2026, 12, 10, 0), local(2026, 12, 11, 0)) == []
    other.delete_event(eid)  # fremder Salon darf nichts löschen
    assert len(cal.list_events(local(2026, 12, 10, 0), local(2026, 12, 11, 0))) == 1
    cal.update_event(eid, local(2026, 12, 11, 14), local(2026, 12, 11, 15))
    assert cal.list_events(local(2026, 12, 10, 0), local(2026, 12, 11, 0)) == []
    assert cal.list_events(local(2026, 12, 11, 0), local(2026, 12, 12, 0))[0].start == local(2026, 12, 11, 14)
    cal.delete_event(eid)
    assert cal.list_events(local(2026, 12, 1, 0), local(2026, 12, 31, 0)) == []
    assert cal.check()[0] is True


def test_ai_booking_goes_into_builtin_calendar(db, reg, internal):
    tenant = reg.get(internal)
    assert isinstance(tenant.calendar, DbCalendar)
    c = db.get_or_create_customer(internal, "facebook", "u1", "Мария")
    db.update_customer(c["id"], internal, phone="0888 123 456")
    r = tenant.booking.book(db.get_customer(c["id"], internal), tenant.booking.find_service("Педикюр"), local(2026, 12, 10, 15))
    assert r.ok
    evs = DbCalendar(db, internal).list_events(local(2026, 12, 10, 0), local(2026, 12, 11, 0))
    assert len(evs) == 1 and "Мария" in evs[0].summary
    # Slot ist danach belegt
    from datetime import date
    slots = tenant.booking.free_slots(tenant.booking.find_service("Педикюр"), date(2026, 12, 10), date(2026, 12, 10), limit=50, max_per_day=None)
    assert slots and local(2026, 12, 10, 15) not in slots


def test_ical_token_and_feed(db, reg, internal, client):
    tenant = reg.get(internal)
    tenant.booking.block_time(local(2026, 12, 9, 12), local(2026, 12, 9, 13), None, "Обучение")
    assert parse_ical_token(SECRET, ical_token(SECRET, internal, "all")) == (internal, "all")
    assert parse_ical_token(SECRET, ical_token(SECRET, internal, "all")[:-2] + "xx") is None
    link = tenant.booking.ical_link()
    assert link.startswith("https://test.example/ical/") and link.endswith(".ics")
    r = client.get(link.replace("https://test.example", ""))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    assert "BEGIN:VCALENDAR" in r.text and "Обучение" in r.text
    assert client.get("/ical/1-all-falsch.ics").status_code == 404


def test_admin_calendar_new_block_move_remove(db, client, sender, internal):
    page = client.get("/admin/calendar?start=2026-12-07")
    assert page.status_code == 200 and "Вграден календар" in page.text
    t = token(client)
    back = {"csrf": t, "back_start": "2026-12-07", "back_staff": "all"}
    r = client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-09", "time": "10:00",
                                                  "name": "Ана Петрова", "phone": "0888 111 222", "note": "по телефона"},
                    follow_redirects=False)
    assert r.headers["location"] == "/admin/calendar?start=2026-12-07&staff=all"
    page = client.get("/admin/calendar?start=2026-12-07").text
    assert "Ана Петрова" in page and "ev-manual" in page
    b = db.one("SELECT * FROM bookings WHERE salon_id = ?", (internal,))
    assert b["source"] == "manual" and b["status"] == "booked"
    # gleiche Zeit nochmal → Kollision
    client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-09", "time": "10:00",
                                             "name": "Друга"})
    assert db.one("SELECT COUNT(*) n FROM bookings WHERE salon_id = ?", (internal,))["n"] == 1
    # Zeit blockieren
    client.post("/admin/calendar/block", data={**back, "date": "2026-12-09", "from": "13:00", "to": "14:00", "title": "Лекар"})
    assert "Лекар" in client.get("/admin/calendar?start=2026-12-07").text
    # verschieben mit SMS an die Kundin
    sender.sent.clear()
    client.post("/admin/calendar/move", data={**back, "event_id": b["event_id"], "date": "2026-12-10", "time": "11:00", "notify": "1"})
    moved = db.get_booking(b["id"], internal)
    assert moved["start"].startswith("2026-12-10T11:00")
    assert any(m["channel"] == "sms" and m["to"] == "0888 111 222" for m in sender.sent)
    # auf blockierte Zeit verschieben geht nicht
    client.post("/admin/calendar/move", data={**back, "event_id": b["event_id"], "date": "2026-12-09", "time": "13:00"})
    assert db.get_booking(b["id"], internal)["start"].startswith("2026-12-10T11:00")
    # absagen
    client.post("/admin/calendar/remove", data={**back, "event_id": b["event_id"], "reason": "Болна служителка"})
    gone = db.get_booking(b["id"], internal)
    assert gone["status"].startswith("cancelled") and gone["cancel_reason"] == "Болна служителка"
    page = client.get("/admin/calendar?start=2026-12-07").text
    assert "Ана Петрова" not in page
    # Block löschen
    block_id = DbCalendar(db, internal).list_events(local(2026, 12, 9, 0), local(2026, 12, 10, 0))[0].id
    client.post("/admin/calendar/remove", data={**back, "event_id": block_id})
    assert DbCalendar(db, internal).list_events(local(2026, 12, 9, 0), local(2026, 12, 10, 0)) == []


def test_calendar_needs_login_and_csrf(client, db, internal):
    r = client.post("/admin/calendar/block", data={"date": "2026-12-09", "from": "13:00", "to": "14:00"})
    assert r.status_code == 400
    client.post("/admin/logout", data={"csrf": token(client)})
    assert client.get("/admin/calendar", follow_redirects=False).headers["location"] == "/admin/login"


def test_integrations_show_ical_links_and_switch_back(db, client, internal):
    page = client.get("/admin/channels").text
    assert "Вграден календар" in page and "/ical/" in page and "активен" in page
    db.update_salon_channels(internal, {"calendar_id": "x@group.calendar.google.com", "calendar_via": "service"}, {})
    page = client.get("/admin/channels").text
    assert "Използвай вградения календар" in page
    t = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/admin/channels/calendar/internal", data={"csrf": t})
    assert db.get_salon(internal)["channels"]["calendar_id"] == ""


def test_overlapping_events_sit_side_by_side(db, client, internal):
    cal = DbCalendar(db, internal)
    cal.create_event(local(2026, 12, 9, 10), local(2026, 12, 9, 11), "А", "")
    cal.create_event(local(2026, 12, 9, 10, 30), local(2026, 12, 9, 11, 30), "Б", "")
    page = client.get("/admin/calendar?start=2026-12-07").text
    assert page.count("width:calc(50.0% - 6px)") == 2


def test_time_fields_are_24h_selects(client):
    page = client.get("/admin/calendar?start=2026-12-07").text
    assert 'type="time"' not in page
    assert '<select name="time" id="n-time"' in page and "<option>18:30</option>" in page and "PM" not in page
    hours = client.get("/admin/hours").text
    assert 'type="time"' not in hours and '<option value="" selected>няма</option>' in hours


def test_manual_booking_with_email_sends_confirmation(db, client, sender, internal):
    back = {"csrf": token(client), "back_start": "2026-12-07", "back_staff": "all"}
    sender.sent.clear()
    r = client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-09", "time": "16:45",
                                                  "name": "Ива Петрова", "email": " Iva@Abv.bg ", "confirm": "1"})
    assert "Потвърждението е изпратено на iva@abv.bg" in r.text
    mail = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "iva@abv.bg"]
    assert len(mail) == 1 and mail[0]["ics"] and "/cancel/" in mail[0]["html"] and "16:45" in mail[0]["text"]
    c = db.one("SELECT * FROM customers WHERE salon_id = ? AND email = ?", (internal, "iva@abv.bg"))
    assert c["name"] == "Ива Петрова" and c["channel"] == "email"
    b = db.one("SELECT * FROM bookings WHERE salon_id = ? AND customer_id = ?", (internal, c["id"]))
    assert b["source"] == "manual"
    # ohne Häkchen keine Nachricht, falsche Adresse wird abgelehnt
    sender.sent.clear()
    client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-10", "time": "10:00",
                                             "name": "Ана", "email": "ana@abv.bg"})
    assert not [m for m in sender.sent if m["channel"] == "email" and m["to"] == "ana@abv.bg"]
    r = client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-10", "time": "12:00",
                                                 "name": "Бо", "email": "kein-mail"})
    assert "Невалиден имейл" in r.text
    assert 'name="email"' in client.get("/admin/calendar").text


def test_manual_booking_notifies_the_salon(db, client, sender, internal):
    back = {"csrf": token(client), "back_start": "2026-12-07", "back_staff": "all"}
    sender.sent.clear()
    client.post("/admin/calendar/new", data={**back, "service": "Педикюр", "date": "2026-12-09", "time": "11:00",
                                             "name": "Нели", "phone": "0888 555 444"})
    n = db.notifications(internal)[0]
    assert n["kind"] == "booking" and n["title"].startswith("Нов час: Нели") and "от салона" in n["body"]
    assert n["link"] == "/admin/calendar?start=2026-12-07"
    owner = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "owner@salon.test"]
    assert len(owner) == 1 and "Записахте нов час в календара" in owner[0]["html"] and ">ДЕК<" in owner[0]["html"]
