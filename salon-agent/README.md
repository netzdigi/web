# Salon Асистент – KI-Rezeption für mehrere Studios

Eine Plattform, auf der **beliebig viele Beauty-Studios** ihre eigene virtuelle Rezeptionistin haben:
Sie antwortet Kundinnen **auf Bulgarisch** in Instagram und Facebook, bucht Termine im
**eingebauten Kalender** (oder auf Wunsch in Google Calendar) des Studios, schickt **Bestätigungen per E-Mail und SMS** und schlägt
**Folgetermine 25–30 Tage später** vor. Jedes Studio hat einen **eigenen Login** im Admin-Bereich.

## Schnell anschauen (ohne Einrichtung)

```bash
pip install -r requirements.txt
python -m app.demo
```
Dann http://localhost:8000/admin öffnen:
- Studio-Login: `bella@demo.bg` / `demo-passwort`
- Super-Admin: `admin@demo.bg` / `demo-passwort`

Der Demo-Server hat Beispieldaten (Termine, Chats, eine offene Übergabe). Nichts wird verschickt.
Mit gesetztem `ANTHROPIC_API_KEY` antwortet die KI im Demo-Modus echt, sonst mit einem Platzhalter.

Den Agenten im Terminal testen: `python -m app.cli chat` (braucht `ANTHROPIC_API_KEY`).
Qualitätstest mit dem echten Modell (30 Gesprächs-Szenarien, Bericht in `eval/report.md`):
`ANTHROPIC_API_KEY=sk-ant-... python -m eval.run_eval`
Tests: `python -m pytest -q tests` (114 Tests).

Im Admin unter **Разговори** gibt es außerdem einen **Test-Chat**: Das Studio schreibt als Kundin und sieht,
wie die KI antwortet (es wird nichts verschickt, Buchungen landen aber im Kalender).

## Wer sieht was

| Rolle | Kann |
|---|---|
| **Super-Admin** (du) | Studios anlegen, aktivieren/stoppen, in jedes Studio hineinschauen |
| **Studio** (Inhaberin) | Nur das eigene Studio: Übersicht, Termine, Chats, Kundinnen, Einstellungen, Kanäle |

Die Trennung ist in der Datenbank verankert: Jede Kundin, jede Nachricht und jede Buchung gehört zu
genau einem Studio, und jede Admin-Abfrage filtert nach dem Studio der eingeloggten Person.

## Der Admin-Bereich (Bulgarisch, für die Studios)

| Seite | Inhalt |
|---|---|
| **Начало** (Übersicht) | Einrichtungs-Checkliste, Zahlen der letzten 30 Tage, heutige Termine, offene Übergaben |
| **Календар** | Eingebauter Wochenkalender: neue Termine, verschieben (Kundin wird informiert), absagen, Zeit blockieren, Filter pro Mitarbeiterin. Termine der KI landen automatisch hier. iCal-Abo-Link fürs Handy/Outlook unter „Интеграции“. Umgekehrt: iPhone-/iCloud-Kalender per Link einbinden („Публичен календар“) – diese Zeiten vergibt die KI nicht (nur lesen, Hintergrund-Sync alle 5 Min.; Abo aufs iPhone per Antippen oder per E-Mail-Link) |
| **Онлайн записване** | Öffentliche Buchungsseite pro Salon `/b/<kurzname>`: Leistung → Mitarbeiterin → Tag → freie Uhrzeit → Name/Telefon/E-Mail. Warteliste, wenn ein Tag voll ist (bei Absage bekommen Wartende sofort ein Angebot). Link unter „Интеграции“ |
| **Erinnerung & Bewertungen** | Erinnerung 12/24/48 h vorher (E-Mail + SMS) mit „Ще дойда ✓“ / „Откажи“; nach dem Besuch Bitte um Google-Bewertung (Link in „Настройки“, max. alle 3 Monate pro Kundin) |
| **Клиенти** | Liste mit letztem Besuch, Leistung, nächstem Termin; Telefonnummer antippen = anrufen. Klick öffnet die Kundenkarte (Historie, Absagen mit Grund, Lieblingsleistung, Daten bearbeiten) |
| **Часове** (Termine) | Termine aus Google Calendar für 1/7/14/30 Tage, markiert ob von der KI oder von Hand |
| **Разговори** (Chats) | Alle Unterhaltungen; Filter „wartet auf Sie“. Im Chat: selbst antworten, KI pausieren/aktivieren, Übergabe als erledigt markieren |
| **Екип** (Team) | Mitarbeiterinnen mit Funktion, Leistungen, Arbeitstagen und optional eigenem Google Kalender. Die KI bucht parallel bei der passenden freien Person und nennt sie |
| **Клиенти** (Kundinnen) | Suche nach Name/Telefon/E-Mail, Anzahl Termine, letzter Termin |
| **Настройки** (Einstellungen) | Salon-Infos (auch für die KI), Öffnungszeiten, Buchungsregeln, Folgetermin-Tage und Uhrzeit, Bestätigungskanäle, Leistungen mit Dauer und Preis |
| **Канали** (Kanäle) | Google-Kalender-ID, Facebook-/Instagram-IDs und Token, SMS-Absender, E-Mail für Benachrichtigungen; Knopf „Kalender prüfen“; Protokoll der Bestätigungen |
| **Профил** | Passwort ändern |

