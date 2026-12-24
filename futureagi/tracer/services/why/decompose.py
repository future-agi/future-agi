"""Split a metric change by segment: how much of it each value of an attribute
carries, and whether the move is even across them.

The metric is a mean over units (spans or eval rows), so the whole is the sum
of ``w * r`` over segments, with ``w`` a segment's share of the units and
``r`` its mean. The change splits exactly (shift-share) into
``mix = sum((w1 - w0) * r0)``, from segments growing or shrinking, and
``behaviour = sum(w1 * (r1 - r0))``, from segments moving. A segment's own
part is ``(w1 - w0) * (r0 - before) + w1 * (r1 - r0)``: the same totals, and a
segment that only grew counts for as much as its mean differs from the whole.
The parts add up to the change. A segment seen on one side only is all mix.
The counterfactual is the value had the units come in the before window's
proportions, ``after - mix``, which equals ``before + behaviour``.

Cost is not split by segment. Its change in cost per trace splits into two
factors that multiply into it, tokens per trace and cost per token. Its
totals are cost per trace, not the series' total cost: when traffic moves,
the series moves with it and the factors do not, so the traces read on each
side come back too, and bars of the factors scale from ``after / before``.

Evenness is judged on behaviour alone. The typical change is the mean change
within the segments seen on both sides, weighted by their units after the
change, which is the behaviour part over those segments' share of the units
after it. A segment stands out when its own change sits far from that, so a
change that comes all from mix, with every segment flat, is even.

``before``, ``after`` and the change are the split's own totals over the
units it reads, which the rows add up to; for every metric but cost they can
differ slightly from the series of the same metric. When the read merged small segments into one row
(``folded``), that row's mix is taken over its pooled means, so the mix and
behaviour parts and the counterfactual are approximate, and so are the typical
change, ``even``, ``worst`` and ``score``, which take that row's pooled change
into the typical change; the totals and every row's contribution still add
up.
"""

import math
from dataclasses import dataclass
from typing import Any

from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.v2.query_builders import why_decompose, why_series
from tracer.services.why import events
from tracer.services.why.series import EVAL_METRIC
from tracer.utils.semantic_conventions import AttributeAliases
from tracer.utils.skill_files_read import stored_attribute_value

TOPIC = "topic"
TOP = 4
# A row counts against an even split only with this many units after the
# change, and only when its own change sits further from the typical change
# within segments than this many points and than its own 95% range, which
# takes both sides' spread.
MIN_UNITS = why_decompose.MIN_UNITS
# A side with fewer units than this has no 95% range, since its spread is not
# known, so its row cannot count against an even split. From it, a rate (0 or
# 100 per unit) takes its Wilson interval, which keeps a width when every unit
# has the same value. Any other mean takes the normal interval, and a side
# whose values are all equal takes the Wilson interval at its mean.
MIN_SIDE_UNITS = 10
# Span metrics whose units are each 0 or 100, so their mean is a rate. A pass
# rate eval is one too.
RATE_SPAN_METRICS = frozenset({"error_rate"})
MIN_POINTS = 3.0
Z95 = 1.96
VALUE = "value"
NOT_SET = "not_set"
OTHER = "other"
KINDS = (VALUE, NOT_SET, OTHER)
# The two factors a cost change splits into; they multiply into cost per trace.
TOKENS_PER_TRACE = "tokens_per_trace"
COST_PER_TOKEN = "cost_per_token"
# A split of cost reads cost per trace, not the series' total cost.
COST_UNIT = "USD/trace"
# Span attributes that a change in each lane is itself a value of. Splitting
# by one would only draw the change again.
OWN_ATTRIBUTES = {
    "prompt": (
        *AttributeAliases.PROMPT_TEMPLATE_NAME,
        *AttributeAliases.PROMPT_TEMPLATE_VERSION,
        *AttributeAliases.PROMPT_TEMPLATE_LABEL,
    ),
    "model": tuple(AttributeAliases.MODEL_NAME),
}


class TooManySegments(ValueError):
    """The segment key has more values worth showing than one split reads."""


@dataclass
class Segment:
    """Units and the sum and sum of squares of their values, per side."""

    key: str | None
    kind: str
    n0: int = 0
    s0: float = 0.0
    q0: float = 0.0
    n1: int = 0
    s1: float = 0.0
    q1: float = 0.0


def parse_segment_key(value: str) -> str:
    """``service_name`` or ``attr:<key>``, else ``ValueError``. Topics are not
    a segment yet."""
    if value == TOPIC:
        raise ValueError("Splitting by topic is not available yet.")
    why_decompose.segment_columns(value)
    return value


