# Google Calendar verbinden

Es gibt zwei Wege. **Empfohlen ist „Mit Google verbinden“**: Die Inhaberin klickt im Admin unter
**Интеграции** auf „Свържи с Google“, meldet sich bei Google an und wählt ihren Kalender aus.

## Einmalig für die Plattform: OAuth-Client anlegen

1. **console.cloud.google.com** → Projekt anlegen (z. B. „Salon Асистент“).
2. **APIs und Dienste → Bibliothek** → **Google Calendar API** aktivieren.
3. **APIs und Dienste → OAuth-Zustimmungsbildschirm** (bzw. **Google Auth Platform**):
   - Typ **Extern**, App-Name, Support-E-Mail, Logo, Link zur Datenschutzerklärung.
   - Bereiche (Scopes) hinzufügen: `.../auth/calendar.events` und `.../auth/calendar.calendarlist.readonly`.
   - Solange die App im Modus **Testen** ist, können sich nur eingetragene **Testnutzer** verbinden
     (bis zu 100). Für alle Salons die App **veröffentlichen** und die **Google-Überprüfung** beantragen
     (Kalender-Bereiche gelten als „sensibel“; die Prüfung dauert meist einige Tage).
4. **APIs und Dienste → Anmeldedaten → Anmeldedaten erstellen → OAuth-Client-ID**:
   - Typ **Webanwendung**
   - **Autorisierte Weiterleitungs-URI:** `https://deine-adresse/admin/oauth/google/callback`
5. Client-ID und Client-Secret in die `.env`:
   ```
   GOOGLE_CLIENT_ID=...apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=...
   ```
   Server neu starten. Im Admin erscheint dann der Knopf **„Свържи с Google“**.

## Pro Studio

Admin → **Интеграции** → **Свържи с Google** → Google-Konto wählen → Zugriff erlauben → Kalender
auswählen → **„Използвай този календар“**. Mit **„Провери връзката“** testen.

Der Zugriff bleibt bestehen, bis die Inhaberin ihn unter myaccount.google.com → Sicherheit →
Drittanbieter-Apps entzieht oder im Admin auf **„Прекъсни“** klickt.

## Alternative: Service-Account (ohne Google-Prüfung)

Ein Service-Account für alle Studios (`GOOGLE_CREDENTIALS_FILE`). Jede Inhaberin teilt ihren Kalender
mit der E-Mail des Service-Accounts (Recht „Änderungen an Terminen vornehmen“) und trägt die
Kalender-ID unter **Интеграции → Ръчна настройка** ein.
