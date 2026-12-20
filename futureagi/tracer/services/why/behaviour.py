"""How the agent behaves on the traces that ran a change against the traces on
the same days that did not.

Side ``b`` is the traces that ran the candidate, a prompt version or a model
(a trace that also ran another one counts there). Side ``a`` is the traces
that ran another version of the candidate's template, or another model, and
not the candidate. Only UTC days on which both sides ran are compared.

Rows are per-run measures of each side: the calls per run of the tool span
names whose calls moved most, LLM calls per run, spans per run, output tokens
per LLM call and the share of runs with an errored span. A trace records no
turns, so spans per run is named for what it counts. There is no reply length
row: an LLM span's stored output length counts the structure its output is
stored in (roles, tool calls, other keys) as well as the reply, and a model
swap changes that structure. Rows are ordered by their standardised change:
side b minus side a over the pooled per-run spread, as a balance check's
standardised mean difference.

The path is each side's most common sequence of the root span's direct
children and the tool calls under them (a tool an LLM call ran is a step too,
so a tool one side stopped calling shows as a ghost), with its share of that
side's runs; past the builder's ``MAX_STEPS``
steps it is cut and marked truncated, and its share is of the runs that begin
with those steps and go on. Both paths are aligned on their longest common
steps; in a block where they differ, a step one side's path does not have
anywhere is added to that side as a ghost step, next to that side's own steps
of the block. A truncated side gets no ghost step, since its cut part may hold
the step. The two rows line up step for step only where every differing step is
unique to its side, and each row can hold up to twice ``MAX_STEPS`` steps. When
a side's most common path is one run's, no two of its runs agree and there is
no path to compare. Each step the side takes carries its median time over the
runs on that path (``ms``); a ghost step, or a step whose spans recorded no
time, has none.

A tool row's label is its span name as sent, or "Unnamed tool" for an empty
name, so it can run past the three words a row label should fit in. A step
with an empty span name is shown as "Unnamed step"; steps are matched on the
names as sent.

The flips and the example pair come from runs matched one to one across the
sides on the same days (``pairs``).
"""

import math
from difflib import SequenceMatcher

from clickhouse_driver.errors import ErrorCodes, ServerException

from model_hub.models.run_prompt import PromptVersion
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.query_builders import why_behaviour
from tracer.services.clickhouse.v2.query_builders.why_behaviour import MODEL, PROMPT
from tracer.services.why import events, pairs
from tracer.services.why.collectors.prompt import _name, _template_scope
from tracer.services.why.lanes import utc

# Each side needs this many runs on the same days for its rows and path to
# say anything.
MIN_TRACES = 10
# A side's most common path must be this many runs' for a path diff.
MIN_PATH_TRACES = 2
# Tool rows shown: the tool span names whose calls per run moved most.
MAX_TOOLS = 3
MAX_PEERS = 500
# The standardised change of measures with no spread on either side, which has
# no finite value.
MAX_CHANGE = 10.0
NO_SAME_DAYS = "no_same_days"
TOO_FEW_TRACES = "too_few_traces"
PATH_BUDGET_EXCEEDED = "path_budget_exceeded"
REASONS = (NO_SAME_DAYS, TOO_FEW_TRACES, PATH_BUDGET_EXCEEDED)
PER_RUN = "per run"
PERCENT = "%"
TOKENS = "tokens"
# The side without the change, as the Why page names it everywhere else.
OTHERS = {PROMPT: "Earlier versions", MODEL: "Other models"}
UNNAMED_TOOL = "Unnamed tool"
UNNAMED_STEP = "Unnamed step"
SIDES = (False, True)
SUMS = (
    "traces",
    "llm_sum",
    "llm_sq",
    "span_sum",
    "span_sq",
    "token_sum",
    "token_sq",
    "token_llm",
    "errored_sum",
)
# Per-run means: (key, label, unit, sum, sum of squares).
PER_RUN_MEASURES = (
    ("llm_calls", "LLM calls", PER_RUN, "llm_sum", "llm_sq"),
    ("spans", "Spans", PER_RUN, "span_sum", "span_sq"),
)
# Means per LLM call: (key, label, unit, sum, sum of squares, sum of its
# product with the run's LLM calls).
TOKENS_PER_CALL = (
    "output_tokens",
    "Tokens per call",
    TOKENS,
    "token_sum",
    "token_sq",
    "token_llm",
)


