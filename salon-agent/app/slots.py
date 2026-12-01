"""Reine Slot-Logik: freie Termine aus Öffnungszeiten und belegten Zeiten berechnen.

Die KI bekommt nur Uhrzeiten, die hier berechnet wurden – sie erfindet nie selbst welche.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS_BG = ["понеделник", "вторник", "сряда", "четвъртък", "петък", "събота", "неделя"]
WEEKDAYS_BG_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
MONTHS_BG = ["януари", "февруари", "март", "април", "май", "юни", "юли",
             "август", "септември", "октомври", "ноември", "декември"]

TIME_WINDOWS = {
    "morning": (time(0, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(17, 0)),
    "evening": (time(17, 0), time(23, 59)),
}


def parse_hhmm(value: str) -> time:
    h, m = value.strip().split(":")
    return time(int(h), int(m))


def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def find_free_slots(
    *,
    busy: list[tuple[datetime, datetime]],
    opening_hours: dict,
    tz: ZoneInfo,
    date_from: date,
    date_to: date,
    duration_min: int,
    now: datetime,
    step_min: int = 30,
    min_notice_min: int = 120,
    buffer_min: int = 0,
    max_days_ahead: int = 60,
    time_of_day: str = "any",
    limit: int = 12,
    max_per_day: int | None = None,
    breaks: dict | None = None,
    closed: list[tuple[date, date]] | None = None,
) -> list[datetime]:
    """Liefert freie Startzeiten (zeitzonenbewusst, in tz).

    busy: belegte Intervalle (beliebige Zeitzone). Ein Termin passt, wenn er komplett in den
    Öffnungszeiten liegt und sich (inkl. Puffer) mit keinem belegten Intervall überschneidet.
    """
    now = now.astimezone(tz)
    earliest = now + timedelta(minutes=min_notice_min)
    last_day = min(date_to, (now + timedelta(days=max_days_ahead)).date())
    duration = timedelta(minutes=duration_min)
    buffer = timedelta(minutes=buffer_min)
    step = timedelta(minutes=max(5, step_min))
    window = TIME_WINDOWS.get(time_of_day)
    busy_local = sorted((s.astimezone(tz), e.astimezone(tz)) for s, e in busy)

    result: list[datetime] = []
    day = max(date_from, now.date())
    while day <= last_day and len(result) < limit:
        hours = opening_hours.get(WEEKDAY_KEYS[day.weekday()])
        if hours and is_closed(day, closed):
            hours = None
        day_busy = busy_local
        brk = (breaks or {}).get(WEEKDAY_KEYS[day.weekday()])
        if hours and brk:
            day_busy = busy_local + [(datetime.combine(day, parse_hhmm(brk[0]), tz),
                                      datetime.combine(day, parse_hhmm(brk[1]), tz))]
        if hours:
            open_t, close_t = parse_hhmm(hours[0]), parse_hhmm(hours[1])
            start = datetime.combine(day, open_t, tz)
            close = datetime.combine(day, close_t, tz)
            per_day = 0
            while start + duration <= close and len(result) < limit:
                if max_per_day is not None and per_day >= max_per_day:
                    break
                end = start + duration
                in_window = window is None or window[0] <= start.time() < window[1]
                if start >= earliest and in_window and not any(
                    overlaps(start - buffer, end + buffer, b_s, b_e) for b_s, b_e in day_busy
                ):
                    result.append(start)
                    per_day += 1
                start += step
        day += timedelta(days=1)
    return result


def is_slot_free(start: datetime, duration_min: int, busy: list[tuple[datetime, datetime]],
                 buffer_min: int = 0) -> bool:
    end = start + timedelta(minutes=duration_min)
    buffer = timedelta(minutes=buffer_min)
    return not any(overlaps(start - buffer, end + buffer, s, e) for s, e in busy)


def is_closed(day: date, closed: list[tuple[date, date]] | None) -> bool:
    return any(a <= day <= b for a, b in (closed or []))


def within_opening_hours(start: datetime, duration_min: int, opening_hours: dict, tz: ZoneInfo,
                         breaks: dict | None = None) -> bool:
    local = start.astimezone(tz)
    key = WEEKDAY_KEYS[local.weekday()]
    hours = opening_hours.get(key)
    if not hours:
        return False
    open_dt = datetime.combine(local.date(), parse_hhmm(hours[0]), tz)
    close_dt = datetime.combine(local.date(), parse_hhmm(hours[1]), tz)
    end = local + timedelta(minutes=duration_min)
    if not (open_dt <= local and end <= close_dt):
        return False
    brk = (breaks or {}).get(key)
    if brk:
        b_s = datetime.combine(local.date(), parse_hhmm(brk[0]), tz)
        b_e = datetime.combine(local.date(), parse_hhmm(brk[1]), tz)
        if overlaps(local, end, b_s, b_e):
            return False
    return True


def closed_ranges(settings: dict) -> list[tuple[date, date, str]]:
    """Urlaub/Feiertage aus den Einstellungen: [(von, bis, Notiz)]."""
    out = []
    for c in settings.get("closed_dates", []) or []:
        try:
            out.append((date.fromisoformat(c["from"]), date.fromisoformat(c["to"]), c.get("note", "")))
        except (KeyError, ValueError):
            continue
    return out


def format_date_short_bg(d: date) -> str:
    return f"{d.day} {MONTHS_BG[d.month - 1]}"


# --- Bulgarische Formate ------------------------------------------------------

def format_dt_bg(dt: datetime, tz: ZoneInfo | None = None) -> str:
    """z. B. 'чт, 3 декември, 15:00'"""
    if tz:
        dt = dt.astimezone(tz)
    return f"{WEEKDAYS_BG_SHORT[dt.weekday()]}, {dt.day} {MONTHS_BG[dt.month - 1]}, {dt:%H:%M}"


def format_date_long_bg(d: date) -> str:
    """z. B. 'четвъртък, 3 декември 2026'"""
    return f"{WEEKDAYS_BG[d.weekday()]}, {d.day} {MONTHS_BG[d.month - 1]} {d.year}"


def format_hours_bg(opening_hours: dict, breaks: dict | None = None) -> str:
    lines = []
    for key, name in zip(WEEKDAY_KEYS, WEEKDAYS_BG):
        hours = opening_hours.get(key)
        brk = (breaks or {}).get(key)
        if not hours:
            lines.append(f"{name}: почивен ден")
        else:
            lines.append(f"{name}: {hours[0]}–{hours[1]}" + (f" (почивка {brk[0]}–{brk[1]})" if brk else ""))
    return "\n".join(lines)
