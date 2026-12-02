"""„Mit Google/Facebook verbinden“ – Anbieter werden mit httpx.MockTransport simuliert."""
import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.calendar_service import GoogleCalendar, MemoryCalendar
from app.main import create_app
from conftest import make_salon

PW = "test-passwort-1"


def provider(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://oauth2.googleapis.com/token"):
        body = parse_qs(request.content.decode())
        if body["grant_type"] == ["authorization_code"]:
            assert body["code"] == ["good-code"]
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt-123"})
        return httpx.Response(200, json={"access_token": "at2"})
    if "calendarList" in url:
        assert request.headers["Authorization"] == "Bearer at2"
        return httpx.Response(200, json={"items": [
            {"id": "work@group.calendar.google.com", "summary": "Салон"},
            {"id": "me@gmail.com", "summary": "Лично", "primary": True}]})
    if "oauth/access_token" in url:
        q = parse_qs(urlparse(url).query)
        if "code" in q:
            return httpx.Response(200, json={"access_token": "short"})
        return httpx.Response(200, json={"access_token": "long-user"})
    if "me/accounts" in url:
        return httpx.Response(200, json={"data": [
            {"id": "P1", "name": "Студио Белла", "access_token": "page-tok-1",
             "instagram_business_account": {"id": "IG9", "username": "studio.bella"}},
            {"id": "P2", "name": "Друга страница", "access_token": "page-tok-2"}]})
    return httpx.Response(404, json={"error": {"message": "unknown"}})


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    settings.google_client_id, settings.google_client_secret = "gid", "gsecret"
    settings.meta_app_id = "mid"
    db.create_user("owner@bella.bg", PW, "salon", salon_id)
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()),
                     oauth_http=httpx.Client(transport=httpx.MockTransport(provider)))
    with TestClient(app) as c:
        token = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"csrf": token, "email": "owner@bella.bg", "password": PW})
        c.csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/channels").text).group(1)
        yield c


