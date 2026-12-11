"""Verbinden mit einem Klick: Google (Kalender) und Meta (Facebook-Seite + Instagram) per OAuth.

Ablauf jeweils: Admin klickt „Свържи“ → Anmeldedialog des Anbieters → Rückkehr an
/admin/oauth/<anbieter>/callback mit einem Code → Code gegen Token tauschen → Auswahl
(Kalender bzw. Seite) → speichern. Tokens werden verschlüsselt in der Datenbank abgelegt.
"""
from __future__ import annotations

import base64
import json
from urllib.parse import urlencode

import httpx

from .config import Settings

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_CAL_LIST = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
GOOGLE_SCOPES = ("openid email https://www.googleapis.com/auth/calendar.events "
                 "https://www.googleapis.com/auth/calendar.calendarlist.readonly "
                 "https://www.googleapis.com/auth/gmail.send")
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
GMAIL_SEND = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
META_SCOPES = ("pages_show_list,pages_messaging,pages_manage_metadata,"
               "instagram_basic,instagram_manage_messages,business_management")


def _id_token_email(id_token: str) -> str:
    """E-Mail aus dem id_token lesen. Der Token kommt direkt von Google (HTTPS), daher ohne Signaturprüfung."""
    try:
        part = id_token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return str(data.get("email", ""))[:200]
    except (IndexError, ValueError):
        return ""


class OAuthError(Exception):
    """Fehler mit einer Meldung, die man der Inhaberin zeigen kann."""


class OAuth:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self.http = http or httpx.Client(timeout=15)

    # --- Google ----------------------------------------------------------------
    @property
    def google_ready(self) -> bool:
        return bool(self.s.google_client_id and self.s.google_client_secret)

    @property
    def google_redirect(self) -> str:
        return f"{self.s.base_url}/admin/oauth/google/callback"

    def google_url(self, state: str) -> str:
        return GOOGLE_AUTH + "?" + urlencode({
            "client_id": self.s.google_client_id, "redirect_uri": self.google_redirect,
            "response_type": "code", "scope": GOOGLE_SCOPES, "access_type": "offline",
            "prompt": "consent", "include_granted_scopes": "true", "state": state,
        })

    def google_exchange(self, code: str) -> dict:
        """Code -> {refresh_token, scopes, email}. Der Refresh-Token bleibt gültig, bis der Zugriff entzogen wird."""
        r = self.http.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
            "redirect_uri": self.google_redirect, "grant_type": "authorization_code",
        })
        data = self._json(r, "Google")
        if not data.get("refresh_token"):
            raise OAuthError("Google не върна дълготраен достъп. Опитайте отново.")
        return {"refresh_token": data["refresh_token"], "scopes": data.get("scope", ""),
                "email": _id_token_email(data.get("id_token", ""))}

    def gmail_send(self, refresh_token: str, msg) -> tuple[bool, str]:
        """Schickt eine E-Mail über das Gmail-Konto des Salons (nur Senden, kein Lesen)."""
        try:
            token = self.google_access(refresh_token)
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            r = self.http.post(GMAIL_SEND, json={"raw": raw}, headers={"Authorization": f"Bearer {token}"})
            self._json(r, "Gmail")
            return True, ""
        except (OAuthError, httpx.HTTPError) as exc:
            return False, f"Gmail: {exc}"[:300]

    def google_access(self, refresh_token: str) -> str:
        r = self.http.post(GOOGLE_TOKEN, data={
            "refresh_token": refresh_token, "client_id": self.s.google_client_id,
            "client_secret": self.s.google_client_secret, "grant_type": "refresh_token",
        })
        return self._json(r, "Google")["access_token"]

    def google_calendars(self, refresh_token: str) -> list[dict]:
        """Kalender, in die das Konto schreiben darf: [{id, name, primary}]"""
        token = self.google_access(refresh_token)
        r = self.http.get(GOOGLE_CAL_LIST, params={"minAccessRole": "writer"},
                          headers={"Authorization": f"Bearer {token}"})
        items = self._json(r, "Google").get("items", [])
        cals = [{"id": c["id"], "name": c.get("summaryOverride") or c.get("summary") or c["id"],
                 "primary": bool(c.get("primary"))} for c in items]
        return sorted(cals, key=lambda c: (not c["primary"], c["name"].lower()))

    # --- Meta (Facebook Login) ---------------------------------------------------
    @property
    def meta_ready(self) -> bool:
        return bool(self.s.meta_app_id and self.s.meta_app_secret)

    @property
    def meta_redirect(self) -> str:
        return f"{self.s.base_url}/admin/oauth/meta/callback"

    def _graph(self, path: str) -> str:
        return f"https://graph.facebook.com/{self.s.meta_graph_version}/{path}"

    def meta_url(self, state: str) -> str:
        """Facebook Login for Business (mit META_CONFIG_ID: Auswahl von Portfolio, Seite und Instagram
        im Meta-Business-Fenster), sonst klassischer Login mit Berechtigungsliste."""
        params = {"client_id": self.s.meta_app_id, "redirect_uri": self.meta_redirect,
                  "state": state, "response_type": "code"}
        if self.s.meta_config_id:
            params["config_id"] = self.s.meta_config_id
        else:
            params["scope"] = META_SCOPES
        return f"https://www.facebook.com/{self.s.meta_graph_version}/dialog/oauth?" + urlencode(params)

    def meta_exchange(self, code: str) -> str:
        """Code -> langlebiger Benutzer-Token (ca. 60 Tage). Daraus abgeleitete Seiten-Tokens laufen nicht ab."""
        r = self.http.get(self._graph("oauth/access_token"), params={
            "client_id": self.s.meta_app_id, "client_secret": self.s.meta_app_secret,
            "redirect_uri": self.meta_redirect, "code": code,
        })
        short = self._json(r, "Meta")["access_token"]
        r = self.http.get(self._graph("oauth/access_token"), params={
            "grant_type": "fb_exchange_token", "client_id": self.s.meta_app_id,
            "client_secret": self.s.meta_app_secret, "fb_exchange_token": short,
        })
        return self._json(r, "Meta")["access_token"]

    def meta_pages(self, user_token: str) -> list[dict]:
        """Seiten des Kontos mit Seiten-Token und verknüpftem Instagram: [{id, name, token, ig_id, ig_name}]"""
        r = self.http.get(self._graph("me/accounts"), params={
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "limit": 100, "access_token": user_token,
        })
        pages = []
        for p in self._json(r, "Meta").get("data", []):
            ig = p.get("instagram_business_account") or {}
            pages.append({"id": p["id"], "name": p.get("name", p["id"]), "token": p.get("access_token", ""),
                          "ig_id": ig.get("id", ""), "ig_name": ig.get("username", "")})
        return pages

    # --- intern --------------------------------------------------------------------
    @staticmethod
    def _json(r: httpx.Response, who: str) -> dict:
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or "error" in data:
            err = data.get("error")
            msg = (err.get("message") if isinstance(err, dict) else data.get("error_description") or err) or r.text[:200]
            raise OAuthError(f"{who}: {msg}")
        return data
