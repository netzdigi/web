"""Bestätigungs-E-Mail an die Kundin: Text, HTML und Kalenderdatei (.ics)."""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote_plus

from .slots import MONTHS_BG, WEEKDAYS_BG, WEEKDAYS_BG_SHORT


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


_E = html.escape
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,Roboto,Arial,sans-serif"
MONTHS_SHORT_BG = ["ЯНУ", "ФЕВ", "МАР", "АПР", "МАЙ", "ЮНИ", "ЮЛИ", "АВГ", "СЕП", "ОКТ", "НОЕ", "ДЕК"]


def _gcal_link(title: str, start: datetime, end: datetime, location: str, details: str) -> str:
    fmt = "%Y%m%dT%H%M%SZ"
    dates = f"{start.astimezone(timezone.utc).strftime(fmt)}/{end.astimezone(timezone.utc).strftime(fmt)}"
    return ("https://calendar.google.com/calendar/render?action=TEMPLATE&text=" + quote_plus(title)
            + "&dates=" + dates + "&location=" + quote_plus(location) + "&details=" + quote_plus(details))


def _btn(label: str, href: str, primary: bool = False) -> str:
    style = ("background:#15150f;color:#ffffff;border:1px solid #15150f" if primary
             else "background:#ffffff;color:#15150f;border:1px solid #d9d6cc")
    return (f'<a href="{_E(href)}" style="display:inline-block;{style};text-decoration:none;font-weight:600;'
            f'font-size:14px;line-height:1;padding:13px 18px;border-radius:12px;margin:0 8px 8px 0">{_E(label)}</a>')


