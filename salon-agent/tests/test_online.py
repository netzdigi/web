"""Online-Buchungsseite, Erinnerung 24 h vorher, Bitte um Google-Bewertung, Warteliste."""
from datetime import timedelta

import pytest

from app.db import iso
from conftest import local
from test_admin import PW, app, client, csrf, login  # noqa: F401  (Fixtures)


def book_json(client, **kw):
    data = {"service": "Педикюр", "staff": "", "name": "Ива Петрова", "phone": "0888 111 222", "email": "iva@abv.bg"}
    data.update(kw)
    return client.post("/b/bella/book", json=data)


def first_slot(client, date="2026-12-09", service="Педикюр"):
    r = client.get("/b/bella/slots", params={"service": service, "date": date})
    assert r.status_code == 200
    return r.json()["slots"]


# --- Buchungsseite ------------------------------------------------------------
def test_booking_page_shows_salon_and_services(client, db, salon_id):
    page = client.get("/b/bella")
    assert page.status_code == 200
    assert "Студио Белла" in page.text and "Педикюр" in page.text and "Запази час" in page.text
    assert client.get("/b/unknown").status_code == 404
    st = db.get_salon(salon_id)["settings"]
    st["online_booking"] = False
    db.update_salon_settings(salon_id, st)
    assert client.get("/b/bella").status_code == 404


def test_online_booking_end_to_end(client, db, sender, salon_id):
    days = client.get("/b/bella/days", params={"service": "Педикюр"}).json()["days"]
    assert "2026-12-09" in days and "2026-12-13" not in days  # Sonntag geschlossen
    slots = first_slot(client)
    assert slots and slots[0]["time"] == "09:00"
    sender.sent.clear()
    r = book_json(client, start=slots[0]["start"])
    assert r.status_code == 200 and r.json()["ok"] and "9 декември" in r.json()["when"] and "/cancel/" in r.json()["cancel_url"]
    b = db.one("SELECT * FROM bookings WHERE salon_id = ? AND source = 'online'", (salon_id,))
    c = db.get_customer(b["customer_id"], salon_id)
    assert c["channel"] == "web" and c["email"] == "iva@abv.bg" and c["phone"] == "0888 111 222"
    assert [m for m in sender.sent if m["channel"] == "email" and m["to"] == "iva@abv.bg"]  # Bestätigung
    n = db.notifications(salon_id)[0]
    assert n["kind"] == "booking" and "онлайн" in n["body"]
    # gleicher Platz ist jetzt weg
    assert slots[0]["start"] not in [s["start"] for s in first_slot(client)]
    assert book_json(client, start=slots[0]["start"], phone="0888 999 000").status_code == 409


def test_online_booking_validation_and_abuse_protection(client, db, salon_id):
    s = first_slot(client)
    assert book_json(client, start=s[0]["start"], phone="").status_code == 400
    assert book_json(client, start=s[0]["start"], email="kein-mail").status_code == 400
    assert book_json(client, start="", ).status_code == 400
    assert book_json(client, start=s[0]["start"], website="spam").json() == {"ok": True, "when": ""}
    assert db.one("SELECT COUNT(*) n FROM bookings WHERE salon_id = ?", (salon_id,))["n"] == 0
    # höchstens 3 offene Termine pro Kundin
    for i in range(3):
        assert book_json(client, start=s[i * 3]["start"]).status_code == 200
    r = book_json(client, start=s[10]["start"])
    assert r.status_code == 409 and "3 предстоящи" in r.json()["error"]


# --- Warteliste -----------------------------------------------------------------
def test_waitlist_join_and_offer_after_cancellation(client, db, sender, salon_id, registry):
    r = client.post("/b/bella/waitlist", json={"service": "Педикюр", "date": "2026-12-09", "name": "Нели",
                                               "phone": "0888 333 444", "email": "neli@abv.bg"})
    assert r.status_code == 200
    w = db.waitlist_upcoming(salon_id, "2026-12-01")
    assert len(w) == 1 and w[0]["status"] == "waiting"
    assert db.notifications(salon_id)[0]["kind"] == "waitlist"
    login(client)
    assert "Лист на чакащите" in client.get("/admin/calendar?start=2026-12-07").text
    # jemand bucht und sagt wieder ab -> Wartende bekommt das Angebot
    t = registry.get(salon_id)
    c = db.get_or_create_customer(salon_id, "facebook", "x1", "Ана")
    res = t.booking.book(db.get_customer(c["id"], salon_id), t.booking.find_service("Педикюр"), local(2026, 12, 9, 15))
    sender.sent.clear()
    assert t.booking.cancel(res.booking_id, by="salon", reason="болна служителка").ok
    offer = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "neli@abv.bg"]
    assert offer and "/b/bella?service=" in offer[0]["html"] and "date=2026-12-09" in offer[0]["html"]
    assert db.waitlist_upcoming(salon_id, "2026-12-01")[0]["status"] == "offered"


