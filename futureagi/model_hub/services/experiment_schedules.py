"""Timetable validation and slot calculation for experiment schedule configuration."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

FREQUENCIES = ("daily", "weekly")
TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def valid_timezone(name):
    """Return True if ``name`` is a valid IANA timezone identifier."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError, TypeError):
        return False
    return isinstance(name, str) and bool(name)


def _clock(value):
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    match = TIME_PATTERN.match(str(value))
    if match is None:
        raise ValueError("time must be HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


def _slot_on(day, clock, zone):
    """The instant the schedule's local ``clock`` occurs on ``day`` (UTC)."""
    local = datetime(
        day.year, day.month, day.day, clock.hour, clock.minute, tzinfo=zone
    )
    return local.astimezone(UTC)


def _slots_around(frequency, clock, weekday, zone, now):
    """Return (latest slot <= now, first slot > now) in UTC."""
    local_today = now.astimezone(zone).date()
    latest = upcoming = None
    # A week plus margin covers the weekly gap and DST day shifts.
    for offset in range(-8, 9):
        day = local_today + timedelta(days=offset)
        if frequency == "weekly" and day.weekday() != weekday:
            continue
        slot = _slot_on(day, clock, zone)
        if slot <= now:
            latest = slot if latest is None or slot > latest else latest
        elif upcoming is None or slot < upcoming:
            upcoming = slot
    return latest, upcoming


def latest_slot(frequency, time_of_day, weekday, tz_name, now):
    """Start of the most recent slot at or before ``now``, or None when off."""
    if frequency not in FREQUENCIES:
        return None
    return _slots_around(
        frequency, _clock(time_of_day), weekday, ZoneInfo(tz_name), now
    )[0]


def next_run_at(frequency, time_of_day, weekday, tz_name, now):
    """Start of the first slot after ``now``, or None when off."""
    if frequency not in FREQUENCIES:
        return None
    return _slots_around(
        frequency, _clock(time_of_day), weekday, ZoneInfo(tz_name), now
    )[1]


def schedule_slot(schedule, now):
    """Return the latest due slot instant for a persisted schedule model."""
    return latest_slot(
        schedule.frequency, schedule.time, schedule.weekday, schedule.timezone, now
    )