def own_keys(candidate: dict) -> set[str]:
    """The segment keys a candidate change is a value of: its lane's own
    attributes and the key it names."""
    keys = {
        why_decompose.ATTRIBUTE_PREFIX + key
        for key in OWN_ATTRIBUTES.get(candidate["kind"], ())
    }
    if candidate.get("key"):
        keys.add(candidate["key"])
    return keys


def largest_remainder(
    parts: list[float], total: float, digits: int
) -> tuple[list[float], float]:
    """``parts`` and ``total`` rounded to ``digits`` so that the rounded parts
    add up to the rounded total: every part is rounded down, then the units
    still missing go to the parts with the largest remainders. The total
    rounds half away from zero."""
    scale = 10**digits
    target = math.floor(abs(total) * scale + 0.5) * (-1 if total < 0 else 1)
    units = [math.floor(part * scale) for part in parts]
    rest = target - sum(units)
    order = sorted(
        range(len(parts)),
        key=lambda i: parts[i] * scale - units[i],
        reverse=rest > 0,
    )
    for i in order[: abs(rest)]:
        units[i] += 1 if rest > 0 else -1
    return [unit / scale for unit in units], target / scale


def _mean(total: float, n: int) -> float | None:
    return total / n if n else None


def _wilson_reach(mean: float, n: int) -> float:
    """How far the Wilson 95% interval of a 0-100 mean reaches from it at its
    farther end, in points. It keeps a width when every unit has the same
    value: no errors on 15 units still reach about 20%."""
    p = min(max(mean / 100.0, 0.0), 1.0)
    z2 = Z95 * Z95 / n
    half = Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n))
    return 100.0 * (half + z2 * abs(0.5 - p)) / (1 + z2)


def _half_width(total: float, squares: float, n: int, rate: bool) -> float:
    """How far a mean's 95% interval reaches from it, in points, from its sums.

    A rate (0 or 100 per unit) takes the Wilson reach. Any other mean takes
    half its normal interval; a side whose values are all equal has no
    observed spread, so it takes the Wilson reach at its mean on the 0-100
    scale instead of a width of zero.
    """
    mean = total / n
    if rate:
        return _wilson_reach(mean, n)
    variance = squares / n - mean * mean
    # Equal values can leave a trace of variance from rounding; it is not spread.
    if variance <= 1e-9 * squares / n:
        return _wilson_reach(mean, n)
    return Z95 * math.sqrt(variance / n)


def _row(seg: Segment, n0: int, n1: int, before: float, rate: bool) -> dict[str, Any]:
    w0, w1 = seg.n0 / n0, seg.n1 / n1
    r0, r1 = _mean(seg.s0, seg.n0), _mean(seg.s1, seg.n1)
    # On one side only, the segment's mean stands in for the missing side.
    base = r0 if r0 is not None else r1
    mix = behaviour = 0.0
    if base is not None:
        mix = (w1 - w0) * (base - before)
        if r1 is not None:
            behaviour = w1 * (r1 - base)
    change: float | None = None
    spread: float | None = None
    if r0 is not None and r1 is not None:
        change = r1 - r0
        if min(seg.n0, seg.n1) >= MIN_SIDE_UNITS:
            side0 = _half_width(seg.s0, seg.q0, seg.n0, rate)
            side1 = _half_width(seg.s1, seg.q1, seg.n1, rate)
            spread = math.hypot(side0, side1)
    return {
        "key": seg.key,
        "kind": seg.kind,
        "n0": seg.n0,
        "n1": seg.n1,
        "w0": w0,
        "w1": w1,
        "r0": r0,
        "r1": r1,
        "change": change,
        "range": spread,
        "mix": mix,
        "behaviour": behaviour,
        "contribution": mix + behaviour,
        "worst": False,
    }


def _uneven(row: dict[str, Any], typical: float) -> bool:
    if row["range"] is None or row["n1"] < MIN_UNITS:
        return False
    return bool(abs(row["change"] - typical) > max(MIN_POINTS, row["range"]))


