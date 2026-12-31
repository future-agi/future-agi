"""The places a change can come from, and the hourly ramps that find changes.

A lane that no collector claims is ``not_connected``. The page shows it as
"Connect", never as "no change", because nothing was checked there. A lane
whose read ran out of its budget is ``unavailable``: it can be checked, but
the read could not answer now. Reads also cover a fixed lookback before the
window, so a shorter window does not always help.
"""

from bisect import bisect_left, bisect_right
from datetime import UTC, timedelta
from itertools import accumulate, pairwise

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
HOUR = timedelta(hours=1)
# A key has stopped when it names nothing for this long while the rest went
# on: a day, so one that only runs by day never reads as stopped each night.
QUIET = timedelta(hours=24)
# For a key used on weekdays only, the hours of a Saturday or a Sunday (UTC)
# are not counted in that day: it is silent then each week, Friday evening to
# Monday morning, and has stopped only once a working day went by as well.
WEEKEND = timedelta(days=2)
# Those hours without it must be no accident: at the share it held in its last
# day, the chance that none of the rows after it named it is under this. A
# model that answers one call in fifty is not stopped by thirty calls.
QUIET_ODDS = 0.01
# A key that stopped and came back this often runs that way (weekdays only, a
# weekly batch): its stops are no changes.
REGULAR_RUNS = 3
# A key that arrives this close to another's last hour, or with no row in
# between, took its place when it then holds about the share the other held
# in its last day: neither under half of it nor over twice.
HANDOVER = timedelta(days=1)
HANDOVER_SHARE = 2.0
# A key already in use took on another's rows only when they made it at least
# this much larger: a smaller rise is how its traffic varies from day to day.
TAKEN_ON = 0.2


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


def _hourly_counts(rows, key_of) -> tuple[dict, dict]:
    """``({hour: rows}, {key: {hour: rows}})``."""
    totals: dict = {}
    counts: dict = {}
    for row in rows:
        hour, n = utc(row["hour"]), int(row["n"])
        totals[hour] = totals.get(hour, 0) + n
        key = key_of(row)
        if key:
            per_hour = counts.setdefault(key, {})
            per_hour[hour] = per_hour.get(hour, 0) + n
    return totals, counts


def hourly_shares(rows, key_of):
    """The hours seen, and each key's share of every hour's rows."""
    totals, counts = _hourly_counts(rows, key_of)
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


