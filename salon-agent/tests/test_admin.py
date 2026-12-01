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
    assert "Начало" in page and "Студио Белла" in page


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


def test_settings_save_parses_services_and_hours(client, db, salon_id):
    login(client)
    token = csrf(client, "/admin/settings")
    data = {"csrf": token, "name": "Белла Студио", "services": "Маникюр | 60 | 30 лв.\nгрешен ред\n",
            "open_mon": "10:00", "close_mon": "18:00", "followup_enabled": "1", "confirm_sms": "1"}
    page = client.post("/admin/settings", data=data).text
    s = db.get_salon(salon_id)
    assert s["name"] == "Белла Студио"
    assert s["settings"]["services"] == [{"name": "Маникюр", "duration": 60, "price": "30 лв."}]
    assert s["settings"]["opening_hours"]["mon"] == ["10:00", "18:00"]
    assert s["settings"]["opening_hours"]["tue"] is None
    assert s["settings"]["confirm_channels"] == {"viber": False, "sms": True, "email": False}
    assert "Ред 2" in page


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
