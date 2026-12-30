"""Compare a metric for the traces that ran a change with the traces on the
same days that did not.

Each group's value is its items' mean (eval rows or spans, as the metric's
series counts them). The gap is taken inside cells and weighted by the with
group's items: ``effect`` inside each UTC day, so a change that ramped onto a
worse day is not blamed for it, and ``reweighted_effect`` inside each day and
level of the other balance dimensions. ``p`` tests the gap a reader should
use: ``reweighted_effect`` when the groups are not alike, else ``effect``.
It is the two-sided ``erfc(z / sqrt(2))`` with
``z = |gap| * 1.96 / sqrt(ci_with^2 + ci_without^2)``, where each group's
``ci`` is its 95% part of that gap's half-width, from the trace-level
variance of its cell means. In one cell that is the group's own half-width,
``1.96 * 100 * sqrt(q(1-q)/n)`` for one pass/fail item per trace. The
balance check gives each dimension's largest standardised mean difference
(SMD) over its levels. The interaction grid shows each group's value by the
largest levels of the other lane, so a reader can see which axis moves, and
the sides give what each group ran on the candidate's own lane.

Each side also carries ``daily``, its value on each UTC day compared, so a
chart can draw both groups day by day after the change. A group's day with
under MIN_TRACES traces is left out of its own days, as a day of a few traces
reads 0% or 100% and would draw noise as a move.
"""

import math
from datetime import UTC, datetime
from typing import TypedDict

from model_hub.models.run_prompt import PromptVersion
from tracer.services.trajectdb.query_builders import why_compare
from tracer.services.trajectdb.query_builders.why_compare import (
    DAY,
    MODEL,
    PROMPT,
    RELEASE,
)
from tracer.services.why import events, series
from tracer.services.why.collectors.prompt import _template_scope
from tracer.services.why.lanes import utc

Z95 = 1.96
# Each group needs this many traces in a cell for the cell to count in a gap:
# the spread of fewer is too uncertain to test with.
MIN_TRACES = 10
# A gap needs the cells that count to hold this share of the with group's
# items; with less it would describe too little of the change, so it is None.
MIN_COVERAGE = 0.8
# A half-width is never narrower than the binomial one at this rate, so a
# group with no spread is not taken as exact.
MIN_Q = 0.001
# Groups are alike when every dimension but the day has its SMD under this on
# every level. They are not alike when an SMD also reaches what sampling noise
# reaches, Z95 * sqrt(1 / n_with + 1 / n_without); in between it is unsure.
# The day is reweighted, not judged: a change that ramps up runs more on later
# days by design.
BALANCE_SMD = 0.1
# The SMD of groups that share no level at all, which has no finite value.
MAX_SMD = 10.0
# Each group's distribution shows this many levels; the rest read OTHER.
MAX_LEVELS = 10
NOT_SET = "(not set)"
OTHER = "(other)"
MAX_PEERS = 500
UNIT = "%"
SIDES = (True, False)
SUMS = (
    "traces",
    "m_sum",
    "y_sum",
    "m_sq",
    "y_sq",
    "ym_sum",
    "e_sum",
    "s_sum",
    "c_sum",
    "l_sum",
    "r_sum",
    "g_sum",
    "o_sum",
    "t_sum",
)
# Other measures of the same two groups: (id, label, unit).
OTHER_MEASURES = (
    ("error_rate", "Error rate", "%"),
    ("cost_per_trace", "Cost per trace", "USD"),
    ("mean_latency", "Mean latency", "ms"),
    ("llm_calls_per_trace", "LLM calls per trace", "calls"),
    ("output_tokens_per_trace", "Output tokens per trace", "tokens"),
    ("tool_calls_per_trace", "Tool calls per trace", "calls"),
)
# The interaction grid shows this many levels of the other lane.
GRID_LEVELS = 2
# What each group's own days are read from.
DAILY_SUMS = ("traces", "m_sum", "y_sum")
# Wall-time cap of the comparison's one statement. It reads every span of
# the window to find what each trace ran, so on a project of a few hundred
# thousand traces over two weeks it takes 10-20 s on a quiet cluster, about
# the lanes' cap (events.READ_CAP_MS). It runs only when asked for.
READ_CAP_MS = 45_000


