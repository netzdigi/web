"""Datenbank (SQLite lokal/Tests, PostgreSQL z. B. Supabase im Betrieb): Studios, Benutzer, Kundinnen, Nachrichten, Buchungen, Folgetermine, Übergaben.

Jede Tabelle mit Kundendaten hat eine Spalte salon_id; Abfragen für ein Studio filtern immer danach.
Tokens (Meta, Google) werden mit Fernet verschlüsselt, Passwörter mit scrypt gehasht.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

SECRET_FIELDS = ("meta_page_token", "google_refresh_token", "meta_user_token")

SCHEMA = """
CREATE TABLE IF NOT EXISTS salons (
    id INTEGER PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    settings TEXT NOT NULL DEFAULT '{}',
    channels TEXT NOT NULL DEFAULT '{}',
    secrets TEXT NOT NULL DEFAULT '{}',
    meta_page_id TEXT,
    meta_ig_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('superadmin', 'salon')),
    salon_id INTEGER REFERENCES salons(id),
    failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    user_id INTEGER NOT NULL REFERENCES users(id),
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    PRIMARY KEY (user_id, salon_id)
);
CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    channel TEXT NOT NULL,
    channel_user_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    ai_paused INTEGER NOT NULL DEFAULT 0,
    last_inbound_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (salon_id, channel, channel_user_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    author TEXT NOT NULL CHECK (author IN ('customer', 'ai', 'staff', 'system')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_customer ON messages (salon_id, customer_id, id);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    customer_id INTEGER REFERENCES customers(id),
    service TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    event_id TEXT,
    source TEXT NOT NULL DEFAULT 'ai',
    status TEXT NOT NULL DEFAULT 'booked',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_salon ON bookings (salon_id, start);
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    options TEXT NOT NULL DEFAULT '[]',
    channel TEXT,
    sent_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_salon ON notifications (salon_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    cal TEXT NOT NULL DEFAULT 'main',
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    private TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_salon ON events (salon_id, cal, start);
CREATE TABLE IF NOT EXISTS salon_logos (
    salon_id INTEGER PRIMARY KEY REFERENCES salons(id),
    png BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS waitlist (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    service TEXT NOT NULL,
    staff_id TEXT NOT NULL DEFAULT '',
    day TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting',
    offered_start TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_waitlist_day ON waitlist (salon_id, day, status);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    salon TEXT NOT NULL,
    phone TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    salon_id INTEGER NOT NULL REFERENCES salons(id),
    customer_id INTEGER,
    channel TEXT NOT NULL,
    kind TEXT NOT NULL,
    recipient TEXT NOT NULL,
    ok INTEGER NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- Passwörter -------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
    except ValueError:
        return False
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
    return hmac.compare_digest(digest, expected)


def fernet_from_secret(secret: str) -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(("salon-fernet:" + secret).encode()).digest())
    return Fernet(key)


_ID_TABLES = {"salons", "users", "customers", "messages", "bookings", "followups", "handoffs", "notifications",
              "events", "waitlist", "leads", "deliveries"}
_INSERT = re.compile(r"^\s*INSERT\s+(OR\s+IGNORE\s+)?INTO\s+(\w+)", re.I)


def is_postgres_url(target: str) -> bool:
    return target.startswith(("postgres://", "postgresql://"))


def pg_schema() -> str:
    """Das SQLite-Schema in PostgreSQL-Form (Autoincrement, BYTEA, "end" ist dort reserviert)."""
    s = SCHEMA.replace("id INTEGER PRIMARY KEY,", "id SERIAL PRIMARY KEY,").replace(" BLOB ", " BYTEA ")
    return re.sub(r"^(\s+)end TEXT", r'\1"end" TEXT', s, flags=re.M)


@lru_cache(maxsize=512)
def pg_sql(sql: str) -> str:
    """Übersetzt die (SQLite-)Abfragen der App für PostgreSQL."""
    s = sql.replace("%", "%%").replace("?", "%s")
    s = re.sub(r'(?<![\w".])end(?![\w"])', '"end"', s)
    s = re.sub(r"\bLIKE\b", "ILIKE", s)
    m = _INSERT.match(s)
    if m:
        if m.group(1):
            s = "INSERT " + s[m.end(1):] + " ON CONFLICT DO NOTHING"
        if m.group(2).lower() in _ID_TABLES and "RETURNING" not in s.upper():
            s += " RETURNING id"
    return s


class Result:
    def __init__(self, lastrowid: int | None = None, rowcount: int = -1):
        self.lastrowid, self.rowcount = lastrowid, rowcount


class Database:
    LOCK_AFTER = 10
    LOCK_MINUTES = 10

    def __init__(self, path: str, secret_key: str):
        """path: Dateipfad bzw. ":memory:" (SQLite) oder postgresql://… (z. B. Supabase)."""
        self.path = path
        self.pg = is_postgres_url(path)
        self._lock = threading.RLock()
        if self.pg:
            self._pg_connect()
            with self._lock:
                self.conn.execute(pg_schema())
                # Supabase stellt Tabellen sonst über seine öffentliche Data-API bereit – sperren.
                # Unser Server verbindet als Eigentümer der Tabellen und ist davon nicht betroffen.
                for table in (*_ID_TABLES, "memberships", "salon_logos"):
                    self.conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        else:
            self.conn = sqlite3.connect(path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.executescript(SCHEMA)
        self._migrate()
        self.fernet = fernet_from_secret(secret_key)

    # --- PostgreSQL --------------------------------------------------------
    def _pg_connect(self) -> None:
        import psycopg
        from psycopg.rows import dict_row
        url = self.path
        if "sslmode=" not in url and not re.search(r"@(localhost|127\.0\.0\.1)[:/]", url):
            url += ("&" if "?" in url else "?") + "sslmode=require"
        # prepare_threshold=None: funktioniert auch hinter dem Supabase-Pooler
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row, prepare_threshold=None,
                                    connect_timeout=15)

    def _pg_run(self, fn):
        """Führt fn(conn) aus; bricht die Verbindung weg (Pooler, Schlafmodus), wird einmal neu verbunden."""
        import psycopg
        try:
            return fn(self.conn)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            if not self.conn.closed and not self.conn.broken:
                raise
            self._pg_connect()
            return fn(self.conn)

    @staticmethod
    def _pg_params(params) -> tuple:
        return tuple(int(p) if isinstance(p, bool) else p for p in params)

    def _columns(self, table: str) -> set[str]:
        if self.pg:
            rows = self.all("SELECT column_name AS name FROM information_schema.columns "
                            "WHERE table_schema = current_schema() AND table_name = ?", (table,))
            return {r["name"] for r in rows}
        return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _migrate(self) -> None:
        """Ergänzt Spalten in älteren Datenbanken."""
        def add(table: str, cols: set[str], name: str, ddl: str) -> None:
            if name not in cols:
                self.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

        cols = self._columns("customers")
        add("customers", cols, "offered", "TEXT NOT NULL DEFAULT '[]'")
        bcols = self._columns("bookings")
        add("bookings", bcols, "staff", "TEXT NOT NULL DEFAULT ''")
        add("bookings", bcols, "cancel_reason", "TEXT NOT NULL DEFAULT ''")
        for col in ("reminder_sent_at", "confirmed_at", "review_sent_at"):
            add("bookings", bcols, col, "TEXT")
        ucols = self._columns("users")
        add("users", ucols, "name", "TEXT NOT NULL DEFAULT ''")
        add("users", ucols, "active", "INTEGER NOT NULL DEFAULT 1")
        # Früher hatte ein Benutzer genau ein Studio (users.salon_id) – in Zugriffe übernehmen
        self.execute("INSERT OR IGNORE INTO memberships (user_id, salon_id) "
                     "SELECT id, salon_id FROM users WHERE salon_id IS NOT NULL")

    # --- Hilfsfunktionen ---------------------------------------------------
    def execute(self, sql: str, params: tuple | list = ()) -> Result:
        with self._lock:
            if self.pg:
                def run(conn):
                    cur = conn.execute(pg_sql(sql), self._pg_params(params))
                    row = cur.fetchone() if cur.description else None
                    return Result(row["id"] if row and "id" in row else None, cur.rowcount)
                return self._pg_run(run)
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return Result(cur.lastrowid, cur.rowcount)

    def batch(self, steps: list[tuple[str, tuple | list]]) -> None:
        """Mehrere Änderungen in einer Transaktion (alles oder nichts)."""
        with self._lock:
            if self.pg:
                def run(conn):
                    with conn.transaction():
                        for sql, params in steps:
                            conn.execute(pg_sql(sql), self._pg_params(params))
                return self._pg_run(run)
            try:
                for sql, params in steps:
                    self.conn.execute(sql, params)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        with self._lock:
            if self.pg:
                row = self._pg_run(lambda conn: conn.execute(pg_sql(sql), self._pg_params(params)).fetchone())
            else:
                row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self._lock:
            if self.pg:
                return [dict(r) for r in self._pg_run(
                    lambda conn: conn.execute(pg_sql(sql), self._pg_params(params)).fetchall())]
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def encrypt(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode() if value else ""

    def decrypt(self, value: str) -> str:
        if not value:
            return ""
        try:
            return self.fernet.decrypt(value.encode()).decode()
        except InvalidToken:
            return ""

    # --- Studios -----------------------------------------------------------
    def create_salon(self, slug: str, name: str, settings: dict | None = None) -> int:
        settings = dict(settings or {})
        settings.setdefault("name", name)
        cur = self.execute(
            "INSERT INTO salons (slug, name, settings, created_at) VALUES (?, ?, ?, ?)",
            (slug, name, json.dumps(settings, ensure_ascii=False), iso(utcnow())),
        )
        return cur.lastrowid

    def get_salon(self, salon_id: int) -> dict | None:
        row = self.one("SELECT * FROM salons WHERE id = ?", (salon_id,))
        return self._salon(row)

    def get_salon_by_slug(self, slug: str) -> dict | None:
        return self._salon(self.one("SELECT * FROM salons WHERE slug = ?", (slug,)))

    def get_salon_by_meta_id(self, meta_id: str) -> dict | None:
        row = self.one(
            "SELECT * FROM salons WHERE meta_page_id = ? OR meta_ig_id = ?", (meta_id, meta_id)
        )
        return self._salon(row)

    def list_salons(self) -> list[dict]:
        return [self._salon(r) for r in self.all("SELECT * FROM salons ORDER BY name")]

    def _salon(self, row: dict | None) -> dict | None:
        if row is None:
            return None
        row["settings"] = json.loads(row["settings"] or "{}")
        row["channels"] = json.loads(row["channels"] or "{}")
        enc = json.loads(row.pop("secrets") or "{}")
        row["secrets"] = {k: self.decrypt(v) for k, v in enc.items()}
        row["active"] = bool(row["active"])
        return row

    def update_salon_settings(self, salon_id: int, settings: dict, name: str | None = None) -> None:
        if name:
            settings["name"] = name
            self.execute("UPDATE salons SET name = ? WHERE id = ?", (name, salon_id))
        self.execute(
            "UPDATE salons SET settings = ? WHERE id = ?",
            (json.dumps(settings, ensure_ascii=False), salon_id),
        )

    def update_salon_channels(self, salon_id: int, channels: dict, secrets: dict | None = None) -> None:
        """Speichert Kanal-Einstellungen. Leere Secrets überschreiben vorhandene nicht."""
        salon = self.get_salon(salon_id)
        stored = json.loads(self.one("SELECT secrets FROM salons WHERE id = ?", (salon_id,))["secrets"] or "{}")
        for key, value in (secrets or {}).items():
            if key in SECRET_FIELDS and value:
                stored[key] = self.encrypt(value)
        merged = {**salon["channels"], **channels}
        self.execute(
            "UPDATE salons SET channels = ?, secrets = ?, meta_page_id = ?, meta_ig_id = ? WHERE id = ?",
            (
                json.dumps(merged, ensure_ascii=False),
                json.dumps(stored),
                merged.get("meta_page_id") or None,
                merged.get("meta_ig_id") or None,
                salon_id,
            ),
        )

    def clear_secrets(self, salon_id: int, *keys: str) -> None:
        stored = json.loads(self.one("SELECT secrets FROM salons WHERE id = ?", (salon_id,))["secrets"] or "{}")
        for k in keys:
            stored.pop(k, None)
        self.execute("UPDATE salons SET secrets = ? WHERE id = ?", (json.dumps(stored), salon_id))

    def set_salon_active(self, salon_id: int, active: bool) -> None:
        self.execute("UPDATE salons SET active = ? WHERE id = ?", (int(active), salon_id))

    # --- Benutzer ----------------------------------------------------------
    def create_user(self, email: str, password: str, role: str, salon_id: int | None = None,
                    name: str = "", salon_ids: list[int] | None = None) -> int:
        ids = list(salon_ids or ([salon_id] if salon_id else []))
        cur = self.execute(
            "INSERT INTO users (email, password_hash, role, salon_id, name, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (email.strip().lower(), hash_password(password), role, ids[0] if ids else None, name.strip(), iso(utcnow())),
        )
        if ids:
            self.set_memberships(cur.lastrowid, ids)
        return cur.lastrowid

    # --- Zugriffe Benutzer <-> Studios -------------------------------------
    def user_salon_ids(self, user_id: int) -> list[int]:
        return [r["salon_id"] for r in self.all(
            "SELECT m.salon_id FROM memberships m JOIN salons s ON s.id = m.salon_id WHERE m.user_id = ? ORDER BY s.name",
            (user_id,))]

    def set_memberships(self, user_id: int, salon_ids: list[int]) -> None:
        self.batch([("DELETE FROM memberships WHERE user_id = ?", (user_id,)),
                    *[("INSERT OR IGNORE INTO memberships (user_id, salon_id) VALUES (?, ?)", (user_id, sid))
                      for sid in salon_ids],
                    ("UPDATE users SET salon_id = ? WHERE id = ?", (salon_ids[0] if salon_ids else None, user_id))])

    def add_membership(self, user_id: int, salon_id: int) -> None:
        self.execute("INSERT OR IGNORE INTO memberships (user_id, salon_id) VALUES (?, ?)", (user_id, salon_id))

    def list_users(self) -> list[dict]:
        users = self.all("SELECT id, email, name, role, active, created_at, locked_until FROM users ORDER BY role DESC, email")
        names = {s["id"]: s["name"] for s in self.all("SELECT id, name FROM salons")}
        for u in users:
            u["salon_ids"] = self.user_salon_ids(u["id"])
            u["salon_names"] = [names[i] for i in u["salon_ids"] if i in names]
        return users

    def update_user(self, user_id: int, **fields) -> None:
        allowed = {"name", "role", "active"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.execute(f"UPDATE users SET {sets} WHERE id = ?", (*fields.values(), user_id))

    def count_active_superadmins(self) -> int:
        return self.one("SELECT COUNT(*) AS n FROM users WHERE role = 'superadmin' AND active = 1")["n"]

    def get_user(self, user_id: int) -> dict | None:
        return self.one("SELECT * FROM users WHERE id = ?", (user_id,))

    def get_user_by_email(self, email: str) -> dict | None:
        return self.one("SELECT * FROM users WHERE email = ?", (email.strip().lower(),))

    def users_for_salon(self, salon_id: int) -> list[dict]:
        return self.all("SELECT u.id, u.email, u.name, u.active FROM users u JOIN memberships m ON m.user_id = u.id "
                        "WHERE m.salon_id = ? ORDER BY u.email", (salon_id,))

    def set_password(self, user_id: int, password: str) -> None:
        self.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id))

    def authenticate(self, email: str, password: str) -> tuple[dict | None, str]:
        """Gibt (user, fehler) zurück. Fehler: '' | 'invalid' | 'locked' | 'inactive'."""
        user = self.get_user_by_email(email)
        if not user:
            verify_password(password, hash_password("x"))  # gleiche Laufzeit
            return None, "invalid"
        if not user.get("active", 1):
            verify_password(password, hash_password("x"))
            return None, "inactive"
        locked = parse_iso(user["locked_until"])
        if locked and locked > utcnow():
            return None, "locked"
        if not verify_password(password, user["password_hash"]):
            fails = user["failed_logins"] + 1
            until = iso(utcnow() + timedelta(minutes=self.LOCK_MINUTES)) if fails >= self.LOCK_AFTER else None
            self.execute(
                "UPDATE users SET failed_logins = ?, locked_until = ? WHERE id = ?",
                (0 if until else fails, until, user["id"]),
            )
            return None, "locked" if until else "invalid"
        self.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = ?", (user["id"],))
        return user, ""

    # --- Kundinnen ---------------------------------------------------------
    def get_or_create_customer(self, salon_id: int, channel: str, channel_user_id: str, name: str = "") -> dict:
        row = self.one(
            "SELECT * FROM customers WHERE salon_id = ? AND channel = ? AND channel_user_id = ?",
            (salon_id, channel, channel_user_id),
        )
        if row:
            if name and not row["name"]:
                self.update_customer(row["id"], salon_id, name=name)
                row["name"] = name
            return row
        cur = self.execute(
            "INSERT INTO customers (salon_id, channel, channel_user_id, name, created_at) VALUES (?, ?, ?, ?, ?)",
            (salon_id, channel, channel_user_id, name or "", iso(utcnow())),
        )
        return self.get_customer(cur.lastrowid, salon_id)

    def get_customer(self, customer_id: int, salon_id: int) -> dict | None:
        return self.one("SELECT * FROM customers WHERE id = ? AND salon_id = ?", (customer_id, salon_id))

    def update_customer(self, customer_id: int, salon_id: int, **fields: Any) -> None:
        allowed = {"name", "phone", "email", "ai_paused", "last_inbound_at", "offered"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.execute(
            f"UPDATE customers SET {sets} WHERE id = ? AND salon_id = ?",
            (*fields.values(), customer_id, salon_id),
        )

    def search_customers(self, salon_id: int, query: str = "") -> list[dict]:
        like = f"%{query.strip()}%"
        return self.all(
            """SELECT c.*,
                      (SELECT COUNT(*) FROM bookings b WHERE b.customer_id = c.id AND b.status = 'booked') AS booking_count,
                      (SELECT MAX(start) FROM bookings b WHERE b.customer_id = c.id AND b.status = 'booked') AS last_booking
               FROM customers c
               WHERE c.salon_id = ? AND (c.name LIKE ? OR c.phone LIKE ? OR c.email LIKE ?)
               ORDER BY c.id DESC LIMIT 200""",
            (salon_id, like, like, like),
        )

    # --- Logo ----------------------------------------------------------------
    def set_logo(self, salon_id: int, png: bytes) -> None:
        self.execute("INSERT INTO salon_logos (salon_id, png, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(salon_id) DO UPDATE SET png = excluded.png, updated_at = excluded.updated_at",
                     (salon_id, png, iso(utcnow())))

    def get_logo(self, salon_id: int) -> bytes | None:
        row = self.one("SELECT png FROM salon_logos WHERE salon_id = ?", (salon_id,))
        return row["png"] if row else None

    def delete_logo(self, salon_id: int) -> None:
        self.execute("DELETE FROM salon_logos WHERE salon_id = ?", (salon_id,))

    # --- Anfragen von der Website ------------------------------------------
    def add_lead(self, name: str, salon: str, phone: str) -> int:
        return self.execute("INSERT INTO leads (name, salon, phone, created_at) VALUES (?, ?, ?, ?)",
                            (name, salon, phone, iso(utcnow()))).lastrowid

    def leads(self, limit: int = 50) -> list[dict]:
        return self.all("SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,))

    def customer_bookings(self, salon_id: int, customer_id: int) -> list[dict]:
        return self.all("SELECT * FROM bookings WHERE salon_id = ? AND customer_id = ? ORDER BY start DESC",
                        (salon_id, customer_id))

    def bookings_with_customer(self, salon_id: int) -> list[dict]:
        """Alle Termine des Salons mit Kundin (für die Kundenliste: letzter Besuch, nächster Termin)."""
        return self.all("SELECT * FROM bookings WHERE salon_id = ? AND customer_id IS NOT NULL AND status = 'booked'",
                        (salon_id,))

    # --- Nachrichten -------------------------------------------------------
    def add_message(self, salon_id: int, customer_id: int, direction: str, author: str, text: str) -> int:
        now = iso(utcnow())
        cur = self.execute(
            "INSERT INTO messages (salon_id, customer_id, direction, author, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (salon_id, customer_id, direction, author, text, now),
        )
        if direction == "in":
            self.update_customer(customer_id, salon_id, last_inbound_at=now)
        return cur.lastrowid

    def recent_messages(self, salon_id: int, customer_id: int, limit: int = 30) -> list[dict]:
        rows = self.all(
            "SELECT * FROM messages WHERE salon_id = ? AND customer_id = ? ORDER BY id DESC LIMIT ?",
            (salon_id, customer_id, limit),
        )
        return list(reversed(rows))

    def conversations(self, salon_id: int, waiting_only: bool = False) -> list[dict]:
        sql = """SELECT c.*, m.text AS last_text, m.created_at AS last_at, m.author AS last_author,
                        (SELECT COUNT(*) FROM handoffs h WHERE h.customer_id = c.id AND h.status = 'open') AS open_handoffs
                 FROM customers c
                 JOIN messages m ON m.id = (SELECT MAX(id) FROM messages WHERE customer_id = c.id)
                 WHERE c.salon_id = ?"""
        if waiting_only:
            sql += " AND (c.ai_paused = 1 OR EXISTS (SELECT 1 FROM handoffs h WHERE h.customer_id = c.id AND h.status = 'open'))"
        sql += " ORDER BY m.id DESC LIMIT 200"
        return self.all(sql, (salon_id,))

    # --- Buchungen ---------------------------------------------------------
    def add_booking(self, salon_id: int, customer_id: int | None, service: str, start: datetime,
                    end: datetime, event_id: str | None, source: str = "ai", staff: str = "",
                    created: datetime | None = None) -> int:
        cur = self.execute(
            "INSERT INTO bookings (salon_id, customer_id, service, start, end, event_id, source, staff, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (salon_id, customer_id, service, iso(start), iso(end), event_id, source, staff, iso(created or utcnow())),
        )
        return cur.lastrowid

    def cancel_booking(self, booking_id: int, salon_id: int, by: str, reason: str = "") -> None:
        self.execute("UPDATE bookings SET status = ?, cancel_reason = ? WHERE id = ? AND salon_id = ?",
                     (f"cancelled_{by}", reason, booking_id, salon_id))
        self.execute("UPDATE followups SET status = 'cancelled' WHERE booking_id = ? AND salon_id = ? "
                     "AND status IN ('pending', 'sent')", (booking_id, salon_id))

    def move_booking(self, booking_id: int, salon_id: int, start: datetime, end: datetime) -> None:
        self.execute("UPDATE bookings SET start = ?, end = ? WHERE id = ? AND salon_id = ?",
                     (iso(start), iso(end), booking_id, salon_id))

    def booking_by_event(self, salon_id: int, event_id: str) -> dict | None:
        return self.one("SELECT * FROM bookings WHERE salon_id = ? AND event_id = ? ORDER BY id DESC LIMIT 1",
                        (salon_id, event_id))

    def bookings_between(self, salon_id: int, start: datetime, end: datetime) -> list[dict]:
        """Gebuchte Termine, deren Beginn grob im Zeitraum liegt (genaue Prüfung macht der Aufrufer)."""
        return self.all("SELECT * FROM bookings WHERE salon_id = ? AND status = 'booked' AND start >= ? AND start <= ?",
                        (salon_id, start.date().isoformat(), (end + timedelta(days=1)).date().isoformat()))

    def mark_booking(self, booking_id: int, salon_id: int, field: str, at: datetime | None = None) -> None:
        if field not in ("reminder_sent_at", "confirmed_at", "review_sent_at"):
            raise ValueError(field)
        self.execute(f"UPDATE bookings SET {field} = ? WHERE id = ? AND salon_id = ?",
                     (iso(at or utcnow()), booking_id, salon_id))

    def last_review_request(self, salon_id: int, customer_id: int) -> str | None:
        row = self.one("SELECT MAX(review_sent_at) AS t FROM bookings WHERE salon_id = ? AND customer_id = ?",
                       (salon_id, customer_id))
        return row["t"] if row else None

    # --- Warteliste ------------------------------------------------------------
    def add_waitlist(self, salon_id: int, service: str, staff_id: str, day: str, name: str, phone: str,
                     email: str) -> int:
        return self.execute(
            "INSERT INTO waitlist (salon_id, service, staff_id, day, name, phone, email, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (salon_id, service, staff_id, day, name, phone, email, iso(utcnow()))).lastrowid

    def waiting_for_day(self, salon_id: int, day: str) -> list[dict]:
        return self.all("SELECT * FROM waitlist WHERE salon_id = ? AND day = ? AND status IN ('waiting', 'offered') "
                        "ORDER BY id", (salon_id, day))

    def waitlist_upcoming(self, salon_id: int, from_day: str) -> list[dict]:
        return self.all("SELECT * FROM waitlist WHERE salon_id = ? AND day >= ? AND status IN ('waiting', 'offered') "
                        "ORDER BY day, id", (salon_id, from_day))

    def get_waitlist(self, wid: int, salon_id: int) -> dict | None:
        return self.one("SELECT * FROM waitlist WHERE id = ? AND salon_id = ?", (wid, salon_id))

    def update_waitlist(self, wid: int, salon_id: int, status: str, offered_start: str | None = None) -> None:
        if offered_start is None:
            self.execute("UPDATE waitlist SET status = ? WHERE id = ? AND salon_id = ?", (status, wid, salon_id))
        else:
            self.execute("UPDATE waitlist SET status = ?, offered_start = ? WHERE id = ? AND salon_id = ?",
                         (status, offered_start, wid, salon_id))

    def get_booking(self, booking_id: int, salon_id: int) -> dict | None:
        return self.one("SELECT * FROM bookings WHERE id = ? AND salon_id = ?", (booking_id, salon_id))

    def future_bookings(self, salon_id: int, customer_id: int, after: datetime) -> list[dict]:
        return self.all(
            "SELECT * FROM bookings WHERE salon_id = ? AND customer_id = ? AND status = 'booked' AND start > ? ORDER BY start",
            (salon_id, customer_id, iso(after)),
        )

    def bookings_by_event(self, salon_id: int) -> dict[str, dict]:
        rows = self.all("SELECT * FROM bookings WHERE salon_id = ? AND event_id IS NOT NULL", (salon_id,))
        return {r["event_id"]: r for r in rows}

    def count_bookings_since(self, salon_id: int, since: datetime, source: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM bookings WHERE salon_id = ? AND created_at >= ? AND status = 'booked'"
        params: list = [salon_id, iso(since)]
        if source:
            sql += " AND source = ?"
            params.append(source)
        return self.one(sql, params)["n"]

    # --- Folgetermine ------------------------------------------------------
    def add_followup(self, salon_id: int, customer_id: int, booking_id: int, due_at: datetime) -> int:
        cur = self.execute(
            "INSERT INTO followups (salon_id, customer_id, booking_id, due_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (salon_id, customer_id, booking_id, iso(due_at), iso(utcnow())),
        )
        return cur.lastrowid

    def due_followups(self, salon_id: int, now: datetime) -> list[dict]:
        return self.all(
            "SELECT * FROM followups WHERE salon_id = ? AND status = 'pending' AND due_at <= ? ORDER BY due_at",
            (salon_id, iso(now)),
        )

    def open_offer(self, salon_id: int, customer_id: int) -> dict | None:
        row = self.one(
            "SELECT * FROM followups WHERE salon_id = ? AND customer_id = ? AND status = 'sent' ORDER BY id DESC LIMIT 1",
            (salon_id, customer_id),
        )
        if row:
            row["options"] = json.loads(row["options"])
        return row

    def update_followup(self, followup_id: int, salon_id: int, status: str,
                        options: list | None = None, channel: str | None = None) -> None:
        if options is not None:
            self.execute(
                "UPDATE followups SET status = ?, options = ?, channel = ?, sent_at = ? WHERE id = ? AND salon_id = ?",
                (status, json.dumps(options), channel, iso(utcnow()), followup_id, salon_id),
            )
        else:
            self.execute("UPDATE followups SET status = ? WHERE id = ? AND salon_id = ?", (status, followup_id, salon_id))

    # --- Übergaben ---------------------------------------------------------
    def add_handoff(self, salon_id: int, customer_id: int, reason: str) -> int:
        cur = self.execute(
            "INSERT INTO handoffs (salon_id, customer_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (salon_id, customer_id, reason, iso(utcnow())),
        )
        return cur.lastrowid

    def open_handoffs(self, salon_id: int, customer_id: int | None = None) -> list[dict]:
        sql = """SELECT h.*, c.name AS customer_name, c.channel FROM handoffs h
                 JOIN customers c ON c.id = h.customer_id
                 WHERE h.salon_id = ? AND h.status = 'open'"""
        params: list = [salon_id]
        if customer_id is not None:
            sql += " AND h.customer_id = ?"
            params.append(customer_id)
        return self.all(sql + " ORDER BY h.id DESC", params)

    def resolve_handoffs(self, salon_id: int, customer_id: int) -> None:
        self.execute(
            "UPDATE handoffs SET status = 'resolved', resolved_at = ? WHERE salon_id = ? AND customer_id = ? AND status = 'open'",
            (iso(utcnow()), salon_id, customer_id),
        )

    # --- Benachrichtigungen für das Studio ---------------------------------
    def add_notification(self, salon_id: int, kind: str, title: str, body: str = "", link: str = "") -> int:
        cur = self.execute(
            "INSERT INTO notifications (salon_id, kind, title, body, link, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (salon_id, kind, title, body, link, iso(utcnow())),
        )
        return cur.lastrowid

    def notifications(self, salon_id: int, after_id: int = 0, limit: int = 50) -> list[dict]:
        return self.all(
            "SELECT * FROM notifications WHERE salon_id = ? AND id > ? ORDER BY id DESC LIMIT ?",
            (salon_id, after_id, limit),
        )

    def unread_notifications(self, salon_id: int) -> int:
        return self.one("SELECT COUNT(*) AS n FROM notifications WHERE salon_id = ? AND read_at IS NULL",
                        (salon_id,))["n"]

    def mark_notifications_read(self, salon_id: int) -> None:
        self.execute("UPDATE notifications SET read_at = ? WHERE salon_id = ? AND read_at IS NULL",
                     (iso(utcnow()), salon_id))

    # --- Versandprotokoll --------------------------------------------------
    def log_delivery(self, salon_id: int, customer_id: int | None, channel: str, kind: str,
                     recipient: str, ok: bool, error: str = "") -> None:
        self.execute(
            "INSERT INTO deliveries (salon_id, customer_id, channel, kind, recipient, ok, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (salon_id, customer_id, channel, kind, recipient, int(ok), error[:500], iso(utcnow())),
        )

    def deliveries(self, salon_id: int, limit: int = 50) -> list[dict]:
        return self.all("SELECT * FROM deliveries WHERE salon_id = ? ORDER BY id DESC LIMIT ?", (salon_id, limit))
