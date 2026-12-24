"""Compare a topic's measure for its sessions that ran a change with its
sessions on the same days that ran another value of the same lane.

A topic measure is read over the topic's sessions (``TopicSessionFact``) in
PostgreSQL, never over the whole project's traces, so its same-days check is
read there too. Each session keeps what it ran in ``attrs``: the prompt
version (``prompt_version``, the version's name as the spans carry it, such
as "v2.4") and the model (``model``). A prompt change's with group is the
topic's sessions on that version, its without group those on another version
of the same template; a model change's with group is the sessions on that
model, its without group those on any other model. A session that recorded
neither is in neither group, but it is in the whole the with group's share is
taken of, as an untagged trace is in ``compare``. A release (the agent
lane) is compared the same way by the release a session ran
(``service_version``, the release's name, such as "Agent 1.9"): its with
group is the topic's sessions on that release, its without group those on
any other release, balanced on the model.

One grouped read returns a cell per UTC hour, value of the change's lane and
value of the other lane, holding the sessions and their measure's sum and
sum of squares. Every session is one item, so the cells have the shape
``compare`` reads traces into, and the gap, its range, the p-value, the
balance check and reweighting on the other lane, the interaction grid and
each group's days are ``compare.summarise``'s own. A second grouped read
gives the other numbers the same two groups moved on the same days.

Rates (a share of the sessions), pass/fail evals and means are compared;
a percentile is not a mean of its sessions, so it is not.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any
from uuid import UUID

from django.db.models import (
    Case,
    Count,
    F,
    FloatField,
    IntegerField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, TruncDay, TruncHour

from model_hub.models.run_prompt import PromptVersion
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.services.topics import measures
from tracer.services.why import compare, topic_series
from tracer.services.why.collectors import model as model_lane
from tracer.services.why.lanes import utc
from tracer.utils.skill_files_read import reserved_value_key, stored_attribute_value

PROMPT = "prompt"
MODEL = "model"
AGENT = "agent"
# The fact attribute each lane's value is kept under.
KEYS = {PROMPT: "prompt_version", MODEL: "model", AGENT: "service_version"}
# Other numbers of the same two groups, all rates: (measure id, label).
OTHER_RATES = (
    ("escalation_rate", "Escalation rate"),
    ("ended_badly", "Ended badly"),
    ("error_share", "Hit an error"),
)
COST = "cost_per_session"
COST_LABEL = "Cost per session"
NOT_SET = compare.NOT_SET


def other_lane(kind: str) -> str:
    """The lane the groups are balanced on: the model for a prompt version or
    a release, the prompt version for a model."""
    return PROMPT if kind == MODEL else MODEL


def supported(metric: dict) -> bool:
    """Whether the topic's measure is a mean of its sessions: a rate, a mean,
    or an eval read as its pass rate. A percentile is not."""
    try:
        kind = measures.kind_of(metric["id"])
    except (KeyError, ValueError):
        return False
    if kind == measures.EVAL:
        return metric.get("output") == PASS_FAIL
    if metric["id"] == "thumbs_down_rate":
        return False
    return kind in (measures.RATE, measures.MEAN)


def _reading(metric: dict, prefix: str = ""):
    """One session's value of the measure as an SQL expression: 1 or 0 for a
    rate or a pass/fail eval (NULL when the session is not in what it counts
    out of), the number for a mean. ``prefix`` reaches the fact from another
    row ("fact__" from an assignment)."""
    code = metric["id"]
    kind = measures.kind_of(code)
    if kind == measures.EVAL:
        return measures._eval_passed(code.removeprefix(measures.EVAL_PREFIX), prefix)
    if kind == measures.RATE:
        counted, out_of = measures._rate_parts(code, prefix)
        if out_of is None:
            return Case(
                When(counted, then=Value(1.0)),
                default=Value(0.0),
                output_field=FloatField(),
            )
        return Case(
            When(out_of & counted, then=Value(1.0)),
            When(out_of, then=Value(0.0)),
            default=Value(None),
            output_field=FloatField(),
        )
    if code == COST:
        return measures._json_number("cost_usd", f"{prefix}metrics")
    if code == "sentiment_avg":
        return Cast(F(f"{prefix}sentiment"), FloatField())
    if code.startswith(measures.ATTR_PREFIX):
        return measures._attr_value(code.removeprefix(measures.ATTR_PREFIX), prefix)
    raise ValueError("This measure is not a mean of its sessions.")


def prompt_values(project, ref: str, peers: list[str]) -> tuple[set, set] | None:
    """The values a session's ``prompt_version`` holds when it ran the
    version ``ref`` and when it ran one of its ``peers`` (the other versions
    of its template): each version's name and its id. None when ``ref`` is
    not a version id."""
    try:
        ids = [UUID(str(ref)), *(UUID(str(peer)) for peer in peers)]
    except ValueError:
        return None
    versions = PromptVersion.no_workspace_objects.filter(id__in=ids)
    names = dict(versions.values_list("id", "template_version"))
    if ids[0] not in names:
        return None
    got = {str(ids[0]), str(names[ids[0]])}
    other = {str(peer) for peer in ids[1:]}
    other |= {str(names[peer]) for peer in ids[1:] if names.get(peer)}
    return got, other - got


def model_values(ref: str) -> set[str]:
    """The values a session's ``model`` holds when it ran the model ``ref``:
    the lane names a model ``provider/model``, a session keeps the model."""
    text = str(ref)
    return {text, text.split("/", 1)[1]} if "/" in text else {text}


def release_values(event: dict) -> set[str]:
    """The value a session's ``service_version`` holds when it ran the
    release: the release's name, as its marker (or the spans) name it.
    Empty when the release has no name."""
    name = " ".join(str(event.get("label") or "").split())
    return {name} if name else set()


def later_values(kind: str, followers) -> set[str]:
    """The values a session holds when it ran a model or a release of
    ``followers``, the changes first seen after the one compared."""
    values: set[str] = set()
    for event in followers:
        if kind == MODEL:
            values |= model_values(str(event["ref"]))
        elif kind == AGENT:
            values |= release_values(event)
    return values


def side_of(level, got: set, other: set | None, later=frozenset()) -> bool | None:
    """True for the with group, False for the without group, None for
    neither: no value recorded, one first seen after the change (``later``),
    or (for a prompt) a version of another template. With ``other`` None
    every other value is the without group."""
    if level is None or str(level) == "":
        return None
    if str(level) in got:
        return True
    if str(level) in later:
        return None
    if other is None or str(level) in other:
        return False
    return None


def side_case(got: set, other: set | None, later=frozenset()):
    """An expression over an annotated ``level``: 1 for a session that ran
    the change, 0 for one that ran another value of its lane (any other but
    ``later``, when ``other`` is None), NULL for neither."""
    without = (
        Q(level__in=sorted(other))
        if other is not None
        else Q(level__isnull=False) & ~Q(level__in=["", *sorted(later)])
    )
    return Case(
        When(level__in=sorted(got), then=Value(1)),
        When(without, then=Value(0)),
        default=Value(None),
        output_field=IntegerField(),
    )


# Other topics a change reached, at most, each with this many sessions on
# each side at least.
MAX_ELSEWHERE = 3
MIN_ELSEWHERE = 20


def elsewhere(
    project, metric, start, end, kind, got, other, later=frozenset()
) -> list[dict]:
    """The other topics of the lens whose sessions in ``[start, end)`` ran
    the change, each ``{topic_id, name, with, without, n_with, n, gap,
    change}``: the measure in points with the change and without it, the
    sessions with it and in all, the gap (with less without) and what going
    back moves the topic by, the gap undone on the share that ran it. Largest
    gap by sessions first, at most MAX_ELSEWHERE; a rate or a pass/fail eval
    only, and only topics with MIN_ELSEWHERE sessions on each side. What
    Restore would do beyond the topic the explanation is about."""
    if not supported(metric) or measures.kind_of(metric["id"]) == measures.MEAN:
        return []
    # A number over every topic has no other topic to show.
    if topic_series.is_all_topics(metric):
        return []
    from tracer.services.topics import store

    if other is not None and not other:
        return []
    window = (start, end)
    lens = metric["lens"]
    own = store._expand_merged(project, lens, [metric["topic_id"]])
    rows = (
        store.with_fact_scope(
            store.assignments(project, lens, window=window, include_other=False),
            project,
            window,
        )
        .exclude(topic_id__in=own)
        .annotate(level=KeyTextTransform(KEYS[kind], "fact__attrs"))
        .annotate(side=side_case(got, other, later))
        .filter(side__isnull=False)
        .values("topic_id", "topic__name", "side")
        .annotate(**measures.aggregates(metric["id"], "fact__"))
        .order_by()
    )
    sides: dict[str, dict] = {}
    for row in rows:
        topic = sides.setdefault(
            str(row["topic_id"]), {"name": str(row["topic__name"] or "")}
        )
        counts = measures.rate_counts(metric["id"], row)
        if counts is not None and counts[1] > 0:
            topic[int(row["side"])] = counts
    found = []
    for topic_id, topic in sides.items():
        if 0 not in topic or 1 not in topic:
            continue
        (k_with, n_with), (k_without, n_without) = topic[1], topic[0]
        if min(n_with, n_without) < MIN_ELSEWHERE:
            continue
        with_value = 100.0 * k_with / n_with
        without_value = 100.0 * k_without / n_without
        gap = with_value - without_value
        n = n_with + n_without
        found.append(
            {
                "topic_id": topic_id,
                "name": topic["name"],
                "with": round(with_value, 2),
                "without": round(without_value, 2),
                "n_with": n_with,
                "n": n,
                "gap": round(gap, 2),
                "change": round(-gap * n_with / n, 2),
            }
        )
    found.sort(key=lambda row: (-abs(row["gap"]) * row["n_with"], row["name"]))
    return found[:MAX_ELSEWHERE]


def _cells(
    project, metric, start, end, kind, got, other, later=frozenset(), took=None
) -> list[dict]:
    """The topic's sessions with a reading, by UTC hour, value of the change's
    lane and value of the other lane, as ``compare.summarise`` reads cells.
    ``took`` holds the values of the model the change took the place of."""
    peer_column = why_compare.dimension_column(other_lane(kind))
    rows = (
        topic_series._facts(project, metric, start, end)
        .annotate(
            hour=TruncHour("started_at", tzinfo=UTC),
            level=KeyTextTransform(KEYS[kind], "attrs"),
            peer=KeyTextTransform(KEYS[other_lane(kind)], "attrs"),
            reading=_reading(metric),
        )
        .values("hour", "level", "peer")
        .annotate(
            sessions=Count("reading"),
            total=Sum("reading"),
            squares=Sum(F("reading") * F("reading")),
        )
        .order_by()
    )
    # Rates read in points, as the topic's series does.
    scale = 100.0 if topic_series.unit_of(metric) == "%" else 1.0
    cells = []
    for row in rows:
        n = int(row["sessions"] or 0)
        if not n:
            continue
        had = side_of(row["level"], got, other, later)
        total = float(row["total"] or 0.0) * scale
        hour = utc(row["hour"])
        by_hour = ([int(hour.timestamp())], [n])
        own = str(row["level"]) in got | took if took else had is not None
        cells.append(
            {
                **dict.fromkeys(compare.SUMS, 0.0),
                "day": hour.replace(hour=0),
                "item_hours": by_hour,
                "own_hours": by_hour if own else None,
                "had": bool(had),
                "member": had is not None,
                peer_column: row["peer"] or NOT_SET,
                "traces": n,
                "m_sum": n,
                "m_sq": n,
                "y_sum": total,
                "ym_sum": total,
                "y_sq": float(row["squares"] or 0.0) * scale * scale,
            }
        )
    return cells


def also_moved(
    project, metric, start, end, kind, got, other, days, later=frozenset()
) -> list[dict]:
    """The other numbers of the same two groups on the UTC ``days`` (their
    midnights), each side's value: three rates in points and the cost per
    session. The measure compared is left out."""
    rates = [(code, label) for code, label in OTHER_RATES if code != metric["id"]]
    aggregates: dict = {}
    for code, _ in rates:
        parts = measures.aggregates(code)
        aggregates[f"{code}_k"], aggregates[f"{code}_n"] = parts["m_k"], parts["m_n"]
    rows = (
        topic_series._facts(project, metric, start, end)
        .annotate(
            day=TruncDay("started_at", tzinfo=UTC),
            level=KeyTextTransform(KEYS[kind], "attrs"),
            cost=measures._json_number("cost_usd", "metrics"),
        )
        .filter(day__in=sorted(days))
        .values("level")
        .annotate(cost_n=Count("cost"), cost_sum=Sum("cost"), **aggregates)
        .order_by()
    )
    sums: dict[bool, dict[str, float]] = {True: {}, False: {}}
    for row in rows:
        had = side_of(row["level"], got, other, later)
        if had is None:
            continue
        for name, value in row.items():
            if name != "level":
                sums[had][name] = sums[had].get(name, 0.0) + float(value or 0.0)

    def rate(side, code):
        n = side.get(f"{code}_n", 0.0)
        return 100.0 * side.get(f"{code}_k", 0.0) / n if n else None

    def cost(side):
        n = side.get("cost_n", 0.0)
        return side.get("cost_sum", 0.0) / n if n else None

    found = [
        {
            "metric": code,
            "label": label,
            "with": rate(sums[True], code),
            "without": rate(sums[False], code),
            "unit": "%",
        }
        for code, label in rates
    ]
    if metric["id"] != COST:
        found.append(
            {
                "metric": COST,
                "label": COST_LABEL,
                "with": cost(sums[True]),
                "without": cost(sums[False]),
                "unit": "USD",
            }
        )
    return found


# ─── Where it moved: the topic's change split by one attribute ──────────────
# A split shows at most this many values; the rest are one Other row.
MAX_VALUES = 12
# An attribute with more values than this in the windows is free text or an
# id, not a group of sessions: it is not split by.
MAX_LEVELS = 40
# At most this many attributes are read for the auto-pick, and kept to pick
# from on the page.
MAX_KEYS = 8
KEPT_SPLITS = 6
# The attribute names are read from this many of the newest sessions.
KEY_SAMPLE = 2000
# Attributes that are never a group of sessions: ids and the user.
NOT_SPLIT = frozenset(
    {"user_id", "session_id", "trace_id", "span_id", "conversation_id", "status"}
)
# The attributes a change on each lane is itself a value of: a split by one
# would only draw the change again.
OWN_KEYS = {
    PROMPT: frozenset({"prompt_version", "llm.prompt_template.version"}),
    MODEL: frozenset({"model", "provider", "gen_ai.request.model"}),
    # A release is a value of the service version its sessions ran: a split
    # by it would only draw the release again, as a mix of old and new.
    AGENT: frozenset({"service_version", "service.version"}),
}
ATTRIBUTE_PREFIX = "attr:"
NO_SEGMENTS = "no_segments"
ONE_SEGMENT = "one_segment"


def split_keys(project, metric, start, end, skip=frozenset()) -> list[str]:
    """The attributes the topic's sessions in ``[start, end)`` carry that can
    group them, at most MAX_KEYS, in name order: not ids, not the user, not
    a key whose values are never read back (``reserved_value_key``: skill
    file-read evidence and its containers), and not those in ``skip``."""
    from tracer.services.topics import split as topic_split

    # The names are read from the newest sessions only, a bounded sample, as
    # the measures catalog reads its attributes.
    sample = (
        topic_series._facts(project, metric, start, end)
        .order_by("-started_at")
        .values_list("attrs", flat=True)[:KEY_SAMPLE]
    )
    found: set[str] = set()
    for attrs in sample:
        if isinstance(attrs, dict):
            found.update(str(key) for key in attrs)
    kept = []
    for key in sorted(found):
        if key in NOT_SPLIT or key in skip or key in topic_split.ID_KEYS:
            continue
        if reserved_value_key(key):
            continue
        if topic_split.ID_RE.search(key):
            continue
        kept.append(key)
    return kept[:MAX_KEYS]


def split_by(project, metric, before, after, key) -> dict | None:
    """``decompose.split`` of the topic's change between the ``before`` and
    ``after`` windows by the attribute ``key``: each session one unit. None
    when the attribute has more than MAX_LEVELS values in the windows, or is
    a key whose values are never read back (``reserved_value_key``).

    Each value is read as ``decompose`` reads an attribute segment, without
    skill file-read evidence (``stored_attribute_value``): values that read
    the same form one segment, and one that reads empty is not set."""
    from tracer.services.why import decompose

    if reserved_value_key(key):
        return None
    at = before[1]
    rows = (
        topic_series._two_sides(project, metric, before, after)
        .annotate(
            level=KeyTextTransform(key, "attrs"),
            side=Case(
                When(started_at__lt=at, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            reading=_reading(metric),
        )
        .values("level", "side")
        .annotate(
            n=Count("reading"),
            total=Sum("reading"),
            squares=Sum(F("reading") * F("reading")),
        )
        .order_by()
    )
    # A value holds at most two rows (one per side), and a missing value one
    # more pair: past that many rows the key has too many values, so the
    # read stops there rather than return one row per session.
    cap = 2 * (MAX_LEVELS + 1)
    rows = list(rows[: cap + 1])
    if len(rows) > cap:
        return None
    scale = 100.0 if topic_series.unit_of(metric) == "%" else 1.0
    # Per value: [n0, s0, q0, n1, s1, q1]; the counts are ints, the sums floats.
    sums: dict[str | None, list[Any]] = {}
    for row in rows:
        level = row["level"]
        if level is not None:
            # One check per grouped value, never per session.
            level = stored_attribute_value(str(level), key=key) or None
        cell = sums.setdefault(level, [0, 0.0, 0.0, 0, 0.0, 0.0])
        at_side = 3 * int(row["side"])
        cell[at_side] += int(row["n"] or 0)
        cell[at_side + 1] += float(row["total"] or 0.0) * scale
        cell[at_side + 2] += float(row["squares"] or 0.0) * scale * scale
    if len(sums) > MAX_LEVELS:
        return None
    named = sorted(
        (level for level in sums if level is not None),
        key=lambda level: (-(sums[level][0] + sums[level][3]), level),
    )
    segments = [
        decompose.Segment(level, decompose.VALUE, *sums[level])
        for level in named[: MAX_VALUES - 1]
    ]
    rest = named[MAX_VALUES - 1 :]
    if rest:
        pooled = [sum(sums[level][i] for level in rest) for i in range(6)]
        segments.append(decompose.Segment(None, decompose.OTHER, *pooled))
    if None in sums:
        segments.append(decompose.Segment(None, decompose.NOT_SET, *sums[None]))
    found = decompose.split(segments, rate=scale == 100.0)
    return {**found, "unit": topic_series.unit_of(metric)}


def cost_factors(project, metric, before, after) -> dict | None:
    """A topic's change in cost per session split into the two factors that
    multiply into it, tokens per session and price per token, as the whole
    project's cost splits (``decompose.cost_factors``): ``{factors, before,
    after}``, cost per session on each side. Only the sessions that record
    both their cost and their tokens are read. None when a side has none,
    or the change does not split."""
    from tracer.services.why import decompose

    at = before[1]
    rows = (
        topic_series._two_sides(project, metric, before, after)
        .annotate(
            cost=measures._json_number("cost_usd", "metrics"),
            tokens=measures._json_number("tokens", "metrics"),
            side=Case(
                When(started_at__lt=at, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
        )
        .filter(cost__isnull=False, tokens__isnull=False)
        .values("side")
        .annotate(n=Count("pk"), k=Sum("tokens"), s=Sum("cost"))
        .order_by()
    )
    row: dict = {}
    for found in rows:
        side = int(found["side"])
        row[f"n{side}"] = int(found["n"] or 0)
        row[f"k{side}"] = float(found["k"] or 0.0)
        row[f"s{side}"] = float(found["s"] or 0.0)
    factors = decompose.cost_factors(row)
    if factors is None:
        return None
    return {
        "factors": factors,
        "before": row["s0"] / row["n0"],
        "after": row["s1"] / row["n1"],
    }


def _values(split: dict) -> int:
    return sum(1 for row in split.get("segments") or [] if row["kind"] == "value")


def auto_split(project, metric, before, after, skip=frozenset()) -> dict:
    """The topic's change split by the attribute it moved most unevenly
    across: ``{segment_key, split, reason, scored, splits}``. Each attribute
    the sessions carry (``split_keys``, but those in ``skip``) is split and
    scored by how far its values' changes sit from the typical change
    (``decompose.split``'s ``score``); the highest is the split shown. A
    split needs two values at least. ``scored`` lists every attribute read,
    highest first, with whether it was even, and ``splits`` keeps the
    KEPT_SPLITS highest so the page can show another without a read.
    ``reason`` says why there is none: no attribute to split by, or only
    one value of each."""
    scored = []
    for key in split_keys(project, metric, before[0], after[1], skip):
        found = split_by(project, metric, before, after, key)
        if found is None or found["delta"] is None or _values(found) < 2:
            continue
        scored.append((float(found["score"] or 0.0), key, found))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if not scored:
        return {
            "segment_key": None,
            "split": None,
            "reason": NO_SEGMENTS,
            "scored": [],
            "splits": {},
        }
    _, key, best = scored[0]
    return {
        "segment_key": ATTRIBUTE_PREFIX + key,
        "split": best,
        "reason": None,
        "scored": [
            {"key": ATTRIBUTE_PREFIX + name, "score": score, "even": split["even"]}
            for score, name, split in scored
        ],
        "splits": {
            ATTRIBUTE_PREFIX + name: split for _, name, split in scored[:KEPT_SPLITS]
        },
    }


def shares(project, metric, sides, changes) -> dict[str, dict[str, float]]:
    """``{event id: {before, after}}``: the share of the topic's sessions
    that ran each of ``changes`` in the two stretches of days ``sides``
    compares (``(start, end)`` each), out of every session the measure
    counts there. A change explains of the gap between the two only what it
    ran more in the second than in the first. One read for all of them, a
    row for each mix of values the sessions ran, however many changes there
    are; {} when a stretch counts no session."""
    ran = _ran_values(project, changes)
    if not ran:
        return {}
    levels = {
        f"ran_{kind}": KeyTextTransform(KEYS[kind], "attrs")
        for kind in sorted({kind for _, kind, _ in ran})
    }
    before, after = (
        Count("reading", filter=Q(started_at__gte=start, started_at__lt=end))
        for start, end in sides
    )
    rows = (
        topic_series._two_sides(project, metric, *sides)
        .annotate(reading=_reading(metric), **levels)
        .values(*levels)
        .annotate(before=before, after=after)
        .order_by()
    )
    whole = {"before": 0, "after": 0}
    held = {key: {"before": 0, "after": 0} for key, _, _ in ran}
    for row in rows:
        for name in whole:
            whole[name] += row[name]
            for key, kind, got in ran:
                if row[f"ran_{kind}"] in got:
                    held[key][name] += row[name]
    if not (whole["before"] and whole["after"]):
        return {}
    return {
        key: {name: found[name] / whole[name] for name in whole}
        for key, found in held.items()
    }


def _ran_values(project, changes) -> list[tuple[str, str, set[str]]]:
    """``(event id, kind, values)`` for each change: the values of its lane a
    session holds when it ran it, as ``compare_change`` reads its with group,
    the names of the prompt versions in one read. A change that is neither a prompt version, a model
    nor a named release is left out."""
    refs = [str(event["ref"]) for event in changes if event["kind"] == PROMPT]
    names: dict[str, str] = {}
    if refs:
        versions = PromptVersion.no_workspace_objects.filter(id__in=refs)
        names = {
            str(pk): str(name)
            for pk, name in versions.values_list("id", "template_version")
        }
    ran = []
    for event in changes:
        kind, ref = event["kind"], str(event.get("ref") or "")
        got: set[str] = set()
        if kind == PROMPT and ref in names:
            got = {ref, names[ref]}
        elif kind == MODEL:
            got = model_values(ref)
        elif kind == AGENT:
            got = release_values(event)
        if got:
            ran.append((str(event["id"]), kind, got))
    return ran


def compare_change(
    project, metric, start, end, event, peers=None, after=None, followers=()
) -> dict | None:
    """``compare.compare``'s result for one change inside the topic over
    ``[start, end)``: ``{with, without, effect, p, share, later_share,
    balance, reweighted_effect, also_moved, interaction_grid, sides, days,
    unit}``, each session one item. The without side also carries ``series``,
    its value on each of the same days, which is what a tool change is read
    against. ``peers`` are the other versions of a prompt version's
    template, and ``after`` the stretches of time ``later_share`` is counted
    over. ``followers`` are the changes of its lane first seen after it: a
    session on one of theirs is in neither group. None when the change is
    neither a prompt version (by id), a model nor a named release."""
    kind = event["kind"]
    later = later_values(kind, followers)
    if kind == PROMPT:
        gone = {str(follower["ref"]) for follower in followers}
        before = [peer for peer in peers or [] if peer not in gone]
        values = prompt_values(project, str(event["ref"]), before)
        if values is None:
            return None
        got, other = values
    elif kind == MODEL:
        got, other = model_values(str(event["ref"])), None
    elif kind == AGENT:
        got, other = release_values(event), None
        if not got:
            return None
    else:
        return None
    replaced = model_lane.replaced(event) if kind == MODEL else ""
    took = model_values(replaced) if replaced else None
    cells = _cells(project, metric, start, end, kind, got, other, later, took)
    dims = [compare.DAY, other_lane(kind)]
    found = compare.summarise(metric, cells, kind, dims, after)
    found["unit"] = topic_series.unit_of(metric)
    without = found["without"]
    if without["daily"] and "series" not in without:
        without["series"] = [
            {"t": point["t"], "value": point["value"], "n": point["n"]}
            for point in without["daily"]
        ]
    found["also_moved"] = []
    found["elsewhere"] = []
    if found["days"]:
        same = compare._same_days([cell for cell in cells if cell["member"]])
        days = {cell["day"] for cell in cells if compare._day(cell) in same}
        sides = (project, metric, start, end, kind, got, other)
        found["also_moved"] = also_moved(*sides, days, later)
        found["elsewhere"] = elsewhere(*sides, later)
    return found