class DailyPoint(TypedDict):
    """One group's value on one UTC day: ``t`` the day's midnight as ISO
    text, ``value`` the mean of its items, ``n`` its traces and ``items``
    the eval rows or spans the value is the mean of."""

    t: str
    value: float
    n: int
    items: int


class SessionsOnly(Exception):
    """Every eval row in the window scores a session, so none has a trace to
    compare by."""


def other_lane(kind) -> str:
    """The lane a candidate of ``kind`` is balanced on: the model for a
    prompt version or a release (a release can ship a prompt version, so
    balancing on that would hide the release), else the prompt version."""
    return MODEL if kind in (PROMPT, RELEASE) else PROMPT


def default_balance(kind) -> list[str]:
    """The day, to reweight by, and the set of values each trace ran on the
    other lane."""
    return [DAY, other_lane(kind)]


def _versions(project):
    """Live prompt versions of the project's organization, from templates its
    workspace sees, by the rule the prompt lane applies."""
    return PromptVersion.no_workspace_objects.filter(
        _template_scope(project),
        original_template__organization_id=project.organization_id,
        original_template__deleted=False,
    )


def prompt_peers(project, version_id) -> list[str] | None:
    """The other versions of the candidate's template, newest first, or None
    when the project cannot see the version. Peers come from the same
    visible versions."""
    visible = _versions(project)
    version = visible.filter(id=version_id).first()
    if version is None:
        return None
    peers = (
        visible.filter(original_template_id=version.original_template_id)
        .exclude(id=version.id)
        .order_by("-created_at")
        .values_list("id", flat=True)[:MAX_PEERS]
    )
    return [str(peer) for peer in peers]


def _day(row) -> str:
    """The row's UTC day as YYYY-MM-DD."""
    return str(utc(row["day"]).date())


def _level(dimension, row) -> str:
    if dimension == DAY:
        return _day(row)
    return str(row[why_compare.dimension_column(dimension)] or NOT_SET)


def _same_days(rows) -> set[str]:
    """UTC days on which both groups have items."""
    seen: dict[str, set[bool]] = {}
    for row in rows:
        if float(row["m_sum"]) > 0:
            seen.setdefault(_day(row), set()).add(bool(row["had"]))
    return {day for day, sides in seen.items() if len(sides) == 2}


def _sums(rows) -> dict[str, float]:
    return {key: sum(float(row[key]) for row in rows) for key in SUMS}


def _side(sums: dict[str, float]) -> dict:
    """``{value, n, items, ci}``: the mean of the items, the traces and the
    items; ``ci`` is filled in when a gap is tested."""
    items, traces = sums["m_sum"], int(sums["traces"])
    value = sums["y_sum"] / items if items else None
    return {"value": value, "n": traces, "items": round(items), "ci": None}


def daily_sides(rows) -> dict[bool, list[DailyPoint]]:
    """Each group's value on each UTC day of ``rows``, oldest first, keyed
    by whether the group had the change. A group's day whose rows hold no
    item or under MIN_TRACES traces is left out of its days only; the other
    group keeps that day. Only ``day``, ``had``, ``traces``, ``m_sum`` and
    ``y_sum`` are read, so cells built by hand in that shape work too."""
    totals: dict[tuple[str, bool], dict[str, float]] = {}
    for row in rows:
        key = (_day(row), bool(row["had"]))
        cell = totals.setdefault(key, dict.fromkeys(DAILY_SUMS, 0.0))
        for name in DAILY_SUMS:
            cell[name] += float(row[name])
    daily: dict[bool, list[DailyPoint]] = {True: [], False: []}
    for day, had in sorted(totals):
        cell = totals[(day, had)]
        if cell["m_sum"] <= 0 or cell["traces"] < MIN_TRACES:
            continue
        midnight = datetime.fromisoformat(day).replace(tzinfo=UTC)
        daily[had].append(
            {
                "t": midnight.isoformat(),
                "value": cell["y_sum"] / cell["m_sum"],
                "n": int(cell["traces"]),
                "items": round(cell["m_sum"]),
            }
        )
    return daily