def prompt_candidate(project, version_id) -> dict | None:
    """The candidate for a prompt version the project can see, by the rule
    the prompt lane applies, with the other versions of its template as
    ``peers``, newest first, up to MAX_PEERS; ``peers_truncated`` is true
    when older versions were left out. None when the project cannot see the
    candidate. A deleted version stays a peer: its traces ran before deletion."""
    version = (
        PromptVersion.no_workspace_objects.filter(
            _template_scope(project),
            id=version_id,
            original_template__organization_id=project.organization_id,
            original_template__deleted=False,
        )
        .select_related("original_template")
        .first()
    )
    if version is None:
        return None
    peers = list(
        PromptVersion.all_objects.filter(
            original_template_id=version.original_template_id
        )
        .exclude(id=version.id)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)[: MAX_PEERS + 1]
    )
    return {
        "kind": PROMPT,
        "value": str(version.id),
        "peers": [str(peer) for peer in peers[:MAX_PEERS]],
        "peers_truncated": len(peers) > MAX_PEERS,
        "label": _name(version),
    }


def model_candidate(value) -> dict:
    """The candidate for a model, named "provider/model" as the model lane
    names it."""
    return {"kind": MODEL, "value": value, "peers": [], "label": value}


def _day(row) -> str:
    """The row's UTC day as YYYY-MM-DD."""
    return str(utc(row["day"]).date())


def _same_days(rows) -> set[str]:
    """UTC days on which both sides have traces."""
    seen: dict[str, set[bool]] = {}
    for row in rows:
        if int(row["traces"]) > 0:
            seen.setdefault(_day(row), set()).add(bool(row["had"]))
    return {day for day, sides in seen.items() if len(sides) == 2}


def _sums(rows) -> tuple[dict[str, float], dict[str, list[float]]]:
    """One side's sums, and per tool span name its calls and the sum of each
    trace's calls squared."""
    sums: dict[str, float] = {key: sum(float(r[key]) for r in rows) for key in SUMS}
    tools: dict[str, list[float]] = {}
    for row in rows:
        for column, index in (("tool_sum", 0), ("tool_sq", 1)):
            names, values = row[column]
            for name, value in zip(names, values, strict=True):
                tools.setdefault(str(name), [0.0, 0.0])[index] += float(value)
    return sums, tools


def _mean_and_variance(
    total: float, squares: float, traces: float
) -> tuple[float, float]:
    """The per-run mean and the per-run variance."""
    mean = total / traces
    return mean, max(squares / traces - mean**2, 0.0)


def _change(
    mean_a: float, variance_a: float, mean_b: float, variance_b: float
) -> float:
    """Side b minus side a over the pooled spread, within +-MAX_CHANGE."""
    pooled = (variance_a + variance_b) / 2
    gap = mean_b - mean_a
    if pooled <= 0:
        return 0.0 if gap == 0 else math.copysign(MAX_CHANGE, gap)
    return max(-MAX_CHANGE, min(gap / math.sqrt(pooled), MAX_CHANGE))


def _row(key, label, unit, a, b, change) -> dict:
    return {
        "key": key,
        "label": label,
        "a": None if a is None else round(a, 4),
        "b": None if b is None else round(b, 4),
        "unit": unit,
        "change": None if change is None else round(change, 4),
    }


def _per_run(key, label, unit, side_a, side_b) -> dict:
    """A per-run mean row from each side's (total, squares, traces)."""
    mean_a, variance_a = _mean_and_variance(*side_a)
    mean_b, variance_b = _mean_and_variance(*side_b)
    change = _change(mean_a, variance_a, mean_b, variance_b)
    return _row(key, label, unit, mean_a, mean_b, change)


def _per_call(sums: dict[bool, dict[str, float]], measure: tuple) -> dict:
    """A mean per LLM call, a ratio of sums over runs, as ``measure`` names
    it. Its spread per call is the linearised one, sum((x - mean * calls)^2)
    / calls, so calls of one run are not taken as independent. A side with no
    LLM call has no value."""
    key, label, unit, total, squares, cross = measure
    means: dict[bool, float | None] = {}
    variances: dict[bool, float] = {}
    for had in SIDES:
        side = sums[had]
        calls = side["llm_sum"]
        if not calls:
            means[had] = None
            continue
        mean = side[total] / calls
        spread = side[squares] - 2 * mean * side[cross]
        means[had] = mean
        variances[had] = max(spread + mean**2 * side["llm_sq"], 0.0) / calls
    mean_a, mean_b = means[False], means[True]
    change: float | None = None
    if mean_a is not None and mean_b is not None:
        change = _change(mean_a, variances[False], mean_b, variances[True])
    return _row(key, label, unit, mean_a, mean_b, change)


