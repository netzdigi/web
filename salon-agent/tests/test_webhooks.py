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


def viber_post(client, body: dict, token="viber-token-1", slug="bella"):
    raw = json.dumps(body).encode()
    sig = hmac.new(token.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(f"/webhook/viber/{slug}", content=raw, headers={"X-Viber-Content-Signature": sig})


def meta_post(client, body: dict, secret="meta-secret"):
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhook/meta", content=raw, headers={"X-Hub-Signature-256": sig})


def test_viber_rejects_bad_signature(client):
    r = client.post("/webhook/viber/bella", content=b'{"event":"message"}',
                    headers={"X-Viber-Content-Signature": "falsch"})
    assert r.status_code == 403
    assert viber_post(client, {"event": "message"}, slug="unknown").status_code == 404


def test_viber_message_gets_ai_reply(client, llm, sender):
    llm.add(response(text("Здравейте! С какво мога да помогна?")))
    r = viber_post(client, {"event": "message", "sender": {"id": "v-1", "name": "Мария"},
                            "message": {"type": "text", "text": "Здравейте"}})
    assert r.status_code == 200
    assert sender.to("viber")[-1] == {"channel": "viber", "to": "v-1", "text": "Здравейте! С какво мога да помогна?"}


def test_viber_conversation_started_welcome(client):
    r = viber_post(client, {"event": "conversation_started", "user": {"id": "v-2"}})
    assert r.status_code == 200 and "Студио Белла" in r.json()["text"]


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