# --- Erinnerung 24 h vorher -------------------------------------------------------
def booked(db, registry, salon_id, start, email="maria@abv.bg", uid=None):
    t = registry.get(salon_id)
    c = db.get_or_create_customer(salon_id, "facebook", uid or f"r-{start:%d%H}", "Мария")
    db.update_customer(c["id"], salon_id, email=email, phone="0888 123 456")
    r = t.booking.book(db.get_customer(c["id"], salon_id), t.booking.find_service("Педикюр"), start)
    assert r.ok
    return r.booking_id


def test_reminder_is_sent_once_and_visit_can_be_confirmed(client, db, sender, salon_id, registry, clock):
    bid = booked(db, registry, salon_id, local(2026, 12, 10, 15))
    clock.dt = local(2026, 12, 9, 12)  # 27 h vorher: noch nicht
    sender.sent.clear()
    registry.run_due_messages()
    assert not [m for m in sender.sent if m["to"] == "maria@abv.bg"]
    clock.dt = local(2026, 12, 9, 15, 30)  # 23,5 h vorher
    stats = registry.run_due_messages()
    assert stats.get("reminder_sent") == 1
    mail = [m for m in sender.sent if m["to"] == "maria@abv.bg"][0]
    assert mail["subject"].startswith("Напомняне: утре в 15:00") and "Ще дойда" in mail["html"] and "/visit/" in mail["html"]
    assert any(m["channel"] == "sms" and "Напомняне" in m["text"] for m in sender.sent)
    assert registry.run_due_messages().get("reminder_sent") is None  # nicht doppelt
    link = [part for part in mail["html"].split('"') if "/visit/" in part][0].replace("https://test.example", "")
    page = client.get(link)
    assert page.status_code == 200 and "Очакваме ви" in page.text
    assert db.get_booking(bid, salon_id)["confirmed_at"]
    assert db.notifications(salon_id)[0]["kind"] == "confirm"
    assert client.get("/visit/1-1-falsch").status_code == 404


def test_no_reminder_for_short_notice_booking(db, sender, salon_id, registry, clock):
    clock.dt = local(2026, 12, 9, 9)
    booked(db, registry, salon_id, local(2026, 12, 9, 16))  # erst 7 h vorher gebucht
    sender.sent.clear()
    clock.dt = local(2026, 12, 9, 10)
    assert registry.run_due_messages().get("reminder_sent") is None


# --- Bitte um Google-Bewertung ---------------------------------------------------------
def test_review_request_after_visit(db, sender, salon_id, registry, clock):
    booked(db, registry, salon_id, local(2026, 12, 8, 10), uid="stammkundin")
    clock.dt = local(2026, 12, 8, 14)
    sender.sent.clear()
    registry.run_due_messages()
    assert not [m for m in sender.sent if "отзив" in m.get("text", "")]  # ohne Link: nichts
    st = db.get_salon(salon_id)["settings"]
    st["review_url"] = "https://g.page/r/bella/review"
    db.update_salon_settings(salon_id, st)
    stats = registry.run_due_messages()
    assert stats.get("review_sent") == 1
    mail = [m for m in sender.sent if m["to"] == "maria@abv.bg" and "g.page" in m.get("html", "")][0]
    assert "Как ви се стори" in mail["html"]
    # nächster Besuch kurz danach: keine zweite Bitte (max. alle 3 Monate)
    clock.dt = local(2026, 12, 9, 8)
    booked(db, registry, salon_id, local(2026, 12, 10, 10), uid="stammkundin")  # dieselbe Kundin
    clock.dt = local(2026, 12, 10, 13)
    assert registry.run_due_messages().get("review_sent") is None


# --- Einstellungen im Admin ------------------------------------------------------------
def test_settings_and_integrations_show_online_booking(client, db, salon_id):
    login(client)
    page = client.get("/admin/channels").text
    assert "Онлайн записване" in page and "https://test.example/b/bella" in page
    client.post("/admin/settings", data={"csrf": csrf(client, "/admin/settings"), "name": "Студио Белла",
                                         "online_booking": "1", "reminder_enabled": "1", "reminder_hours": "48",
                                         "review_enabled": "1", "review_url": "https://g.page/r/x/review"})
    st = db.get_salon(salon_id)["settings"]
    assert st["online_booking"] and st["reminder_hours"] == 48 and st["review_url"] == "https://g.page/r/x/review"
    assert st["reminder_sms"] is False
    page = client.post("/admin/settings", data={"csrf": csrf(client, "/admin/settings"), "name": "Студио Белла",
                                                "review_url": "javascript:alert(1)"}).text
    assert "https://" in page and db.get_salon(salon_id)["settings"]["review_url"] == "https://g.page/r/x/review"
