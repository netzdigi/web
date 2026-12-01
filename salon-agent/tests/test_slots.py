from datetime import date, timezone

from app.slots import find_free_slots, format_dt_bg, is_slot_free, within_opening_hours
from conftest import TZ, local

HOURS = {"mon": ["09:00", "19:00"], "tue": ["09:00", "19:00"], "wed": ["09:00", "19:00"],
         "thu": ["09:00", "19:00"], "fri": ["09:00", "19:00"], "sat": ["10:00", "16:00"], "sun": None}
NOW = local(2026, 12, 7, 8)  # Montag 08:00


def slots(**kw):
    base = dict(busy=[], opening_hours=HOURS, tz=TZ, date_from=date(2026, 12, 7), date_to=date(2026, 12, 7),
                duration_min=60, now=NOW, step_min=60, min_notice_min=0, limit=50)
    base.update(kw)
    return find_free_slots(**base)


def test_slots_inside_opening_hours_and_closed_sunday():
    result = slots()
    assert result[0] == local(2026, 12, 7, 9)
    assert result[-1] == local(2026, 12, 7, 18)  # 18:00 + 60 min = Ladenschluss
    assert slots(date_from=date(2026, 12, 13), date_to=date(2026, 12, 13)) == []  # Sonntag


def test_busy_events_and_buffer_are_respected():
    busy = [(local(2026, 12, 7, 10), local(2026, 12, 7, 11, 30))]
    result = slots(busy=busy)
    assert local(2026, 12, 7, 10) not in result and local(2026, 12, 7, 11) not in result
    assert local(2026, 12, 7, 12) in result
    with_buffer = slots(busy=busy, buffer_min=60)
    assert local(2026, 12, 7, 12) not in with_buffer and local(2026, 12, 7, 9) not in with_buffer


def test_min_notice_and_time_of_day():
    assert slots(min_notice_min=180)[0] == local(2026, 12, 7, 11)
    evening = slots(time_of_day="evening")
    assert evening and all(s.hour >= 17 for s in evening)
    assert all(s.hour < 12 for s in slots(time_of_day="morning"))


def test_max_per_day_and_limit():
    result = slots(date_to=date(2026, 12, 9), max_per_day=1)
    assert [s.date() for s in result] == [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    assert len(slots(limit=3)) == 3


def test_busy_in_utc_is_converted():
    busy_utc = [(local(2026, 12, 7, 9).astimezone(timezone.utc), local(2026, 12, 7, 10).astimezone(timezone.utc))]
    assert local(2026, 12, 7, 9) not in slots(busy=busy_utc)
    assert local(2026, 12, 7, 10) in slots(busy=busy_utc)


def test_helpers_and_bulgarian_format():
    assert format_dt_bg(local(2026, 12, 3, 15)) == "чт, 3 декември, 15:00"
    assert within_opening_hours(local(2026, 12, 7, 18), 60, HOURS, TZ)
    assert not within_opening_hours(local(2026, 12, 7, 18, 30), 60, HOURS, TZ)
    assert not is_slot_free(local(2026, 12, 7, 9), 60, [(local(2026, 12, 7, 9, 30), local(2026, 12, 7, 10))])
    assert is_slot_free(local(2026, 12, 7, 9), 60, [(local(2026, 12, 7, 10), local(2026, 12, 7, 11))])


def test_breaks_and_closed_days():
    result = slots(breaks={"mon": ["13:00", "14:00"]})
    assert local(2026, 12, 7, 12) in result and local(2026, 12, 7, 14) in result
    assert local(2026, 12, 7, 13) not in result
    assert slots(closed=[(date(2026, 12, 7), date(2026, 12, 7))]) == []
    assert not within_opening_hours(local(2026, 12, 7, 12, 30), 60, HOURS, TZ, {"mon": ["13:00", "14:00"]})
