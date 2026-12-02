"""Kundinnen sagen Termine selbst ab – im Chat oder per Link aus der Bestätigungs-E-Mail."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.booking import cancel_token, parse_cancel_token
from app.calendar_service import MemoryCalendar
from app.main import create_app
from conftest import SECRET, local, response, text, tool


def booked(db, tenant, salon_id, uid="c1", hour=15, day=10, email="maria@abv.bg"):
    c = db.get_or_create_customer(salon_id, "facebook", uid, "Мария Иванова")
    db.update_customer(c["id"], salon_id, phone="0888 123 456", email=email)
    c = db.get_customer(c["id"], salon_id)
    r = tenant.booking.book(c, tenant.booking.find_service("Педикюр"), local(2026, 12, day, hour))
    assert r.ok
    return c, r


def test_cancel_frees_slot_stops_followup_and_notifies(db, tenant, salon_id, sender):
    c, r = booked(db, tenant, salon_id)
    assert len(tenant.calendar.events) == 1
    sender.sent.clear()
    assert tenant.booking.cancel(r.booking_id, customer_id=c["id"]).message == "Моля, напишете причина за отказа."
    res = tenant.booking.cancel(r.booking_id, customer_id=c["id"], reason="  Разболях се  ")
    assert res.ok and tenant.calendar.events == []
    b = db.get_booking(r.booking_id, salon_id)
    assert b["status"] == "cancelled_customer" and b["cancel_reason"] == "Разболях се"
    assert db.one("SELECT status FROM followups WHERE booking_id = ?", (r.booking_id,))["status"] == "cancelled"
    assert any(m["channel"] == "email" and m["to"] == "maria@abv.bg" and m["subject"].startswith("Отказан час") for m in sender.sent)
    assert any(m["channel"] == "sms" and m["to"] == "0888 123 456" for m in sender.sent)
    n = db.notifications(salon_id)[0]
    assert n["kind"] == "cancel" and n["title"].startswith("Отказан час: Мария Иванова") and "Разболях се" in n["body"]
    owner = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "owner@salon.test"][0]
    assert owner["subject"] == n["title"] and "Причина: Разболях се" in owner["text"]
    assert tenant.booking.book(c, tenant.booking.find_service("Педикюр"), local(2026, 12, 10, 15)).ok  # Zeit wieder frei
    assert not tenant.booking.cancel(r.booking_id, customer_id=c["id"], reason="x").ok  # zweimal geht nicht


def test_cancel_rules_owner_and_notice(db, tenant, salon_id, clock):
    c, r = booked(db, tenant, salon_id)
    other = db.get_or_create_customer(salon_id, "facebook", "x", "Друга")
    assert tenant.booking.cancel(r.booking_id, customer_id=other["id"], reason="x").message == "Не намерих такъв час."
    clock.dt = local(2026, 12, 10, 6)  # 9 Stunden vorher, Frist 12 h
    res = tenant.booking.cancel(r.booking_id, customer_id=c["id"], reason="болна съм")
    assert not res.ok and "до 12 ч." in res.message
    assert tenant.booking.cancel(r.booking_id, by="salon").ok  # das Studio darf immer


def test_assistant_cancels_after_confirmation(db, registry, tenant, salon_id, llm):
    c, r = booked(db, tenant, salon_id)
    llm.add(response(tool("get_my_appointments")), response(text("Имате педикюр в четвъртък в 15:00. Да го откажа ли?")))
    registry.handle_inbound(salon_id, "facebook", "c1", "искам да откажа часа си")
    mine = json.loads(llm.last_tool_results()[0]["content"])
    assert mine[0]["booking_id"] == r.booking_id and mine[0]["when"] == "чт, 10 декември, 15:00"
    system = llm.calls[0]["system"]
    assert "попитай за причината" in system and "cancel_appointment с reason" in system and "до 12 ч." in system
    assert "Отказ, преместване" not in system
    llm.add(response(tool("cancel_appointment", booking_id=r.booking_id, reason="")),
            response(text("Ще ми кажете ли защо отказвате?")))
    registry.handle_inbound(salon_id, "facebook", "c1", "да")
    assert llm.last_tool_results()[0]["is_error"] and "причина" in llm.last_tool_results()[0]["content"]
    llm.add(response(tool("cancel_appointment", booking_id=r.booking_id, reason="заминавам в командировка")),
            response(text("Готово, часът е отказан.")))
    reply = registry.handle_inbound(salon_id, "facebook", "c1", "заминавам в командировка")
    assert reply == "Готово, часът е отказан." and json.loads(llm.last_tool_results()[0]["content"])["cancelled"]
    assert db.get_customer(c["id"], salon_id)["ai_paused"] == 0  # keine Übergabe nötig
    assert db.get_booking(r.booking_id, salon_id)["cancel_reason"] == "заминавам в командировка"


def test_assistant_cannot_cancel_foreign_booking(db, registry, tenant, salon_id, llm):
    _, r = booked(db, tenant, salon_id)
    llm.add(response(tool("cancel_appointment", booking_id=r.booking_id, reason="x")), response(text("Не намерих такъв час.")))
    registry.handle_inbound(salon_id, "facebook", "stranger", "откажи час " + str(r.booking_id))
    assert llm.last_tool_results()[0]["is_error"] and db.get_booking(r.booking_id, salon_id)["status"] == "booked"


def test_tokens_are_signed():
    t = cancel_token(SECRET, 3, 42)
    assert parse_cancel_token(SECRET, t) == (3, 42)
    assert parse_cancel_token(SECRET, t[:-1] + ("0" if t[-1] != "0" else "1")) is None
    assert parse_cancel_token(SECRET, "3-43-" + t.split("-")[2]) is None
    assert parse_cancel_token("другият-ключ-" + "x" * 30, t) is None


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
    with TestClient(app) as c:
        c.app_ = app
        yield c


def test_cancel_link_in_email_and_page(client, db, salon_id, sender):
    tenant = client.app_.state.registry.get(salon_id)
    c, r = booked(db, tenant, salon_id)
    mail = [m for m in sender.to("email") if m["to"] == "maria@abv.bg"][0]
    link = re.search(r'href="(https://test\.example/cancel/[^"]+)"', mail["html"]).group(1)
    assert "Откажи часа" in mail["html"] and link in mail["text"]
    path = link.replace("https://test.example", "")
    page = client.get(path).text
    assert "Да откажем ли часа?" in page and "Педикюр" in page and "чт, 10 декември, 15:00" in page
    assert "Защо отказвате?" in page and 'value="Разболях се"' in page
    r0 = client.post(path, data={})
    assert r0.status_code == 400 and "Моля, изберете или напишете причина" in r0.text
    assert db.get_booking(r.booking_id, salon_id)["status"] == "booked"
    page = client.post(path, data={"reason": "Не мога да дойда в този час", "reason_text": "имам изпит"}).text
    b = db.get_booking(r.booking_id, salon_id)
    assert "Часът е отказан" in page and b["status"] == "cancelled_customer"
    assert b["cancel_reason"] == "Не мога да дойда в този час: имам изпит"
    assert "Часът вече е отказан" in client.get(path).text
    assert client.get("/cancel/1-1-falsch").status_code == 404


def test_cancel_page_other_reason_uses_text(client, db, salon_id):
    tenant = client.app_.state.registry.get(salon_id)
    _, r = booked(db, tenant, salon_id, uid="c9", hour=10)
    path = "/cancel/" + cancel_token(SECRET, salon_id, r.booking_id)
    client.post(path, data={"reason": "Друго", "reason_text": "детето е болно"})
    assert db.get_booking(r.booking_id, salon_id)["cancel_reason"] == "детето е болно"
