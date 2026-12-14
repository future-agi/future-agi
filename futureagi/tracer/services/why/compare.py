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
(SMD) over its levels.
"""

import math

from model_hub.models.run_prompt import PromptVersion
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.services.clickhouse.v2.query_builders.why_compare import DAY, MODEL, PROMPT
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
)
# Other measures of the same two groups: (id, label, unit).
OTHER_MEASURES = (
    ("error_rate", "Error rate", "%"),
    ("cost_per_trace", "Cost per trace", "USD"),
)


class SessionsOnly(Exception):
    """Every eval row in the window scores a session, so none has a trace to
    compare by."""


def default_balance(kind) -> list[str]:
    """The day, to reweight by, and the set of values each trace ran on the
    other lane."""
    return [DAY, MODEL if kind == PROMPT else PROMPT]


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
    when the project cannot see the version."""
    version = _versions(project).filter(id=version_id).first()
    if version is None:
        return None
    peers = (
        PromptVersion.no_workspace_objects.filter(
            original_template_id=version.original_template_id
        )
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
    spans, traces = sums["s_sum"], sums["traces"]
    return {
        "error_rate": 100 * sums["e_sum"] / spans if spans else None,
        "cost_per_trace": sums["c_sum"] / traces if traces else None,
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


def compare(project, metric, start, end, candidate, balance_on, run=None) -> dict:
    """``{with, without, effect, p, share, balance, reweighted_effect,
    also_moved, days, unit, skipped_session_rows}``.

    ``candidate`` is ``{kind, value}``, plus ``peers`` for a prompt version
    (the other versions of its template). Each side's ``value`` is the mean
    of its items on the same days, ``n`` its traces and ``items`` the eval
    rows or spans the value is the mean of. ``effect`` is with minus without
    in the metric's points inside each day, weighted by the with group's
    items, and ``share`` the with group's items over all the metric's items
    on the same days, in or out of either group: ``effect * share`` is the
    change's part of the whole metric. ``reweighted_effect`` is the gap
    inside each day and level of the balance dimensions; it is None when
    balance is not checked.

    ``p`` and both sides' ``ci`` describe ``reweighted_effect`` when
    ``balanced`` is False and ``effect`` otherwise; when that gap is None so
    are they. A gap is None when its cells with MIN_TRACES traces on both
    sides hold under MIN_COVERAGE of the with group's items. With no day on
    which both groups ran, each group still shows its value but the rest is
    None or empty. ``balanced`` is None when no dimension but the day was
    checked or the groups are too small to tell.

    An eval's rows in the window that score a session have no trace, so they
    are in neither group and not in ``share``'s whole; ``skipped_session_rows``
    counts them, and is 0 for a span metric. Both count only rows with a
    verdict, as the whole does. Raises ``SessionsOnly`` when the window has
    such rows and no row with a trace, and ``events.NotConnected`` when there
    is no cluster to read.
    """
    run = run or events.connected_rows
    dims = list(balance_on)
    read = run(
        *why_compare.compare_query(project.id, metric, start, end, candidate, dims)
    )
    skipped = round(sum(float(row["m_sum"]) for row in read if row["session_row"]))
    rows = [row for row in read if not row["session_row"]]
    if skipped and not rows:
        raise SessionsOnly
    members = [row for row in rows if row["member"]]
    days = _same_days(members)
    kept = [row for row in members if _day(row) in days] if days else members
    sums = {
        had: _sums([row for row in kept if bool(row["had"]) is had]) for had in SIDES
    }
    got, other = _side(sums[True]), _side(sums[False])
    effect: float | None = None
    p: float | None = None
    share: float | None = None
    balance: dict = {"dimension": [], "balanced": None}
    reweighted: float | None = None
    also_moved: list[dict] = []
    if days:
        by_day = _stratified(kept, [DAY])
        tested = by_day
        effect = by_day["gap"] if by_day else None
        whole = sum(float(row["m_sum"]) for row in rows if _day(row) in days)
        share = sums[True]["m_sum"] / whole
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
    return {
        "with": got,
        "without": other,
        "effect": effect,
        "p": p,
        "share": share,
        "balance": balance,
        "reweighted_effect": reweighted,
        "also_moved": also_moved,
        "days": len(days),
        "unit": UNIT,
        "skipped_session_rows": skipped,
    }