def _errors(sums: dict[bool, dict[str, float]]) -> dict:
    """The share of runs with an errored span, in percent."""
    shares = {had: sums[had]["errored_sum"] / sums[had]["traces"] for had in SIDES}
    a, b = shares[False], shares[True]
    change = _change(a, a * (1 - a), b, b * (1 - b))
    return _row("errored_runs", "Runs with errors", PERCENT, 100 * a, 100 * b, change)


def _tools(sums, tools) -> list[dict]:
    """Calls per run of the MAX_TOOLS tool span names whose calls per run
    moved most; a tool one side never called is at zero there. The label is
    the span name as sent, or UNNAMED_TOOL for an empty one."""
    rows: list[dict] = []
    for name in sorted({*tools[False], *tools[True]}):
        sides = [
            (*tools[had].get(name, (0.0, 0.0)), sums[had]["traces"]) for had in SIDES
        ]
        label = name or UNNAMED_TOOL
        rows.append(_per_run(f"tool:{name}", label, PER_RUN, *sides))
    rows.sort(key=lambda row: -abs(row["b"] - row["a"]))
    return rows[:MAX_TOOLS]


def _rows(sums, tools) -> list[dict]:
    """Every row, largest standardised change first; rows with no change
    last."""
    rows = _tools(sums, tools)
    for key, label, unit, total, squares in PER_RUN_MEASURES:
        side_a, side_b = (
            (side[total], side[squares], side["traces"])
            for side in (sums[False], sums[True])
        )
        rows.append(_per_run(key, label, unit, side_a, side_b))
    rows.append(_per_call(sums, TOKENS_PER_CALL))
    rows.append(_errors(sums))
    rows.sort(key=lambda row: (row["change"] is None, -abs(row["change"] or 0.0)))
    return rows


def _step(name: str, ghost: bool = False) -> dict:
    """A step, shown as UNNAMED_STEP when its span name is empty."""
    return {"name": name or UNNAMED_STEP, "ghost": ghost}


def ghost_steps(
    a: list[str], b: list[str], cut_a: bool = False, cut_b: bool = False
) -> tuple[list[dict], list[dict]]:
    """Both paths as steps, aligned on their longest common steps. In each
    block where they differ, side a lists its own steps, then side b's steps
    of that block it has nowhere in its path, marked ``ghost``; side b lists
    side a's such steps as ghosts, then its own. A step both paths have, in
    another place, is never a ghost, so the rows line up step for step only
    where every differing step is unique to its side. A side whose path was
    cut (``cut_a``, ``cut_b``) gets no ghost: its cut part may hold the step.
    Steps are matched on their names as sent."""
    # Side a's steps side b lacks are ghosts on side b, and the other way.
    only_a: set[str] = set() if cut_b else set(a) - set(b)
    only_b: set[str] = set() if cut_a else set(b) - set(a)
    left: list[dict] = []
    right: list[dict] = []
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    for tag, a_from, a_to, b_from, b_to in matcher.get_opcodes():
        if tag == "equal":
            left += [_step(name) for name in a[a_from:a_to]]
            right += [_step(name) for name in b[b_from:b_to]]
            continue
        left += [_step(name) for name in a[a_from:a_to]]
        left += [_step(name, True) for name in b[b_from:b_to] if name in only_b]
        right += [_step(name, True) for name in a[a_from:a_to] if name in only_a]
        right += [_step(name) for name in b[b_from:b_to]]
    return left, right


def _ms(value) -> int | None:
    """A step's median time in whole ms, or None when its spans recorded
    none (a time of 0 is the column's default)."""
    if value is None:
        return None
    ms = float(value)
    return round(ms) if math.isfinite(ms) and ms > 0 else None


def _timed(steps: list[dict], times: list) -> list[dict]:
    """The side's steps, each it takes with its median time in order of its
    own path (``times``), each ghost step with none."""
    own = iter(times)
    for step in steps:
        step["ms"] = None if step["ghost"] else _ms(next(own, None))
    return steps