def _other(
    segments: list[Segment],
    rows: list[dict[str, Any]],
    n0: int,
    n1: int,
    before: float,
    rate: bool,
) -> dict[str, Any]:
    merged = Segment(key=None, kind=OTHER)
    for seg in segments:
        merged.n0 += seg.n0
        merged.s0 += seg.s0
        merged.q0 += seg.q0
        merged.n1 += seg.n1
        merged.s1 += seg.s1
        merged.q1 += seg.q1
    other = _row(merged, n0, n1, before, rate)
    # Its parts are the sums of the rows it holds, so every part still adds up.
    for name in ("mix", "behaviour", "contribution"):
        other[name] = sum(row[name] for row in rows)
    return other


def _empty() -> dict[str, Any]:
    return {
        "before": None,
        "after": None,
        "delta": None,
        "delta_display": None,
        "digits": 0,
        "mix_part": None,
        "behaviour_part": None,
        "counterfactual_value": None,
        "even": None,
        "worst": None,
        "score": None,
        "folded": False,
        "segments": [],
    }


def split(
    segments: list[Segment], top: int = TOP, rate: bool = False
) -> dict[str, Any]:
    """The change between the two sides, its mix and behaviour parts, whether
    it is even, and the ``top`` segments carrying most of it plus one Other
    row for the rest. Displayed parts are rounded to ``digits`` so they add
    up to the displayed change. ``rate`` says every unit is 0 or 100, so each
    row's 95% range is taken from Wilson intervals.

    Every value segment read decides evenness, not only the rows shown, each
    against the typical change within segments. When the split is uneven,
    the worst row is the uneven row that moved furthest past the typical
    change in its direction (furthest down when segments fell on the whole,
    or when they did not move on the whole and the whole change is a drop);
    when every uneven row sits the other side of it, it is the one furthest
    from it. When mix turns the whole change the other way, that direction is
    still the segments' own. It is always shown, taking the last top place if
    it carries too little to earn one, and it is flagged ``worst``. ``worst`` is
    also its key at the top level, which is null for the not-set row, so read
    the row flag. Segments the read already merged (kind Other) only ever go to
    the Other row, and ``folded`` says there were some. Rows that tie are
    ordered by kind and key, so the worst row and the rows shown do not
    depend on the order the read returned them in.
    """
    n0 = sum(seg.n0 for seg in segments)
    n1 = sum(seg.n1 for seg in segments)
    if not n0 or not n1:
        return _empty()
    before = sum(seg.s0 for seg in segments) / n0
    after = sum(seg.s1 for seg in segments) / n1
    if not (math.isfinite(before) and math.isfinite(after)):
        return _empty()
    delta = after - before
    rows = [_row(seg, n0, n1, before, rate) for seg in segments]
    mix = sum(row["mix"] for row in rows)
    # The typical change within segments: their changes weighted by their
    # units after the change, the behaviour part over their share of them.
    moved = [row for row in rows if row["change"] is not None]
    mass = sum(row["w1"] for row in moved)
    typical = sum(row["w1"] * row["change"] for row in moved) / mass if mass else 0.0
    score = sum(row["w1"] * (row["change"] - typical) ** 2 for row in moved)
    sign = -1 if delta < 0 else 1
    level = round(typical, 9)
    way = sign if level == 0 else -1 if level < 0 else 1
    values = [i for i, seg in enumerate(segments) if seg.kind != OTHER]
    uneven = [i for i in values if _uneven(rows[i], typical)]

    def lead(i: int) -> tuple[bool, float, str, str]:
        # Rows past the typical change in its direction first, the furthest
        # first; then rows short of it or the other side, the furthest first;
        # then by kind and key.
        row = rows[i]
        gap = way * (row["change"] - typical)
        return gap <= 0, -round(abs(gap), 9), row["kind"], row["key"] or ""

    def size(i: int) -> tuple[float, int, str, str]:
        # The rows carrying most of the change first, then the largest, then by
        # kind and key.
        row = rows[i]
        units = row["n0"] + row["n1"]
        return -abs(row["contribution"]), -units, row["kind"], row["key"] or ""

    worst = min(uneven, key=lead, default=None)
    ranked = sorted(values, key=size)
    head, rest = ranked[:top], ranked[top:]
    if worst is not None:
        rows[worst]["worst"] = True
        if worst not in head:
            rest = [head[-1], *(i for i in rest if i != worst)]
            head = [*head[:-1], worst]
    rest += [i for i, seg in enumerate(segments) if seg.kind == OTHER]
    shown = sorted((rows[i] for i in head), key=lambda row: -sign * row["contribution"])
    if rest:
        shown.append(
            _other(
                [segments[i] for i in rest],
                [rows[i] for i in rest],
                n0,
                n1,
                before,
                rate,
            )
        )
    digits = 1 if abs(delta) < 5 else 0
    parts, delta_display = largest_remainder(
        [row["contribution"] for row in shown], delta, digits
    )
    for row, part in zip(shown, parts, strict=True):
        row["contribution_display"] = part
    return {
        "before": before,
        "after": after,
        "delta": delta,
        "delta_display": delta_display,
        "digits": digits,
        "mix_part": mix,
        "behaviour_part": sum(row["behaviour"] for row in rows),
        "counterfactual_value": after - mix,
        "even": worst is None,
        "worst": rows[worst]["key"] if worst is not None else None,
        "score": score,
        "folded": any(seg.kind == OTHER for seg in segments),
        "segments": shown,
    }


