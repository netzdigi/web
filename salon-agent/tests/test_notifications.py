"""Benachrichtigungen an das Studio: im Admin (Glocke/Pop-up), per E-Mail und optional per SMS."""
import re

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.main import create_app
from conftest import local, make_salon, response, text, tool

PW = "test-passwort-1"


def book(db, tenant, salon_id, uid="u1", name="Мария Иванова", hour=15):
    c = db.get_or_create_customer(salon_id, "instagram", uid, name)
    db.update_customer(c["id"], salon_id, phone="0888 123 456", email="maria@abv.bg")
    tenant.booking.book(db.get_customer(c["id"], salon_id), tenant.booking.find_service("Педикюр"),
                        local(2026, 12, 10, hour))
    return c


def test_new_booking_notifies_salon_in_admin_and_by_email(db, tenant, salon_id, sender):
    c = book(db, tenant, salon_id)
    n = db.notifications(salon_id)[0]
    assert n["kind"] == "booking" and n["title"] == "Нов час: Мария Иванова · чт, 10 декември, 15:00"
    assert "Педикюр" in n["body"] and "0888 123 456" in n["body"] and n["link"] == f"/admin/chats/{c['id']}"
    assert "maria@abv.bg" not in n["body"]  # kurze Bestätigung ohne Nebensächliches
    mail = [m for m in sender.to("email") if m["to"] == "owner@salon.test"][0]
    assert mail["subject"] == n["title"] and "Instagram" in mail["text"]
    assert f"https://test.example/admin/chats/{c['id']}" in mail["html"] and "Виж в админ панела" in mail["html"]
    assert not [m for m in sender.to("sms") if m["to"] != "0888 123 456"]  # SMS an Inhaberin ist aus


def test_sms_to_owner_and_preferences(db, tenant, salon_id, sender, registry):
    db.update_salon_channels(salon_id, {"notify_phone": "0899 111 222", "notify_sms": True, "notify_email_on": False})
    t = registry.get(salon_id)
    book(db, t, salon_id)
    assert any(m["to"] == "0899 111 222" and m["text"].startswith("Нов час: Мария Иванова") for m in sender.to("sms"))
    # kurze Bestätigung per E-Mail an den Salon kommt bei neuen Terminen IMMER
    assert [m for m in sender.to("email") if m["to"] == "owner@salon.test"]
    sender.sent.clear()
    db.update_salon_channels(salon_id, {"notify_on_booking": False})
    book(db, registry.get(salon_id), salon_id, uid="u2", name="Ана", hour=10)
    assert not [m for m in sender.sent if m["to"] == "0899 111 222"]  # SMS aus
    assert [m for m in sender.to("email") if m["to"] == "owner@salon.test"]  # E-Mail trotzdem
    assert db.notifications(salon_id)[0]["title"].startswith("Нов час: Ана")


def test_salon_email_falls_back_to_owner_logins(db, registry, salon_id, sender):
    db.update_salon_channels(salon_id, {"notify_email": ""})
    db.create_user("boss@bella.bg", "x" * 12, "salon", salon_ids=[salon_id])
    db.create_user("gone@bella.bg", "x" * 12, "salon", salon_ids=[salon_id])
    db.update_user(db.get_user_by_email("gone@bella.bg")["id"], active=0)
    book(db, registry.get(salon_id), salon_id)
    to = {m["to"] for m in sender.to("email") if m["subject"].startswith("Нов час")}
    assert to == {"boss@bella.bg"}


def test_handoff_email_still_follows_preference(db, registry, salon_id, llm, sender):
    db.update_salon_channels(salon_id, {"notify_email_on": False})
    llm.add(response(tool("handoff_to_human", reason="оплакване")), response(text("Предадох.")))
    registry.handle_inbound(salon_id, "facebook", "h2", "недоволна съм", "Ивана")
    assert not [m for m in sender.to("email") if m["to"] == "owner@salon.test"]


def test_handoff_creates_notification(db, registry, salon_id, llm):
    llm.add(response(tool("handoff_to_human", reason="Иска да отмени час")), response(text("Предадох на салона.")))
    registry.handle_inbound(salon_id, "facebook", "h1", "искам да отменя", "Ивана")
    n = db.notifications(salon_id)[0]
    assert n["kind"] == "handoff" and n["title"] == "Ивана чака вашия отговор" and "Иска да отмени час" in n["body"]


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("owner@bella.bg", PW, "salon", salon_id)
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
    with TestClient(app) as c:
        token = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"csrf": token, "email": "owner@bella.bg", "password": PW})
        yield c


def test_bell_api_and_notifications_page(client, db, tenant, salon_id):
    other = make_salon(db, "lili", "Студио Лили")
    db.add_notification(other, "booking", "Чужд час")
    page = client.get("/admin").text
    assert 'id="bell-n" hidden' in page
    last = int(re.search(r"let last = (\d+);", page).group(1))
    book(db, tenant, salon_id)
    data = client.get(f"/admin/api/notifications?after={last}").json()
    assert data["unread"] == 1 and len(data["items"]) == 1
    assert data["items"][0]["title"].startswith("Нов час: Мария") and data["items"][0]["link"].startswith("/admin/chats/")
    assert 'aria-label="Известия, 1 нови"' in client.get("/admin").text
    page = client.get("/admin/notifications").text
    assert "Нов час: Мария Иванова" in page and "Чужд час" not in page
    assert client.get("/admin/api/notifications?after=0").json()["unread"] == 0  # beim Öffnen gelesen


def test_notification_preferences_are_saved(client, db, salon_id):
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/channels").text).group(1)
    page = client.post("/admin/channels", data={"csrf": token, "notify_prefs": "1", "notify_email": "boss@salon.bg",
                                                "notify_phone": "0899 111 222", "notify_on_booking": "1",
                                                "notify_sms": "1"}).text
    ch = db.get_salon(salon_id)["channels"]
    assert ch["notify_email"] == "boss@salon.bg" and ch["notify_phone"] == "0899 111 222"
    assert ch["notify_on_booking"] is True and ch["notify_on_handoff"] is False
    assert ch["notify_sms"] is True and ch["notify_email_on"] is False
    assert ch["meta_page_id"] == "PAGE1"  # andere Felder unverändert
    page = client.post("/admin/channels", data={"csrf": token, "notify_prefs": "1", "notify_phone": "12"}).text
    assert "Невалиден телефон" in page
