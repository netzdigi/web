import smtplib
from email import message_from_bytes, policy

from app.config import Settings
from app.emails import confirmation_mail, make_ics
from app.messaging import RealSender
from conftest import local, response, text, tool


def test_booking_sends_designed_confirmation_email_with_calendar_file(db, tenant, salon_id, sender):
    c = db.get_or_create_customer(salon_id, "facebook", "u1", "Мария Иванова")
    db.update_customer(c["id"], salon_id, phone="0888 123 456", email="maria@abv.bg")
    c = db.get_customer(c["id"], salon_id)
    tenant.booking.book(c, tenant.booking.find_service("Маникюр с гел лак"), local(2026, 12, 10, 15))
    mail = [m for m in sender.to("email") if m["to"] == "maria@abv.bg"][0]
    assert mail["subject"] == "Потвърждение: Маникюр с гел лак, 10 декември в 15:00 – Студио Белла"
    assert mail["from_name"] == "Студио Белла" and mail["reply_to"] == "owner@salon.test"
    assert "Здравейте, Мария!" in mail["text"] and "15:00 – 16:30" in mail["text"] and "23 €" in mail["text"]
    assert "Часът ви е запазен" in mail["html"] and "четвъртък, 10 декември 2026" in mail["html"]
    assert "calendar.google.com/calendar/render?action=TEMPLATE" in mail["html"] and "20261210T130000Z" in mail["html"]
    assert ">ДЕК<" in mail["html"] and "Откажи часа" in mail["html"]
    assert "DTSTART:20261210T130000Z" in mail["ics"] and "DTEND:20261210T143000Z" in mail["ics"]
    assert "SUMMARY:Маникюр с гел лак – Студио Белла" in mail["ics"] and "TRIGGER:-PT2H" in mail["ics"]


def test_no_email_when_customer_has_none_or_salon_disabled(db, tenant, salon_id, sender):
    c = db.get_or_create_customer(salon_id, "facebook", "u2", "Ана")
    db.update_customer(c["id"], salon_id, phone="0888 000 000")
    tenant.booking.book(db.get_customer(c["id"], salon_id), tenant.booking.find_service("Педикюр"), local(2026, 12, 10, 10))
    assert [m for m in sender.to("email") if m["to"] != "owner@salon.test"] == []
    assert sender.to("sms")  # Bestätigung kommt dann per SMS


def test_html_is_escaped_and_ics_is_valid():
    salon = {"id": 1, "name": "X", "settings": {"name": "Студио <b>", "address": "ул. „А“ 1, София", "phone": "0888"}}
    m = confirmation_mail(salon, {"name": "<script>"}, {"name": "Педикюр", "price": "20 €"},
                          local(2026, 12, 10, 10), local(2026, 12, 10, 11), 7)
    assert "<script>" not in m.html and "&lt;b&gt;" in m.html
    assert "LOCATION:ул. „А“ 1\\, София" in m.ics
    assert all(len(line.encode()) <= 75 for line in m.ics.split("\r\n"))
    long = make_ics("u", local(2026, 12, 10, 10), local(2026, 12, 10, 11), "Я" * 80, "", "")
    assert "\r\n " in long  # lange Zeilen werden gefaltet


def test_real_sender_builds_multipart_with_attachment(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["host"] = host
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def starttls(self):
            pass
        def login(self, u, p):
            pass
        def send_message(self, msg):
            sent["msg"] = message_from_bytes(msg.as_bytes(), policy=policy.default)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    s = Settings(smtp_host="smtp.test", smtp_user="u", smtp_from="Салон Асистент <no-reply@test.bg>")
    ok, err = RealSender(s).send_email("maria@abv.bg", "Тема", "текст", html="<p>html</p>",
                                       ics="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
                                       reply_to="salon@test.bg", from_name="Студио Белла")
    assert ok, err
    msg = sent["msg"]
    assert "Студио Белла" in str(msg["From"]) and "no-reply@test.bg" in str(msg["From"])
    assert str(msg["Reply-To"]) == "salon@test.bg"
    types = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in types and "text/html" in types and "application/ics" in types
    assert "text/calendar" not in types  # keine „Einladung“ – sonst zeigen manche Programme nur Text
    assert msg["Date"] and msg["Message-ID"]
    # HTML ist die bevorzugte Alternative (steht nach dem Text) – Mailprogramme zeigen dann direkt HTML
    alt = [p for p in msg.walk() if p.get_content_type() == "multipart/alternative"][0]
    assert [p.get_content_type() for p in alt.iter_parts()] == ["text/plain", "text/html"]
    att = [p for p in msg.walk() if p.get_content_type() == "application/ics"][0]
    assert att.get_filename() == "chas.ics"


def test_assistant_asks_for_email_and_rejects_invalid(registry, salon_id, llm, sender):
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-10T10:00:00+02:00",
                      name="Ана", phone="0888 000 111", email="ana(at)abv")),
        response(text("Имейлът изглежда непълен – може ли да го проверите?")),
    )
    registry.handle_inbound(salon_id, "facebook", "u3", "10:00, Ана, 0888 000 111, ana(at)abv")
    assert llm.last_tool_results()[0]["is_error"] is True
    assert "имейл" in llm.calls[0]["system"] and "потвърждение с всички детайли" in llm.calls[0]["system"]
    llm.add(
        response(tool("book_appointment", service="Педикюр", start="2026-12-10T10:00:00+02:00",
                      name="Ана", phone="0888 000 111", email="ana@abv.bg")),
        response(text("Готово! Изпратих потвърждение на ana@abv.bg.")),
    )
    registry.handle_inbound(salon_id, "facebook", "u3", "ana@abv.bg")
    assert '"confirmation_email": "ana@abv.bg"' in llm.last_tool_results()[0]["content"]
    assert any(m["to"] == "ana@abv.bg" and "ics" in m for m in sender.to("email"))


def test_moved_and_cancelled_mails_are_designed(db, tenant, salon_id, sender):
    from conftest import local

    c = db.get_or_create_customer(salon_id, "facebook", "mv", "Ана Петрова")
    db.update_customer(c["id"], salon_id, phone="0888 123 456", email="ana@abv.bg")
    c = db.get_customer(c["id"], salon_id)
    r = tenant.booking.book(c, tenant.booking.find_service("Педикюр"), local(2026, 12, 10, 15))
    b = db.get_booking(r.booking_id, salon_id)
    sender.sent.clear()
    assert tenant.booking.move(b["event_id"], local(2026, 12, 11, 11)).ok
    moved = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "ana@abv.bg"][0]
    assert moved["subject"].startswith("Нов час: Педикюр, 11 декември в 11:00")
    assert "Часът ви е преместен" in moved["html"] and "11:00" in moved["html"] and moved["ics"]
    sender.sent.clear()
    assert tenant.booking.cancel(r.booking_id, by="salon", reason="болна служителка").ok
    off = [m for m in sender.sent if m["channel"] == "email" and m["to"] == "ana@abv.bg"][0]
    assert "Часът ви е отказан" in off["html"] and "болна служителка" in off["html"] and "Отказан час" in off["html"]