def _quiet(per_hour: dict, at, until, weekends=False) -> bool:
    """Whether the hours after ``at`` and before ``until``, which name nothing
    of a key, are QUIET or longer. A silence that a WEEKEND can make so long
    counts without its hours (with them, for ``weekends``), unless the key is
    used at weekends too: it then names something between a Saturday's noon
    and the Sunday's, hours that are weekend in every time zone."""
    silence = until - at - HOUR
    if weekends or not QUIET <= silence < QUIET + WEEKEND:
        return bool(silence >= QUIET)
    if any((hour + 12 * HOUR).weekday() == 6 for hour in per_hour):
        return True
    hours = (at + n * HOUR for n in range(1, silence // HOUR + 1))
    return bool(sum(hour.weekday() < 5 for hour in hours) * HOUR >= QUIET)


def _runs(totals: dict, counts: dict, weekends=False) -> dict[str, list[tuple]]:
    """Each key's runs, ``[(first hour, last hour, stopped)]`` in time order.
    A run ends where the key then names nothing for QUIET or longer
    (``_quiet``, which takes ``weekends``) while enough other rows went by
    that this is no accident (``QUIET_ODDS``), at the share it held in the day
    before; a key under MIN_SHARE of that day never stops. The last run has
    stopped when the hours after it say so."""
    hours = sorted(totals)
    upto: list[int] = [0, *accumulate(totals[hour] for hour in hours)]

    def between(after, until) -> int:
        """The rows of the hours after ``after`` and before ``until``."""
        return upto[bisect_left(hours, until)] - upto[bisect_right(hours, after)]

    def stops(per_hour: dict, at, until) -> bool:
        if not _quiet(per_hour, at, until, weekends):
            return False
        since = at - QUIET
        own = sum(n for hour, n in per_hour.items() if since < hour <= at)
        share = own / between(since, at + HOUR)
        silent: bool = (1 - share) ** between(at, until) < QUIET_ODDS
        return share >= MIN_SHARE and silent

    found: dict[str, list[tuple]] = {}
    for key, per_hour in counts.items():
        seen = sorted(per_hour)
        first, runs = seen[0], []
        for at, later in pairwise(seen):
            if stops(per_hour, at, later):
                runs.append((first, at, True))
                first = later
        runs.append((first, seen[-1], stops(per_hour, seen[-1], hours[-1] + HOUR)))
        found[key] = runs
    return found


def switched(rows, key_of, start) -> tuple[list[tuple], list[tuple]]:
    """``(stopped, back)`` in the window from ``start``: ``(key, last hour)``
    for each key that stopped being used, and ``(key, first hour, ramp)`` for
    each one used again after it had stopped. ``rows`` also cover the lookback
    before ``start``, so a key that ran only then can stop or come back in the
    window. A key that goes on and off (REGULAR_RUNS) is left out, and so is
    one that never reached ``MIN_SHARE`` of a day."""
    start = utc(start)
    totals, counts = _hourly_counts(rows, key_of)
    stopped: list[tuple] = []
    back: list[tuple] = []
    for key, runs in sorted(_runs(totals, counts).items()):
        if len(runs) >= REGULAR_RUNS:
            continue
        stopped.extend(
            (key, last) for _, last, ended in runs if ended and last >= start
        )
        for first, _, _ in runs[1:]:
            if first < start:
                continue
            ramp = [
                {"t": hour, "share": round(counts[key].get(hour, 0) / totals[hour], 4)}
                for hour in sorted(totals)
                if hour >= first
            ]
            back.append((key, first, ramp))
    if len(stopped) + len(back) > MAX_NEW_KEYS:
        raise TooManyKeys(f"{len(stopped) + len(back)} keys stopped or came back")
    return stopped, back


def _over_weekend(totals: dict, counts: dict) -> list[tuple]:
    """``(key, last hour)`` for each key whose silence since is QUIET long only
    with the weekend's hours in it: one used on weekdays, last seen on a
    Friday. It may be back on Monday, so it has not stopped (``switched``)."""
    without, whole = _runs(totals, counts), _runs(totals, counts, weekends=True)
    return [
        (key, runs[-1][1])
        for key, runs in sorted(without.items())
        if len(runs) < REGULAR_RUNS and not runs[-1][2] and whole[key][-1][2]
    ]


def handed_over(rows, key_of, arrived, stopped) -> dict[tuple, tuple]:
    """Which key each arriving one took over from: ``{(key, first hour): (old
    key, its last hour)}`` for the ``arrived`` and ``stopped`` pairs that are
    one switch. The two are at most HANDOVER apart, or nothing ran between
    them, and the new key holds about the share (HANDOVER_SHARE) in the day
    after the switch that the old one held in the day before it, so a small
    key that ends as a large one starts is no switch. Each key is in one pair
    at most, the closest in time first.

    A key that a weekend alone keeps from having stopped (``_over_weekend``)
    did stop when another took its place as it went, on a working day."""
    totals, counts = _hourly_counts(rows, key_of)
    waiting = _over_weekend(totals, counts)

    def rows_in(per_hour: dict, since, until) -> int:
        return sum(n for hour, n in per_hour.items() if since <= hour < until)

    def share(key, since) -> float:
        held = rows_in(counts.get(key, {}), since, since + QUIET)
        return held / (rows_in(totals, since, since + QUIET) or 1)

    near = []
    for new in arrived:
        for old in [*stopped, *(waiting if new[1].weekday() < 5 else ())]:
            (key, first), (left, last) = new, old
            # The day before the switch ends where the two meet, and the day
            # after starts there: past the hours both ran in, or none did.
            ends, starts = sorted((first, last + HOUR))
            apart = starts - ends
            idle = first > last and not rows_in(totals, last + HOUR, first)
            if key == left or (apart > HANDOVER and not idle):
                continue
            before, after = share(left, ends - QUIET), share(key, starts)
            if before and 1 / HANDOVER_SHARE <= after / before <= HANDOVER_SHARE:
                near.append((apart, new, old))
    pairs: dict[tuple, tuple] = {}
    for _, new, old in sorted(near):
        if new not in pairs and old not in pairs.values():
            pairs[new] = old
    return pairs


def taken_on(rows, key_of, stopped) -> dict[tuple, str]:
    """``{(key, its last hour): the key that took on its rows}`` for each
    ``stopped`` pair whose rows went to one key that was already in use. That
    key answered more rows in the day after than in the day before, by about
    as many (HANDOVER_SHARE) as the stopped one had, and by enough of its own
    (TAKEN_ON) to be no ordinary day. Rows are counted, not shares: when one
    of two keys ends, the other's share rises whether its rows did or not."""
    _, counts = _hourly_counts(rows, key_of)
    found: dict[tuple, str] = {}
    for left, last in stopped:
        ends = last + HOUR

        def day(key, since) -> int:
            per_hour = counts.get(key, {})
            return sum(
                n for hour, n in per_hour.items() if since <= hour < since + QUIET
            )

        lost = day(left, ends - QUIET)
        took = []
        for key in counts:
            before = day(key, ends - QUIET)
            more = day(key, ends) - before
            about = lost / HANDOVER_SHARE <= more <= lost * HANDOVER_SHARE
            if key != left and before and about and more >= TAKEN_ON * before:
                took.append(key)
        if len(took) == 1:
            found[(left, last)] = took[0]
    return found
