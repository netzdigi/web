"""Mehrere Mitarbeiterinnen in einem Salon (Nägel, Friseur, Make-up)."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.main import create_app
from app.tenants import Registry
from conftest import local, response, text, tool

TEAM = [
    {"id": "ani", "name": "Ани", "title": "Маникюристка", "services": ["Маникюр с гел лак", "Класически маникюр"],
     "days": ["mon", "tue", "wed", "thu", "fri"], "calendar_id": "", "active": True},
    {"id": "gerg", "name": "Гергана", "title": "Маникюристка", "services": ["Маникюр с гел лак"],
     "days": ["mon", "tue", "wed", "thu", "fri", "sat"], "calendar_id": "", "active": True},
    {"id": "petya", "name": "Петя", "title": "Педикюр", "services": ["Педикюр"],
     "days": ["tue", "thu"], "calendar_id": "", "active": True},
]


@pytest.fixture
def team(db, salon_id):
    st = db.get_salon(salon_id)["settings"]
    st["staff"] = json.loads(json.dumps(TEAM))
    db.update_salon_settings(salon_id, st)


def cust(db, salon_id, uid):
    c = db.get_or_create_customer(salon_id, "facebook", uid, f"Клиентка {uid}")
    db.update_customer(c["id"], salon_id, phone="0888 000 000")
    return db.get_customer(c["id"], salon_id)


def test_two_staff_can_take_the_same_time_in_parallel(db, registry, salon_id, team):
    t = registry.get(salon_id)
    gel = t.booking.find_service("Маникюр с гел лак")
    r1 = t.booking.book(cust(db, salon_id, "a"), gel, local(2026, 12, 8, 15))
    r2 = t.booking.book(cust(db, salon_id, "b"), gel, local(2026, 12, 8, 15))
    r3 = t.booking.book(cust(db, salon_id, "c"), gel, local(2026, 12, 8, 15))
    assert r1.ok and r2.ok and not r3.ok
    assert {r1.staff["name"], r2.staff["name"]} == {"Ани", "Гергана"}
    events = t.calendar.events
    assert {e.private["staff_id"] for e in events} == {"ani", "gerg"}
    assert any("(Ани)" in e.summary for e in events)
    assert {b["staff"] for b in db.all("SELECT staff FROM bookings")} == {"Ани", "Гергана"}


def test_only_staff_who_do_the_service_and_work_that_day(db, registry, salon_id, team):
    t = registry.get(salon_id)
    ped = t.booking.find_service("Педикюр")
    assert not t.booking.book(cust(db, salon_id, "a"), ped, local(2026, 12, 9, 10)).ok  # Mittwoch: Петя frei
    r = t.booking.book(cust(db, salon_id, "b"), ped, local(2026, 12, 10, 10))  # Donnerstag
    assert r.ok and r.staff["name"] == "Петя"
    slots = t.booking.free_slots_staff(ped, local(2026, 12, 7, 0).date(), local(2026, 12, 13, 0).date(), limit=50, max_per_day=None)
    assert {s.weekday() for s, _ in slots} <= {1, 3} and all(m["name"] == "Петя" for _, m in slots)
    classic = t.booking.find_service("Класически маникюр")
    sat = t.booking.free_slots(classic, local(2026, 12, 12, 0).date(), local(2026, 12, 12, 0).date())
    assert sat == []  # Ани arbeitet samstags nicht


def test_preferred_staff_and_manual_events_in_shared_calendar(db, registry, salon_id, team):
    t = registry.get(salon_id)
    gel = t.booking.find_service("Маникюр с гел лак")
    t.calendar.create_event(local(2026, 12, 8, 10), local(2026, 12, 8, 12), "Гел лак – Мира (Ани)")
    t.calendar.create_event(local(2026, 12, 8, 16), local(2026, 12, 8, 17), "Зъболекар")  # ohne Namen: blockiert alle
    day = local(2026, 12, 8, 0).date()
    ani = [s for s, _ in t.booking.free_slots_staff(gel, day, day, member=t.booking.find_staff("Ани"), limit=50, max_per_day=None)]
    gerg = [s for s, _ in t.booking.free_slots_staff(gel, day, day, member=t.booking.find_staff("Гергана"), limit=50, max_per_day=None)]
    assert local(2026, 12, 8, 10) not in ani and local(2026, 12, 8, 10) in gerg
    assert local(2026, 12, 8, 16) not in ani and local(2026, 12, 8, 16) not in gerg
    r = t.booking.book(cust(db, salon_id, "x"), gel, local(2026, 12, 8, 10), member=t.booking.find_staff("Ани"))
    assert not r.ok


def test_staff_with_own_calendar(db, settings, sender, llm, clock, salon_id, team):
    cals = {}
    st = db.get_salon(salon_id)["settings"]
    st["staff"][2]["calendar_id"] = "petya@cal"
    db.update_salon_settings(salon_id, st)
    reg = Registry(db, settings, sender, llm, now=clock,
                   calendar_factory=lambda s: cals.setdefault(s["channels"].get("calendar_id", ""), MemoryCalendar()))
    t = reg.get(salon_id)
    pcal = t.booking.staff_calendar(t.booking.find_staff("Петя"))
    pcal.create_event(local(2026, 12, 10, 10), local(2026, 12, 10, 11), "Лично")
    ped = t.booking.find_service("Педикюр")
    assert not t.booking.book(cust(db, salon_id, "a"), ped, local(2026, 12, 10, 10)).ok
    assert t.booking.book(cust(db, salon_id, "b"), ped, local(2026, 12, 10, 11)).ok
    assert pcal is cals["petya@cal"] and len(pcal.events) == 2 and cals["test"].events == []


def test_assistant_knows_team_and_books_named_staff(db, registry, salon_id, llm, team):
    llm.add(
        response(tool("find_free_slots", service="Маникюр с гел лак", date_from="2026-12-08", date_to="2026-12-08",
                      time_of_day="afternoon", staff="Гергана")),
        response(text("При Гергана във вторник имаме 12:00, 12:30 и 13:00.")),
    )
    registry.handle_inbound(salon_id, "facebook", "t1", "гел лак при Гергана във вторник следобед")
    system = llm.calls[0]["system"]
    assert "- Ани (Маникюристка): Маникюр с гел лак, Класически маникюр" in system and "при кого е часът" in system
    res = json.loads(llm.last_tool_results()[0]["content"])
    assert {s["staff"] for s in res["slots"]} == {"Гергана"}
    llm.add(
        response(tool("book_appointment", service="Маникюр с гел лак", start=res["slots"][0]["start"], staff="Гергана",
                      name="Ана", phone="0888 111 222", email="")),
        response(text("Готово! Записах ви при Гергана.")),
    )
    registry.handle_inbound(salon_id, "facebook", "t1", "първия. Ана 0888 111 222, без имейл")
    assert '"staff": "Гергана"' in llm.last_tool_results()[0]["content"]
    llm.add(
        response(tool("find_free_slots", service="Педикюр", date_from="2026-12-08", date_to="2026-12-08",
                      time_of_day="any", staff="Ани")),
        response(text("Педикюр прави Петя.")),
    )
    registry.handle_inbound(salon_id, "facebook", "t2", "педикюр при Ани?")
    err = llm.last_tool_results()[0]
    assert err["is_error"] and "Ани не прави „Педикюр“. Прави я: Петя" in err["content"]


def test_followup_prefers_same_staff(db, registry, salon_id, clock, team, sender):
    t = registry.get(salon_id)
    c = cust(db, salon_id, "f1")
    gel = t.booking.find_service("Маникюр с гел лак")
    r = t.booking.book(c, gel, local(2026, 12, 8, 15), member=t.booking.find_staff("Гергана"))
    clock.dt = local(2026, 12, 8, 19, 5)
    registry.run_due_followups()
    reply = registry.handle_inbound(salon_id, "facebook", "f1", "1")
    assert reply.startswith("Готово")
    last = db.all("SELECT staff FROM bookings ORDER BY id DESC LIMIT 1")[0]
    assert r.ok and last["staff"] == "Гергана"


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("owner@bella.bg", "test-passwort-1", "salon", salon_id)
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
    with TestClient(app) as c:
        token = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"csrf": token, "email": "owner@bella.bg", "password": "test-passwort-1"})
        c.csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/team").text).group(1)
        yield c


def test_team_page_saves_and_validates(client, db, salon_id):
    data = {"csrf": client.csrf, "row": ["ani", "new1"],
            "ani_name": "Ани", "ani_title": "Маникюристка", "ani_svc": ["Маникюр с гел лак", "Измислена"],
            "ani_day": ["mon", "xyz"], "ani_cal": "", "ani_active": "1",
            "new1_name": "Петя", "new1_title": "", "new1_svc": ["Педикюр"], "new1_day": ["tue"], "new1_cal": "p@cal",
            "new1_active": "1"}
    page = client.post("/admin/team", data=data).text
    assert "Екипът е запазен: 2 активни" in page
    staff = db.get_salon(salon_id)["settings"]["staff"]
    assert staff[0]["services"] == ["Маникюр с гел лак"] and staff[0]["days"] == ["mon"]
    assert staff[1]["calendar_id"] == "p@cal"
    data["new1_svc"] = []
    page = client.post("/admin/team", data=data).text
    assert "Не е запазено" in page and "Петя: изберете поне една услуга" in page
    assert len(db.get_salon(salon_id)["settings"]["staff"][1]["services"]) == 1
