"""Decide what changed a metric and how sure we are: the family, the verdict,
one state per lane, the confidence, the chance of noise, the waterfall and
the checks. Pure functions over what the other why services return; no I/O,
and the verdict text is templated."""

import math
from datetime import datetime, timedelta
from typing import TypeGuard

from tracer.services.why import lanes

# "Very likely" stays off until back-tests on known past incidents show that
# the timing and same-days checks keep false alarms low. Until then the best
# a verdict says is "Likely". Turn it on only with that evidence.
VERY_LIKELY_ENABLED = False

CAUSE = "cause"
PARTLY = "partly"
NOT_IT = "not_it"
AFTER = "after"
NOT_TESTED = "not_tested"
NO_CHANGE = "no_change"
NOT_CONNECTED = "not_connected"
# Which of a lane's events the lane shows. An unchecked change that fits by
# timing is an open lead, so it is never hidden behind a ruled-out one.
LANE_PICK = (CAUSE, PARTLY, NOT_TESTED, NOT_IT, AFTER)

VERY_LIKELY = "very_likely"
LIKELY = "likely"
TIMING_ONLY = "timing_only"
CANT_SEPARATE = "cant_separate"

AGENT = "agent"
USERS = "users"
MEASUREMENT = "measurement"
NOISE = "noise"
# Every other lane is a change to the agent.
LANE_FAMILY = {"eval": MEASUREMENT, "traffic": USERS}
# Events that tie are ordered by time, then by the lane's place in the strip.
LANE_ORDER = {lane: index for index, lane in enumerate(lanes.LANES)}

# Verdict kinds; a cause verdict uses CAUSE and normal ups and downs NOISE.
PARTIAL = "partial"
OVERLAP = "overlap"
TIMING = "timing"
UNKNOWN = "unknown"
# The metric is an eval whose own definition changed as it moved.
EVAL_CHANGED = "eval_changed"
# A number over every topic moved because a new kind of request came in: the
# users verdict, read from the split by topic (``topic_mix``).
MIX = "mix"
# A new kind of request is the verdict when it carries at least this share
# of the change ("About half is a new kind of request"), "Mostly" from
# MOSTLY_SHARE, and only when it carries more than any measured agent change.
USERS_SHARE = 0.4
MOSTLY_SHARE = 0.55
USERS_CHECK = "Same requests vs new requests"
OTHER_TOPICS = "Other topics"

PASS = "pass"
FAIL = "fail"
NOT_APPLICABLE = "not_applicable"
NOT_AVAILABLE = "not_available"
NOT_RUN = "not_run"
# The second check when the eval itself changed.
RESCORED = "Re-scored old sessions"

SIDES = ("with", "without")
# A change fits by timing when it lands at most this long before the onset,
# or inside the onset's own bucket. A change from the next bucket on came
# after the metric started to move.
FIT_BEFORE = timedelta(days=3)
STEP = {"hour": timedelta(hours=1), "day": timedelta(days=1)}
# Unchecked changes on different lanes less than this apart landed together.
TOGETHER = timedelta(hours=1)
# A connected lane's part whose read ran out of budget (``events.collect``'s
# ``unchecked``, kept on the lane's row), as the lane's word names it.
PART_WORDS = {"speech": "speech models not checked"}
# Lanes left out of that grouping: a release is compared only when the spans
# name it (a marker alone has no traces to split), and tool changes and new
# kinds of requests are never compared, so without a comparison they fit by
# timing only. A new kind of request is not something sessions ran with or
# without, so "no sessions ran with one and not the other" never holds for
# it. Eval changes join them when the caller says what the metric is
# (``explain``'s ``eval_config_id``).
NOT_GROUPED_KINDS = frozenset({"agent", "tool", "traffic"})
EVAL = "eval"
# A tool change reached every session, so when the leading measured change is
# a prompt version or a model and the sessions without it held across the
# tool's step (from before it to after it they moved, either way, less than
# this share of the change), a tool change with no comparison of its own is
# not it. Only the without side's own points over time show that; a
# whole-window value cannot, so without them the tool change stays open.
HELD_SHARE = 0.2
HELD_BY = {"prompt": "Earlier versions", "model": "Other models"}
HELD_WHILE = {"latency": "the tool was slower", "errors": "the tool failed more"}
# A same-days comparison separates the groups below this p-value when its
# gap points the way the metric moved. Such a gap up to RULE_OUT_ALPHA is not
# settled, nor is one, either way, read from too few sessions to tell
# (``_leaves_room``), so the change stays an open lead; anything else rules it
# out.
SAME_DAYS_ALPHA = 0.01
RULE_OUT_ALPHA = 0.05
# The largest part is the cause from half of the change. A cause under 60%
# of it is "Likely" at most.
CAUSE_SHARE = 0.5
STRONG_SHARE = 0.6
# A "Not explained" rest of at least this share of the change names the
# open leads: the lanes not checked, otherwise the lanes that came after.
LEADS_SHARE = 0.15
# change_points draws the normal band at mean ± 2 sd.
BAND_SD = 2.0
# A rate's normal range as wide as this, in points of 100, holds nearly any
# value: it is not shown as a range, and no value is set against it.
WIDE_RANGE = 75.0
# Series units whose values are never below zero: rates, latency, cost,
# counts and scores. Any other unit ("" when it is not known) is left as is.
NON_NEGATIVE_UNITS = frozenset({"%", "ms", "USD", "spans", "count", "score"})
# A headline is at most this many words, counting "·" and "+". Labels are cut
# to fit, and a cut label never ends on one of these words.
HEADLINE_WORDS = 10
DANGLING = ("and", "from", "of", "to")
# How the chance of noise reads, by two-sided p-value.
ODDS = (
    (0.0001, "< 1 in 10,000"),
    (0.001, "1 in 1,000"),
    (0.01, "1 in 100"),
    (0.05, "1 in 20"),
)
# The key under which a change keeps the release that named it, once the two
# are folded into one change (``events.fold_releases``): ``{kind, id, label,
# at}``. That release's own lane then reads it as the same change.
FOLDED = "release"
SAME_AS = {"prompt": "the prompt version", "model": "the model"}


def odds(p: float) -> str:
    """The chance that noise alone gives a gap this big, in the page's words:
    a fixed bucket below 0.05, otherwise "1 in N" with N from 2 to 20."""
    for limit, text in ODDS:
        if p < limit:
            return text
    return f"1 in {min(20, max(2, int(1 / p + 0.5)))}"


def _day(at: datetime) -> str:
    return f"{at:%b} {at.day}"


def _when(at: datetime) -> str:
    return f"{_day(at)}, {at:%H:%M} UTC"


def _num(value: float, sign: bool = False) -> str:
    """Three significant digits, never in exponent form."""
    digits = max(0, 2 - math.floor(math.log10(abs(value)))) if value else 0
    text = f"{value:{'+' if sign else ''}.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _count(value: float) -> str:
    """A count of sessions with thousands separators: "10,608"."""
    return f"{value:,.0f}" if float(value).is_integer() else _num(value)


def _in_unit(value: float, unit: str = "") -> str:
    """A level as the page writes it: "56%", "1,260 ms", "$0.042", rounded
    half up. With no unit known, a level of 10 or more is a whole number and
    a smaller one keeps three significant digits."""
    size = abs(value)
    if unit == "ms":
        digits = 0
    elif unit == "USD":
        digits = 2 if size >= 1 else 3
    elif unit:
        digits = 1 if size < 10 else 0
    elif size >= 10:
        digits = 0
    else:
        return _num(value)
    scale = 10**digits
    rounded = math.floor(size * scale + 0.5) / scale
    text = f"{rounded:,.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    sign = "-" if value < 0 and rounded else ""
    if unit == "%":
        return f"{sign}{text}%"
    if unit == "ms":
        return f"{sign}{text} ms"
    if unit == "USD":
        return f"{sign}${text}"
    return f"{sign}{text}"


def _join(names: list[str]) -> str:
    head = ", ".join(names[:-1])
    return f"{head} and {names[-1]}" if len(names) > 2 else " and ".join(names)


def _names(events: list[dict]) -> list[str]:
    """The events' labels in order, each once: a release and the prompt
    version it named can carry the same label."""
    return list(dict.fromkeys(str(event["label"]) for event in events))


def _labels(events: list[dict]) -> str:
    return _join(_names(events))


def _hangs(word: str) -> bool:
    return word in DANGLING or not any(char.isalnum() for char in word)


def _clip(label: str, words: int) -> str:
    """The first ``words`` words of a label, with no word or arrow left
    hanging at the end of the cut."""
    kept = label.split()
    if len(kept) <= words:
        return label
    kept = kept[: max(1, words)]
    while len(kept) > 1 and _hangs(kept[-1]):
        kept.pop()
    return " ".join(kept)


def _named(leads: list[dict], points: str, less=()) -> str:
    """The cause or part causes and their points in at most ten words: the
    labels are cut word by word until the headline fits. The full labels stay
    in the sentence, the source rows and the waterfall. A change in ``less``,
    which the later period ran less, says so after its name."""
    names = _names(leads)
    ends = {str(event["label"]): LESS for event in leads if event["id"] in less}
    tail = f" · {points}"
    if len(names) > 2:
        names, tail = names[:1], f" and {len(names) - 1} more{tail}"
    words = max([len(name.split()) for name in names] + [1])
    while True:
        cut = [_clip(name, words) + ends.get(name, "") for name in names]
        headline = " + ".join(cut) + tail
        if words <= 1 or len(headline.split()) <= HEADLINE_WORDS:
            return headline
        words -= 1


