import re

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.main import create_app
from conftest import make_salon, response, text

PW = "test-passwort-1"


@pytest.fixture
def app(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("owner@bella.bg", PW, "salon", salon_id)
    db.create_user("root@platform.bg", PW, "superadmin")
    return create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                      calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def csrf(client, url="/admin/login") -> str:
    return re.search(r'name="csrf" value="([^"]+)"', client.get(url).text).group(1)


def login(client, email="owner@bella.bg", pw=PW):
    return client.post("/admin/login", data={"csrf": csrf(client), "email": email, "password": pw},
                       follow_redirects=False)


def test_login_and_overview(client):
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"
    bad = login(client, pw="falsch")
    assert bad.headers["location"] == "/admin/login"
    assert "Грешен имейл" in client.get("/admin/login").text
    ok = login(client)
    assert ok.headers["location"] == "/admin"
    page = client.get("/admin").text
    assert "Табло" in page and "Студио Белла" in page


def test_post_without_csrf_is_rejected(client):
    login(client)
    r = client.post("/admin/settings", data={"name": "X"})
    assert r.status_code == 400


def test_salon_cannot_see_other_salons_chats(client, db):
    other = make_salon(db, "lili", "Студио Лили")
    foreign = db.get_or_create_customer(other, "viber", "x", "Чужда")
    db.add_message(other, foreign["id"], "in", "customer", "тайно")
    login(client)
    assert client.get(f"/admin/chats/{foreign['id']}").status_code == 404
    assert "тайно" not in client.get("/admin/chats").text
    token = csrf(client, "/admin/chats")
    r = client.post(f"/admin/chats/{foreign['id']}/reply", data={"csrf": token, "text": "hi"})
    assert r.status_code == 404


def test_staff_reply_pauses_ai_and_sends(client, db, salon_id, sender):
    c = db.get_or_create_customer(salon_id, "viber", "v1", "Мария")
    db.add_message(salon_id, c["id"], "in", "customer", "Здравейте")
    login(client)
    token = csrf(client, f"/admin/chats/{c['id']}")
    client.post(f"/admin/chats/{c['id']}/reply", data={"csrf": token, "text": "Здравейте, Мария!"})
    assert sender.to("viber")[-1]["text"] == "Здравейте, Мария!"
    assert db.get_customer(c["id"], salon_id)["ai_paused"] == 1
    client.post(f"/admin/chats/{c['id']}/ai", data={"csrf": token, "paused": "0"})
    assert db.get_customer(c["id"], salon_id)["ai_paused"] == 0


def test_settings_save_hours_and_rules(client, db, salon_id):
    login(client)
    token = csrf(client, "/admin/settings")
    data = {"csrf": token, "name": "Белла Студио", "followup_enabled": "1", "confirm_sms": "1"}
    client.post("/admin/settings", data=data)
    s = db.get_salon(salon_id)
    assert s["name"] == "Белла Студио"
    assert s["settings"]["opening_hours"]["mon"] == ["09:00", "19:00"]  # Öffnungszeiten bleiben unverändert
    assert s["settings"]["confirm_channels"] == {"viber": False, "sms": True, "email": False}
    assert len(s["settings"]["services"]) == 5  # Leistungen bleiben unverändert


def svc_form(token, rows):
    data = {"csrf": token, "svc_name": [], "svc_duration": [], "svc_price": [], "svc_note": [], "svc_active": []}
    for name, dur, price, note, active in rows:
        data["svc_name"].append(name); data["svc_duration"].append(dur); data["svc_price"].append(price)
        data["svc_note"].append(note); data["svc_active"].append(active)
    return data


def test_services_editor_saves_per_salon(client, db, salon_id):
    other = make_salon(db, "lili", "Студио Лили")
    login(client)
    page = client.get("/admin/services").text
    assert 'value="Маникюр с гел лак"' in page and 'value="23 €"' in page
    token = csrf(client, "/admin/services")
    page = client.post("/admin/services", data=svc_form(token, [
        ("Мигли 3D", "120", "45 €", "включва сваляне на старите", "1"),
        ("Вежди", "30", "15 €", "", "0"),
        ("", "", "", "", "1"),  # leere Zeile wird ignoriert
    ])).text
    assert "Запазено: 2 услуги" in page
    services = db.get_salon(salon_id)["settings"]["services"]
    assert services == [
        {"name": "Мигли 3D", "duration": 120, "price": "45 €", "note": "включва сваляне на старите", "active": True},
        {"name": "Вежди", "duration": 30, "price": "15 €", "note": "", "active": False}]
    assert len(db.get_salon(other)["settings"]["services"]) == 5  # anderes Studio unverändert


def test_services_editor_rejects_bad_input_and_keeps_old(client, db, salon_id):
    login(client)
    token = csrf(client, "/admin/services")
    page = client.post("/admin/services", data=svc_form(token, [
        ("Маникюр", "3", "10 €", "", "1"), ("Педикюр", "60", "", "", "1"), ("педикюр", "45", "", "", "1"),
    ])).text
    assert "Не е запазено" in page and "между 5 и 600" in page and "два пъти" in page
    assert 'value="Маникюр"' in page  # Eingaben bleiben stehen
    assert len(db.get_salon(salon_id)["settings"]["services"]) == 5
    page = client.post("/admin/services", data=svc_form(token, [("Педикюр", "60", "", "", "0")])).text
    assert "поне една активна" in page


def test_channels_keep_token_and_block_duplicate_meta_id(client, db, salon_id):
    make_salon(db, "lili", "Студио Лили", meta_page_id="TAKEN")
    login(client)
    token = csrf(client, "/admin/channels")
    page = client.get("/admin/channels").text
    assert "viber-token-1" not in page and "запазен" in page
    client.post("/admin/channels", data={"csrf": token, "calendar_id": "cal@x", "viber_token": "",
                                         "sms_sender": "Bella", "meta_page_id": "TAKEN"})
    assert db.get_salon(salon_id)["channels"]["meta_page_id"] == "PAGE1"  # abgelehnt
    client.post("/admin/channels", data={"csrf": token, "calendar_id": "cal@x", "viber_token": "",
                                         "sms_sender": "Bella", "meta_page_id": "NEW"})
    s = db.get_salon(salon_id)
    assert s["channels"]["meta_page_id"] == "NEW" and s["secrets"]["viber_token"] == "viber-token-1"


def test_meta_connect_subscribes_page(client, db, salon_id, sender):
    login(client)
    token = csrf(client, "/admin/channels")
    page = client.post("/admin/channels/meta-connect", data={"csrf": token}).text
    assert sender.to("meta_subscribe") == [{"channel": "meta_subscribe", "page": "PAGE1"}]
    assert "са свързани" in page
    db.update_salon_channels(salon_id, {"meta_page_id": ""})
    page = client.post("/admin/channels/meta-connect", data={"csrf": token}).text
    assert "Първо въведете" in page and len(sender.to("meta_subscribe")) == 1


def test_superadmin_creates_and_enters_salon(client, db):
    assert login(client, "root@platform.bg").headers["location"] == "/admin/salons"
    token = csrf(client, "/admin/salons")
    client.post("/admin/salons", data={"csrf": token, "name": "Студио Нова", "slug": "nova",
                                       "email": "nova@salon.bg", "password": "nova-passwort-1"})
    nova = db.get_salon_by_slug("nova")
    assert nova and nova["settings"]["services"]
    client.post(f"/admin/salons/{nova['id']}/enter", data={"csrf": token})
    assert "Студио Нова" in client.get("/admin").text
    client.post(f"/admin/salons/{nova['id']}/active", data={"csrf": token, "active": "0"})
    assert not db.get_salon(nova["id"])["active"]


def test_salon_user_cannot_open_superadmin_pages(client):
    login(client)
    assert client.get("/admin/salons").status_code == 403


def test_test_chat_runs_agent_without_sending(client, db, salon_id, llm, sender):
    llm.add(response(text("Здравейте! Как мога да помогна?")))
    login(client)
    token = csrf(client, "/admin/chats")
    r = client.post("/admin/test-chat", data={"csrf": token, "text": "Здравейте"})
    assert "Как мога да помогна" in r.text
    assert sender.sent == []


def hours_form(token, **days):
    data = {"csrf": token, "cl_from": [], "cl_to": [], "cl_note": []}
    for key, val in days.items():
        if key == "closed":
            for f, t, n in val:
                data["cl_from"].append(f); data["cl_to"].append(t); data["cl_note"].append(n)
            continue
        o, c, *brk = val
        data[f"open_{key}"] = "1"; data[f"from_{key}"] = o; data[f"to_{key}"] = c
        if brk:
            data[f"bfrom_{key}"], data[f"bto_{key}"] = brk
    return data


def test_hours_page_saves_hours_breaks_and_closed_days(client, db, salon_id):
    other = make_salon(db, "lili", "Студио Лили")
    login(client)
    token = csrf(client, "/admin/hours")
    page = client.post("/admin/hours", data=hours_form(
        token, mon=("10:00", "18:00", "13:00", "14:00"), sat=("10:00", "14:00"),
        closed=[("2026-12-24", "2026-12-26", "Коледа"), ("2026-12-31", "", "")])).text
    assert "Работното време е запазено" in page
    s = db.get_salon(salon_id)["settings"]
    assert s["opening_hours"]["mon"] == ["10:00", "18:00"] and s["opening_hours"]["tue"] is None
    assert s["breaks"] == {"mon": ["13:00", "14:00"]}
    assert s["closed_dates"] == [{"from": "2026-12-24", "to": "2026-12-26", "note": "Коледа"},
                                 {"from": "2026-12-31", "to": "2026-12-31", "note": ""}]
    assert db.get_salon(other)["settings"]["opening_hours"]["tue"] == ["09:00", "19:00"]


def test_hours_page_rejects_bad_input(client, db, salon_id):
    login(client)
    token = csrf(client, "/admin/hours")
    page = client.post("/admin/hours", data=hours_form(
        token, mon=("18:00", "10:00"), tue=("09:00", "17:00", "16:00", "18:00"),
        closed=[("2026-12-26", "2026-12-24", "")])).text
    assert "Не е запазено" in page and "понеделник" in page and "почивката" in page and "„до“ е преди „от“" in page
    assert db.get_salon(salon_id)["settings"]["opening_hours"]["mon"] == ["09:00", "19:00"]
    page = client.post("/admin/hours", data=hours_form(token)).text
    assert "Поне един ден" in page


def test_dashboard_day_board_shows_timeline_gauge_and_days(client, db, tenant, salon_id, clock):
    from conftest import local

    c = db.get_or_create_customer(salon_id, "viber", "d1", "Мария")
    db.update_customer(c["id"], salon_id, phone="0888 123 456")
    c = db.get_customer(c["id"], salon_id)
    assert tenant.booking.book(c, tenant.booking.find_service("Педикюр"), local(2026, 12, 7, 15)).ok
    tenant.booking.block_time(local(2026, 12, 7, 12), local(2026, 12, 7, 13), None, "Обучение")
    login(client)
    page = client.get("/admin").text
    assert "Днес · понеделник, 7 декември 2026" in page
    assert "1 час, 1 от асистентката" in page and "Следващ: 15:00" in page
    assert 'class="tlb ai"' in page and 'class="tlb block"' in page and "Обучение" in page
    assert 'aria-current="date"' in page and page.count('<a class="stile') == 14
    # 2 Stunden von 10 Öffnungsstunden belegt
    assert 'stroke-dasharray:20.0 100' in page and "20,0%" in page
    sunday = client.get("/admin?day=6").text
    assert "Почивен ден" in sunday and "неделя, 13 декември" in sunday
    assert client.get("/admin?day=99").status_code == 200  # wird begrenzt