def _path(rows, traces: dict[bool, int]) -> dict | None:
    """``{a: {share, truncated, steps}, b: {...}}``, or None when a side has
    no trace with a path, or its most common path is under MIN_PATH_TRACES
    runs'. ``truncated`` says the side's path goes on past the builder's
    ``MAX_STEPS`` steps; its share is then of the runs that begin with them
    and go on. Each step is ``{name, ghost, ms}``, ``ms`` its median time."""
    top = {bool(row["had"]): row for row in rows}
    if set(top) != set(SIDES):
        return None
    if min(int(top[had]["traces"]) for had in SIDES) < MIN_PATH_TRACES:
        return None
    names = {had: [str(name) for name in top[had]["path"]] for had in SIDES}
    cut = {had: bool(top[had]["truncated"]) for had in SIDES}
    times = {had: list(top[had].get("step_ms") or ()) for had in SIDES}
    diff = ghost_steps(names[False], names[True], cut[False], cut[True])
    steps = {
        had: _timed(side, times[had]) for had, side in zip(SIDES, diff, strict=True)
    }
    # The path is a second read, so a trace that arrived between the two can
    # count in it and not in the side's runs.
    shares = {had: min(int(top[had]["traces"]) / traces[had], 1.0) for had in SIDES}
    return {
        side: {
            "share": round(shares[had], 4),
            "truncated": cut[had],
            "steps": steps[had],
        }
        for side, had in (("a", False), ("b", True))
    }


def _read(run, statement):
    try:
        return run(*statement)
    except ServerException as exc:
        # The server can reject the estimated runtime before the deadline fires.
        if exc.code != ErrorCodes.TOO_SLOW:
            raise
        raise ReadDeadlineExceeded("Estimated read time exceeds the budget") from exc


def summarise(project, start, end, candidate, run=None, *, outcome=None) -> dict:
    """``{a: {label}, b: {label}, rows, path, traces: {a, b}, reason, flips,
    example_pair, pairs_reason}``.

    ``candidate`` comes from ``prompt_candidate`` or ``model_candidate``.
    If the prompt peer list was truncated, side a's label shows how many of
    the newest other versions were compared. ``traces`` counts each side's
    runs on the same days, or on every day when no day has both.
    ``rows`` and ``path`` are None with a ``reason`` when no day has both
    sides (``no_same_days``) or a side has under MIN_TRACES runs on them
    (``too_few_traces``); ``path`` is also None, with no reason, when a side
    has no run with a path or no path that MIN_PATH_TRACES runs share. If
    only the path read exceeds its budget, rows and trace counts are kept,
    with a null path and reason ``path_budget_exceeded``.

    ``flips``, ``example_pair`` and ``pairs_reason`` are the matched pairs on
    the same days (``pairs.compare``), whose outcome is the error flag, or
    with ``outcome`` (``pairs.eval_outcome``) an eval's pass. With a
    ``reason`` nothing is paired and all three are None. Raises
    ``events.NotConnected`` when there is no cluster to read.
    """
    run = run or events.connected_rows
    rows = _read(run, why_behaviour.measures_query(project.id, start, end, candidate))
    days = _same_days(rows)
    kept = [row for row in rows if _day(row) in days] if days else rows
    split = {had: _sums([r for r in kept if bool(r["had"]) is had]) for had in SIDES}
    sums = {had: split[had][0] for had in SIDES}
    tools = {had: split[had][1] for had in SIDES}
    traces = {had: int(sums[had]["traces"]) for had in SIDES}
    label_a = OTHERS[candidate["kind"]]
    if candidate.get("peers_truncated"):
        label_a += f" (newest {len(candidate['peers'])} only)"
    result: dict = {
        "a": {"label": label_a},
        "b": {"label": candidate["label"]},
        "rows": None,
        "path": None,
        "traces": {"a": traces[False], "b": traces[True]},
        "reason": None,
        "flips": None,
        "example_pair": None,
        "pairs_reason": None,
    }
    if not days:
        result["reason"] = NO_SAME_DAYS
        return result
    if min(traces.values()) < MIN_TRACES:
        result["reason"] = TOO_FEW_TRACES
        return result
    result["rows"] = _rows(sums, tools)
    statement = why_behaviour.path_query(
        project.id, start, end, candidate, sorted(days)
    )
    try:
        paths = _read(run, statement)
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        result["reason"] = PATH_BUDGET_EXCEEDED
        return result
    result["path"] = _path(paths, traces)
    labels = (result["a"]["label"], result["b"]["label"])
    result.update(
        pairs.compare(
            project.id,
            start,
            end,
            candidate,
            sorted(days),
            labels,
            run,
            outcome,
            most=min(traces.values()),
        )
    )
    return result
