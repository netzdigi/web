# Facebook und Instagram verbinden

Diese Anleitung verbindet die Facebook-Seite und das Instagram-Konto eines Studios mit Salon Асистент.
Die Meta-App legst du **einmal für die ganze Plattform** an (Schritte 2–4). Danach verbindest du
jedes Studio in wenigen Minuten (Schritte 5–7).

> Meta ändert die Menüs im Entwickler-Portal öfter. Wenn ein Name nicht genau passt, such nach dem
> fett gedruckten Begriff.

## 0. Voraussetzung: Der Server läuft online

Meta schickt Nachrichten nur an eine öffentliche **HTTPS-Adresse**. Der Server muss also schon laufen
(z. B. bei Render oder Railway), und in der `.env` stehen:

```
BASE_URL=https://deine-adresse
META_APP_SECRET=          # kommt aus Schritt 2
META_VERIFY_TOKEN=ein-beliebiges-geheimes-wort
META_GRAPH_VERSION=v21.0
```

Test: `https://deine-adresse/health` zeigt `{"ok":true}`.

## 1. Instagram und Facebook-Seite vorbereiten (pro Studio)

1. Instagram-App → Einstellungen → **Kontotyp**: auf **Business** (oder Creator) umstellen.
2. Instagram mit der **Facebook-Seite** des Studios verknüpfen (Meta Business Suite → Einstellungen →
   Konten → Instagram-Konten → Verbinden).
3. Instagram-App → Einstellungen → **Nachrichten und Story-Antworten** → **Nachrichtensteuerung** →
   **Verbundene Tools: Zugriff auf Nachrichten erlauben** einschalten. Ohne diesen Schalter kommen
   keine Instagram-Nachrichten an.

## 2. Meta-App anlegen (einmalig)

1. Auf **developers.facebook.com** anmelden → **Meine Apps** → **App erstellen**.
2. Typ **Business** wählen, Namen vergeben (z. B. „Salon Асистент“) und dein Business-Portfolio auswählen.
3. **App-Einstellungen → Allgemein**: Den **App-Geheimcode** in die `.env` als `META_APP_SECRET`
   eintragen und den Server neu starten. Dort auch eine **Datenschutzrichtlinien-URL** eintragen
   (wird für die Prüfung in Schritt 8 gebraucht).

## 3. Produkte hinzufügen (einmalig)

Im App-Dashboard unter **Produkte hinzufügen**:

- **Messenger** → Einrichten
- **Instagram** → Einrichten (Variante **„Instagram-API mit Facebook-Login“** bzw. „Messenger API for Instagram“)

## 4. Webhook eintragen (einmalig)

Bei **Messenger → Webhooks** und bei **Instagram → Webhooks**:

| Feld | Wert |
|---|---|
| Callback-URL | `https://deine-adresse/webhook/meta` |
| Verifizierungs-Token | genau der Wert von `META_VERIFY_TOKEN` |

Auf **Bestätigen und speichern** klicken. Klappt das nicht, stimmt meist das Token nicht oder der Server
ist nicht erreichbar.

Danach die Felder **messages** und **messaging_postbacks** abonnieren (bei Messenger und bei Instagram).

## 5a. Empfohlen: „Свържи с Facebook“ (pro Studio, ein Klick)

Einmalig für die Plattform: In der Meta-App das Produkt **Facebook Login for Business** hinzufügen und
als **Gültige OAuth-Weiterleitungs-URI** `https://deine-adresse/admin/oauth/meta/callback` eintragen.
Die **App-ID** (App-Einstellungen → Allgemein) als `META_APP_ID` in die `.env` schreiben und den Server neu starten.

Dann pro Studio: Admin → **Интеграции** → **„Свържи с Facebook“** → mit dem Facebook-Konto anmelden,
das die Seite verwaltet → Berechtigungen bestätigen → Seite auswählen. Page Token, Page ID und das
verknüpfte Instagram-Konto werden automatisch übernommen, die Seite wird bei der App angemeldet.
Die Schritte 5 bis 7 entfallen dann.

## 5. Page Access Token holen (pro Studio, manueller Weg)

