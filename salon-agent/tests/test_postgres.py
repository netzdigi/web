"""PostgreSQL (z. B. Supabase): Übersetzung der SQLite-Abfragen.
Die komplette Testsuite läuft gegen Postgres mit TEST_DATABASE_URL=postgresql://… python -m pytest tests"""
import os

import pytest

from app.config import Settings
from app.db import is_postgres_url, pg_schema, pg_sql


def test_sql_is_translated_for_postgres():
    assert pg_sql("SELECT * FROM bookings WHERE salon_id = ? AND end > ?") == \
        'SELECT * FROM bookings WHERE salon_id = %s AND "end" > %s'
    assert pg_sql("INSERT INTO leads (name) VALUES (?)").endswith("VALUES (%s) RETURNING id")
    assert pg_sql("INSERT OR IGNORE INTO memberships (user_id, salon_id) VALUES (?, ?)") == \
        "INSERT INTO memberships (user_id, salon_id) VALUES (%s, %s) ON CONFLICT DO NOTHING"
    assert "ILIKE" in pg_sql("SELECT * FROM customers WHERE name LIKE ?")
    assert "excluded.updated_at" in pg_sql("INSERT INTO salon_logos (salon_id) VALUES (?) "
                                           "ON CONFLICT(salon_id) DO UPDATE SET updated_at = excluded.updated_at")


def test_schema_for_postgres():
    s = pg_schema()
    assert "id SERIAL PRIMARY KEY" in s and "BYTEA" in s and '"end" TEXT' in s and "BLOB" not in s


def test_database_url_wins_over_path(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example:5432/postgres")
    monkeypatch.setenv("DATABASE_PATH", "/tmp/x.db")
    monkeypatch.setenv("APP_SECRET_KEY", "k" * 40)
    assert is_postgres_url(Settings.from_env(read_dotenv=False).database_path)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="nur mit TEST_DATABASE_URL")
def test_postgres_locks_supabase_data_api_and_survives_reconnect(db):
    rows = db.all("SELECT relname FROM pg_class WHERE relkind = 'r' AND relrowsecurity AND relname = ?", ("bookings",))
    assert rows
    sid = db.create_salon("pg", "PG салон")
    db.conn.close()  # Verbindung bricht weg (z. B. Pooler)
    assert db.get_salon(sid)["name"] == "PG салон"