def _control_series(rows, items) -> list[dict]:
    """Pool observed items, not cell means. A series is evidence only if the
    live observations account for the whole control denominator."""
    totals: dict[int, float] = {}
    counts: dict[int, int] = {}
    for row in rows:
        if row["had"]:
            continue
        for hour, total, count in zip(*row.get("control_hours", ()), strict=True):
            totals[hour] = totals.get(hour, 0.0) + total
            counts[hour] = counts.get(hour, 0) + count
    if sum(counts.values()) != items:
        return []
    return [
        {
            "t": datetime.fromtimestamp(hour, UTC).isoformat(),
            "value": totals[hour] / counts[hour],
            "n": counts[hour],
        }
        for hour in sorted(counts)
        if counts[hour] > 0
    ]


def _variance(sums: dict[str, float]) -> float:
    """The linearised variance of a ratio of sums over traces, so items of
    one trace are not taken as independent: sum((y - mean * m)^2) / items^2."""
    mean = sums["y_sum"] / sums["m_sum"]
    spread = sums["y_sq"] - 2 * mean * sums["ym_sum"] + mean**2 * sums["m_sq"]
    return max(spread, 0.0) / sums["m_sum"] ** 2


def _floor(traces: float) -> float:
    """The narrowest standard error: the binomial one at MIN_Q, in points."""
    return 100 * math.sqrt(MIN_Q * (1 - MIN_Q) / traces)


def _cells(rows, dims) -> list[dict[bool, dict[str, float]]]:
    """Both groups' sums in each cell of ``dims``."""
    cells: dict[tuple[str, ...], dict[bool, list[dict]]] = {}
    for row in rows:
        key = tuple(_level(dimension, row) for dimension in dims)
        sides = cells.setdefault(key, {True: [], False: []})
        sides[bool(row["had"])].append(row)
    return [{had: _sums(sides[had]) for had in SIDES} for sides in cells.values()]


def _counts(sides: dict[bool, dict[str, float]]) -> bool:
    """Whether both groups have MIN_TRACES traces with items in the cell."""
    return all(
        sides[had]["traces"] >= MIN_TRACES and sides[had]["m_sum"] > 0 for had in SIDES
    )


def _stratified(rows, dims) -> dict | None:
    """``{gap, ci_with, ci_without}``: the gap inside each cell of ``dims``,
    weighted by the with group's items, which is what the gap would be had
    the other group the with group's mix, and each group's 95% part of its
    half-width. Only cells in which both groups have MIN_TRACES traces
    count; None when they hold under MIN_COVERAGE of the with group's
    items."""
    cells = _cells(rows, dims)
    items = sum(sides[True]["m_sum"] for sides in cells)
    counted = [sides for sides in cells if _counts(sides)]
    weight = sum(sides[True]["m_sum"] for sides in counted)
    if not items or not weight or weight < MIN_COVERAGE * items:
        return None
    gap = 0.0
    variance = dict.fromkeys(SIDES, 0.0)
    traces = dict.fromkeys(SIDES, 0.0)
    for sides in counted:
        got, other = sides[True], sides[False]
        part = got["m_sum"] / weight
        gap += part * (got["y_sum"] / got["m_sum"] - other["y_sum"] / other["m_sum"])
        for had in SIDES:
            variance[had] += part**2 * _variance(sides[had])
            traces[had] += sides[had]["traces"]
    ci_with, ci_without = (
        Z95 * max(math.sqrt(variance[had]), _floor(traces[had])) for had in SIDES
    )
    return {"gap": gap, "ci_with": ci_with, "ci_without": ci_without}


def p_value(gap: float, ci_with: float, ci_without: float) -> float:
    """Two-sided p of the gap from both groups' 95% half-widths."""
    width = math.hypot(ci_with, ci_without)
    if not width:
        return 1.0 if gap == 0 else 0.0
    z = abs(gap) * Z95 / width
    return math.erfc(z / math.sqrt(2))


def _smd(share_with: float, share_without: float) -> float:
    pooled = (share_with * (1 - share_with) + share_without * (1 - share_without)) / 2
    if pooled <= 0:
        return 0.0 if share_with == share_without else MAX_SMD
    return min(abs(share_with - share_without) / math.sqrt(pooled), MAX_SMD)


def _dist(counts: dict[str, float], total: float, levels: list[str]) -> dict:
    shown = levels[:MAX_LEVELS]
    dist = {level: round(counts.get(level, 0.0) / total, 4) for level in shown}
    rest = sum(counts.get(level, 0.0) for level in levels[MAX_LEVELS:])
    if rest:
        dist[OTHER] = round(rest / total, 4)
    return dist


