"""Website: Landingpage unter / und Anfragen für eine Demonstration."""
from fastapi.testclient import TestClient

from app.main import create_app
from test_admin import PW, app, client, csrf, login  # noqa: F401  (Fixtures)


def test_landing_page_is_the_start_page(client):
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    page = r.text
    assert "Вашата виртуална рецепционистка" in page and 'href="/admin/login"' in page
    assert 'id="s-dash"' in page and 'id="dform"' in page
    assert "[ЦЕНА]" not in page and "[ВАШИЯТ" not in page and "data-go" not in page


def test_demo_request_is_stored_and_shown_to_the_platform_owner(client, db, sender, settings):
    sender.sent.clear()
    settings.admin_email = "root@platform.bg"
    r = client.post("/demo-request", json={"name": "Мария Петрова", "salon": "Студио Роза", "phone": "0888 123 456"})
    assert r.status_code == 200 and r.json()["name"] == "Мария"
    assert db.leads()[0]["salon"] == "Студио Роза"
    assert any(m["channel"] == "email" and "Студио Роза" in m["subject"] for m in sender.sent)
    assert client.post("/demo-request", json={"name": "", "salon": "X", "phone": "1"}).status_code == 400
    # Bot füllt das versteckte Feld aus -> scheinbar ok, aber nichts gespeichert
    assert client.post("/demo-request", json={"name": "Bot", "salon": "Spam", "phone": "0888000000",
                                              "website": "http://spam"}).status_code == 200
    assert [l["salon"] for l in db.leads()] == ["Студио Роза"]
    login(client, "root@platform.bg")
    page = client.get("/admin/salons").text
    assert "Заявки за демонстрация" in page and "Студио Роза" in page and 'href="tel:+359888123456"' in page


def test_demo_requests_are_rate_limited(client):
    codes = [client.post("/demo-request", json={"name": "А", "salon": f"С{i}", "phone": "0888123456"}).status_code
             for i in range(6)]
    assert codes[:5] == [200] * 5 and codes[5] == 429
