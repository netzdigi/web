"""Verbinden mit einem Klick: Google (Kalender) und Meta (Facebook-Seite + Instagram) per OAuth.

Ablauf jeweils: Admin klickt „Свържи“ → Anmeldedialog des Anbieters → Rückkehr an
/admin/oauth/<anbieter>/callback mit einem Code → Code gegen Token tauschen → Auswahl
(Kalender bzw. Seite) → speichern. Tokens werden verschlüsselt in der Datenbank abgelegt.
"""
from __future__ import annotations

from urllib.parse import urlencode

import httpx

from .config import Settings

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_CAL_LIST = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
GOOGLE_SCOPES = ("https://www.googleapis.com/auth/calendar.events "
                 "https://www.googleapis.com/auth/calendar.calendarlist.readonly")
META_SCOPES = ("pages_show_list,pages_messaging,pages_manage_metadata,"
               "instagram_basic,instagram_manage_messages,business_management")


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

    def google_exchange(self, code: str) -> str:
        """Code -> Refresh-Token (bleibt gültig, bis die Inhaberin den Zugriff entzieht)."""
        r = self.http.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
            "redirect_uri": self.google_redirect, "grant_type": "authorization_code",
        })
        data = self._json(r, "Google")
        if not data.get("refresh_token"):
            raise OAuthError("Google не върна дълготраен достъп. Опитайте отново.")
        return data["refresh_token"]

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
        return f"https://www.facebook.com/{self.s.meta_graph_version}/dialog/oauth?" + urlencode({
            "client_id": self.s.meta_app_id, "redirect_uri": self.meta_redirect,
            "state": state, "scope": META_SCOPES, "response_type": "code",
        })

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
