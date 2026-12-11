# Salon Асистент – Projektkontext für Claude Code

Multi-Studio-Plattform: KI-Rezeption für Beauty-Salons in Bulgarien. Kundinnen schreiben über
Instagram / Facebook Messenger, der Agent (Claude) antwortet auf Bulgarisch, bucht im
eingebauten Kalender (oder Google Calendar), bestätigt per E-Mail/SMS und schlägt Folgetermine (25–30 Tage) vor.
Jedes Studio hat einen eigenen Login im Admin-Bereich (FastAPI + Jinja2, UI auf Bulgarisch).

## Befehle
- Tests: `python -m pytest -q tests` (müssen immer grün sein)
- Demo mit Beispieldaten: `python -m app.demo` → http://localhost:8000/admin
  (bella@demo.bg / demo-passwort, admin@demo.bg / demo-passwort)
- Agent im Terminal: `python -m app.cli chat` (braucht ANTHROPIC_API_KEY)
- Server: `uvicorn app.main:create_app --factory --port 8000`

## Architektur
- `app/main.py` – App-Fabrik, Landingpage `/`, Webhook `/webhook/meta` (eine Meta-App, Routing über entry.id → meta_page_id/meta_ig_id)
- `app/admin.py` + `app/templates/` – Admin. `ctx(request)` liefert (user, salon_id) und
  erzwingt die Mandanten-Trennung; jede POST-Route ruft `form_checked` (CSRF)
- `app/tenants.py` – `Registry.get(salon_id)` baut pro Anfrage Tenant (Config aus DB,
  Kalender gecacht, Sender, Agent). `run_due_followups()` läuft alle 5 Min. (APScheduler)
- `app/agent.py` – System-Prompt (Bulgarisch) + Tools: find_free_slots, book_appointment,
  get_my_appointments, handoff_to_human
- `app/booking.py` – Buchung (Lock + erneute Prüfung gegen Doppelbuchung), Bestätigungen,
  Folgetermine. `app/slots.py` – reine Slot-Logik (KI erfindet nie Uhrzeiten)
- `app/db.py` – SQLite (lokal/Tests) oder PostgreSQL/Supabase, wenn `DATABASE_URL` gesetzt ist
  (Abfragen bleiben im SQLite-Stil, `pg_sql()` übersetzt; Postgres-Tests: `TEST_DATABASE_URL=postgresql://… pytest`); Tokens mit Fernet (Schlüssel aus APP_SECRET_KEY) verschlüsselt,
  Passwörter scrypt
- `app/messaging.py` – RealSender (Meta Graph, Twilio, SMTP; Gmail-API über das Google-Konto des Salons) / RecordingSender (Demo/Tests)

## Regeln
- Jede DB-Abfrage im Admin nach `salon_id` filtern; Kundinnen nur via `get_customer(cid, sid)`.
- Texte für Kundinnen und Studio-UI auf Bulgarisch; Code-Kommentare/README auf Deutsch.
- Keine echten Nachrichten in Tests: RecordingSender, MemoryCalendar, Fake-LLM (`tests/conftest.py`).
- Meta: Nachrichten nur < 24 h nach letzter Kundennachricht → Folgetermine per SMS/E-Mail.
- Neue Features immer mit Test in `tests/`.

## Offene Ideen
Absagen/Verschieben durch den Agenten, Erinnerung 24 h vorher, mehrere Mitarbeiterinnen
(Kalender pro Person), Google-Bewertungsanfrage, Passwort-Reset per E-Mail.
