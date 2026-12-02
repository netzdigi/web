"""Versand: Viber, Meta (Facebook/Instagram), SMS (Twilio), E-Mail (SMTP).

RealSender schickt wirklich, RecordingSender merkt sich nur alles (Demo und Tests).
Jede Methode gibt (ok, fehlermeldung) zurück und wirft nie.
"""
from __future__ import annotations

import logging
import re
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import Protocol

import httpx

from .config import Settings

log = logging.getLogger(__name__)

VIBER_API = "https://chatapi.viber.com/pa"


def normalize_phone_bg(phone: str) -> str:
    """'0888 123 456' -> '+359888123456'; leere/ungültige Nummern -> ''."""
    digits = re.sub(r"[^\d+]", "", phone or "")
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if digits.startswith("0") and len(digits) == 10:
        digits = "+359" + digits[1:]
    elif digits.startswith("359"):
        digits = "+" + digits
    return digits if re.fullmatch(r"\+\d{8,15}", digits) else ""


class Sender(Protocol):
    def send_viber(self, token: str, receiver: str, text: str) -> tuple[bool, str]: ...
    def send_meta(self, page_token: str, recipient: str, text: str) -> tuple[bool, str]: ...
    def send_sms(self, sender_name: str, phone: str, text: str) -> tuple[bool, str]: ...
    def send_email(self, to: str, subject: str, text: str, html: str | None = None, ics: str | None = None,
                   reply_to: str | None = None, from_name: str | None = None) -> tuple[bool, str]: ...
    def set_viber_webhook(self, token: str, url: str) -> tuple[bool, str]: ...
    def subscribe_meta_page(self, page_id: str, page_token: str) -> tuple[bool, str]: ...


@dataclass
class RecordingSender:
    """Schickt nichts, merkt sich alles."""

    sent: list[dict] = field(default_factory=list)
    fail_channels: set[str] = field(default_factory=set)

    def _record(self, channel: str, **data) -> tuple[bool, str]:
        self.sent.append({"channel": channel, **data})
        if channel in self.fail_channels:
            return False, "simulierter Fehler"
        return True, ""

    def send_viber(self, token, receiver, text):
        return self._record("viber", to=receiver, text=text)

    def send_meta(self, page_token, recipient, text):
        return self._record("meta", to=recipient, text=text)

    def send_sms(self, sender_name, phone, text):
        return self._record("sms", to=phone, sender=sender_name, text=text)

    def send_email(self, to, subject, text, html=None, ics=None, reply_to=None, from_name=None):
        data = {"to": to, "subject": subject, "text": text}
        if html:
            data["html"] = html
        if ics:
            data["ics"] = ics
        if reply_to:
            data["reply_to"] = reply_to
        if from_name:
            data["from_name"] = from_name
        return self._record("email", **data)

    def set_viber_webhook(self, token, url):
        return self._record("viber_webhook", url=url)

    def subscribe_meta_page(self, page_id, page_token):
        return self._record("meta_subscribe", page=page_id)

    def to(self, channel: str) -> list[dict]:
        return [m for m in self.sent if m["channel"] == channel]


def build_email(sender: str, to: str, subject: str, text: str, html: str | None = None, ics: str | None = None,
                reply_to: str | None = None, from_name: str | None = None) -> EmailMessage:
    """E-Mail mit Text, HTML und optionaler Kalenderdatei (für SMTP und Gmail gleich)."""
    msg = EmailMessage()
    if from_name:  # Absendername = Name des Studios
        sender = formataddr((from_name, parseaddr(sender)[1])) if sender else from_name
    if sender:
        msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    if ics:
        msg.add_attachment(ics.encode("utf-8"), maintype="text", subtype="calendar", filename="chas.ics")
    return msg