Antwortet das Studio selbst im Chat, pausiert die KI für diese Kundin automatisch, damit sich
beide nicht in die Quere kommen. Bei Instagram/Facebook ist eine Antwort nur bis 24 Stunden nach
der letzten Nachricht der Kundin möglich (Meta-Regel); die Seite zeigt das an.

## Einrichtung auf einem Server

1. **Server mit HTTPS** (z. B. kleiner VPS, Railway, Render). Docker:
   `docker build -t salon-agent . && docker run --env-file .env -v salondata:/data -e DATABASE_PATH=/data/salon.db -p 8000:8000 salon-agent`
   Ohne Docker: `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000`
   **Datenbank:** ohne weitere Angabe SQLite (`DATABASE_PATH`). Für dauerhafte Daten auf Gratis-Servern
   PostgreSQL, z. B. **Supabase** (Gratis-Plan, Region Frankfurt): Supabase → *Connect* → **Session pooler**
   kopieren, Passwort einsetzen und als `DATABASE_URL` eintragen. Tabellen legt die App selbst an und
   sperrt die öffentliche Supabase-Data-API (Row Level Security).
2. **`.env`** aus `.env.example` erstellen. Wichtig: `APP_SECRET_KEY` (lang, zufällig, danach nie
   mehr ändern, weil damit die Tokens verschlüsselt sind), `BASE_URL`, `ADMIN_EMAIL`/`ADMIN_PASSWORD`
   für den ersten Super-Admin.
3. **Einmal für die ganze Plattform:**
   - Claude-API-Schlüssel (console.anthropic.com)
   - Google: Projekt + Calendar API + **ein Service-Account** (JSON-Datei)
   - Meta: **eine App** mit Messenger + Instagram; Webhook `BASE_URL/webhook/meta`, Abo `messages`;
     für echte Kundinnen die App-Prüfung (App Review)
   - Twilio-Konto für SMS, SMTP-Konto für E-Mails
4. **Pro Studio** (im Admin unter „Всички салони“ anlegen, dann loggt sich die Inhaberin ein):
   - Kalender: ohne Einrichtung aktiv (eingebaut). Optional Google Calendar: unter „Интеграции“ auf „Свържи с Google“ klicken und den Kalender wählen
     (`ANLEITUNG-GOOGLE.md`), oder alternativ den Kalender mit der E-Mail des Service-Accounts teilen
     (Recht „Änderungen an Terminen vornehmen“), Kalender-ID eintragen, „Kalender prüfen“
   - Facebook-Seite/Instagram: Page-ID, Instagram-ID und Page Token eintragen, dann „Свържи Facebook / Instagram“
     (Schritt für Schritt: `ANLEITUNG-FACEBOOK-INSTAGRAM.md`)
   - SMS-Absendername (max. 11 Zeichen, vorher bei Twilio für Bulgarien prüfen)