def bucket_end(at: datetime, bucket: str) -> datetime:
    """The end of the UTC hour or day bucket ``at`` falls in; a time on a
    bucket boundary starts its bucket. A change from then on came after the
    onset, however far into its bucket the onset fell."""
    start: datetime = lanes.utc(at).replace(minute=0, second=0, microsecond=0)
    if bucket == "day":
        start = start.replace(hour=0)
    return start + STEP[bucket]


def _order(event: dict) -> tuple[datetime, int]:
    """Time, then the lane's place in the strip: an order that does not
    depend on the order the events came in."""
    return lanes.utc(event["at"]), LANE_ORDER.get(event["kind"], len(LANE_ORDER))


def _together(events: list[dict]) -> list[list[dict]]:
    """Events in time order, in runs where each lands less than an hour after
    the one before."""
    runs: list[list[dict]] = []
    for event in sorted(events, key=_order):
        at = lanes.utc(event["at"])
        if runs and at - lanes.utc(runs[-1][-1]["at"]) < TOGETHER:
            runs[-1].append(event)
        else:
            runs.append([event])
    return runs


def _before(events: list[dict], at: datetime) -> str:
    """Reads "just before" the onset, or "as" when one landed in its bucket."""
    early = all(lanes.utc(event["at"]) < at for event in events)
    return "just before" if early else "as"


def shipped_at(event: dict) -> datetime:
    """When a change reached the agent, for whether it fits by timing: a
    prompt version or model folded with the release that shipped it
    (``FOLDED``) shipped with that release when the release came first. A
    release marked at 23:59 whose prompt version the spans first show at
    00:00 is one change that landed at 23:59, so around that release it is
    the change at the split, not one that came after."""
    own: datetime = lanes.utc(event["at"])
    folded = event.get(FOLDED)
    shipped = _at(folded.get("at")) if isinstance(folded, dict) else None
    return min(own, shipped) if shipped is not None else own


def _landed(event: dict, at: datetime | None) -> datetime:
    """When the sentence says a change landed: a prompt version folded with
    the release that shipped it lands when the release did, the time its
    chart marker and Compare show, unless that puts it on the other side of
    the onset ``at`` from the version itself, which "just before" reads."""
    own: datetime = lanes.utc(event["at"])
    folded = event.get(FOLDED)
    if event.get("kind") != "prompt" or not isinstance(folded, dict) or at is None:
        return own
    shipped = _at(folded.get("at"))
    if shipped is None or (shipped < at) != (own < at):
        return own
    return shipped


def _share_word(share: float) -> str:
    if share >= 0.9:
        return "almost all of"
    if share >= 0.6:
        return "most of"
    return "about half of" if share >= 0.4 else "part of"


def _sides(cmp: dict) -> list[dict]:
    return [cmp.get(side) or {} for side in SIDES]


def _gap(cmp: dict | None) -> float | None:
    """The gap between the groups, the reweighted one when they are not
    alike. None unless both sides have a finite count of sessions above zero
    and the p and gap are finite."""
    if not cmp:
        return None
    sides = _sides(cmp)
    if not all(_finite(side.get("n")) and side["n"] > 0 for side in sides):
        return None
    p = cmp.get("p")
    if p is None or not math.isfinite(p):
        return None
    unlike = (cmp.get("balance") or {}).get("balanced") is False
    if unlike and cmp.get("reweighted_effect") is not None:
        gap = float(cmp["reweighted_effect"])
    elif cmp.get("effect") is not None:
        gap = float(cmp["effect"])
    else:
        if not all(_finite(side.get("value")) for side in sides):
            return None
        gap = float(sides[0]["value"] - sides[1]["value"])
    return gap if math.isfinite(gap) else None