def start(client, path):
    r = client.post(path, data={"csrf": client.csrf}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"], parse_qs(urlparse(r.headers["location"]).query)["state"][0]


def test_google_connect_flow(client, db, salon_id):
    url, state = start(client, "/admin/channels/google/start")
    assert url.startswith("https://accounts.google.com/") and "access_type=offline" in url
    assert "redirect_uri=https%3A%2F%2Ftest.example%2Fadmin%2Foauth%2Fgoogle%2Fcallback" in url
    r = client.get(f"/admin/oauth/google/callback?code=good-code&state={state}", follow_redirects=False)
    assert r.headers["location"] == "/admin/channels/google"
    assert db.get_salon(salon_id)["secrets"]["google_refresh_token"] == "rt-123"
    page = client.get("/admin/channels/google").text
    assert page.index('value="me@gmail.com"') < page.index('value="work@group.calendar.google.com"')  # Hauptkalender zuerst
    page = client.post("/admin/channels/google", data={"csrf": client.csrf,
                                                      "calendar_id": "work@group.calendar.google.com"}).text
    assert "Google Calendar е свързан: „Салон“" in page
    ch = db.get_salon(salon_id)["channels"]
    assert ch["calendar_id"] == "work@group.calendar.google.com" and ch["calendar_via"] == "oauth"
    # fremde Kalender-ID wird abgelehnt
    client.post("/admin/channels/google", data={"csrf": client.csrf, "calendar_id": "evil@x"})
    assert db.get_salon(salon_id)["channels"]["calendar_id"] == "work@group.calendar.google.com"
    client.post("/admin/channels/google/disconnect", data={"csrf": client.csrf})
    s = db.get_salon(salon_id)
    assert "google_refresh_token" not in s["secrets"] and s["channels"]["calendar_id"] == ""


def test_callback_with_wrong_state_is_rejected(client, db, salon_id):
    start(client, "/admin/channels/google/start")
    page = client.get("/admin/oauth/google/callback?code=good-code&state=forged").text
    assert "прекъсната" in page and "google_refresh_token" not in db.get_salon(salon_id)["secrets"]
    page = client.get("/admin/oauth/meta/callback?code=x&state=none").text
    assert "прекъсната" in page


def test_meta_connect_flow_picks_page_and_instagram(client, db, salon_id, sender):
    url, state = start(client, "/admin/channels/meta/start")
    assert url.startswith("https://www.facebook.com/v21.0/dialog/oauth") and "instagram_manage_messages" in url
    client.get(f"/admin/oauth/meta/callback?code=c1&state={state}", follow_redirects=False)
    assert db.get_salon(salon_id)["secrets"]["meta_user_token"] == "long-user"
    page = client.get("/admin/channels/meta").text
    assert "Студио Белла" in page and "@studio.bella" in page and "Няма свързан Instagram" in page
    page = client.post("/admin/channels/meta", data={"csrf": client.csrf, "page_id": "P1"}).text
    assert "Свързани: Facebook „Студио Белла“ и Instagram @studio.bella" in page
    s = db.get_salon(salon_id)
    assert s["channels"]["meta_page_id"] == "P1" and s["channels"]["meta_ig_id"] == "IG9"
    assert s["secrets"]["meta_page_token"] == "page-tok-1" and "meta_user_token" not in s["secrets"]
    assert sender.to("meta_subscribe") == [{"channel": "meta_subscribe", "page": "P1"}]
    assert db.get_salon_by_meta_id("IG9")["id"] == salon_id  # Webhooks finden das Studio


def test_meta_page_of_other_salon_is_refused(client, db, salon_id):
    make_salon(db, "lili", "Студио Лили", meta_page_id="P1")
    _, state = start(client, "/admin/channels/meta/start")
    client.get(f"/admin/oauth/meta/callback?code=c1&state={state}")
    page = client.post("/admin/channels/meta", data={"csrf": client.csrf, "page_id": "P1"}).text
    assert "вече е свързана с друг салон" in page
    assert db.get_salon(salon_id)["channels"]["meta_page_id"] == "PAGE1"


def test_manual_card_does_not_wipe_other_fields(client, db, salon_id):
    client.post("/admin/channels", data={"csrf": client.csrf, "notify_email": "new@salon.bg"})
    ch = db.get_salon(salon_id)["channels"]
    assert ch["notify_email"] == "new@salon.bg" and ch["meta_page_id"] == "PAGE1" and ch["sms_sender"] == "Bella"


def test_oauth_calendar_is_used_when_connected(registry, db, salon_id, settings):
    settings.google_client_id, settings.google_client_secret = "gid", "gsecret"
    db.update_salon_channels(salon_id, {"calendar_id": "work@x"}, {"google_refresh_token": "rt"})
    cal = registry._default_calendar(db.get_salon(salon_id))
    assert isinstance(cal, GoogleCalendar) and cal.calendar_id == "work@x" and cal.service_email == ""


def test_google_button_shows_setup_until_configured(db, settings, sender, llm, calendars, clock, salon_id):
    db.create_user("owner@bella.bg", PW, "salon", salon_id)
    db.create_user("root@platform.bg", PW, "superadmin", salon_ids=[salon_id])

    def page_for(email):
        app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                         calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
        with TestClient(app) as c:
            token = re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/login").text).group(1)
            c.post("/admin/login", data={"csrf": token, "email": email, "password": PW})
            if email.startswith("root"):
                c.post(f"/admin/salons/{salon_id}/enter", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/admin/salons").text).group(1)})
            return c.get("/admin/channels").text

    settings.google_client_id = settings.google_client_secret = ""
    salon_page = page_for("owner@bella.bg")
    assert 'class="gbtn" disabled' in salon_page and "ще бъде включен скоро" in salon_page
    assert "service account" not in salon_page and "GOOGLE_CLIENT_ID" not in salon_page
    root_page = page_for("root@platform.bg")
    assert "https://test.example/admin/oauth/google/callback" in root_page and "GOOGLE_CLIENT_ID" in root_page
    settings.google_client_id, settings.google_client_secret = "gid", "gsecret"
    ready = page_for("owner@bella.bg")
    assert 'form="f-gstart" class="gbtn"' in ready and "disabled" not in ready.split("Google Calendar</h2>")[1].split("</section>")[0]