def _segments(rows: list[dict], segment_key: str | None = None) -> list[Segment]:
    """One segment per value; units without one form a single not-set
    segment, and the segments the read merged form one Other segment.

    The value of an ``attr:<key>`` segment is read as the value of that span
    attribute without skill file-read evidence (``stored_attribute_value``).
    Values that read the same form one segment, and a value that reads empty
    is not set."""
    attribute: str | None = None
    if segment_key and segment_key.startswith(why_decompose.ATTRIBUTE_PREFIX):
        attribute = segment_key[len(why_decompose.ATTRIBUTE_PREFIX) :]
    merged: dict[tuple[str, str | None], Segment] = {}
    for row in rows:
        key: str | None = None
        kind = NOT_SET
        if row.get("rest"):
            kind = OTHER
        elif row["has_value"]:
            key, kind = str(row["segment"]), VALUE
            if attribute is not None:
                key = stored_attribute_value(key, key=attribute) or None
                if key is None:
                    kind = NOT_SET
        seg = merged.setdefault((kind, key), Segment(key=key, kind=kind))
        # A side with no units sums to nothing.
        seg.n0 += int(row["n0"] or 0)
        seg.s0 += float(row["s0"] or 0.0)
        seg.q0 += float(row["q0"] or 0.0)
        seg.n1 += int(row["n1"] or 0)
        seg.s1 += float(row["s1"] or 0.0)
        seg.q1 += float(row["q1"] or 0.0)
    return list(merged.values())


def _positive(*values: float) -> bool:
    return all(math.isfinite(value) and value > 0 for value in values)


def cost_factors(row: dict) -> dict[str, dict[str, float]] | None:
    """A change in cost per trace as two factors that multiply into it: tokens
    per trace and cost per token, each with its value before and after and its
    relative change. ``(1 + change)`` of the two multiply to the after/before
    ratio of cost per trace, so on a log scale they add up to the whole
    change. None when a side has no traces or no tokens, or no cost, or usage
    of unknown price, or a factor too small or large to divide by, since then
    the ratio does not split."""
    n0, n1 = int(row.get("n0") or 0), int(row.get("n1") or 0)
    k0, k1 = float(row.get("k0") or 0.0), float(row.get("k1") or 0.0)
    s0, s1 = float(row.get("s0") or 0.0), float(row.get("s1") or 0.0)
    if n0 <= 0 or n1 <= 0 or row.get("u0") or row.get("u1"):
        return None
    if not _positive(k0, k1, s0, s1):
        return None
    sides = {
        TOKENS_PER_TRACE: (k0 / n0, k1 / n1),
        COST_PER_TOKEN: (s0 / k0, s1 / k1),
    }
    factors: dict[str, dict[str, float]] = {}
    for name, (first, last) in sides.items():
        if not _positive(first, last):
            return None
        change = last / first - 1
        if not math.isfinite(change):
            return None
        factors[name] = {"before": first, "after": last, "change": change}
    return factors


# The lanes whose change can move each factor: a model or a gateway route
# sets the price per token, and what the agent is asked and does sets the
# tokens a run takes.
FACTOR_LANES = {
    COST_PER_TOKEN: frozenset({"model", "gateway"}),
    TOKENS_PER_TRACE: frozenset({"prompt", "agent", "tool", "kb", "traffic"}),
}
# A factor that moved less than this share moved with no change.
FACTOR_MOVED = 0.01