1. **Messenger → Messenger-API-Einstellungen → Zugriffsschlüssel generieren**: Die Facebook-Seite des
   Studios hinzufügen und auf **Token generieren** klicken. Der Token beginnt mit `EAA…` und läuft nicht ab.
   Gib ihn niemandem weiter.
2. Folgende Berechtigungen müssen dabei erteilt sein: `pages_messaging`, `pages_manage_metadata`,
   `pages_show_list`, `instagram_basic`, `instagram_manage_messages`.

## 6. IDs herausfinden (pro Studio)

- **Facebook Page ID**: Facebook-Seite → **Info** → **Seitentransparenz** (oder sie steht in den
  Messenger-API-Einstellungen neben dem Seitennamen).
- **Instagram ID**: Im **Graph API Explorer** (developers.facebook.com/tools/explorer) mit dem Page
  Token aus Schritt 5 abfragen:
  `GET /DEINE_PAGE_ID?fields=instagram_business_account`
  Die Zahl bei `instagram_business_account → id` ist die Instagram ID.

## 7. Im Admin eintragen und verbinden (pro Studio)

1. Im Admin anmelden → **Канали**.
2. **Facebook Page ID**, **Instagram ID** und **Page Access Token** eintragen → **Запази**.
3. Auf **„Свържи Facebook / Instagram“** klicken. Damit meldet der Server die Seite bei der Meta-App an.
   Grün heißt: verbunden.
4. Testen: Mit deinem eigenen Facebook-/Instagram-Konto an die Seite schreiben. Die Antwort der
   Assistentin kommt nach ein paar Sekunden, und das Gespräch erscheint im Admin unter **Разговори**.

> Solange die App im **Entwicklungsmodus** ist, antwortet sie nur Personen mit einer Rolle in der App
> (Admin, Entwickler, Tester). Weitere Tester fügst du unter **App-Rollen** hinzu.

## 8. Für echte Kundinnen freischalten (einmalig)

1. **Unternehmensverifizierung** im Meta Business Manager abschließen.
2. **App-Prüfung → Berechtigungen und Funktionen**: **Advanced Access** beantragen für
   `pages_messaging`, `pages_manage_metadata`, `instagram_basic`, `instagram_manage_messages`.
   Meta verlangt pro Berechtigung eine kurze Beschreibung und ein Bildschirmvideo: Kundin schreibt →
   Assistentin antwortet → Termin erscheint im Admin.
3. Nach der Freigabe die App oben auf **Live** stellen.

Das dauert meist einige Tage, manchmal ein paar Wochen.

## Gut zu wissen

- **24-Stunden-Regel von Meta:** Auf Facebook und Instagram darf nur bis 24 Stunden nach der letzten
  Nachricht der Kundin geantwortet werden. Der Server hält sich daran und schickt Folgetermin-Angebote
  danach per SMS oder E-Mail.
- **Ein Studio, eine Seite:** Jede Page ID und Instagram ID kann nur einem Studio gehören. Der Admin
  lehnt doppelte IDs ab.
- **Token ändern:** Einfach den neuen Token unter „Канали“ eintragen und speichern. Ein leeres Feld
  lässt den alten Token unverändert.

## Wenn es nicht klappt

| Problem | Ursache |
|---|---|
| Webhook lässt sich nicht bestätigen | `META_VERIFY_TOKEN` stimmt nicht, oder der Server ist nicht per HTTPS erreichbar |
| Nachrichten kommen nicht an | Seite nicht angemeldet („Свържи Facebook / Instagram“ klicken) oder Feld `messages` nicht abonniert |
| Nur Instagram kommt nicht an | Schalter „Zugriff auf Nachrichten erlauben“ in der Instagram-App aus, oder Instagram ID fehlt |
| Antwort kommt nicht an, Gespräch ist im Admin | Token falsch oder abgelaufen; unter „Канали → Изпратени съобщения“ steht die Fehlermeldung von Meta |
| Fremde Personen bekommen keine Antwort | App noch im Entwicklungsmodus (Schritt 8) |
| Server meldet 403 im Log | `META_APP_SECRET` falsch: Die Signatur der Nachricht passt nicht |
