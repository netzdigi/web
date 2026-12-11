import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.calendar_service import MemoryCalendar
from app.main import create_app
from conftest import make_salon, response, text


@pytest.fixture
def client(db, settings, sender, llm, calendars, clock, salon_id):
    app = create_app(settings, db=db, sender=sender, llm=llm, start_scheduler=False, now=clock,
                     calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()))
    with TestClient(app) as c:
        yield c


def meta_post(client, body: dict, secret="meta-secret"):
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhook/meta", content=raw, headers={"X-Hub-Signature-256": sig})


def test_viber_webhook_is_gone(client):
    assert client.post("/webhook/viber/bella", content=b"{}").status_code in (404, 405)


def test_meta_verify(client):
    ok = client.get("/webhook/meta", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me",
                                             "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    bad = client.get("/webhook/meta", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "1"})
    assert bad.status_code == 403


def test_meta_routes_by_entry_id_and_ignores_echo(client, db, llm, sender, salon_id):
    other = make_salon(db, "lili", "Студио Лили", meta_page_id="PAGE2")
    llm.add(response(text("Отговор за Лили")))
    body = {"object": "page", "entry": [
        {"id": "PAGE2", "messaging": [
            {"sender": {"id": "fb-user"}, "message": {"text": "Здравейте"}},
            {"sender": {"id": "PAGE2"}, "message": {"text": "echo", "is_echo": True}},
        ]},
    ]}
    assert meta_post(client, body).status_code == 200
    assert len(llm.calls) == 1 and "Студио Лили" in llm.calls[0]["system"]
    assert sender.to("meta") == [{"channel": "meta", "to": "fb-user", "text": "Отговор за Лили"}]
    assert db.conversations(salon_id) == [] and len(db.conversations(other)) == 1
    assert meta_post(client, body, secret="wrong").status_code == 403


def test_instagram_channel(client, db, llm, salon_id):
    llm.add(response(text("Здравейте от Instagram")))
    body = {"object": "instagram", "entry": [{"id": "IG1", "messaging": [
        {"sender": {"id": "ig-user"}, "message": {"text": "Цена?"}}]}]}
    meta_post(client, body)
    assert db.conversations(salon_id)[0]["channel"] == "instagram"


def test_meta_verify_token_with_plus_sign(client, settings):
    settings.meta_verify_token = "Ab+c/d="
    # Meta schickt das "+" teils unkodiert → kommt als Leerzeichen an
    r = client.get("/webhook/meta?hub.mode=subscribe&hub.verify_token=Ab+c/d%3D&hub.challenge=7")
    assert r.status_code == 200 and r.text == "7"
    r = client.get("/webhook/meta", params={"hub.mode": "subscribe", "hub.verify_token": "Ab+c/d=", "hub.challenge": "8"})
    assert r.text == "8"
