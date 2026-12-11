"""Gemeinsame Test-Hilfen: Fake-LLM, feste Uhr, Test-Kalender, RecordingSender. Nichts geht nach außen."""
from __future__ import annotations

import itertools
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.calendar_service import MemoryCalendar  # noqa: E402
from app.cli import load_salon_yaml  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.messaging import RecordingSender  # noqa: E402
from app.tenants import Registry  # noqa: E402

TZ = ZoneInfo("Europe/Sofia")
SECRET = "test-secret-" + "s" * 40
_ids = itertools.count(1)


def text(t: str):
    return SimpleNamespace(type="text", text=t)


def tool(tool_name: str, /, **inp):
    return SimpleNamespace(type="tool_use", id=f"toolu_{next(_ids)}", name=tool_name, input=inp)


def response(*blocks, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason)


class FakeLLM:
    """Gibt vorbereitete Antworten der Reihe nach zurück und merkt sich jeden Aufruf."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    def add(self, *items):
        self.script.extend(items)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            return response(text("OK"))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item(kwargs) if callable(item) else item

    def last_tool_results(self) -> list[dict]:
        last_user = self.calls[-1]["messages"][-1]
        return [c for c in last_user["content"] if isinstance(c, dict) and c.get("type") == "tool_result"]


class Clock:
    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> datetime:
        return self.dt

    def advance(self, **kw):
        self.dt += timedelta(**kw)


@pytest.fixture
def clock():
    # Montag, 7. Dezember 2026, 08:00 Sofia
    return Clock(datetime(2026, 12, 7, 8, 0, tzinfo=TZ))


@pytest.fixture
def settings():
    return Settings(app_secret_key=SECRET, base_url="https://test.example", meta_app_secret="meta-secret",
                    meta_verify_token="verify-me", anthropic_model="claude-sonnet-5-5")


@pytest.fixture
def db():
    """SQLite im Speicher; mit TEST_DATABASE_URL=postgresql://… laufen alle Tests gegen PostgreSQL."""
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        return Database(":memory:", SECRET)
    import psycopg
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return Database(url, SECRET)


@pytest.fixture
def sender():
    return RecordingSender()


@pytest.fixture
def calendars():
    return {}


@pytest.fixture
def llm():
    return FakeLLM()


def make_salon(db: Database, slug: str = "bella", name: str = "Студио Белла", page_token: str = "page-token",
               meta_page_id: str = "", meta_ig_id: str = "") -> int:
    data = load_salon_yaml()
    data["name"] = name
    sid = db.create_salon(slug, name, data)
    db.update_salon_channels(sid, {"calendar_id": "test", "sms_sender": "Bella", "notify_email": "owner@salon.test",
                                   "meta_page_id": meta_page_id, "meta_ig_id": meta_ig_id},
                             {"meta_page_token": page_token})
    return sid


@pytest.fixture
def salon_id(db):
    return make_salon(db, meta_page_id="PAGE1", meta_ig_id="IG1")


@pytest.fixture
def registry(db, settings, sender, llm, calendars, clock, salon_id):
    return Registry(db, settings, sender, llm,
                    calendar_factory=lambda s: calendars.setdefault(s["id"], MemoryCalendar()), now=clock)


@pytest.fixture
def tenant(registry, salon_id):
    return registry.get(salon_id)


def local(y, m, d, h, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=TZ)