def _dimension(dimension, rows) -> dict:
    """Both groups' shares of traces per level, and the largest SMD."""
    counts: dict[bool, dict[str, float]] = {True: {}, False: {}}
    for row in rows:
        side, level = counts[bool(row["had"])], _level(dimension, row)
        side[level] = side.get(level, 0.0) + float(row["traces"])
    got, other = counts[True], counts[False]
    levels = sorted(
        {*got, *other},
        key=lambda level: (-(got.get(level, 0.0) + other.get(level, 0.0)), level),
    )
    n_with, n_without = sum(got.values()), sum(other.values())
    smd = max(
        _smd(got.get(level, 0.0) / n_with, other.get(level, 0.0) / n_without)
        for level in levels
    )
    return {
        "name": dimension,
        "with_dist": _dist(got, n_with, levels),
        "without_dist": _dist(other, n_without, levels),
        "smd": round(smd, 4),
    }


def _balanced(checked: list[dict], n_with: float, n_without: float) -> bool | None:
    """True when the groups are alike, False when they are not, and None when
    no dimension but the day was checked or the SMD is within noise."""
    smds = [row["smd"] for row in checked if row["name"] != DAY]
    if not smds:
        return None
    noise = Z95 * math.sqrt(1 / n_with + 1 / n_without)
    if max(smds) >= max(BALANCE_SMD, noise):
        return False
    return True if max(smds) < BALANCE_SMD else None


def _measures(sums: dict[str, float]) -> dict[str, float | None]:
    """Each other measure of one group. A trace's latency is its root span's;
    a trace with no root span in the window is left out of the mean."""
    spans, traces, rooted = sums["s_sum"], sums["traces"], sums["r_sum"]

    def per_trace(key):
        return sums[key] / traces if traces else None

    return {
        "error_rate": 100 * sums["e_sum"] / spans if spans else None,
        "cost_per_trace": per_trace("c_sum"),
        "mean_latency": sums["l_sum"] / rooted if rooted else None,
        "llm_calls_per_trace": per_trace("g_sum"),
        "output_tokens_per_trace": per_trace("o_sum"),
        "tool_calls_per_trace": per_trace("t_sum"),
    }


def _also_moved(metric, sums: dict[bool, dict[str, float]]) -> list[dict]:
    """The other measures of the same two groups on the same days, each
    side's value; the metric being compared is left out. They are split by
    group, not shown as each measure's move over the window, so a measure
    that moved with the change shows it on the with side."""
    got, other = _measures(sums[True]), _measures(sums[False])
    compared = metric["id"] if metric["type"] == series.SYSTEM_METRIC else None
    return [
        {
            "metric": key,
            "label": label,
            "with": got[key],
            "without": other[key],
            "unit": unit,
        }
        for key, label, unit in OTHER_MEASURES
        if key != compared
    ]


def _grid_cell(rows) -> dict | None:
    """``{value, n, items, ci}``: the mean of the rows' items, their traces,
    the items and the mean's own 95% half-width; None under MIN_TRACES
    traces."""
    sums = _sums(rows)
    if sums["traces"] < MIN_TRACES or sums["m_sum"] <= 0:
        return None
    error = max(math.sqrt(_variance(sums)), _floor(sums["traces"]))
    return {
        "value": sums["y_sum"] / sums["m_sum"],
        "n": int(sums["traces"]),
        "items": round(sums["m_sum"]),
        "ci": Z95 * error,
    }


def interaction_grid(kind, rows, dims) -> dict | None:
    """``{by, columns: [{level, with, without}]}``: each group's value in the
    GRID_LEVELS levels of the other lane with the most traces, from the rows
    the groups are read from; traces on any other level are in no column.
    A tie goes to a set level before NOT_SET. None when that lane is not
    balanced on, so the rows carry no level of it, or there are no rows."""
    lane = other_lane(kind)
    if lane not in dims or not rows:
        return None
    totals: dict[str, float] = {}
    for row in rows:
        level = _level(lane, row)
        totals[level] = totals.get(level, 0.0) + float(row["traces"])
    levels = sorted(totals, key=lambda level: (-totals[level], level == NOT_SET, level))
    columns: list[dict] = []
    for level in levels[:GRID_LEVELS]:
        inside = [row for row in rows if _level(lane, row) == level]
        cells = {
            had: _grid_cell([row for row in inside if bool(row["had"]) is had])
            for had in SIDES
        }
        columns.append({"level": level, "with": cells[True], "without": cells[False]})
    return {"by": lane, "columns": columns}