def attribute_factors(saved: dict | None, waterfall: list[dict]) -> dict | None:
    """The saved cost split (``result.decompose``) with each factor of a
    change that landed with others named by the one change among them that
    can move it (``FACTOR_LANES``): ``event_id`` and ``lane`` on the factor.
    No sessions ran with one of them and not another, so which lane can move
    a factor is all that tells them apart: a factor two of them could move,
    or none, or one that barely moved, is left unnamed. None when there is
    no cost split or no changes landed together, so the split is kept as
    saved."""
    if not isinstance(saved, dict):
        return None
    holder_key = "factors" if isinstance(saved.get("factors"), dict) else "split"
    holder = saved.get(holder_key)
    factors = holder.get("factors") if isinstance(holder, dict) else None
    if not isinstance(holder, dict) or not isinstance(factors, dict):
        return None
    together: list[tuple[str, str]] = []
    for step in waterfall:
        if not isinstance(step, dict) or step.get("kind") != "joint":
            continue
        ids = step.get("event_ids") or []
        lanes_of = step.get("sources") or []
        together.extend(
            (str(event_id), str(lane))
            for event_id, lane in zip(ids, lanes_of, strict=False)
            if event_id and lane
        )
    if not together:
        return None
    named: dict[str, dict] = {}
    for key, factor in factors.items():
        if not isinstance(factor, dict):
            named[key] = factor
            continue
        change = factor.get("change")
        movers = [
            (event_id, lane)
            for event_id, lane in together
            if lane in FACTOR_LANES.get(key, frozenset())
        ]
        moved = isinstance(change, int | float) and abs(change) >= FACTOR_MOVED
        if moved and len(movers) == 1:
            event_id, lane = movers[0]
            named[key] = {**factor, "event_id": event_id, "lane": lane}
        else:
            named[key] = {
                k: v for k, v in factor.items() if k not in ("event_id", "lane")
            }
    return {**saved, holder_key: {**holder, "factors": named}}


def _per_trace(row: dict, side: int) -> float | None:
    """Cost per trace on one side; None with no traces there, or with usage
    of unknown price, whose cost is not known. A known zero stays zero."""
    traces = int(row.get(f"n{side}") or 0)
    if traces <= 0 or row.get(f"u{side}"):
        return None
    value = float(row.get(f"s{side}") or 0.0) / traces
    return value if math.isfinite(value) else None


def _cost(project, before, after, run) -> dict[str, Any]:
    """Cost per trace in each window, its split into factors and the traces
    on each side. Cost has no split by segment, so the rows are empty. Each
    side's cost per trace stands on its own; the change and the factors need
    both."""
    found = run(*why_decompose.cost_factors_query(project.id, before, after))
    row = found[0] if found else {}
    value0, value1 = _per_trace(row, 0), _per_trace(row, 1)
    result = {
        "unit": COST_UNIT,
        **_empty(),
        "before": value0,
        "after": value1,
        "factors": None,
        "traces": {
            "before": int(row.get("n0") or 0),
            "after": int(row.get("n1") or 0),
        },
    }
    if value0 is None or value1 is None:
        return result
    result.update(delta=value1 - value0, factors=cost_factors(row))
    return result


def build(project, metric, before, after, segment_key, top=TOP, run=None) -> dict:
    """A metric change between the ``before`` and ``after`` windows, each
    ``(start, end)``, split by ``segment_key``. An eval metric's id is an eval
    config the caller has checked belongs to ``project``, and its ``output``
    is that eval's output type, as for the series. A key with more segments
    worth showing than one read returns raises ``TooManySegments``. Raises
    ``events.NotConnected`` when there is no cluster to read, as the series
    does, so no cluster is never shown as an empty split.

    Cost is read as cost per trace and splits into ``factors`` (see
    ``cost_factors``) instead of by segment, with the ``traces`` read on each
    side, so ``segment_key`` is not read for it and may be None. Every other
    metric has no factors and no traces."""
    run = run or events.connected_rows
    if metric["type"] != EVAL_METRIC and metric["id"] == why_decompose.COST_METRIC:
        return _cost(project, before, after, run)
    if metric["type"] == EVAL_METRIC:
        query = why_decompose.eval_segments_query(
            project.id, metric["id"], metric["output"], before, after, segment_key
        )
        unit = "%"
        rate = metric["output"] == PASS_FAIL
    else:
        query = why_decompose.span_segments_query(
            project.id, metric["id"], before, after, segment_key
        )
        unit = why_series.SYSTEM_METRICS[metric["id"]][1]
        rate = metric["id"] in RATE_SPAN_METRICS
    found = run(*query)
    if len(found) > why_decompose.MAX_SEGMENTS:
        raise TooManySegments("This key has too many values to split by.")
    return {
        "unit": unit,
        **split(_segments(found, segment_key), top, rate),
        "factors": None,
        "traces": None,
    }
