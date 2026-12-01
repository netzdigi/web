"""Bestätigungs-E-Mail an die Kundin: Text, HTML und Kalenderdatei (.ics)."""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote_plus

from .slots import WEEKDAYS_BG, MONTHS_BG


@dataclass
class Mail:
    subject: str
    text: str
    html: str
    ics: str


def _ics_escape(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    """ICS-Zeilen höchstens 75 Bytes lang (RFC 5545)."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 74:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def make_ics(uid: str, start: datetime, end: datetime, summary: str, location: str, description: str) -> str:
    fmt = "%Y%m%dT%H%M%SZ"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Salon Asistent//BG", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime(fmt)}",
        f"DTSTART:{start.astimezone(timezone.utc).strftime(fmt)}",
        f"DTEND:{end.astimezone(timezone.utc).strftime(fmt)}",
        f"SUMMARY:{_ics_escape(summary)}",
        f"LOCATION:{_ics_escape(location)}",
        f"DESCRIPTION:{_ics_escape(description)}",
        "BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_escape(summary)}", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"


def confirmation_mail(salon: dict, customer: dict, service: dict, start: datetime, end: datetime,
                      booking_id: int | None, cancel_url: str = "") -> Mail:
    s = salon["settings"]
    name = s.get("name") or salon["name"]
    address, phone = s.get("address", ""), s.get("phone", "")
    first = (customer.get("name") or "").split(" ")[0]
    day = f"{WEEKDAYS_BG[start.weekday()]}, {start.day} {MONTHS_BG[start.month - 1]} {start.year}"
    time_ = f"{start:%H:%M} – {end:%H:%M}"
    price = service.get("price") or ""
    greeting = f"Здравейте, {first}!" if first else "Здравейте!"
    rows = [("Услуга", service["name"]), ("Дата", day), ("Час", time_)]
    if price:
        rows.append(("Цена", price))
    rows += [("Адрес", address), ("Телефон", phone)]
    rows = [(k, v) for k, v in rows if v]

    text = "\n".join([
        greeting, "", f"Вашият час в {name} е потвърден.", "",
        *[f"{k}: {v}" for k, v in rows], "",
        (f"Отказ на часа: {cancel_url}" if cancel_url else ""),
        "Ако трябва да отмените или преместите часа, отговорете на този имейл"
        + (f" или се обадете на {phone}." if phone else "."),
        "Във файла към имейла е часът за вашия календар.", "", f"До скоро!\n{name}",
    ])

    e = html.escape
    maps = f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}" if address else ""
    table = "".join(
        f'<tr><td style="padding:10px 0;color:#6b6b6b;font-size:14px;width:90px;vertical-align:top">{e(k)}</td>'
        f'<td style="padding:10px 0;font-size:16px;font-weight:600;color:#0a0a0a">'
        + (f'<a href="{e(maps)}" style="color:#0a0a0a">{e(v)}</a>' if k == "Адрес" and maps
           else f'<a href="tel:{e(v.replace(" ", ""))}" style="color:#0a0a0a">{e(v)}</a>' if k == "Телефон"
           else e(v)) + "</td></tr>"
        for k, v in rows)
    body = f"""<!doctype html><html lang="bg"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{e(name)}</title></head>
<body style="margin:0;background:#f2f2f2;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,Arial,sans-serif;color:#0a0a0a">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2f2f2;padding:24px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#ffffff;border-radius:20px;overflow:hidden">
<tr><td style="background:#0a0a0a;color:#ffffff;padding:28px 28px 24px">
<div style="font-size:14px;opacity:.7">{e(name)}</div>
<div style="font-size:28px;font-weight:700;letter-spacing:-.02em;margin-top:6px">Часът ви е потвърден</div></td></tr>
<tr><td style="padding:24px 28px 8px;font-size:16px;line-height:1.5">{e(greeting)} Очакваме ви.</td></tr>
<tr><td style="padding:0 28px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid #e6e6e6">{table}</table></td></tr>
{('<tr><td style="padding:18px 28px 0"><a href="' + e(cancel_url) + '" style="display:inline-block;border:1px solid #0a0a0a;color:#0a0a0a;text-decoration:none;font-weight:600;font-size:14px;padding:10px 16px;border-radius:12px">Откажи часа</a></td></tr>') if cancel_url else ''}
<tr><td style="padding:20px 28px 28px;font-size:14px;line-height:1.6;color:#4a4a4a">
Ако трябва да отмените или преместите часа, отговорете на този имейл{(' или се обадете на <a href="tel:' + e(phone.replace(' ', '')) + '" style="color:#0a0a0a">' + e(phone) + '</a>') if phone else ''}.<br>
Във файла към имейла е часът за вашия календар.</td></tr>
</table>
<div style="font-size:12px;color:#8a8a8a;margin-top:14px">{e(name)}{(' · ' + e(address)) if address else ''}</div>
</td></tr></table></body></html>"""
    ics = make_ics(f"booking-{booking_id or int(start.timestamp())}-{salon['id']}@salon-asistent",
                   start, end, f"{service['name']} – {name}", address,
                   f"{service['name']}{', ' + price if price else ''}. Телефон: {phone}")
    return Mail(f"Потвърждение: {service['name']}, {start.day} {MONTHS_BG[start.month - 1]} в {start:%H:%M} – {name}",
                text, body, ics)


def salon_notification_mail(salon_name: str, headline: str, rows: list[tuple[str, str]], link: str,
                            button: str) -> tuple[str, str]:
    """Benachrichtigung an das Studio: (Text, HTML)."""
    e = html.escape
    rows = [(k, v) for k, v in rows if v]
    text = "\n".join([headline, "", *[f"{k}: {v}" for k, v in rows], "", f"{button}: {link}" if link else ""]).strip()
    table = "".join(
        f'<tr><td style="padding:8px 0;color:#6b6b6b;font-size:14px;width:110px;vertical-align:top">{e(k)}</td>'
        f'<td style="padding:8px 0;font-size:15px;font-weight:600;color:#0a0a0a">{e(v)}</td></tr>' for k, v in rows)
    btn = (f'<tr><td style="padding:8px 28px 28px"><a href="{e(link)}" style="display:inline-block;background:#0a0a0a;'
           f'color:#ffffff;text-decoration:none;font-weight:600;padding:12px 18px;border-radius:12px">{e(button)}</a></td></tr>'
           if link else "")
    body = f"""<!doctype html><html lang="bg"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head>
<body style="margin:0;background:#f2f2f2;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,Arial,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:24px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#ffffff;border-radius:20px;overflow:hidden">
<tr><td style="background:#0a0a0a;color:#ffffff;padding:22px 28px"><div style="font-size:13px;opacity:.7">Салон Асистент · {e(salon_name)}</div>
<div style="font-size:22px;font-weight:700;letter-spacing:-.02em;margin-top:4px">{e(headline)}</div></td></tr>
<tr><td style="padding:14px 28px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{table}</table></td></tr>
{btn}</table></td></tr></table></body></html>"""
    return text, body


def make_ics_feed(name: str, events: list, tz_name: str = "Europe/Sofia") -> str:
    """Abo-Kalender (.ics) mit mehreren Terminen – für iPhone, Android, Outlook."""
    fmt = "%Y%m%dT%H%M%SZ"
    now = datetime.now(timezone.utc).strftime(fmt)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Salon Asistent//BG", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{_ics_escape(name)}", f"X-WR-TIMEZONE:{tz_name}",
             "REFRESH-INTERVAL;VALUE=DURATION:PT15M", "X-PUBLISHED-TTL:PT15M"]
    for e in events:
        lines += ["BEGIN:VEVENT", f"UID:{_ics_escape(str(e.id))}@salon-asistent", f"DTSTAMP:{now}",
                  f"DTSTART:{e.start.astimezone(timezone.utc).strftime(fmt)}",
                  f"DTEND:{e.end.astimezone(timezone.utc).strftime(fmt)}",
                  f"SUMMARY:{_ics_escape(e.summary)}"]
        if e.description:
            lines.append(f"DESCRIPTION:{_ics_escape(e.description)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"