def _fraction(value) -> float | None:
    """A share from 0 to 1, or None: NaN and infinities fail the range check,
    so they read as missing too."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        if 0.0 <= value <= 1.0:
            return float(value)
    return None


def _weight(cmp: dict) -> float:
    """How much of the metric the change held once the metric had moved: the
    move is the gap between the groups times that share, whether the change
    reached every session at once or a few more each day. It is the
    comparison's ``later_share`` when that was read, otherwise its ``share``
    of all the metric's items on the days both groups ran (for a change that
    reached every session at once that is the one day it shipped, so it says
    little but the hour), otherwise the with group's share of both groups'
    sessions. The last overstates a change that only part of the traffic
    could have: a prompt version's without group holds only the template's
    other versions."""
    for key in ("later_share", "share"):
        share = _fraction(cmp.get(key))
        if share is not None:
            return share
    n_with, n_without = (float(side["n"]) for side in _sides(cmp))
    return n_with / (n_with + n_without)


# Two stretches of days ran a change alike when its share of the sessions in
# one is within this share of the larger of the two: 80% and 76%, or 5% and
# 4.6%. It cannot be what sets them apart then, whatever its own gap.
SAME_SHARE = 0.1


def _pair(found) -> tuple[float, float] | None:
    """A share of each of two stretches of days; None when either is missing
    or no share."""
    before, after = ((found or {}).get(key) for key in ("before", "after"))
    if not _finite(before) or not _finite(after):
        return None
    if not (0.0 <= before <= 1.0 and 0.0 <= after <= 1.0):
        return None
    return float(before), float(after)


def _shares(cmp: dict | None) -> tuple[float, float] | None:
    """The share of the sessions that ran a change in each of the two
    stretches of days a question compares (the comparison's ``shares``);
    None when they were not read."""
    return _pair((cmp or {}).get("shares"))


def _held(cmp: dict | None) -> list[tuple[float, float]]:
    """The share of the sessions in each of two stretches of days that had
    what a change did, the least and the most it can be: those that ran it,
    and those that ran the later versions of its line that kept it
    (``lasted``) or may have (``at_most``). ``_shares`` when none came after
    it; empty when they were not read."""
    found = (cmp or {}).get("shares") or {}
    carried = (_pair(found.get(key)) for key in ("lasted", "at_most"))
    pairs = [pair for pair in carried if pair is not None]
    own = _shares(cmp)
    return pairs or ([own] if own is not None else [])


def _same(pair: tuple[float, float]) -> bool:
    return abs(pair[1] - pair[0]) <= SAME_SHARE * max(pair)


def _mores(cmp: dict | None) -> list[float]:
    """How much more of the second stretch's sessions had what a change did
    than of the first's, for each of ``_held``: below zero when fewer had it,
    zero when about as many did."""
    return [0.0 if _same(pair) else pair[1] - pair[0] for pair in _held(cmp)]


def differs(shares: dict | None) -> float:
    """How far apart two stretches of days are in the sessions that had what a
    change did, at the least: what it can explain goes by that."""
    return min((abs(more) for more in _mores({"shares": shares})), default=0.0)


def _in_both(cmp: dict | None) -> bool:
    """Whether both stretches ran the change, and about as much, as far as any
    later version can have carried it on."""
    found = _shares(cmp)
    return bool(found and min(found) and _same(found) and not any(_mores(cmp)))


def _alike(cmp: dict, units: str, kind: str = "") -> dict:
    """Why a change both stretches ran is not it, for its lane's row."""
    before, after = (_in_unit(100 * share, "%") for share in _shares(cmp) or (0, 0))
    had = "Scored" if kind == EVAL else "Ran in"
    if before == after:
        return {"reason": f"{had} {before} of {units} in both periods"}
    return {"reason": f"{had} {before} of {units} before and {after} after"}


def _left_out(comparisons: dict, event: dict) -> bool:
    """Whether a change could be compared and was left out: only the shares
    of the two stretches that ran it were read."""
    return bool((comparisons.get(event["id"]) or {}).get("left_out"))


def _uncompared(left) -> str:
    """How many changes the same-days comparisons left out: a question
    compares only the few most likely to be what set the days apart."""
    if len(left) == 1:
        return "1 more change was not compared."
    return f"{len(left)} more changes were not compared."


def _ran(events: list[dict]) -> str:
    """What sessions did with the changes: an eval is not one they ran."""
    return "had" if any(event["kind"] == EVAL for event in events) else "ran"


def _took_over(cmp: dict | None) -> bool:
    """Whether most of the first stretch was without a change and most of the
    second with it."""
    found = _shares(cmp)
    return found is not None and found[0] < 0.5 < found[1]


def ran_less(cmp: dict | None) -> bool:
    """Whether the second of two stretches of days ran a change less than the
    first: one that then explains the gap between them does so by going away,
    so going back to what came before it would only add to the gap. One whose
    later versions kept what it did did not go away with it."""
    mores = _mores(cmp)
    return bool(mores) and mores[0] < 0


# How a change that the later of two stretches ran less is named, and why it
# is what moved the number, or was ruled out.
LESS = " ran less"
RAN_LESS = "Ran less in the later period"


def _less(cmp: dict, units: str) -> str:
    """How much less of a change the second stretch ran: "80% of sessions
    before, 20% after"."""
    own = _shares(cmp)
    if own is None or own[1] >= own[0]:
        # It was the later versions with what it did that ran less.
        own = (_held(cmp) or [(0.0, 0.0)])[0]
    before, after = (_in_unit(100 * share, "%") for share in own)
    return f"{before} of {units} before, {after} after"


def _line(event: dict) -> tuple[str, str]:
    """What a session runs one of at a time: a model, a release, or a version
    of one prompt template (its name comes before the version's own)."""
    name = str(event.get("prompt_label") or "") if event["kind"] == "prompt" else ""
    return event["kind"], name.rpartition(" ")[0]


def _made_way(fits: list[dict], comparisons: dict) -> dict[str, tuple[str, bool]]:
    """``{event id: (label, most)}`` for each change the second of two
    stretches ran less whose place others of its own line took: the one that
    took the most sessions, and whether it took half of those lost at least.
    A version rolled back to one from before both stretches has no such change
    beside it."""
    ran: dict[tuple[str, str, str], tuple[dict, float]] = {}
    for event in fits:
        shares = _shares(comparisons.get(event["id"]))
        if shares is not None and not _same(shares):
            key = (*_line(event), str(event.get("ref") or event["id"]))
            ran[key] = (event, shares[1] - shares[0])
    found: dict[str, tuple[str, bool]] = {}
    for key, (event, more) in ran.items():
        took = [
            (gained, str(other["label"]))
            for line, (other, gained) in ran.items()
            if gained > 0 and line[:2] == key[:2]
        ]
        if more < 0 and took:
            gained, label = max(took)
            found[event["id"]] = (label, 2 * gained >= -more)
    return found


def _between(cmp: dict | None, delta: float) -> tuple[str, float]:
    """``_read`` for a change between two stretches of days, with its part of
    what sets them apart: its gap times how much more of the sessions had
    what it did in the second (``_mores``), in the versions that came after
    it as well. A version that does better and was then run less brings the
    number down as a worse one run more does, so the sign read is that of the
    part, not of the gap. Its part is the least it can be, and one that is a
    part of it only if later versions kept what it did, which too few sessions
    tell, stays not tested, as does one whose shares were not read. One that
    both ran alike, or neither ran, is ruled out."""
    mores, gap = _mores(cmp), _gap(cmp)
    if _in_both(cmp):
        return NOT_IT, 0.0
    if cmp is None or gap is None or not mores:
        return NOT_TESTED, 0.0

    def read(more: float) -> str:
        if not more:
            return NOT_IT
        return _read(cmp, math.copysign(delta, delta * more), most=abs(more))

    role, *others = {read(more) for more in mores}
    if others:
        return NOT_TESTED, 0.0
    return role, gap * min(mores, key=abs) if role == PARTLY else 0.0


def _kept(cmp: dict | None) -> list[str]:
    """The ids of the later changes of its line that read the same as the
    ones before them, so what a change did went on in them."""
    return list(((cmp or {}).get("shares") or {}).get("kept") or ())


def _drop_kept(
    fits: list[dict], comparisons: dict, roles: dict[str, str], parts: dict[str, float]
) -> None:
    """Takes out of ``parts``, as ruled out, each change that only went on
    with what an earlier one of its line did: that one has the sessions of
    both. Set against sessions from before both, it shows the same gap."""
    for event in sorted(fits, key=_order):
        if event["id"] in parts:
            for key in _kept(comparisons.get(event["id"])):
                if parts.pop(key, None) is not None:
                    roles[key] = NOT_IT


# Of the two sides of a switch, the version that came in is the one named when
# its part is at least this much of the other's: each gap is read from its own
# days, so two that say the same rarely come out equal.
AS_MUCH = 0.75


def _drop_twice(
    fits: list[dict], comparisons: dict, roles: dict[str, str], parts: dict[str, float]
) -> None:
    """Counts a switch once. A version that came in and the one that went for
    it can each show the whole of it, so in each line the side that explains
    less is taken out of ``parts``, as ruled out. That is the one that went
    when the new one was set against it. The new one shows no gap when a third
    version ran on beside both and is no better: the number then fell because
    the better one went."""
    lines: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
    for event in fits:
        if event["id"] in parts:
            came, went = lines.setdefault(_line(event), ([], []))
            less = ran_less(comparisons.get(event["id"]))
            (went if less else came).append(event["id"])
    for came, went in lines.values():
        new, old = (abs(sum(parts[key] for key in side)) for side in (came, went))
        if came and went:
            for key in went if new >= AS_MUCH * old else came:
                del parts[key]
                roles[key] = NOT_IT


def _at_most(cmp: dict) -> float:
    """The most of the metric a change can hold, for ruling it out: its
    ``later_share``, and all of it when that was not read. A version that
    reached every session late in the day holds a fifth of that day and may
    hold all of the later ones."""
    later = _fraction(cmp.get("later_share"))
    return 1.0 if later is None else later


def _leaves_room(cmp: dict, gap: float, delta: float, most: float) -> bool:
    """Whether the gap read may still hide one as large as a cause's: taken
    the way the metric moved, with the two sides' own ranges (``ci``) on top,
    times the most of the metric the change can hold (``most``), it
    reaches CAUSE_SHARE of the move. A few sessions side by side, as on
    the day one model took over from another, can read no gap, or a small one
    the other way, by chance alone, so they say too little to rule it out.
    Nothing is left open when the metric did not move."""
    halves = [float(s["ci"]) for s in _sides(cmp) if _finite(s.get("ci"))]
    if not delta or len(halves) < len(SIDES):
        return False
    widest = math.copysign(1.0, delta) * gap + math.hypot(*halves)
    return widest * most >= CAUSE_SHARE * abs(delta)


def _read(cmp: dict | None, delta: float, most: float | None = None) -> str:
    """PARTLY when the comparison separates the groups the way the metric
    moved, NOT_IT when it rules the change out, otherwise NOT_TESTED.
    ``most`` is the most of the metric the change can hold, where the caller
    knows it (``_at_most`` otherwise)."""
    gap = _gap(cmp)
    if cmp is None or gap is None:
        return NOT_TESTED
    same_way, p = gap * delta > 0, float(cmp["p"])
    if same_way and p < SAME_DAYS_ALPHA:
        return PARTLY
    held = _at_most(cmp) if most is None else most
    if (same_way and p < RULE_OUT_ALPHA) or _leaves_room(cmp, gap, delta, held):
        return NOT_TESTED
    return NOT_IT


def _chance(p: float | None, **extra) -> dict | None:
    """A p-value as its bucket, plus ``extra``; None without a finite p."""
    if p is None or not math.isfinite(p):
        return None
    return {"p": p, "bucket": odds(p), **extra}


def _pair_odds(cmp: dict) -> dict | None:
    """The comparison's p as a bucket, plus the likely range and each side's
    half-width when both sides carry one. A half-width that is missing,
    negative, NaN or infinite drops the range, never the p."""
    cis = [side.get("ci") for side in _sides(cmp)]
    extra: dict = {}
    if all(_finite(ci) and ci >= 0 for ci in cis):
        halves = [ci for ci in cis if _finite(ci)]
        width = math.hypot(*halves)
        if math.isfinite(width):
            extra["range"] = width
            extra["half_widths"] = dict(zip(SIDES, halves, strict=True))
    return _chance(float(cmp["p"]), **extra)


def _band_odds(band: dict, value: float | None) -> dict | None:
    """How far the last point sits from the middle of the normal band. A band
    of zero width is a flat history: any other value is not noise."""
    lo, hi = band.get("lo"), band.get("hi")
    if value is None or lo is None or hi is None:
        return None
    centre, half = (lo + hi) / 2, (hi - lo) / 2
    if half:
        p = math.erfc(abs(value - centre) / (half / BAND_SD) / math.sqrt(2))
    else:
        p = 1.0 if value == centre else 0.0
    return _chance(p, lo=lo, hi=hi, inside=lo <= value <= hi)


def bounded(band: dict | None, unit: str) -> dict | None:
    """The band with its limits held to what the unit can read: none of
    these numbers goes below zero, and a rate never above 100. The band is
    the mean ± 2 sd of the days before, so a small, noisy number reaches
    past them ("−$20.34 to $22.69"). Its chance of noise and whether the
    last point is inside were read from the band itself, so they stay."""
    if not band or unit not in NON_NEGATIVE_UNITS:
        return band
    held = dict(band)
    if _finite(held.get("lo")):
        held["lo"] = max(0.0, float(held["lo"]))
    if unit == "%" and _finite(held.get("hi")):
        held["hi"] = min(100.0, float(held["hi"]))
    return held


# What a number can be, by its unit; "score" is the user sentiment, 1 to 5.
_UNIT_LIMITS = {
    "": (-math.inf, math.inf),
    "%": (0.0, 100.0),
    "score": (1.0, 5.0),
}


def _band_limits(band: dict, unit: str) -> str:
    """The normal band as text, cut to what the number can be: mean ± 2 sd can
    pass its limits. A level that is itself past a limit is not cut there, nor
    is a number with no unit known."""
    lo, hi = band["lo"], band["hi"]
    centre = (lo + hi) / 2
    floor, ceiling = _UNIT_LIMITS.get(unit, (0.0, math.inf))
    if centre >= floor:
        lo = max(lo, floor)
    if centre <= ceiling:
        hi = min(hi, ceiling)
    return f"{_num(lo)} to {_num(hi)}"


def says_nothing(band: dict | None, unit: str) -> bool:
    """Whether a rate's normal range, held to 0 and 100, covers so much of
    them that any value would sit inside it: "3.6% to 100%" is no range."""
    held = bounded(band, unit) or {}
    lo, hi = held.get("lo"), held.get("hi")
    return unit == "%" and _finite(lo) and _finite(hi) and hi - lo >= WIDE_RANGE


def _tangled(
    fits: list[dict],
    roles: dict,
    comparisons: dict,
    loose=NOT_GROUPED_KINDS,
    near: datetime | None = None,
    stretch: bool = False,
) -> list[dict]:
    """Uncompared changes on two or more lanes, each less than an hour after
    the one before: no sessions ran with one and not the other. On one lane
    each session ran one version, so changes there can still be split. Every
    such run counts, not only the largest. Changes on the ``loose`` lanes
    (agent releases and tool changes) are left out: with no comparison of
    their own they stay candidates by timing only.

    Only a run that reached the break counts: its last change landed at or
    after ``near`` (the start of the bucket before the onset's), as two
    changes in the hour cost rose do. A run that landed earlier, with the
    number holding level in the buckets after it, is not what moved it: its
    changes fit by timing only. With no ``near`` every run counts.

    Two stretches of days (``stretch``) have no break to reach: a run counts
    when the sessions say how much more the second one ran it (``_shares`` of
    any of its changes), so one that ran through both is never given their
    whole difference."""

    def reached(run: list[dict]) -> bool:
        if stretch:
            return any(_shares(comparisons.get(event["id"])) for event in run)
        return near is None or lanes.utc(run[-1]["at"]) >= near

    uncompared = [
        event
        for event in fits
        if event["kind"] not in loose
        and roles[event["id"]] == NOT_TESTED
        and _gap(comparisons.get(event["id"])) is None
        # Nobody looked whether sessions ran one of these without the other.
        and not _left_out(comparisons, event)
    ]
    return [
        event
        for run in _together(uncompared)
        if len({e["kind"] for e in run}) >= 2 and reached(run)
        for event in run
    ]


def _decide(
    fits: list[dict],
    comparisons: dict[str, dict],
    delta: float,
    loose=NOT_GROUPED_KINDS,
    compared: bool = True,
    near: datetime | None = None,
    stretch: bool = False,
) -> tuple[str, str | None, dict[str, str], dict[str, float]]:
    """``(kind, cause id, roles, parts)`` from the changes that fit by
    timing. Roles map event ids to lane states; parts map each change whose
    comparison separates the groups to its effect on the whole metric. A
    change whose part is zero holds none of the metric and is ruled out.
    Changes on the ``loose`` lanes never count as landed together. Without
    ``compared`` no same-days comparison was read, so changes that landed
    together fit by timing only: they are not read as one change. Changes
    that landed together before ``near`` fit by timing only (``_tangled``).

    Between two stretches of days (``stretch``) a change may have run in both,
    so its part is the gap times how much more of the sessions ran it in the
    second (``_between``): a better version that was run less can be what
    brought the number down. The sessions of later versions that kept what it
    did are its own (``_drop_kept``): an agent that ships every day broke with
    one release, not with each one since. A switch from one version to another
    counts once (``_drop_twice``). One both ran alike, or whose part points the
    other way, is ruled out; one whose shares were not read stays not
    tested."""
    roles: dict[str, str] = {}
    parts: dict[str, float] = {}
    # In time, then lane, order, so parts that tie go to the first of them
    # however the events came in.
    for event in sorted(fits, key=_order):
        cmp = comparisons.get(event["id"])
        if stretch:
            role, part = _between(cmp, delta)
            roles[event["id"]] = role
            if role == PARTLY:
                parts[event["id"]] = part
            continue
        roles[event["id"]] = _read(cmp, delta)
        gap = _gap(cmp)
        if roles[event["id"]] == PARTLY and cmp is not None and gap is not None:
            # The gap between the groups times the with group's share of the
            # metric. A gap is only set when both sides have sessions, so the
            # fallback never divides by zero.
            part = gap * _weight(cmp)
            if part:
                parts[event["id"]] = part
            else:
                # A change that holds none of the metric explains none of it,
                # so it is ruled out, as a compared change is when nothing
                # moved.
                roles[event["id"]] = NOT_IT
    if stretch:
        _drop_kept(fits, comparisons, roles, parts)
        _drop_twice(fits, comparisons, roles, parts)
    # Gaps of changes that overlap can add up to more than the change, so
    # scale them down to it: the waterfall then ends at After.
    total = sum(parts.values())
    if abs(total) > abs(delta):
        parts = {key: part * delta / total for key, part in parts.items()}
    if parts:
        top = max(parts, key=lambda key: abs(parts[key]))
        cause = top if parts[top] / delta >= CAUSE_SHARE else None
        if cause:
            roles[cause] = CAUSE
        return (CAUSE if cause else PARTIAL), cause, roles, parts
    tangled: list[dict] = []
    if compared:
        tangled = _tangled(fits, roles, comparisons, loose, near, stretch)
    if tangled:
        roles.update({event["id"]: PARTLY for event in tangled})
        return OVERLAP, None, roles, parts
    if NOT_TESTED in roles.values():
        return TIMING, None, roles, parts
    return UNKNOWN, None, roles, parts


def _untangle(fits: list[dict], roles: dict) -> None:
    """Changes that landed together go back to open leads once another
    verdict replaces OVERLAP: they hold no measured part."""
    roles.update({e["id"]: NOT_TESTED for e in fits if roles[e["id"]] == PARTLY})


def _eval_change(fits, roles, eval_config_id, comparisons, stretch) -> dict | None:
    """The latest unchecked change to the eval the metric is, among the
    changes that fit by timing; None when the metric is not an eval. Between
    two stretches of days, only one that took over between them, by the share
    of each it scored (``shares``): one that scored much of both is an open
    lead at most."""
    mine = [
        event
        for event in fits
        if eval_config_id
        and event["kind"] == EVAL
        and roles.get(event["id"]) == NOT_TESTED
        and str((event.get("diff") or {}).get("config_id")) == str(eval_config_id)
        and (not stretch or _took_over(comparisons.get(event["id"])))
    ]
    return max(mine, key=_order) if mine else None


def _users(mix, fits, roles, parts) -> dict | None:
    """The new kind of request a number over every topic moved with:
    ``{event, d, share, total}`` for the topic new after the change that
    carries most of it the way it moved, read from the split by topic
    (``topic_mix``'s ``mix``), when a traffic change that fits by timing
    names it, it carries at least USERS_SHARE of the change and more than
    any measured agent change. None otherwise."""
    if not isinstance(mix, dict):
        return None
    total = mix.get("delta")
    if not _finite(total) or not total:
        return None
    new = {
        str(row.get("topic_id")): row
        for row in mix.get("new_topics") or []
        if isinstance(row, dict) and _finite(row.get("d"))
    }
    found = []
    for event in fits:
        row = new.get(str(event.get("ref")))
        if event["kind"] != "traffic" or row is None:
            continue
        if roles.get(event["id"]) not in (NOT_TESTED, None):
            continue
        if row["d"] * total > 0:
            found.append((abs(row["d"]), event, row))
    if not found:
        return None
    size, event, row = max(found, key=lambda item: (item[0], _order(item[1])))
    share = size / abs(total)
    agent = max((abs(part) for part in parts.values()), default=0.0)
    if share < USERS_SHARE or size <= agent:
        return None
    return {"event": event, "d": float(row["d"]), "share": share, "total": total}


def _tenths(value: float, sign: bool = False) -> str:
    """Rate points at one decimal, rounded half up, with a whole number
    written without its ".0", as the design writes a change split by kind
    of request and the page draws its bars: 2.98 is "3", 5.11 is "5.1"."""
    rounded = math.floor(abs(value) * 10 + 0.5) / 10
    text = f"{rounded:.1f}".removesuffix(".0")
    if not sign or rounded == 0:
        return text
    return f"{'+' if value > 0 else '-'}{text}"


def _amount(part: float, whole: float, unit: str) -> str:
    """The part of the whole: in points for a rate ("2.5 of 4.4 points"),
    else both in the unit."""
    if unit == "%":
        return f"{_tenths(part)} of {_tenths(whole)} points"
    return f"{_in_unit(abs(part), unit)} of {_in_unit(abs(whole), unit)}"


def _signed(value: float, unit: str) -> str:
    if unit == "%":
        return f"{_tenths(value, True)} points"
    sign = "+" if value > 0 else ""
    return f"{sign}{_in_unit(value, unit)}"


def _users_rest(mix: dict, cause: dict, leads: list[dict], unit: str) -> str:
    """What the rest of the change is, after the new kind of request: a
    measured agent change, else the existing topic that moved it most."""
    measured = [event for event in leads if event["id"] != cause["id"]]
    if measured:
        return f"The rest is mostly {_labels(measured[:1])}."
    total = float(mix["delta"])
    steps = [
        step
        for step in mix.get("steps") or []
        if isinstance(step, dict) and not step.get("new") and _finite(step.get("d"))
    ]
    same_way = [step for step in steps if step["d"] * total > 0]
    if same_way:
        top = max(same_way, key=lambda step: abs(step["d"]))
        handled = "worse" if total < 0 else "better"
        return f"The rest is mostly {top['label']}, handled {handled}."
    if _finite(mix.get("same_part")) and abs(mix["same_part"]) > 0:
        return f"Existing topics moved it {_signed(mix['same_part'], unit)}."
    return "The rest is spread thin across topics."


def _users_verdict(users, mix, leads, unit) -> dict:
    """The new topic and its points as a cause's headline reads them
    ("Cancel subscription · 2.5 of 4.4 points"; the page writes it "New
    request: Cancel subscription · explains 57%"), and the design's
    sentence: "Mostly a new kind of request: Cancel subscription (2.5 of
    4.4 points). The rest is …"."""
    name = str(users["event"]["label"])
    prefix = "Mostly" if users["share"] >= MOSTLY_SHARE else "About half is"
    lead = f"{prefix} a new kind of request:"
    points = f"{_tenths(users['d'])} of {_tenths(users['total'])} points"
    headline = _named([users["event"]], points)
    amount = _amount(users["d"], users["total"], unit)
    rest = _users_rest(mix, users["event"], leads, unit)
    sentence = f"{lead} {name} ({amount}). {rest}"
    return {"kind": MIX, "headline": headline, "sentence": sentence}


def _users_checks(users, mix, at, metric, unit) -> list[dict]:
    event = users["event"]
    move = "drop" if users["total"] < 0 else "rise"
    started = lanes.utc(event["at"])
    text = (
        f"{event['label']} started {_day(started)}, {_before([event], at)} "
        f"{metric} started to {move}."
    )
    new, same = float(mix.get("new_part") or 0.0), float(mix.get("same_part") or 0.0)
    split = f"New topics {_signed(new, unit)}, existing topics {_signed(same, unit)}."
    return _items(
        ("Timing fits", PASS, text),
        (USERS_CHECK, PASS, split),
        ("Replay", NOT_APPLICABLE, "Not needed for a change in who is asking."),
    )


def _users_waterfall(users, mix) -> list[dict]:
    """The change split by kind of request, as Explore's "What moved" shows
    it: one step per topic named there, the rest as one step."""
    cause = users["event"]
    steps: list[dict] = []
    for step in mix.get("steps") or []:
        if not isinstance(step, dict) or not _finite(step.get("d")):
            continue
        row = {
            "kind": "step",
            "label": str(step.get("label") or ""),
            "d": float(step["d"]),
            "d_display": step.get("d_display"),
            "topic_id": step.get("topic_id"),
            "new": bool(step.get("new")),
            "source": "traffic",
            "event_id": None,
        }
        if str(step.get("topic_id")) == str(cause.get("ref")):
            row["event_id"] = cause["id"]
        steps.append(row)
    rest = float(mix.get("rest") or 0.0)
    return [
        {"kind": "anchor", "label": "Before", "value": float(mix["before"])},
        *steps,
        {
            "kind": "rest",
            "label": OTHER_TOPICS,
            "d": rest,
            "d_display": mix.get("rest_display"),
            "leads": None,
        },
        {"kind": "anchor", "label": "After", "value": float(mix["after"])},
    ]


def _level(points: list[dict]) -> float | None:
    """The sessions-weighted mean of ``points``; None when they hold none."""
    n = float(sum(point["n"] for point in points))
    total = float(sum(point["value"] * point["n"] for point in points))
    return total / n if n else None


def _without_points(cmp: dict) -> list[dict]:
    """The without side's points over time, ``{t, value, n}`` with a finite
    value and at least one session. Times may be ISO text, as a saved
    comparison keeps them."""
    points: list[dict] = []
    for point in (cmp.get("without") or {}).get("series") or []:
        if not isinstance(point, dict):
            continue
        t, value, n = point.get("t"), point.get("value"), point.get("n")
        if isinstance(t, str):
            try:
                t = datetime.fromisoformat(t)
            except ValueError:
                continue
        if not isinstance(t, datetime) or not _finite(value) or not _finite(n):
            continue
        if n > 0:
            points.append({"t": lanes.utc(t), "value": float(value), "n": float(n)})
    return points


def _finite(value) -> TypeGuard[float]:
    """A real number, not a bool, NaN or an infinity."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value)


def _held_at(cmp: dict, at: datetime, delta: float) -> float | None:
    """The level of the sessions without the leading change after a tool's
    step at ``at``, when it stayed near their own level before the step; None
    when they moved or there are no sessions on either side of it."""
    points = _without_points(cmp)
    before = _level([point for point in points if point["t"] < at])
    after = _level([point for point in points if point["t"] >= at])
    if before is None or after is None:
        return None
    return after if abs(after - before) / abs(delta) < HELD_SHARE else None


def _held_tools(fits, roles, comparisons, lead, cmp, delta) -> dict[str, dict]:
    """Rules out the tool changes that fit by timing, have no comparison of
    their own and landed inside the leading change's comparison, when the
    sessions without the leading change held across the tool's step; returns
    each one's ``{reason, held_value}``."""
    since = lanes.utc(lead["at"]) - FIT_BEFORE
    who = HELD_BY[lead["kind"]]
    reasons: dict[str, dict] = {}
    for event in fits:
        if event["kind"] != "tool" or roles[event["id"]] != NOT_TESTED:
            continue
        if event["id"] in comparisons or lanes.utc(event["at"]) < since:
            continue
        held = _held_at(cmp, lanes.utc(event["at"]), delta)
        if held is None:
            continue
        metric = (event.get("diff") or {}).get("metric")
        what = "the tool changed"
        if metric is not None:
            what = HELD_WHILE.get(metric, what)
        roles[event["id"]] = NOT_IT
        reasons[event["id"]] = {
            "reason": f"{who} held at {_num(held)} while {what}",
            "held_value": held,
        }
    return reasons


def _at(value) -> datetime | None:
    """A time, also as the ISO text a saved explanation keeps; None when it
    is neither."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    at: datetime = lanes.utc(value)
    return at


def _folded(lane: str, events: list[dict]) -> str | None:
    """The row's words for a lane whose latest change was folded into the
    change it named on another lane ("Prompt v2.4, Dec 6 · same change as
    the prompt version"), or None when none was."""
    found = []
    for event in events:
        release = event.get(FOLDED)
        if not isinstance(release, dict) or release.get("kind") != lane:
            continue
        at = _at(release.get("at"))
        if at is not None and str(release.get("label") or "").strip():
            found.append((at, str(release["label"]), event["kind"]))
    if not found:
        return None
    at, label, kind = max(found, key=lambda item: item[0])
    return f"{label}, {_day(at)} · same change as {SAME_AS.get(kind, 'it')}"


def _lane(lane, source, events, roles, onset, last_change, reasons=None) -> dict:
    """The lane's row in the strip. A lane nobody connected reads "Connect",
    never "no change", and neither does a lane with events in view: with no
    onset to read them against, it reads its last change. A lane read only in
    part shows the change it has, never "no change". A lane with nothing near
    that was read without one of its parts says which. A change ruled out by
    ``reasons`` carries its reason."""
    row = {"source": lane, "origin": source.get("origin", ""), "event_id": None}
    state = source.get("state", lanes.NOT_CONNECTED)
    if state == lanes.NOT_CONNECTED:
        return {**row, "state": NOT_CONNECTED, "word": "Not connected"}
    unread = state == lanes.UNAVAILABLE
    mine = [event for event in events if event["kind"] == lane]
    shown = [event for event in mine if event["id"] in roles]
    if shown:
        event = min(
            shown,
            key=lambda e: (LANE_PICK.index(roles[e["id"]]), lanes.utc(e["at"])),
        )
        state = roles[event["id"]]
        label, day = event["label"], _day(lanes.utc(event["at"]))
        tail = {AFTER: ", after it started", NOT_TESTED: ", not checked"}
        word = f"{label}, {day}{tail.get(state, '')}"
        row = {**row, "state": state, "event_id": event["id"], "word": word}
        if reasons and event["id"] in reasons:
            row.update(reasons[event["id"]])
        return row
    if unread:
        word = "Could not be read for this window"
        return {**row, "state": NOT_TESTED, "word": word}
    folded = _folded(lane, events)
    if folded is not None:
        return {**row, "state": NO_CHANGE, "word": folded}
    word = "No change"
    if mine:
        last = _day(max(lanes.utc(event["at"]) for event in mine))
        word = f"Last change {last}"
        if onset is not None:
            word = f"Nothing near {_day(onset)} · last change {last}"
    elif lane in last_change:
        word = f"No change since {_day(lanes.utc(last_change[lane]))}"
    parts = [PART_WORDS[p] for p in source.get("unchecked") or () if p in PART_WORDS]
    return {**row, "state": NO_CHANGE, "word": " · ".join([word, *parts])}


def _mix_confidence(users: dict, unchecked: list[str]) -> str:
    """A new kind of request counted on both sides is "Very likely" when it
    carries most of the change and every lane was read, else "Likely"."""
    strong = users["share"] >= MOSTLY_SHARE
    if strong and not unchecked and VERY_LIKELY_ENABLED:
        return VERY_LIKELY
    return LIKELY


def _confidence(kind, strong, share, unchecked) -> str | None:
    if kind == OVERLAP:
        return CANT_SEPARATE
    if kind in (TIMING, EVAL_CHANGED):
        return TIMING_ONLY
    if kind not in (CAUSE, PARTIAL):
        return None
    # A lane not checked (not connected, or its read ran out of budget) caps
    # the verdict at "Likely".
    weak = kind == PARTIAL or not strong or share < STRONG_SHARE
    if weak or unchecked or not VERY_LIKELY_ENABLED:
        return LIKELY
    return VERY_LIKELY


def _sources(names: list[str]) -> str:
    """A count, not the lane keys: the page names lanes per project."""
    return f"{len(names)} source{'s' if len(names) > 1 else ''}"


# Where a change landed when the question compares two stretches of days: any
# change in them can set the two apart, so none is "just before" a move.
IN_STRETCH = "within the days compared"


def _landed_by(events: list[dict], at, words: str, stretch) -> str:
    """Where the events landed: just before ``words`` ("error rate started to
    rise"), or in the stretch of days a question compares."""
    return IN_STRETCH if stretch else f"{_before(events, at)} {words}"


def _quiet(at, delta, later, unread, missing, partly=(), stretch=None) -> str:
    """The sentence when no change fits by timing. It says nothing changed
    only when every lane was read whole and nothing landed after the onset;
    otherwise it names the changes after (the first and how many more) and
    counts the lanes that could not be read, or only in part (``partly``), or
    are not connected."""
    if not (later or unread or missing or partly):
        where = IN_STRETCH if stretch else f"around {_day(at)}"
        return f"Nothing we track changed {where}."
    seen = "we could see" if unread or missing or partly else "we track"
    move = "drop" if delta < 0 else "rise"
    found: list[str] = []
    if later:
        names = _names(later)
        if len(names) > 2:
            names = [names[0], f"{len(names) - 1} more"]
        found.append(f"{_join(names)} landed after it started")
    if unread:
        found.append(f"{_sources(unread)} could not be read")
    if partly:
        found.append(f"{_sources(partly)} could only be read in part")
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        found.append(f"{_sources(missing)} {verb} not connected")
    where = f"in the {FIT_BEFORE.days} days before the {move}"
    if stretch:
        where = IN_STRETCH
    return f"No change {seen} landed {where}, but {_join(found)}."


# The sessions a side of two compared stretches needs before a gap between
# them is read as a change, and the least a rate has to move to be one: the
# Topics list's own floor (``analytics.MIN_N``, ``RATE_POINTS``).
STRETCH_MIN = 30
STRETCH_POINTS = 5
TOO_FEW_TO_TELL = "Too few to tell"


def _stretch_noise(metric, segments, unit, p, units, among=None) -> tuple[str, str]:
    """The headline and sentence of two compared stretches whose gap is no
    change: both levels with their sessions, and why it is not called one.
    ``among`` (``topic_series.judged``) when it would pass by itself, and
    does not among the changes of the topics tested with it."""
    name = f"{metric[:1].upper()}{metric[1:]}"
    if len(segments) < 2:
        return TOO_FEW_TO_TELL, (
            f"{name} has no {units} on one side of the days compared, so there "
            "is nothing to set it against."
        )
    before, after = segments[:2]
    shown = [
        f"{_in_unit(side['mean'], unit)} ({_count(side['n'])} {units})"
        for side in (before, after)
    ]
    sentence = f"{name} went from {shown[0]} to {shown[1]}."
    if min(before["n"], after["n"]) < STRETCH_MIN:
        return TOO_FEW_TO_TELL, (
            f"{sentence} With fewer than {STRETCH_MIN} {units} on a side, a gap "
            "like this can be chance."
        )
    small = abs(after["mean"] - before["mean"]) < STRETCH_POINTS
    if among:
        others = int(among["topics"]) - 1
        one = "topic" if others == 1 else "topics"
        why = (
            f"Set beside the changes of the {others} other {one} tested with it, "
            "a gap this size is within what chance gives."
        )
    elif p is None or (unit == "%" and small):
        why = "That is too small a move to call a change."
    else:
        why = f"A gap this size comes up by chance about {odds(p)} times."
    return "Not a real change", f"{sentence} {why}"


def _inside_range(metric, at, band, unit, method, bucket) -> str:
    """Normal ups and downs read against the range the run read: the day
    the last point is on, inside that range, and for a range read from the
    same weekday (and hour) in the weeks before, which day it is normal for,
    "Error rate on Dec 1 is inside its normal range for a Sunday, 3.1% to
    4.2%." so a slow weekday reads as one."""
    limits = f"{_in_unit(band['lo'], unit)} to {_in_unit(band['hi'], unit)}"
    weekday = ""
    if method == "same_weekday_4w":
        weekday = f" for a {at:%A}"
        if bucket == "hour":
            weekday += f" at {at:%H}:00 UTC"
    name = f"{metric[:1].upper()}{metric[1:]}"
    return f"{name} on {_day(at)} is inside its normal range{weekday}, {limits}."


def _too_wide(metric: str, bucket: str) -> str:
    """Normal ups and downs of a rate whose own range says nothing
    (``says_nothing``): why there is none to set the last point against."""
    name = f"{metric[:1].upper()}{metric[1:]}"
    return (
        f"{name} swings too widely from {bucket} to {bucket} to have a normal "
        "range, and no lasting change stands out."
    )


def _too_thin(metric: str, bucket: str) -> str:
    """A rate whose only sign of a change is in days (or hours) of a few
    readings, which its change points call ``thin``: why it is not told."""
    name = f"{metric[:1].upper()}{metric[1:]}"
    return (
        f"{name} reads differently only on {bucket}s with a few readings each, "
        "too few to tell a change from chance."
    )


def _verdict(
    kind,
    leads,
    fits,
    roles,
    parts,
    at,
    delta,
    metric,
    band,
    idle,
    quiet,
    *,
    unit="",
    band_method="",
    bucket="hour",
    stretch=None,
    both=frozenset(),
    less=None,
    left=frozenset(),
    kept=(),
) -> dict:
    """A headline of at most ten words with the numbers, and one sentence.
    Changes that landed together are named run by run. ``idle`` holds the
    changes ruled out because they hold none of the metric, ``both`` those
    ruled out because two compared stretches ran them alike; ``less`` says of
    each part of the change that the later stretch ran less how much less
    (``_less``); ``left`` holds the open leads that were left out of the
    comparisons, which are counted and not named; ``kept`` the later versions
    of the cause that kept what it did (``_kept``); ``quiet`` is the
    sentence when no change fits by timing. Normal ups and downs inside a
    range the run read name the day and the range (``band_method`` says how
    it was read, ``unit`` writes its limits)."""
    less = less or {}
    move = "drop" if delta < 0 else "rise"
    started = f"{metric} started to {move}"
    # A cause verdict counts only the cause; a partial one every part.
    counted = leads[:1] if kind == CAUSE else leads
    explained = sum(parts.get(event["id"], 0.0) for event in counted)
    shown_part, shown_change = _num(abs(explained)), _num(abs(delta))
    points = f"{shown_part} of {shown_change} points"
    if kind == NOISE:
        headline = "Not a real change"
        sentence = f"{metric[:1].upper()}{metric[1:]} stays within its normal "
        sentence += "ups and downs."
        if band and band["inside"] and at is not None:
            sentence = _inside_range(metric, at, band, unit, band_method, bucket)
        if band and not band["inside"]:
            headline = "Not a lasting change"
            sentence = "The last point is outside its normal range, but no "
            sentence += "lasting change stands out."
    elif kind == CAUSE:
        # Only the cause is named; part causes show on the strip.
        name, landed = leads[0]["label"], _landed(leads[0], at)
        headline = _named(leads[:1], points, less)
        # Read from the numbers the headline prints, so "31 of 31 points"
        # never sits next to "almost all".
        whole = shown_part == shown_change
        share = "all of" if whole else _share_word(explained / delta)
        where = _landed_by(leads[:1], at, started, stretch)
        sentence = (
            f"{name} caused {share} the {move}: it "
            f"landed {_when(landed)}, {where}, and sessions that had it differ "
            "from sessions on the same days that did not."
        )
        if leads[0]["id"] in less:
            # It came in earlier: what moved the number is that it went away.
            sentence = (
                f"{name} ran less in the later period ({less[leads[0]['id']]}), "
                f"which caused {share} the {move}: sessions that had it differ "
                "from sessions on the same days that did not."
            )
        elif kept:
            # Its part counts the sessions that ran these as well.
            names = _names(kept)
            if len(names) > 2:
                names = [names[0], f"{len(names) - 1} more"]
            sentence += f" {_join(names)} came after it and kept what it changed."
    elif kind == PARTIAL:
        headline = _named(leads, points, less)
        sentence = f"Sessions that had {_labels(leads)} differ from sessions on "
        # Read from the numbers the headline prints, so a headline that shows
        # the whole change never sits next to "only part".
        if shown_part == shown_change:
            sentence += "the same days that did not; together they explain the "
            sentence += f"{move}, but none explains half of it."
        else:
            they = "it explains" if len(leads) == 1 else "they explain"
            sentence += f"the same days that did not, but {they} only part of "
            sentence += f"the {move}."
        for event in leads:
            if event["id"] in less:
                sentence += f" {event['label']} ran less in the later period "
                sentence += f"({less[event['id']]})."
    elif kind == OVERLAP:
        headline = f"Can't separate yet: {len(leads)} changes landed together"
        first, *others = _together(leads)
        sentence = f"{_labels(first)} landed within an hour of each other"
        for run in others:
            sentence += f", as did {_labels(run)}"
        sentence += ", so no sessions ran with one and not the other."
        # What they did together (the waterfall gives them the whole change
        # as one step), and the one way to tell them apart.
        sentence += f" Together they account for the {move}; only a replay "
        sentence += "could separate them."
    elif kind == EVAL_CHANGED:
        name, landed = str(leads[0]["label"]), lanes.utc(leads[0]["at"])
        headline = f"Eval changed: {_clip(name, HEADLINE_WORDS - 2)}"
        where = _landed_by(leads[:1], at, started, stretch)
        sentence = (
            f"{name} landed {_when(landed)}, {where}, so the {move} may come "
            "from the new scoring, not the agent."
        )
    else:
        headline = "Not sure yet"
        sentence = quiet
        open_leads = [
            event
            for event in fits
            if roles[event["id"]] == NOT_TESTED and event["id"] not in left
        ]
        if open_leads:
            it = "them" if len(_names(open_leads)) > 1 else "it"
            sentence = (
                f"{_labels(open_leads)} landed "
                f"{_landed_by(open_leads, at, started, stretch)}; we have no "
                f"clear same-days comparison for {it} yet."
            )
            if left:
                sentence += f" {_uncompared(left)}"
        elif left:
            shown = "explain" if idle else "show"
            sentence = f"The changes compared do not {shown} the {move}. "
            sentence += _uncompared(left)
        elif fits and all(event["id"] in both for event in fits):
            many = len(_names(fits)) > 1
            it, they = ("them", "they do") if many else ("it", "it does")
            sentence = (
                f"{_labels(fits)} landed {IN_STRETCH}, but about the same share "
                f"of sessions {_ran(fits)} {it} in both periods, so {they} not "
                f"explain the {move}."
            )
        elif fits:
            # A change that holds none of the metric may still show a gap.
            it = "them" if len(_names(fits)) > 1 else "it"
            shown = "explain" if idle else "show"
            where = _landed_by(fits, at, "it moved", stretch)
            sentence = (
                f"{_labels(fits)} landed {where}, but on the same days sessions "
                f"that had {it} do not {shown} the {move}."
            )
    return {"kind": kind, "headline": headline, "sentence": sentence}


def _waterfall(change, kind, delta, leads, parts, rows, less=()) -> list[dict]:
    """Before, one step per measured part, the rest not explained, after.
    Changes that landed together share one step until a replay splits them."""
    before = float(change["segments"][0]["mean"])
    steps: list[dict] = [
        {
            "kind": "step",
            "label": event["label"] + (LESS if event["id"] in less else ""),
            "d": parts[event["id"]],
            "event_id": event["id"],
            "source": event["kind"],
        }
        for event in leads
        if event["id"] in parts
    ]
    if kind == OVERLAP:
        joint = {
            "kind": "joint",
            "label": " + ".join(_names(leads)),
            "d": delta,
            "event_ids": [event["id"] for event in leads],
            "sources": [event["kind"] for event in leads],
        }
        steps = [joint]
    total = sum(step["d"] for step in steps)
    rest = 0.0 if math.isclose(total, delta) else delta - total
    open_leads: dict | None = None
    if abs(rest) >= LEADS_SHARE * abs(delta):
        for state in (NOT_TESTED, AFTER):
            found = [row["source"] for row in rows if row["state"] == state]
            if found:
                open_leads = {"state": state, "sources": found}
                break
    return [
        {"kind": "anchor", "label": "Before", "value": before},
        *steps,
        {"kind": "rest", "label": "Not explained", "d": rest, "leads": open_leads},
        {"kind": "anchor", "label": "After", "value": before + delta},
    ]


def _checks(
    kind,
    fits,
    leads,
    roles,
    lead_cmp,
    band,
    at,
    delta,
    idle,
    unit="",
    stretch=None,
    both=frozenset(),
    left=frozenset(),
) -> list[dict]:
    """Timing, the same-days comparison, and replay (not built yet). ``band``
    is the last point against the normal band, when there is a band; ``idle``
    holds the changes ruled out because they hold none of the metric, ``both``
    those two compared stretches ran alike and ``left`` the open leads left
    out of the comparisons. The groups' levels are written in ``unit`` when it
    is known."""
    same = "Same days, side by side"
    if kind == NOISE:
        state, text = FAIL, "It stays within its normal ups and downs."
        if band:
            limits = _band_limits(band, unit)
            text = f"It stays within its normal range, {limits}."
            if not band["inside"]:
                state = PASS
                text = f"The last point is outside its normal range, {limits}, "
                text += "but no lasting change stands out."
        return _items(
            ("Outside the normal range", state, text),
            (same, NOT_APPLICABLE, "Nothing to compare: no change stands out."),
            ("Replay", NOT_APPLICABLE, "Not needed."),
        )
    if fits:
        named = (leads + [event for event in fits if event not in leads])[:3]
        where = _landed_by(named, at, f"it moved on {_when(at)}", stretch)
        text = f"{_labels(named)} landed {where}."
        timing = ("Timing fits", PASS, text)
    else:
        where = f"in the {FIT_BEFORE.days} days before {_when(at)}"
        text = f"No change landed {IN_STRETCH if stretch else where}."
        timing = ("Timing fits", FAIL, text)
    ruled = [event for event in fits if roles[event["id"]] == NOT_IT]
    unsettled = [
        event
        for event in fits
        if roles[event["id"]] == NOT_TESTED and event["id"] not in left
    ]
    if lead_cmp is not None:
        # The two groups' values and sizes; the p-value reads as the odds.
        got, other = _sides(lead_cmp)
        text = f"Sessions that had it differ by {_num(_gap(lead_cmp) or 0.0, True)}"
        if _finite(got.get("value")) and _finite(other.get("value")):
            with_it = _in_unit(got["value"], unit)
            text = f"With it {with_it} vs without {_in_unit(other['value'], unit)}"
        text += f", same days, {_count(got['n'])} vs {_count(other['n'])} sessions."
        balanced = (lead_cmp.get("balance") or {}).get("balanced")
        if balanced is False:
            text += " The two groups are not alike, so this stays at Likely."
        elif balanced is None:
            text += " The two groups were not checked for balance yet."
        same_days = (same, PASS, text)
    elif kind == EVAL_CHANGED:
        # The eval's own change is checked by scoring old sessions again with
        # the new version, not by a same-days comparison.
        text = "Old sessions are not re-scored with the new version yet."
        same_days = (RESCORED, NOT_RUN, text)
    elif kind == OVERLAP:
        text = "The changes landed together, so no sessions ran without them."
        same_days = (same, FAIL, text)
    elif fits:
        texts: list[str] = []
        if unsettled:
            texts.append(f"No clear comparison yet for {_labels(unsettled)}.")
        alike = [event for event in ruled if event["id"] in both]
        ruled = [event for event in ruled if event["id"] not in both]
        if ruled:
            move = "drop" if delta < 0 else "rise"
            text = f"On the same days, sessions that had {_labels(ruled)} do not"
            shown = "explain" if any(e["id"] in idle for e in ruled) else "show"
            texts.append(f"{text} {shown} the {move}.")
        if alike:
            text = f"About the same share of sessions {_ran(alike)} {_labels(alike)}"
            texts.append(f"{text} in both periods.")
        state = NOT_APPLICABLE if unsettled or left else FAIL
        same_days = (same, state, " ".join(texts))
    else:
        same_days = (same, NOT_APPLICABLE, "No comparison yet.")
    if left:
        label, state, text = same_days
        same_days = (label, state, f"{text} {_uncompared(left)}".strip())
    replay = ("Replay", NOT_AVAILABLE, "Replay is not available yet.")
    return _items(timing, same_days, replay)


def _items(*checks: tuple[str, str, str]) -> list[dict]:
    keys = ("timing", "same_days", "replay")
    return [
        {"id": key, "label": label, "state": state, "text": text}
        for key, (label, state, text) in zip(keys, checks, strict=True)
    ]


def explain(
    change: dict,
    sources: list[dict],
    events: list[dict],
    comparisons: dict[str, dict] | None = None,
    bucket: str = "hour",
    metric: str = "the number",
    latest: float | None = None,
    last_change: dict[str, datetime] | None = None,
    eval_config_id: str | None = None,
    compared: bool = True,
    unit: str = "",
    mix: dict | None = None,
    stretch: tuple[datetime, datetime] | None = None,
    units: str = "sessions",
    latest_at: datetime | None = None,
) -> dict:
    """``{family, verdict, cause_event_id, confidence, confidence_capped_by,
    odds, replay_confirmed, checks, sources, waterfall}`` for one change.

    ``stretch`` is the window of a question that compares two stretches of
    days (this week with the one before) rather than a break in a line: any
    change inside it can set the two apart, so each fits by timing and none
    comes "after". With no change between them, the answer gives both levels
    with their ``units`` and why the gap is not called one.

    ``mix`` is the change of a number over every topic split by kind of
    request (``topic_mix``'s ``mix``). When a new kind of request that fits
    by timing carries most of it (``_users``), the verdict is that users
    changed (``mix``): the new topic is the cause, a measured agent change
    stays a part cause, the waterfall is the split by topic and the second
    check sets new requests against the same requests.

    ``comparisons`` maps an event id to its same-days comparison. A change
    that separates the groups explains its gap times what it held of the
    metric once that had moved: the comparison's ``later_share``, or its
    ``share`` on the days both groups ran when that was not read; without a
    usable one, the with group's share of both groups' sessions stands in
    (``_weight``). A part of zero (a share of 0) explains none of the change,
    so that change is ``not_it``. Between two stretches it explains its gap
    times how much more of the sessions ran it in the second (``shares``,
    ``{before, after}``), as it may have run in both, with those of the later
    versions that kept what it did (its ``lasted`` and ``kept``); one both ran
    alike is ``not_it``, and its row says so.

    ``bucket`` is ``hour`` or ``day``; ``metric`` names the metric in the text;
    ``latest``, the last value, is read against the normal band when there is
    no break, and ``latest_at`` is its time when it is not the last point's
    (a rate's last day of enough rows); ``last_change`` maps a lane to its last change before the
    window. ``confidence_capped_by`` lists the lanes not checked that hold a
    "Likely" verdict there. A change after the onset's bucket is never the
    cause: it is ``not_it`` when its comparison rules it out, else ``after``.

    ``eval_config_id`` says what the metric is, for the eval lane: the eval
    config's id when it is an eval, "" when it is any other metric. Eval
    changes then never count as landed together with others: nothing compares
    them, so they fit by timing only. When the metric is that eval, nothing
    measured explains the change and a change to that eval fits by timing,
    the eval changing is the verdict, at timing-only confidence, until old
    sessions are re-scored; changes on other lanes that landed together stay
    not tested. Between two stretches that holds only for a version that
    scored most of the second and little of the first (its ``shares``). With
    None, eval changes read like any other.

    ``compared`` is False when no same-days comparison could be read for
    this question (a scoped one): the changes then fit by timing only, and
    none is read as landing together with another.

    A tool change that fits by timing, with no comparison of its own, is
    ``not_it`` when the sessions without the leading prompt or model change
    held across the tool's step (``HELD_SHARE``), read from the points over
    time in the comparison's ``without.series`` (``[{t, value, n}]``); its
    lane row then carries the ``reason``. With no such points before and
    after the step it stays ``not_tested``.

    ``unit`` is the series' unit ("%", "ms", "USD"), so the same-days check
    writes the groups' levels as the page does; "" when it is not known.
    """
    comparisons = comparisons or {}
    last_change = last_change or {}
    by_lane = {row["source"]: row for row in sources}
    unchecked = [
        lane
        for lane in lanes.LANES
        if by_lane.get(lane, {}).get("state") != lanes.CONNECTED
    ]
    onset: dict = change.get("onset") or {}
    segments = change.get("segments") or []
    # The change-point test decides whether anything moved; with no break the
    # last point is only read against the normal band.
    noise = bool(change.get("is_noise")) or not (onset and onset.get("delta"))
    band = _band_odds(change.get("normal_band") or {}, latest) if noise else None
    band = bounded(band, unit)
    ref = (segments[-1]["end"] if segments else None) if noise else onset["t"]
    at = lanes.utc(ref) if ref is not None else None
    kind, delta = NOISE, 0.0
    cause: str | None = None
    fits: list[dict] = []
    roles: dict[str, str] = {}
    parts: dict[str, float] = {}
    later: list[dict] = []
    users: dict | None = None
    if at is not None:
        early, late = stretch or (at - FIT_BEFORE, bucket_end(at, bucket))
        fits = [
            e
            for e in events
            if (noise or early <= shipped_at(e)) and shipped_at(e) < late
        ]
        if noise:
            # Nothing moved, so no day is the one to look near: each change
            # of the days read is named. A compared one is not it, the rest
            # fit only by timing, and nothing came after.
            roles = {e["id"]: _read(comparisons.get(e["id"]), 0.0) for e in fits}
        else:
            delta = float(onset["delta"])
            loose = NOT_GROUPED_KINDS
            if eval_config_id is not None:
                loose = NOT_GROUPED_KINDS | {EVAL}
            # Changes landed together are what moved the number only when
            # they reached the break: in the onset's bucket or the one before.
            # Two stretches of days have no break to reach.
            near = None if stretch else bucket_end(at, bucket) - 2 * STEP[bucket]
            kind, cause, roles, parts = _decide(
                fits, comparisons, delta, loose, compared, near, stretch is not None
            )
            later = sorted((e for e in events if shipped_at(e) >= late), key=_order)
            for event in events:
                if event["id"] in roles:
                    continue
                if _read(comparisons.get(event["id"]), delta) == NOT_IT:
                    roles[event["id"]] = NOT_IT
                elif shipped_at(event) >= late:
                    roles[event["id"]] = AFTER
            # The metric's own eval changed and nothing measured explains the
            # change: until old sessions are re-scored that is the verdict.
            # Changes that landed together with each other stay open leads.
            rescored = _eval_change(fits, roles, eval_config_id, comparisons, stretch)
            if kind in (TIMING, OVERLAP) and rescored is not None:
                if kind == OVERLAP:
                    _untangle(fits, roles)
                kind, cause = EVAL_CHANGED, str(rescored["id"])
                roles[rescored["id"]] = CAUSE
            # A new kind of request that carries most of a number over every
            # topic: users changed. A measured agent change stays a part.
            if kind != EVAL_CHANGED and mix:
                users = _users(mix, fits, roles, parts)
            if users is not None:
                if kind == OVERLAP:
                    _untangle(fits, roles)
                kind, cause = MIX, str(users["event"]["id"])
                for key, role in list(roles.items()):
                    if role == CAUSE:
                        roles[key] = PARTLY
                roles[cause] = CAUSE
    leads = sorted(
        (event for event in fits if roles[event["id"]] in (CAUSE, PARTLY)),
        key=lambda e: (e["id"] != cause, -abs(parts.get(e["id"], 0.0)), _order(e)),
    )
    # An eval change named by timing alone holds no measured part.
    share = parts.get(cause, 0.0) / delta if cause else 0.0
    measured = (comparisons.get(e["id"]) for e in leads if e["id"] in parts)
    lead_cmp = next(measured, None)
    lead = next((e for e in leads if e["id"] in parts), None)
    reasons: dict[str, dict] = {}
    if not noise and delta and lead is not None and lead_cmp is not None:
        if lead["kind"] in HELD_BY:
            reasons = _held_tools(fits, roles, comparisons, lead, lead_cmp, delta)
    # Changes ruled out for holding none of the metric, though their groups
    # differ the way it moved.
    ruled = [e["id"] for e in fits if roles[e["id"]] == NOT_IT]
    idle = {key for key in ruled if _read(comparisons.get(key), delta) == PARTLY}
    # Changes both of two compared stretches ran, about as much, and the parts
    # of the change that come from one the later stretch ran less.
    both: set[str] = set()
    less: dict[str, str] = {}
    if stretch and not noise:
        for e in fits:
            if _in_both(comparisons.get(e["id"])):
                both.add(e["id"])
                reasons[e["id"]] = _alike(comparisons[e["id"]], units, e["kind"])
        away = {
            e["id"]: _less(comparisons[e["id"]], units)
            for e in fits
            if ran_less(comparisons.get(e["id"]))
        }
        made_way = _made_way(fits, comparisons)
        for key in parts:
            if key in away:
                label, most = made_way.get(key, ("", False))
                less[key] = away[key] + (f", as {label} took its place" if most else "")
        shown = {**{key: away[key] for key in idle if key in away}, **less}
        reasons.update({key: {"reason": f"{RAN_LESS}: {shown[key]}"} for key in shown})
        for key in ruled:
            if key in made_way:
                ran = _less(comparisons[key], units)
                words = f"Made way for {made_way[key][0]}: {ran}"
                reasons[key] = {"reason": words}
    strong = bool(lead_cmp and (lead_cmp.get("balance") or {}).get("balanced"))
    if kind == NOISE:
        # A last point outside the band is not ordinary ups and downs, so no
        # chance of noise is shown for it.
        chance = band if band and band["inside"] else None
    elif kind == OVERLAP:
        chance = _chance(onset.get("p"))
    elif kind == MIX:
        # Who asked is counted, not sampled: there are no groups to test.
        chance = None
    else:
        chance = _pair_odds(lead_cmp) if lead_cmp else None
    confidence = _confidence(kind, strong, share, unchecked)
    if users is not None:
        confidence = _mix_confidence(users, unchecked)
    rows = [
        _lane(lane, by_lane.get(lane, {}), events, roles, at, last_change, reasons)
        for lane in lanes.LANES
    ]
    family = NOISE if kind == NOISE else None
    if leads:
        family = LANE_FAMILY.get(leads[0]["kind"], AGENT)
    waterfall: list[dict] = []
    if users is not None and isinstance(mix, dict):
        waterfall = _users_waterfall(users, mix)
    elif kind != NOISE:
        waterfall = _waterfall(change, kind, delta, leads, parts, rows, less)
    unread = [
        lane
        for lane in unchecked
        if by_lane.get(lane, {}).get("state") == lanes.UNAVAILABLE
    ]
    missing = [lane for lane in unchecked if lane not in unread]
    partly = [lane for lane in lanes.LANES if by_lane.get(lane, {}).get("unchecked")]
    quiet = ""
    if at is not None:
        quiet = _quiet(at, delta, later, unread, missing, partly, stretch)
    left = {
        event["id"]
        for event in fits
        if roles[event["id"]] == NOT_TESTED and _left_out(comparisons, event)
    }
    verdict = _verdict(
        kind,
        leads,
        fits,
        roles,
        parts,
        # With no change, the day named is the one set against the range.
        latest_at if noise and latest_at is not None else at,
        delta,
        metric,
        band,
        idle,
        quiet,
        unit=unit,
        band_method=str((change.get("normal_band") or {}).get("method") or ""),
        bucket=bucket,
        stretch=stretch,
        both=both,
        less=less,
        left=left,
        kept=[e for e in sorted(fits, key=_order) if e["id"] in _kept(lead_cmp)],
    )
    if users is not None and isinstance(mix, dict):
        verdict = _users_verdict(users, mix, leads, unit)
        checks = _users_checks(users, mix, at, metric, unit)
    else:
        checks = _checks(
            kind,
            fits,
            leads,
            roles,
            lead_cmp,
            band,
            at,
            delta,
            idle,
            unit,
            stretch,
            both,
            left,
        )
    if noise and stretch:
        # Read by the two levels and their sessions, not by a normal range.
        p, among = change.get("p"), change.get("among")
        headline, sentence = _stretch_noise(metric, segments, unit, p, units, among)
        verdict.update(headline=headline, sentence=sentence)
        few = headline == TOO_FEW_TO_TELL
        checks[0].update(
            label="More than chance",
            state=NOT_APPLICABLE if few else FAIL,
            text=sentence,
        )
        # The odds of a gap that passes by itself would read as a real one.
        chance = None if few or among else _chance(p)
        family = None if few else family
    elif noise and change.get("thin"):
        sentence = _too_thin(metric, bucket)
        verdict.update(headline=TOO_FEW_TO_TELL, sentence=sentence)
        checks[0].update(state=NOT_APPLICABLE, text=sentence)
        chance = family = None
    elif noise and change.get("wide"):
        sentence = _too_wide(metric, bucket)
        verdict["sentence"] = sentence
        checks[0].update(state=NOT_APPLICABLE, text=sentence)
    return {
        "family": family,
        "verdict": verdict,
        "cause_event_id": cause,
        "confidence": confidence,
        "confidence_capped_by": unchecked if confidence == LIKELY else [],
        "odds": chance,
        "replay_confirmed": False,
        "checks": checks,
        "sources": rows,
        "waterfall": waterfall,
    }