**Erste Zugänge anlegen:** `python -m app.cli setup DEINE@EMAIL --name "Dein Name"` legt deinen Hauptaccount
(Hersteller, sieht alle Salons) und einen „Тест Салон“ mit Test-Login an und zeigt die Passwörter einmal an.
Weitere Profile und Zugriffe verwaltest du danach im Admin unter **Профили**.

Alternativ per Kommandozeile: `python -m app.cli create-superadmin EMAIL`, `python -m app.cli run-followups`,
`python -m app.cli import-salon salon.yaml INHABERIN@EMAIL` (`salon.yaml` ist auch die Vorlage
für die Beispiel-Leistungen neuer Studios).

## Kosten und Grenzen, die du kennen solltest

- **Claude:** Modell aus `ANTHROPIC_MODEL` (Standard `claude-sonnet-5-5`) mit niedriger Denk-Stufe
  (`effort: low`) – das reicht für Chat und hält die Kosten klein. Lehnt das Modell eine Anfrage ab,
  springt serverseitig automatisch ein Ersatzmodell ein (`fallbacks: "default"`); klappt auch das nicht,
  bekommt die Kundin eine höfliche Standardantwort und das Studio übernimmt.

- **Instagram/Facebook:** Nachrichten nur innerhalb von 24 Stunden nach der Kundin; Folgetermine
  gehen deshalb per SMS/E-Mail.
- **SMS:** Kyrillische SMS haben 70 Zeichen pro Teil; die Texte sind kurz gehalten.
- **Absagen/Verschieben:** Kundinnen sagen selbst ab – im Chat (nach Rückfrage) oder per Link „Откажи часа“ in der
  Bestätigungs-E-Mail. Ein Grund ist Pflicht und steht in der Nachricht ans Studio. Online-Absage bis X Stunden vorher (Einstellungen, Standard 12 h), danach übernimmt das Studio.
  Beim Verschieben bucht die KI zuerst den neuen Termin und sagt erst dann den alten ab.
- **Ein Server, eine SQLite-Datenbank:** gut für Dutzende Studios. Für deutlich mehr später auf
  PostgreSQL umstellen.

## Sicherheit

- Passwörter mit scrypt gehasht, Login-Sperre nach 10 Fehlversuchen (10 Min.), Sitzungscookie
  signiert, alle Formulare mit CSRF-Schutz.
- Meta- und Google-Tokens verschlüsselt in der Datenbank, im Admin nie im Klartext angezeigt.
- Der Meta-Webhook prüft die Signatur jeder Nachricht.

## Datenschutz (DSGVO)
Gespeichert werden Name, Telefon, E-Mail und Chatverlauf der Kundinnen. Du bist Auftragsverarbeiter
der Studios: Auftragsverarbeitungsvertrag mit jedem Studio, Datenschutzhinweis, Einwilligung bzw.
Abmeldemöglichkeit für Folgetermin-Nachrichten. Bitte juristisch prüfen lassen.

## Projektstruktur

```
app/main.py           Webserver, Landingpage (/), Webhook (/webhook/meta)
app/admin.py          Admin-Bereich (Login, Seiten, Super-Admin)
app/templates/        HTML-Seiten des Admin-Bereichs (Bulgarisch)
app/tenants.py        baut pro Studio Agent, Kalender und Versand; tägliche Folgetermine
app/agent.py          KI-Agent mit bulgarischem System-Prompt und Werkzeugen
app/booking.py        Buchung, Bestätigungen, Folgetermine
app/slots.py          freie Termine berechnen, bulgarische Datumsformate
app/calendar_service.py  Eingebauter Kalender (SQLite), Google Calendar, Test-Kalender
app/messaging.py      Meta, SMS (Twilio), E-Mail
app/db.py             Datenbank (Studios, Benutzer, Kundinnen, Chats, Übergaben …)
app/demo.py           Demo-Server mit Beispieldaten
app/cli.py            Hilfsbefehle
salon.yaml            Vorlage für Leistungen/Öffnungszeiten neuer Studios
tests/                114 automatische Tests
```