def customer_mail_html(salon_name: str, *, status: str, status_tone: str, title: str, intro: str,
                       when: datetime | None = None, end: datetime | None = None, service: str = "",
                       rows: list[tuple[str, str]] | None = None, buttons: list[str] | None = None,
                       note: str = "", address: str = "", phone: str = "", preheader: str = "", logo_url: str = "") -> str:
    """Gemeinsames, modernes Layout für alle E-Mails an Kundinnen (Tabellen + Inline-Styles für Mail-Programme)."""
    e = _E
    tone = {"ok": ("#eaf7c6", "#3d5200"), "info": ("#f2ead6", "#6a4b00"), "off": ("#f6e1dc", "#8a2b17")}[status_tone]
    initial = (salon_name or "С").strip()[:1].upper()
    maps = f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}" if address else ""
    tile = ""
    if when:
        wd = WEEKDAYS_BG[when.weekday()]
        tile = f"""<tr><td style="padding:22px 28px 6px">
<table role="presentation" cellpadding="0" cellspacing="0" width="100%"><tr>
<td width="76" valign="top"><table role="presentation" cellpadding="0" cellspacing="0" width="68" style="border-radius:14px;overflow:hidden;border:1px solid #e4e1d6">
<tr><td align="center" style="background:#15150f;color:#d7f25c;font-size:11px;font-weight:700;letter-spacing:.12em;padding:6px 0">{MONTHS_SHORT_BG[when.month - 1]}</td></tr>
<tr><td align="center" style="background:#ffffff;font-size:30px;font-weight:700;color:#15150f;padding:6px 0 2px;line-height:1">{when.day}</td></tr>
<tr><td align="center" style="background:#ffffff;font-size:11px;color:#7a776c;padding:0 0 8px">{e(WEEKDAYS_BG_SHORT[when.weekday()])}</td></tr></table></td>
<td valign="middle" style="padding-left:14px">
<div style="font-size:26px;font-weight:700;letter-spacing:-.02em;color:#15150f;line-height:1.1">{when:%H:%M}{(' <span style="color:#a19d8e;font-weight:500">– ' + f'{end:%H:%M}' + '</span>') if end else ''}</div>
<div style="font-size:15px;color:#4a473f;margin-top:4px">{e(wd)}, {when.day} {MONTHS_BG[when.month - 1]} {when.year}</div>
{('<div style="font-size:15px;font-weight:600;color:#15150f;margin-top:6px">' + e(service) + '</div>') if service else ''}
</td></tr></table></td></tr>"""
    detail = ""
    for k, v in rows or []:
        if not v:
            continue
        val = e(v)
        if k == "Адрес" and maps:
            val = f'<a href="{e(maps)}" style="color:#15150f;text-decoration:underline">{val}</a>'
        elif k == "Телефон":
            val = f'<a href="tel:{e(v.replace(" ", ""))}" style="color:#15150f;text-decoration:none">{val}</a>'
        detail += (f'<tr><td style="padding:11px 0;border-top:1px solid #efece3;color:#7a776c;font-size:13px;width:96px;'
                   f'vertical-align:top">{e(k)}</td><td style="padding:11px 0;border-top:1px solid #efece3;font-size:15px;'
                   f'font-weight:600;color:#15150f">{val}</td></tr>')
    detail_block = (f'<tr><td style="padding:14px 28px 4px"><table role="presentation" width="100%" cellpadding="0" '
                    f'cellspacing="0">{detail}</table></td></tr>') if detail else ""
    btn_block = (f'<tr><td style="padding:18px 28px 6px">{"".join(buttons)}</td></tr>') if buttons else ""
    note_block = (f'<tr><td style="padding:10px 28px 0;font-size:14px;line-height:1.6;color:#5a574e">{note}</td></tr>') if note else ""
    foot = " · ".join(filter(None, [e(salon_name), e(address),
                                    (f'<a href="tel:{e(phone.replace(" ", ""))}" style="color:#7a776c">{e(phone)}</a>' if phone else "")]))
    return f"""<!doctype html><html lang="bg"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"><title>{e(title)}</title></head>
<body style="margin:0;padding:0;background:#f3f1ea;font-family:{_FONT};color:#15150f;-webkit-font-smoothing:antialiased">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{e(preheader or intro)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f1ea"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:540px">
<tr><td style="padding:0 4px 14px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>
{(f'<td width="44" height="44" valign="middle"><img src="{e(logo_url)}" width="44" height="44" alt="{e(salon_name)}" style="display:block;width:44px;height:44px;border-radius:12px;background:#ffffff;object-fit:contain;border:1px solid #e7e4da"></td>') if logo_url else f'<td width="36" height="36" align="center" valign="middle" style="background:#c9a95c;background-image:linear-gradient(140deg,#f3e3a8,#c9a95c);border-radius:10px;color:#1b1a14;font-weight:700;font-size:16px">{e(initial)}</td>'}
<td style="padding-left:10px;font-size:15px;font-weight:700;color:#15150f">{e(salon_name)}</td></tr></table></td></tr>
<tr><td style="background:#ffffff;border-radius:22px;border:1px solid #e7e4da;overflow:hidden">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr><td style="background:#15150f;background-image:radial-gradient(120% 140% at 85% 0%,#3b3622 0%,#15150f 60%);padding:26px 28px 24px">
<span style="display:inline-block;background:{tone[0]};color:{tone[1]};font-size:12px;font-weight:700;padding:5px 10px;border-radius:99px">{e(status)}</span>
<div style="font-size:27px;font-weight:700;letter-spacing:-.02em;color:#ffffff;margin-top:12px;line-height:1.15">{e(title)}</div>
<div style="font-size:15px;color:#c9c5b6;margin-top:8px;line-height:1.5">{e(intro)}</div></td></tr>
{tile}{detail_block}{btn_block}{note_block}
<tr><td style="padding:22px 28px 26px"></td></tr>
</table></td></tr>
<tr><td align="center" style="padding:16px 8px 0;font-size:12px;line-height:1.6;color:#8d8a7f">{foot}</td></tr>
</table></td></tr></table></body></html>"""


def _salon_bits(salon: dict) -> tuple[str, str, str]:
    s = salon["settings"]
    return s.get("name") or salon["name"], s.get("address", ""), s.get("phone", "")