def side_sets(kind, rows, sums) -> dict:
    """Both groups' shares for the union of their most frequent sets."""
    counts = {
        level or NOT_SET: (int(with_n), int(without_n))
        for row in rows
        for level, with_n, without_n in row["side_levels"]
    }

    def dist(index, total):
        ordered = sorted(counts, key=lambda level: (-counts[level][index], level))
        shares = {level: round(counts[level][index] / total, 4) for level in ordered}
        remainder = total - sum(pair[index] for pair in counts.values())
        if remainder:
            shares[OTHER] = round(remainder / total, 4)
        return shares

    return {
        "by": kind,
        "with_dist": dist(0, sums[True]["traces"]),
        "without_dist": dist(1, sums[False]["traces"]),
    }


def compare(
    project, metric, start, end, candidate, balance_on, run=None, after=None
) -> dict:
    """``{with, without, effect, p, share, later_share, balance,
    reweighted_effect, also_moved, interaction_grid, sides, days, unit,
    skipped_session_rows}``.

    ``candidate`` is ``{kind, value}``, plus ``peers`` for a prompt version
    (the other versions of its template), ``replaces`` for a model that took
    another's place, with the models that came after it (``successors``), and
    ``later``, what was first seen after a candidate of its kind: a trace on
    one of those is in neither group, as it says nothing of what the
    candidate changed. Where only what came after it ran, the candidate held
    none of the metric. Each side's ``value``
    is the mean of its items on the same days, ``n`` its traces and ``items``
    the eval rows or spans the value is the mean of. ``effect`` is with minus without
    in the metric's points inside each day, weighted by the with group's
    items, and ``share`` the with group's items over all the metric's items
    on the same days, in or out of either group. ``later_share`` is the same
    share while the metric held the level it moved to, over the stretches of
    time in ``after`` (``_later_share``): ``effect * later_share`` is the
    change's part of the move. It is None without ``after``.
    ``reweighted_effect`` is the gap inside each day and level of the balance
    dimensions; it is None when balance is not checked.

    ``p`` and both sides' ``ci`` describe ``reweighted_effect`` when
    ``balanced`` is False and ``effect`` otherwise; when that gap is None so
    are they. A gap is None when its cells with MIN_TRACES traces on both
    sides hold under MIN_COVERAGE of the with group's items. With no day on
    which both groups ran, each group still shows its value but the rest is
    None or empty. ``balanced`` is None when no dimension but the day was
    checked or the groups are too small to tell.

    ``also_moved`` gives both groups' value of every other measure on the
    same days. ``interaction_grid`` splits both groups by the largest levels
    of the other lane on the same days; a cell is None under MIN_TRACES
    traces, and the grid is None when that lane is not balanced on or no
    day had both groups. ``sides`` gives each group's share of traces per
    set it ran on the candidate's own lane on the same days; it is None
    when no day had both groups.

    An eval's rows in the window that score a session have no trace, so they
    are in neither group and not in ``share``'s whole; ``skipped_session_rows``
    counts them, and is 0 for a span metric. Both count only rows with a
    verdict, as the whole does. Raises ``SessionsOnly`` when the window has
    such rows and no row with a trace.

    The without side also carries ``series``, its hourly points
    ``[{t, value, n}]``, when the hourly control observations account for
    all its items; each hour keeps its item count as its weight.

    Both sides always carry ``daily``, the group's value on each of the same
    days (``daily_sides``): ``[{t, value, n, items}]`` oldest first, ``t``
    the day's UTC midnight. A day the group ran under MIN_TRACES traces on
    is left out of that group's days, and with no day on which both groups
    ran both are empty. Weighted by ``items``, a side's daily values average
    to its ``value`` when none of its days is left out.
    """
    run = run or events.connected_rows
    dims = list(balance_on)
    with events.read_cap(READ_CAP_MS):
        read = why_compare.compare_rows(
            run(
                *why_compare.compare_query(
                    project.id, metric, start, end, candidate, dims
                )
            )
        )
    skipped = round(sum(float(row["m_sum"]) for row in read if row["session_row"]))
    rows = [row for row in read if not row["session_row"]]
    if skipped and not rows:
        raise SessionsOnly
    found = summarise(metric, rows, candidate["kind"], dims, after)
    found["skipped_session_rows"] = skipped
    return found