class RealSender:
    def __init__(self, settings: Settings):
        self.s = settings
        self.http = httpx.Client(timeout=15)

    def send_viber(self, token, receiver, text):
        if not token:
            return False, "няма Viber токен"
        try:
            r = self.http.post(
                f"{VIBER_API}/send_message",
                headers={"X-Viber-Auth-Token": token},
                json={"receiver": receiver, "type": "text", "text": text,
                      "sender": {"name": "Рецепция"}},
            )
            data = r.json()
            if data.get("status") == 0:
                return True, ""
            return False, f"Viber: {data.get('status_message', r.text)}"
        except Exception as exc:  # noqa: BLE001
            log.exception("Viber-Versand fehlgeschlagen")
            return False, f"Viber: {exc}"

    def set_viber_webhook(self, token, url):
        try:
            r = self.http.post(
                f"{VIBER_API}/set_webhook",
                headers={"X-Viber-Auth-Token": token},
                json={"url": url, "send_name": True,
                      "event_types": ["delivered", "seen", "failed", "subscribed",
                                      "unsubscribed", "conversation_started"]},
            )
            data = r.json()
            if data.get("status") == 0:
                return True, ""
            return False, data.get("status_message", r.text)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def subscribe_meta_page(self, page_id, page_token):
        """Meldet die Facebook-Seite bei der Meta-App an, damit Nachrichten (auch Instagram) ankommen."""
        if not (page_id and page_token):
            return False, "липсва Page ID или Page Token"
        try:
            r = self.http.post(
                f"https://graph.facebook.com/{self.s.meta_graph_version}/{page_id}/subscribed_apps",
                params={"access_token": page_token, "subscribed_fields": "messages,messaging_postbacks"},
            )
            if r.status_code == 200 and r.json().get("success"):
                return True, ""
            return False, f"Meta: {r.text[:300]}"
        except Exception as exc:  # noqa: BLE001
            return False, f"Meta: {exc}"

    def send_meta(self, page_token, recipient, text):
        if not page_token:
            return False, "няма Page Token"
        try:
            r = self.http.post(
                f"https://graph.facebook.com/{self.s.meta_graph_version}/me/messages",
                params={"access_token": page_token},
                json={"recipient": {"id": recipient}, "message": {"text": text[:2000]},
                      "messaging_type": "RESPONSE"},
            )
            if r.status_code == 200:
                return True, ""
            return False, f"Meta: {r.text[:300]}"
        except Exception as exc:  # noqa: BLE001
            log.exception("Meta-Versand fehlgeschlagen")
            return False, f"Meta: {exc}"

    def send_sms(self, sender_name, phone, text):
        to = normalize_phone_bg(phone)
        if not to:
            return False, "невалиден телефон"
        if not (self.s.twilio_account_sid and self.s.twilio_auth_token and sender_name):
            return False, "SMS не е настроен"
        try:
            r = self.http.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{self.s.twilio_account_sid}/Messages.json",
                auth=(self.s.twilio_account_sid, self.s.twilio_auth_token),
                data={"From": sender_name, "To": to, "Body": text},
            )
            if r.status_code in (200, 201):
                return True, ""
            return False, f"Twilio: {r.text[:300]}"
        except Exception as exc:  # noqa: BLE001
            log.exception("SMS-Versand fehlgeschlagen")
            return False, f"Twilio: {exc}"

    def send_email(self, to, subject, text, html=None, ics=None, reply_to=None, from_name=None):
        if not (self.s.smtp_host and to):
            return False, "имейл не е настроен"
        # Absendername = Name des Studios, Adresse bleibt die der Plattform
        msg = build_email(self.s.smtp_from or self.s.smtp_user, to, subject, text, html, ics, reply_to, from_name)
        try:
            with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=15) as smtp:
                smtp.starttls()
                if self.s.smtp_user:
                    smtp.login(self.s.smtp_user, self.s.smtp_password)
                smtp.send_message(msg)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            log.exception("E-Mail-Versand fehlgeschlagen")
            return False, f"SMTP: {exc}"
