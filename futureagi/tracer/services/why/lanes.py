"""The places a change can come from, and the hourly ramps that find changes.

A lane that no collector claims is ``not_connected``. The page shows it as
"Connect", never as "no change", because nothing was checked there. A lane
whose read ran out of its budget is ``unavailable``: it can be checked, but
the read could not answer now. Reads also cover a fixed lookback before the
window, so a shorter window does not always help.
"""

from datetime import UTC, timedelta

from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

LANES = ("prompt", "model", "agent", "tool", "kb", "gateway", "eval", "traffic")
CONNECTED = "connected"
NOT_CONNECTED = "not_connected"
UNAVAILABLE = "unavailable"
STATES = (CONNECTED, NOT_CONNECTED, UNAVAILABLE)
# A version or model that never reaches this share of an hour's LLM spans is
# too small to report as a change.
MIN_SHARE = 0.05
# Ramp reads start this long before the window. A key that ran then is not
# new, however quiet it was in the window's first hour; a week also covers
# keys that run only on some weekdays.
LOOKBACK = timedelta(days=7)
# A lane with more keys than these holds a value that changes per request (a
# hash or a timestamp), not a few changes: one answer cannot carry it.
MAX_KEYS = 1000
MAX_NEW_KEYS = 100


class TooManyKeys(ReadDeadlineExceeded):
    """A lane names more keys than one answer carries, so it is over budget
    and reported unavailable like a read that ran out of budget."""


class PartlyRead(ReadDeadlineExceeded):
    """One of a lane's sources could not be read, so the lane is reported
    unavailable; ``events`` are the changes its other sources still name."""

    def __init__(self, message: str, events: list[dict]) -> None:
        super().__init__(message)
        self.events = events


class SwitchedOff(Exception):
    """The lane is off for the project's organization, so nothing was read and
    it reads not connected."""


def source_states(claimed: dict[str, str], only=None, unavailable=()) -> list[dict]:
    """One row per lane: a claimed lane carries its origin, a lane whose read
    ran out of budget is unavailable, the rest are not connected."""

    def state(lane):
        if lane in claimed:
            return CONNECTED
        return UNAVAILABLE if lane in unavailable else NOT_CONNECTED

    return [
        {"source": lane, "state": state(lane), "origin": claimed.get(lane, "")}
        for lane in LANES
        if not only or lane in only
    ]


def utc(value):
    """Aware UTC, whether a time came from ClickHouse or from Postgres."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def event(kind, key, at, label, origin, ref="", ramp=None) -> dict:
    at = utc(at)
    return {
        "id": f"{kind}:{key}:{at:%Y%m%dT%H%M}",
        "kind": kind,
        "at": at,
        "label": label,
        "ramp": ramp,
        "origin": origin,
        "ref": ref,
        "diff": None,
    }


def hourly_shares(rows, key_of):
    """The hours seen, and each key's share of every hour's rows."""
    totals: dict = {}
    counts: dict = {}
    for row in rows:
        hour, n = utc(row["hour"]), int(row["n"])
        totals[hour] = totals.get(hour, 0) + n
        key = key_of(row)
        if key:
            per_hour = counts.setdefault(key, {})
            per_hour[hour] = per_hour.get(hour, 0) + n
    shares = {
        key: {hour: n / totals[hour] for hour, n in per_hour.items()}
        for key, per_hour in counts.items()
    }
    return sorted(totals), shares


def appeared(rows, key_of, start) -> list[tuple]:
    """``(key, first hour, ramp)`` for each key that is new in the window from
    ``start`` and reaches ``MIN_SHARE`` of a window hour.

    ``rows`` also cover the lookback before ``start``; a key seen there is not
    new. With no rows before ``start`` (a new project, or a lane with no
    earlier spans), the window's first hour stands in for the lookback.
    More than ``MAX_NEW_KEYS`` new keys raise ``TooManyKeys``.
    """
    start = utc(start)
    hours, shares = hourly_shares(rows, key_of)
    window = [hour for hour in hours if hour >= start]
    if not window:
        return []
    before = [hour for hour in hours if hour < start] or window[:1]
    new: dict[str, dict] = {}
    for key, by_hour in sorted(shares.items()):
        if any(hour in by_hour for hour in before):
            continue
        in_window = {hour: share for hour, share in by_hour.items() if hour >= start}
        if not in_window or max(in_window.values()) < MIN_SHARE:
            continue
        new[key] = in_window
    if len(new) > MAX_NEW_KEYS:
        raise TooManyKeys(f"{len(new)} new keys in one lane")
    found = []
    for key, in_window in new.items():
        first = min(in_window)
        ramp = [
            {"t": hour, "share": round(in_window.get(hour, 0.0), 4)}
            for hour in window
            if hour >= first
        ]
        found.append((key, first, ramp))
    return found
