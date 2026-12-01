"""Demo-Server mit Beispieldaten. Nichts wird verschickt (RecordingSender, Test-Kalender).

    python -m app.demo   ->  http://localhost:8000/admin
    Studio:      bella@demo.bg / demo-passwort
    Super-Admin: admin@demo.bg / demo-passwort
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .calendar_service import MemoryCalendar
from .cli import load_salon_yaml
from .config import Settings, load_dotenv
from .db import Database, iso, utcnow
from .messaging import RecordingSender

DEMO_PASSWORD = "demo-passwort"


def build_demo(db: Database, calendars: dict[int, MemoryCalendar]) -> None:
    tz = ZoneInfo("Europe/Sofia")
    data = load_salon_yaml()
    bella = db.create_salon("bella", data["name"], data)
    db.update_salon_channels(bella, {"calendar_id": "demo", "notify_email": "bella@demo.bg",
                                     "sms_sender": "StudioBella"})
    db.create_user("bella@demo.bg", DEMO_PASSWORD, "salon", bella)
    db.create_user("admin@demo.bg", DEMO_PASSWORD, "superadmin")

    other = dict(data, name="Студио Лили", address="бул. „Витоша“ 40, София")
    lili = db.create_salon("lili", "Студио Лили", other)
    db.create_user("lili@demo.bg", DEMO_PASSWORD, "salon", lili)

    cal = calendars.setdefault(bella, MemoryCalendar())
    calendars.setdefault(lili, MemoryCalendar())
    today = datetime.now(tz).replace(minute=0, second=0, microsecond=0)

    def at(days: int, hour: int, minute: int = 0) -> datetime:
        return (today + timedelta(days=days)).replace(hour=hour, minute=minute)

    # Von Hand eingetragene Termine
    cal.create_event(at(0, 10), at(0, 11, 30), "Маникюр с гел лак – Елена")
    cal.create_event(at(1, 14), at(1, 15), "Педикюр – Галя")
    cal.create_event(at(2, 9), at(2, 11), "Изграждане с гел – Ани")

    # Kundinnen mit Chats
    maria = db.get_or_create_customer(bella, "viber", "demo-viber-maria", "Мария")
    db.update_customer(maria["id"], bella, phone="0888 123 456")
    for direction, author, text in [
        ("in", "customer", "Здравейте, искам маникюр с гел лак в четвъртък следобед"),
        ("out", "ai", "Здравейте! В четвъртък имаме свободно в 14:00, 15:00 и 16:30. Кой час ви е удобен?"),
        ("in", "customer", "В 15:00. Мария, 0888 123 456"),
        ("out", "ai", "Готово, Мария! Часът ви е запазен и ви изпратих потвърждение по SMS. "
                      "Да ви запазя ли и следващ час след около месец?"),
    ]:
        db.add_message(bella, maria["id"], direction, author, text)
    start = at(3, 15)
    ev = cal.create_event(start, start + timedelta(minutes=90), "Маникюр с гел лак – Мария",
                          private={"source": "salon-agent"})
    booking = db.add_booking(bella, maria["id"], "Маникюр с гел лак", start, start + timedelta(minutes=90), ev)
    db.add_followup(bella, maria["id"], booking, (start + timedelta(hours=4)).replace(hour=19))
    db.log_delivery(bella, maria["id"], "sms", "confirmation", "0888 123 456", True)

    ivana = db.get_or_create_customer(bella, "instagram", "demo-ig-ivana", "Ивана")
    db.add_message(bella, ivana["id"], "in", "customer", "Здравейте, имам час утре в 14:00, може ли да го преместя за събота?")
    db.add_message(bella, ivana["id"], "out", "ai", "Разбирам ви! Предадох молбата ви на колежка от салона – тя ще се свърже с вас съвсем скоро.")
    db.add_handoff(bella, ivana["id"], "Иска да премести час от утре 14:00 за събота")
    db.update_customer(ivana["id"], bella, ai_paused=1)

    petya = db.get_or_create_customer(bella, "facebook", "demo-fb-petya", "Петя")
    db.add_message(bella, petya["id"], "in", "customer", "Колко струва педикюр и имате ли паркинг?")
    db.add_message(bella, petya["id"], "out", "ai", "Педикюрът е 40 лв. Наблизо има платен паркинг (синя зона). Искате ли да ви запиша час?")
    db.execute("UPDATE customers SET last_inbound_at = ? WHERE id = ?", (iso(utcnow() - timedelta(days=2)), petya["id"]))

    # Ein Chat im anderen Studio – darf im Studio Bella nie sichtbar sein
    other_c = db.get_or_create_customer(lili, "viber", "demo-viber-lili", "Клиентка на Лили")
    db.add_message(lili, other_c["id"], "in", "customer", "Здравейте!")


def main() -> None:
    import uvicorn

    from .main import create_app

    load_dotenv()
    settings = Settings.from_env(read_dotenv=False)
    settings.app_secret_key = settings.app_secret_key or "demo-secret-" + "d" * 40
    settings.demo_mode = True
    settings.base_url = "http://localhost:8000"
    settings.secure_cookies = False
    settings.admin_email = settings.admin_password = ""
    db = Database(":memory:", settings.app_secret_key)
    calendars: dict[int, MemoryCalendar] = {}
    build_demo(db, calendars)
    app = create_app(settings, db=db, sender=RecordingSender(),
                     calendar_factory=lambda salon: calendars.setdefault(salon["id"], MemoryCalendar()))
    has_ai = "да" if settings.anthropic_api_key else "не (отговорите са примерни)"
    print("\nДемо: http://localhost:8000/admin")
    print(f"  Салон:       bella@demo.bg / {DEMO_PASSWORD}")
    print(f"  Супер-админ: admin@demo.bg / {DEMO_PASSWORD}")
    print(f"  Истинска KI: {has_ai}\n")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