def _held(rows, since: datetime, until: datetime) -> float | None:
    """The with group's items over all the metric's items in the hours from
    ``since`` up to ``until``. None when nothing of the change's own lane had
    an item there (``own_hours``: the change, what it took the place of or
    what came after it): what it held was not read, which is not the same as
    none."""
    lo, hi = since.timestamp(), until.timestamp()

    def items(row, key) -> float:
        hours, counts = row.get(key) or ((), ())
        pairs = zip(hours, counts, strict=True)
        return sum(float(count) for hour, count in pairs if lo <= hour < hi)

    if not sum(items(row, "own_hours") for row in rows):
        return None
    ran = [row for row in rows if row["member"] and row["had"]]
    held = sum(items(row, "item_hours") for row in ran)
    return held / sum(items(row, "item_hours") for row in rows)


def _later_share(rows, after) -> float | None:
    """The most of the metric the with group held over one of the stretches of
    time ``after``, each ``(since, until)``; None when none was read. Its items
    are counted by the hour, so a change that reached every session at once
    holds all of them whatever the hour it shipped."""
    shares = [_held(rows, since, until) for since, until in after or ()]
    return max((share for share in shares if share is not None), default=None)


def summarise(metric, rows, kind, dims, after=None) -> dict:
    """``compare``'s result, but ``skipped_session_rows``, from cells already
    read: each row one cell of a UTC ``day``, ``had`` (whether its items ran
    the change), ``member`` (whether they are in either group at all) and the
    levels of ``dims``, with the SUMS of its traces and items and, for
    ``later_share``, its items by hour (``item_hours``, ``own_hours``). A
    topic's comparison builds such cells from its sessions
    (``topic_compare``)."""
    members = [row for row in rows if row["member"]]
    days = _same_days(members)
    kept = [row for row in members if _day(row) in days] if days else members
    sums = {
        had: _sums([row for row in kept if bool(row["had"]) is had]) for had in SIDES
    }
    got, other = _side(sums[True]), _side(sums[False])
    daily: dict[bool, list[DailyPoint]] = (
        daily_sides(kept) if days else {True: [], False: []}
    )
    got["daily"], other["daily"] = daily[True], daily[False]
    effect: float | None = None
    p: float | None = None
    share: float | None = None
    later_share: float | None = None
    balance: dict = {"dimension": [], "balanced": None}
    reweighted: float | None = None
    also_moved: list[dict] = []
    grid: dict | None = None
    ran: dict | None = None
    if days:
        control = _control_series(kept, other["items"])
        if control:
            other["series"] = control
        by_day = _stratified(kept, [DAY])
        tested = by_day
        effect = by_day["gap"] if by_day else None
        whole = sum(float(row["m_sum"]) for row in rows if _day(row) in days)
        share = sums[True]["m_sum"] / whole
        later_share = _later_share(rows, after)
        if dims:
            checked = [_dimension(dimension, kept) for dimension in dims]
            balanced = _balanced(checked, sums[True]["traces"], sums[False]["traces"])
            balance = {"dimension": checked, "balanced": balanced}
            strata = [DAY, *(dimension for dimension in dims if dimension != DAY)]
            mixed = _stratified(kept, strata)
            reweighted = mixed["gap"] if mixed else None
            if balanced is False:
                tested = mixed
        if tested is not None:
            p = p_value(tested["gap"], tested["ci_with"], tested["ci_without"])
            got["ci"], other["ci"] = tested["ci_with"], tested["ci_without"]
        also_moved = _also_moved(metric, sums)
        grid = interaction_grid(kind, kept, dims)
        # Cells built from sessions carry no sets per trace.
        if "side_levels" in kept[0]:
            ran = side_sets(kind, kept, sums)
    return {
        "with": got,
        "without": other,
        "effect": effect,
        "p": p,
        "share": share,
        "later_share": later_share,
        "balance": balance,
        "reweighted_effect": reweighted,
        "also_moved": also_moved,
        "interaction_grid": grid,
        "sides": ran,
        "days": len(days),
        "unit": UNIT,
    }
