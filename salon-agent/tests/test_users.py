"""Hauptaccount (Hersteller), Profile und Zugriffe auf mehrere Salons."""
import re

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.cli import bootstrap
from app.db import Database
from app.main import create_app
from conftest import SECRET, make_salon

PW = "test-passwort-1"


@pytest.fixture
def app(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("root@platform.bg", PW, "superadmin", name="Хершел")
    return create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                      calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))


def new_client(app):
    return TestClient(app)


def csrf(c, url="/admin/login"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(url).text).group(1)


def login(c, email, pw=PW):
    return c.post("/admin/login", data={"csrf": csrf(c), "email": email, "password": pw}, follow_redirects=False)


def test_superadmin_creates_profile_with_access_and_password_shown_once(app, db, salon_id):
    lili = make_salon(db, "lili", "Студио Лили")
    with new_client(app) as root:
        login(root, "root@platform.bg")
        t = csrf(root, "/admin/users")
        page = root.post("/admin/users", data={"csrf": t, "email": "Maria@Salon.bg", "name": "Мария",
                                               "role": "salon", "salon_ids": [str(salon_id), str(lili)]}).text
        pw = re.search(r"<span>Парола</span><b>([^<]+)</b>", page).group(1)
        assert "maria@salon.bg" in page and len(pw) == 14
        assert "<span>Парола</span>" not in root.get("/admin/users").text  # nur einmal sichtbar
    u = db.get_user_by_email("maria@salon.bg")
    assert u["name"] == "Мария" and set(db.user_salon_ids(u["id"])) == {salon_id, lili}
    with new_client(app) as maria:
        assert login(maria, "maria@salon.bg", pw).headers["location"] == "/admin"
        page = maria.get("/admin").text
        assert 'name="salon_id"' in page and "Студио Лили" in page  # Salon-Wechsler
        maria.post("/admin/switch-salon", data={"csrf": csrf(maria, "/admin"), "salon_id": str(lili)})
        assert '<span class="c-salon">Студио Лили</span>' in maria.get("/admin").text
        assert maria.get("/admin/users").status_code == 403


def test_salon_user_cannot_switch_to_foreign_salon(app, db, salon_id):
    other = make_salon(db, "lili", "Студио Лили")
    db.create_user("own@salon.bg", PW, "salon", salon_ids=[salon_id])
    with new_client(app) as c:
        login(c, "own@salon.bg")
        r = c.post("/admin/switch-salon", data={"csrf": csrf(c, "/admin"), "salon_id": str(other)})
        assert r.status_code == 403
        assert 'name="salon_id"' not in c.get("/admin").text  # nur ein Salon -> kein Wechsler


def test_changing_access_and_deactivating_take_effect(app, db, salon_id):
    lili = make_salon(db, "lili", "Студио Лили")
    uid = db.create_user("own@salon.bg", PW, "salon", salon_ids=[salon_id])
    with new_client(app) as user, new_client(app) as root:
        login(user, "own@salon.bg")
        login(root, "root@platform.bg")
        t = csrf(root, "/admin/users")
        root.post(f"/admin/users/{uid}", data={"csrf": t, "action": "save", "name": "Ани", "role": "salon",
                                               "salon_ids": [str(lili)]})
        assert '<span class="c-salon">Студио Лили</span>' in user.get("/admin").text  # Zugriff umgestellt
        root.post(f"/admin/users/{uid}", data={"csrf": t, "action": "deactivate"})
        assert user.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"
        assert "Този профил е спрян" in (login(user, "own@salon.bg") and user.get("/admin/login").text)
        root.post(f"/admin/users/{uid}", data={"csrf": t, "action": "activate"})
        page = root.post(f"/admin/users/{uid}", data={"csrf": t, "action": "reset"}).text
        pw = re.search(r"<span>Парола</span><b>([^<]+)</b>", page).group(1)
    with new_client(app) as again:
        assert login(again, "own@salon.bg", pw).headers["location"] == "/admin"


def test_superadmin_cannot_lock_themselves_out(app, db):
    me = db.get_user_by_email("root@platform.bg")
    with new_client(app) as root:
        login(root, "root@platform.bg")
        t = csrf(root, "/admin/users")
        assert "собствения си профил" in root.post(f"/admin/users/{me['id']}", data={"csrf": t, "action": "deactivate"}).text
        page = root.post(f"/admin/users/{me['id']}", data={"csrf": t, "action": "save", "role": "salon"}).text
        assert "Не можете да премахнете" in page
    assert db.get_user(me["id"])["role"] == "superadmin" and db.get_user(me["id"])["active"] == 1


def test_create_salon_for_existing_profile_adds_access(app, db, salon_id):
    uid = db.create_user("multi@salon.bg", PW, "salon", salon_ids=[salon_id])
    with new_client(app) as root:
        login(root, "root@platform.bg")
        page = root.post("/admin/salons", data={"csrf": csrf(root, "/admin/salons"), "name": "Втори салон",
                                                "slug": "vtori", "email": "multi@salon.bg", "password": ""}).text
        assert "получи достъп" in page
    assert len(db.user_salon_ids(uid)) == 2


def test_old_single_salon_users_are_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    db = Database(path, SECRET)
    sid = db.create_salon("old", "Стар салон", {})
    db.execute("INSERT INTO users (email, password_hash, role, salon_id, created_at) VALUES ('o@x.bg', 'x', 'salon', ?, '2026-01-01')", (sid,))
    db.execute("DELETE FROM memberships")
    db.conn.close()
    db2 = Database(path, SECRET)
    assert db2.user_salon_ids(db2.get_user_by_email("o@x.bg")["id"]) == [sid]


def test_bootstrap_creates_owner_test_salon_and_login_once(db):
    created = bootstrap(db, "Owner@Example.bg", "Николай")
    roles = [c[0] for c in created]
    assert roles == ["Hauptaccount (Hersteller)", "Salon-Account (Test)"]
    owner = db.get_user_by_email("owner@example.bg")
    assert owner["role"] == "superadmin" and owner["name"] == "Николай"
    test_user = db.get_user_by_email("test-salon@salonasistent.bg")
    salon = db.get_salon_by_slug("test")
    assert salon["name"] == "Тест Салон" and db.user_salon_ids(test_user["id"]) == [salon["id"]]
    assert salon["settings"]["services"]
    user, err = db.authenticate("owner@example.bg", created[0][2])
    assert user and not err
    assert bootstrap(db, "owner@example.bg") == []  # zweiter Aufruf legt nichts doppelt an