def confirmation_mail(salon: dict, customer: dict, service: dict, start: datetime, end: datetime,
                      booking_id: int | None, cancel_url: str = "", staff: str = "", logo_url: str = "") -> Mail:
    name, address, phone = _salon_bits(salon)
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
    e = _E
    details = f"{service['name']}{', ' + price if price else ''}. {name}" + (f", тел. {phone}" if phone else "")
    buttons = [_btn("Добави в Google Календар", _gcal_link(f"{service['name']} – {name}", start, end, address, details), True)]
    if address:
        buttons.append(_btn("Как да стигна", f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}"))
    if cancel_url:
        buttons.append(_btn("Откажи часа", cancel_url))
    note = ("Ако трябва да преместите часа, просто отговорете на този имейл"
            + (f' или се обадете на <a href="tel:{e(phone.replace(" ", ""))}" style="color:#15150f">{e(phone)}</a>' if phone else "")
            + ". За iPhone и Outlook часът е и във файла към имейла.")
    body = customer_mail_html(
        name, status="✓ Потвърден час", status_tone="ok", title="Часът ви е запазен",
        intro=f"{greeting} Очакваме ви.", when=start, end=end, service=service["name"],
        rows=[("Цена", price), ("При", staff), ("Адрес", address), ("Телефон", phone)],
        buttons=buttons, note=note, address=address, phone=phone,
        preheader=f"{service['name']} · {day}, {start:%H:%M}", logo_url=logo_url)
    ics = make_ics(f"booking-{booking_id or int(start.timestamp())}-{salon['id']}@salon-asistent",
                   start, end, f"{service['name']} – {name}", address,
                   f"{service['name']}{', ' + price if price else ''}. Телефон: {phone}")
    return Mail(f"Потвърждение: {service['name']}, {start.day} {MONTHS_BG[start.month - 1]} в {start:%H:%M} – {name}",
                text, body, ics)


def moved_mail(salon: dict, customer: dict, service_name: str, start: datetime, end: datetime,
               cancel_url: str = "", logo_url: str = "") -> Mail:
    name, address, phone = _salon_bits(salon)
    first = (customer.get("name") or "").split(" ")[0]
    when = f"{WEEKDAYS_BG[start.weekday()]}, {start.day} {MONTHS_BG[start.month - 1]}, {start:%H:%M}"
    text = (f"Здравейте{', ' + first if first else ''}! Часът ви за {service_name} е преместен за {when}. "
            f"Ако не ви е удобно, отговорете на този имейл{(' или се обадете на ' + phone) if phone else ''}. {name}")
    buttons = [_btn("Добави в Google Календар", _gcal_link(f"{service_name} – {name}", start, end, address, name), True)]
    if cancel_url:
        buttons.append(_btn("Откажи часа", cancel_url))
    body = customer_mail_html(
        name, status="↻ Нов час", status_tone="info", title="Часът ви е преместен",
        intro=f"Здравейте{', ' + first if first else ''}! Ето новото време на вашия час.", when=start, end=end,
        service=service_name, rows=[("Адрес", address), ("Телефон", phone)], buttons=buttons,
        note="Ако новият час не ви е удобен, отговорете на този имейл и ще намерим друг.",
        address=address, phone=phone, preheader=f"Нов час: {when}", logo_url=logo_url)
    ics = make_ics(f"moved-{int(start.timestamp())}-{salon['id']}@salon-asistent", start, end,
                   f"{service_name} – {name}", address, f"{service_name}. Телефон: {phone}")
    return Mail(f"Нов час: {service_name}, {start.day} {MONTHS_BG[start.month - 1]} в {start:%H:%M} – {name}",
                text, body, ics)


def cancelled_mail(salon: dict, customer: dict, service_name: str, start: datetime, by: str = "customer",
                   reason: str = "", logo_url: str = "") -> Mail:
    name, address, phone = _salon_bits(salon)
    first = (customer.get("name") or "").split(" ")[0]
    when = f"{WEEKDAYS_BG[start.weekday()]}, {start.day} {MONTHS_BG[start.month - 1]}, {start:%H:%M}"
    if by == "salon":
        title, intro = "Часът ви е отказан", "За съжаление салонът трябваше да откаже часа ви. Извиняваме се!"
        text = (f"За съжаление салонът отказа часа ви за {service_name} на {when}" + (f" ({reason})" if reason else "")
                + f". Пишете ни или се обадете на {phone} за нов час. {name}")
        note = "Пишете ни в отговор на този имейл и ще ви предложим нов час."
    else:
        title, intro = "Отказът е приет", "Часът ви е отказан. Благодарим, че ни уведомихте навреме."
        text = f"Часът ви за {service_name} на {when} е отказан. Ще се радваме да ви видим отново! {name}"
        note = "Ще се радваме да ви видим отново – запишете нов час, когато ви е удобно."
    buttons = [_btn("Обадете се", f"tel:{phone.replace(' ', '')}", True)] if phone else []
    body = customer_mail_html(
        name, status="✕ Отказан час", status_tone="off", title=title,
        intro=(f"Здравейте{', ' + first if first else ''}! " + intro), when=start, service=service_name,
        rows=[("Причина", reason if by == "salon" else ""), ("Телефон", phone)], buttons=buttons, note=note,
        address=address, phone=phone, preheader=f"Отказан час: {service_name}, {when}", logo_url=logo_url)
    return Mail(f"Отказан час – {service_name}, {start.day} {MONTHS_BG[start.month - 1]} в {start:%H:%M}", text, body, "")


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
             "REFRESH-INTERVAL;VALUE=DURATION:PT5M", "X-PUBLISHED-TTL:PT5M"]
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
