"""Failing parts ("lobes"), behaviour regions and "Show me" links for the
conversation map (E33).

``map_read`` builds the map's clusters and points, then calls these three
functions:

- ``lobes_for`` finds, inside each group, a part that fails far more than the
  rest of the group (a "lobe"), or marks the whole group when the part is
  almost all of it. It tags each member point with ``lobe_id`` in place.
- ``regions_for`` names the region of each "What the AI did" group (C4).
- ``highlights`` picks at most three "Show me" links, in the SPEC §10 order.

Everything here is deterministic, reads no ClickHouse and calls no model; the
only database read is one ``Topic`` name lookup for parts defined by a group
in the paired lens.
"""

from __future__ import annotations

import math
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import cast

from tracer.services.topics.change_dimensions import LINKED_ID_KEYS

# ─── Constants ───────────────────────────────────────────────────────────────
THIS_WEEK = range(7, 14)
BAD = frozenset({"unresolved", "escalated"})
OUTCOMES = ("resolved", "partial", "escalated", "unresolved", "unclear")
OTHER = "other"
MIN_DOTS = 10
RATIO = 1.5
GAP = 0.15
Z_MIN = 2.5
MIN_SHARE = 0.05
# A part is the smaller side of its group: a value on more than half of it is
# the group's body, not a part pulled out of it (and only from WHOLE_SHARE up
# does it mark the whole group).
MAX_PART_SHARE = 0.5
WHOLE_SHARE = 0.9
WHOLE_LIFT = 2.0
MAX_LOBES = 2
# A part mostly inside a part already chosen adds nothing a reader can see:
# its dots are drawn as the first part's.
CONTAINED_MAX = 0.5
MAX_DISTINCT = 50
SKIP_KEYS = frozenset({"user_id", *LINKED_ID_KEYS})
SCATTER = 0.85
LINK_LENS = {"want": "short"}  # every other lens pairs with "want"
MIN_RADIUS = 0.4
EXTRA_ROWS = 4
EXTRA_LIFT = 1.3
EXTRA_SHARE = 0.15
# A value on (nearly) every dot of a part is worth a row even when the rest
# of the group carries it often too ("Prompt v2.4 100% here").
EXTRA_PURE = 0.9
EXTRA_PURE_GAP = 0.05
LIFT_CAP = 9.9
EPS = 1e-9

LENS_LABEL = {
    "want": "What users want",
    "short": "Where AI falls short",
    "feel": "How users feel",
    "did": "What the AI did",
}
KEY_LABEL = {
    "prompt_version": "Prompt",
    "service_version": "Version",
    "gen_ai.agent.version": "Agent",
    "tool_name": "Tool",
    "model": "Model",
    "provider": "Provider",
    "environment": "Environment",
}
# Values that say nothing was recorded, a text too long to name a value by,
# and a number or text that is an id or a time (``said_value``).
SAYS_NOTHING = frozenset(
    {"", "-", "n/a", "nil", "none", "not set", "null", OTHER, "undefined", "unknown"}
)
SAID_CHARS = 40
SAID_NUMBER = 1_000_000_000
_ID_LIKE = re.compile(r"[0-9a-fA-F-]{16,}|\d{10,}")

REGIONS = ("worked", "failed_quietly", "loops", "dead_ends", "hand_over")
BEHAVIOUR_ORDER = ("failed_quietly", "dead_ends", "loops", "hand_over")
MAX_HIGHLIGHTS = 3


# ─── Small helpers (module level so tests can patch them) ────────────────────
def _z(k1: int, n1: int, k2: int, n2: int) -> float:
    """Pooled two-proportion z of k1/n1 against k2/n2."""
    if not n1 or not n2:
        return 0.0
    p1 = k1 / n1
    p2 = k2 / n2
    pooled = (k1 + k2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return math.inf if p1 > p2 else 0.0
    return (p1 - p2) / se


def _unit_many(project) -> str:
    """The plural unit word: sessions, or calls (voice) / runs for traces."""
    from django.core.exceptions import ObjectDoesNotExist

    try:
        config = project.topic_config
    except (ObjectDoesNotExist, AttributeError):
        config = None
    unit = getattr(config, "unit", None) or "sessions"
    if unit == "traces":
        return "calls" if getattr(project, "source", "") == "simulator" else "runs"
    return "sessions"


def _topic_names(project, ids) -> dict[str, str]:
    """{topic id: name} for the ids that parse as UUIDs, in one query."""
    valid = []
    for raw in ids or []:
        try:
            valid.append(str(uuid.UUID(str(raw))))
        except (ValueError, TypeError, AttributeError):
            continue
    if not valid or project is None:
        return {}
    from tracer.models.topics import Topic

    manager = getattr(Topic, "no_workspace_objects", Topic.objects)
    rows = manager.filter(project=project, id__in=valid).values_list("id", "name")
    return {str(pk): name for pk, name in rows}


def _humanise(key: str) -> str:
    tail = str(key).rsplit(".", 1)[-1].replace("_", " ").strip()
    return tail[:1].upper() + tail[1:] if tail else str(key)


def _cap(value) -> str:
    text = str(value)
    return text[:1].upper() + text[1:]


def _key_label(key: str) -> str:
    key = str(key)
    if key in KEY_LABEL:
        return KEY_LABEL[key]
    if key.startswith("annotation."):
        return key[len("annotation.") :] or key
    if key.endswith("plan_tier"):
        return "Plan"
    if key.endswith("org_plan"):
        return "Org plan"
    return _humanise(key)


def _value_label(key: str, value) -> str:
    """How a value reads on a chip: 'Prompt v2.4', 'Agent 1.9', 'Business plan'."""
    key = str(key)
    if value is True:
        return _humanise(key)
    if key == "prompt_version":
        return f"Prompt {value}"
    if key == "service_version":
        return f"Version {value}"
    if key == "gen_ai.agent.version":
        return f"Agent {value}"
    if key == "tool_name":
        return f"Tool {value}"
    if key.endswith("plan_tier") or key.endswith("org_plan"):
        return f"{_cap(value)} plan"
    if key == "environment":
        return _cap(value)
    if key.startswith("annotation."):
        return f"{key[len('annotation.') :]}: {value}"
    return str(value)


def said_value(key: str, value, *, counts_turns: bool = False) -> str | None:
    """A value with its property in words, as it reads after a share: "63% in
    Spanish", "40% on gpt-4o", "71% Prompt v2.4", "55% with retries: 3", "20%
    with returning customer: no". A session's own turn number is the turn it
    ended on (``counts_turns``: numbered from 1). None where no plain words
    fit: nothing recorded ("", "unknown"), a long text, an id or a time."""
    key = str(key)
    label = _key_label(key)
    word = (label[:1].lower() + label[1:]).removeprefix("is ")
    if not any(letter.isalpha() for letter in word):
        return None
    tail = key.rsplit(".", 1)[-1]
    if isinstance(value, bool):
        return f"with {word}: {'yes' if value else 'no'}"
    if isinstance(value, int | float):
        if abs(value) >= SAID_NUMBER:
            return None
        number = int(value) if float(value).is_integer() else round(value, 2)
        if counts_turns and tail == "turn_number" and value >= 1:
            return f"ended after {'one turn' if number == 1 else f'{number} turns'}"
        return f"with {word}: {number}"
    text = " ".join(str(value).split())
    if text.casefold() in SAYS_NOTHING or len(text) > SAID_CHARS:
        return None
    if _ID_LIKE.fullmatch(text):
        return None
    if key == "environment":
        return f"in {text}"
    if not key.startswith("annotation.") and _value_label(key, text) != text:
        return _value_label(key, text)
    if tail == "model":
        return f"on {text}"
    # A name ("Spanish"), not a code ("es", "pt-BR").
    if tail == "language" and len(text) > 3 and text[:4].isalpha():
        return f"in {text}"
    if tail in ("country", "city"):
        return f"from {text}"
    text = {"true": "yes", "false": "no"}.get(text.casefold(), text)
    return f"with {word}: {text}"


def _part_name(key: str, value) -> str:
    """A failing part's name from the value its dots share. A value that
    already says what it is reads '<value> part' ('Prompt v2.4 part'); a
    release reads 'On Concierge 3.1', and a bare value carries its
    attribute's name ('Model claude-sonnet-5-5'), never 'claude-sonnet-5-5
    part'."""
    key = str(key)
    v_label = _value_label(key, value)
    if key == "service_version":
        return f"On {value}"
    if value is not True and v_label == str(value):
        return f"{_key_label(key)} {value}"
    return f"{v_label} part"


def _run_start(member_days: list[int], group_days: list[int]) -> int | None:
    """The first day a part's share of its group's dots reaches half its
    share this week, on that day and the next day with dots: the day the
    part began, not the day of its first stray dot. None without members."""
    if not member_days:
        return None
    members = Counter(member_days)
    groups = Counter(group_days)
    week_all = sum(groups[d] for d in THIS_WEEK)
    week_in = sum(members[d] for d in THIS_WEEK)
    if not week_all or not week_in:
        return min(member_days)
    bar = 0.5 * week_in / week_all
    days = sorted(groups)

    def reaches(day: int) -> bool:
        return members[day] / groups[day] >= bar

    for i, day in enumerate(days):
        if reaches(day) and (i + 1 >= len(days) or reaches(days[i + 1])):
            return day
    return min(member_days)


def _pct(x: float) -> str:
    """A share as a whole percent, rounded half up like the frontend."""
    return f"{int(math.floor(x * 100 + 0.5))}%"


def _day_label(iso) -> str | None:
    try:
        day = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return None
    return f"{day:%b} {day.day}"


def _r3(x: float) -> float:
    return round(float(x), 3)


def _sessions(point: dict) -> float:
    value = point.get("sessions")
    return float(value) if isinstance(value, int | float) and value > 0 else 1.0


def _is_bad(point: dict, handoff: bool = False) -> bool:
    """Whether a dot ended badly. In a group where a hand-over is the
    expected end ("Talk to a human"), an escalation is the group working."""
    outcome = point.get("outcome")
    if handoff:
        return outcome == "unresolved"
    return outcome in BAD


def _this_week(point: dict) -> bool:
    day = point.get("day")
    return isinstance(day, int) and day in THIS_WEEK


def _lift(share: float, rest: float) -> float:
    if rest <= 0:
        return LIFT_CAP
    return round(min(share / rest, LIFT_CAP), 1)


def _centre(points: list[dict]) -> list[float]:
    if not points:
        return [0.0, 0.0, 0.0]
    n = len(points)
    return [
        _r3(sum(float(p.get(axis) or 0.0) for p in points) / n)
        for axis in ("x", "y", "z")
    ]


def _p80(points: list[dict], centre: list[float]) -> float:
    """80th-percentile (nearest rank) xy distance of points from centre."""
    if not points:
        return 0.0
    gaps = sorted(
        math.hypot(
            float(p.get("x") or 0.0) - centre[0], float(p.get("y") or 0.0) - centre[1]
        )
        for p in points
    )
    rank = max(0, math.ceil(0.8 * len(gaps)) - 1)
    return gaps[rank]


# ─── Candidates ──────────────────────────────────────────────────────────────
def _attr_values(point: dict, banned: set[str]):
    """(key, value) pairs a point can define a part by: string values, and
    True for booleans. Numbers, user ids and many-valued keys are skipped."""
    attrs = point.get("attrs")
    if not isinstance(attrs, dict):
        return
    for key, value in attrs.items():
        if key in SKIP_KEYS or key in banned:
            continue
        if isinstance(value, bool):
            if value:
                yield key, True
        # A value that is itself a catch-all ("Other") names no part.
        elif isinstance(value, str) and value.strip().lower() not in ("", OTHER):
            yield key, value


def _candidates(point: dict, link_lens: str, banned: set[str]) -> list[tuple]:
    out = [("attr", key, value) for key, value in _attr_values(point, banned)]
    links = point.get("links")
    if isinstance(links, dict):
        linked = links.get(link_lens)
        if linked not in (None, "", OTHER):
            out.append(("link", link_lens, str(linked)))
    return out


def _banned_keys(cluster_points: dict) -> set[str]:
    """Attribute keys with more than MAX_DISTINCT values across the lens."""
    distinct: dict[str, set] = defaultdict(set)
    for points in cluster_points.values():
        for point in points or []:
            attrs = point.get("attrs")
            if not isinstance(attrs, dict):
                continue
            for key, value in attrs.items():
                distinct[key].add(str(value))
    return {key for key, values in distinct.items() if len(values) > MAX_DISTINCT}


def _cand_order(cand: tuple) -> tuple:
    source, key, value = cand
    return (str(key), str(value), source)


@dataclass
class _Found:
    cand: tuple
    whole: bool
    members: frozenset  # this-week indices into the cluster's point list
    share: float
    z: float
    score: float = 0.0
    rest_share: float = 0.0
    lift: float = 0.0
    # How many times more often the part fails than the rest of its group.
    fail_lift: float = 0.0


def _contained(a: frozenset, b: frozenset) -> float:
    """The share of the smaller set that is inside the other."""
    smaller = min(len(a), len(b))
    return len(a & b) / smaller if smaller else 0.0


# ─── lobes_for ───────────────────────────────────────────────────────────────
def lobes_for(
    project,
    lens: str,
    cluster_points: dict[str, list[dict]],
    *,
    days: list[str] | None = None,
    handoff: frozenset | set | None = None,
    earlier: dict[str, list[dict]] | None = None,
) -> dict[str, list[dict]]:
    """{cluster_id: [Lobe]}: the failing parts of each group.

    A part qualifies when it fails at least 1.5× and 15 points more than the
    rest of its group, with z ≥ 2.5 and at least 10 dots, and is at most half
    of the group (more is the group's body). A value carried by 90% or more
    of a group marks the whole group instead, when the group fails that much
    more than the rest of the lens and the value is at least twice as common
    there. Parts rank by how many times more often they fail than the rest
    of their group; a part mostly inside a better one is dropped. In the
    ``handoff`` groups (a hand-over is their expected end) only unresolved
    dots count as failing. Statistics use this week's dots (days 7–13);
    membership covers every dot received. Each member point gets
    ``lobe_id`` in place; an earlier lobe's id is never overwritten.
    ``earlier`` ({cluster_id: points}, the days before those received) only
    dates a part: its ``since_day`` is the first day over both that a dot of
    the group carried its value, so a part there from the start of the
    range has no "since" and one that began with a release has that day.
    """
    earlier = {str(cid): list(pts or []) for cid, pts in (earlier or {}).items()}
    cluster_points = {
        str(cid): list(points or []) for cid, points in (cluster_points or {}).items()
    }
    handoff = frozenset(str(cid) for cid in handoff or ())
    link_lens = LINK_LENS.get(lens, "want")
    banned = _banned_keys(cluster_points)

    # Lens-wide tallies over this week's dots.
    lens_dots = 0
    lens_bad = 0
    lens_sessions = 0.0
    lens_value_dots: Counter = Counter()
    # Summed session weights are floats; the Counter keeps its missing-key 0.
    lens_value_sessions = cast(dict[tuple, float], Counter())
    for cid, points in cluster_points.items():
        for point in points:
            if not _this_week(point):
                continue
            lens_dots += 1
            lens_bad += _is_bad(point, cid in handoff)
            weight = _sessions(point)
            lens_sessions += weight
            for cand in set(_candidates(point, link_lens, banned)):
                lens_value_dots[cand] += 1
                lens_value_sessions[cand] += weight

    chosen_by_cluster: dict[str, list[_Found]] = {}
    for cid in sorted(cluster_points):
        if cid == OTHER or cid.startswith("sug:"):
            continue
        points = cluster_points[cid]
        week = [i for i, p in enumerate(points) if _this_week(p)]
        n = len(week)
        if n < MIN_DOTS:
            continue
        expected = cid in handoff

        def bad(i: int, _points=points, _expected=expected) -> bool:
            return _is_bad(_points[i], _expected)

        c_bad = sum(bad(i) for i in week)
        members: dict[tuple, list[int]] = defaultdict(list)
        for i in week:
            for cand in set(_candidates(points[i], link_lens, banned)):
                members[cand].append(i)

        wholes: list[_Found] = []
        parts: list[_Found] = []
        for cand in sorted(members, key=_cand_order):
            idx = members[cand]
            s_n = len(idx)
            share = s_n / n
            if s_n < MIN_DOTS or share < MIN_SHARE:
                continue
            if share < WHOLE_SHARE:
                r_n = n - s_n
                if r_n < MIN_DOTS or share > MAX_PART_SHARE + EPS:
                    continue
                s_bad = sum(bad(i) for i in idx)
                r_bad = c_bad - s_bad
                bad_s = s_bad / s_n
                bad_r = r_bad / r_n
                if bad_s < RATIO * bad_r - EPS or bad_s - bad_r < GAP - EPS:
                    continue
                z = _z(s_bad, s_n, r_bad, r_n)
                if z < Z_MIN:
                    continue
                weight = sum(_sessions(points[i]) for i in idx)
                parts.append(
                    _Found(
                        cand=cand,
                        whole=False,
                        members=frozenset(idx),
                        share=share,
                        z=z,
                        score=weight * (bad_s - bad_r),
                        rest_share=0.0,
                        lift=LIFT_CAP,
                        fail_lift=_lift(bad_s, bad_r),
                    )
                )
            else:
                o_n = lens_dots - n
                if o_n < MIN_DOTS:
                    continue
                o_bad = lens_bad - c_bad
                bad_c = c_bad / n
                bad_o = o_bad / o_n
                if bad_c < RATIO * bad_o - EPS or bad_c - bad_o < GAP - EPS:
                    continue
                z = _z(c_bad, n, o_bad, o_n)
                if z < Z_MIN:
                    continue
                share_o = (lens_value_dots[cand] - s_n) / o_n
                lift = share / share_o if share_o > 0 else math.inf
                if lift < WHOLE_LIFT - EPS:
                    continue
                wholes.append(
                    _Found(
                        cand=cand,
                        whole=True,
                        members=frozenset(idx),
                        share=share,
                        z=z,
                        rest_share=share_o,
                        lift=_lift(share, share_o),
                    )
                )

        chosen: list[_Found] = []
        if wholes:
            wholes.sort(key=lambda f: (-f.share, -f.z, *_cand_order(f.cand)))
            chosen.append(wholes[0])
        # The part that fails most against the rest of its group leads; a
        # bigger part breaks a tie.
        parts.sort(key=lambda f: (-f.fail_lift, -f.score, *_cand_order(f.cand)))
        for part in parts:
            if len(chosen) >= MAX_LOBES:
                break
            if any(
                not other.whole
                and _contained(other.members, part.members) >= CONTAINED_MAX - EPS
                for other in chosen
            ):
                continue
            chosen.append(part)
        if chosen:
            chosen_by_cluster[cid] = chosen

    if not chosen_by_cluster:
        return {}

    link_ids = {
        found.cand[2]
        for chosen in chosen_by_cluster.values()
        for found in chosen
        if found.cand[0] == "link"
    }
    names = _topic_names(project, sorted(link_ids)) if link_ids else {}
    unit_many: list[str] = []  # read lazily: only whole attribute lobes need it

    def many() -> str:
        if not unit_many:
            unit_many.append(_unit_many(project))
        return unit_many[0]

    result: dict[str, list[dict]] = {}
    for cid in sorted(chosen_by_cluster):
        points = cluster_points[cid]
        week = [i for i, p in enumerate(points) if _this_week(p)]
        week_points = [points[i] for i in week]
        cluster_centre = _centre(week_points)
        spread = _p80(week_points, cluster_centre)
        lobes = []
        for rank, found in enumerate(chosen_by_cluster[cid]):
            lobe_id = f"{cid}:fail" if rank == 0 else f"{cid}:fail{rank + 1}"
            lobes.append(
                _lobe(
                    lobe_id,
                    found,
                    points,
                    week,
                    cluster_centre,
                    spread,
                    link_lens=link_lens,
                    banned=banned,
                    names=names,
                    many=many,
                    days=days,
                    lens_dots=lens_dots,
                    lens_sessions=lens_sessions,
                    lens_value_dots=lens_value_dots,
                    lens_value_sessions=lens_value_sessions,
                    handoff=cid in handoff,
                    before=earlier.get(cid),
                )
            )
        result[cid] = lobes
    return result


def _lobe(
    lobe_id: str,
    found: _Found,
    points: list[dict],
    week: list[int],
    cluster_centre: list[float],
    spread: float,
    *,
    link_lens: str,
    banned: set[str],
    names: dict[str, str],
    many,
    days,
    lens_dots: int,
    lens_sessions: float,
    lens_value_dots: Counter,
    lens_value_sessions: dict[tuple, float],
    handoff: bool = False,
    before: list[dict] | None = None,
) -> dict:
    source, key, value = found.cand

    # Membership: every received dot of the group that carries the value.
    unit_ids = []
    member_days = []
    # Each member's own date by the map's day it falls in, to date the part.
    member_dates: dict[int, list[str]] = {}
    for point in points:
        if found.cand not in _candidates(point, link_lens, banned):
            continue
        day = point.get("day")
        if isinstance(day, int):
            member_days.append(day)
            if point.get("date"):
                member_dates.setdefault(day, []).append(str(point["date"]))
        if not point.get("lobe_id"):
            point["lobe_id"] = lobe_id
            if point.get("id") is not None:
                unit_ids.append(str(point["id"]))

    here = [points[i] for i in sorted(found.members)]
    weight = sum(_sessions(p) for p in here)
    mix = dict.fromkeys(OUTCOMES, 0.0)
    for point in here:
        outcome = point.get("outcome")
        mix[outcome if outcome in mix else "unclear"] += _sessions(point)
    failing = mix["unresolved"] + (0.0 if handoff else mix["escalated"])
    bad_share = failing / weight if weight else 0.0

    if found.whole:
        centroid = list(cluster_centre)
        radius = max(MIN_RADIUS, spread)
        scattered = False
    else:
        centroid = _centre(here)
        radius = max(MIN_RADIUS, _p80(here, centroid))
        scattered = radius >= SCATTER * spread

    if source == "link":
        v_label = names.get(value) or "Linked group"
        label = LENS_LABEL.get(key, _humanise(key))
        name = names.get(value) or "Failing part"
    else:
        v_label = _value_label(key, value)
        label = _key_label(key)
        name = f"{v_label} {many()}" if found.whole else _part_name(key, value)

    overall = lens_value_sessions[found.cand] / lens_sessions if lens_sessions else 0.0
    first = {
        "key": key,
        "label": label,
        "v": value,
        "v_label": v_label,
        "share": _r3(found.share if found.whole else 1.0),
        "rest": _r3(found.rest_share),
        "lift": found.lift,
        "overall": _r3(overall),
    }
    extra = _extra_rows(found, points, week, banned, lens_dots, lens_value_dots)
    top_attrs = [first, *extra]

    group_days: list[int] = [p["day"] for p in points if isinstance(p.get("day"), int)]
    since_day = min(member_days) if member_days else None
    if before:
        # The days before those received date the part, and nothing else:
        # from the first day its share of the group's dots reaches half its
        # share this week, two days running, so a stray early dot never
        # dates it. A part as old as the range has no since_day at all.
        early = [p for p in before if isinstance(p.get("day"), int)]
        group_days += [p["day"] for p in early]
        early_in = [p for p in early if found.cand in _candidates(p, link_lens, banned)]
        early_members = [p["day"] for p in early_in]
        for p in early_in:
            if p.get("date"):
                member_dates.setdefault(p["day"], []).append(str(p["date"]))
        since_day = _run_start(member_days + early_members, group_days)
        if since_day is not None and group_days and since_day <= min(group_days):
            since_day = None
    # "since" only when the part started after the first day this group's
    # dots were received for, so a caller that sends one week never makes
    # every part look new.
    first_day = min(group_days) if group_days else 0
    fact = f"{v_label} {_pct(first['share'])} here vs {_pct(overall)} overall"
    # A part named after a group of the paired lens already says what it is:
    # its fact is the attribute its dots carry most ("Prompt v2.4 100% here
    # vs 86% overall"), when one stands out.
    lead = _purest(extra) if source == "link" else None
    if lead is not None:
        cand = ("attr", lead["key"], lead["v"])
        lead_overall = (
            lens_value_sessions[cand] / lens_sessions if lens_sessions else 0.0
        )
        lead["overall"] = _r3(lead_overall)
        fact = (
            f"{lead['v_label']} {_pct(lead['share'])} here vs "
            f"{_pct(lead_overall)} overall"
        )
    bits = [fact, f"{_pct(bad_share)} failed"]
    # The map's day runs from the hour its read ends on, so the day a part
    # began on can hold the evening before: the part is dated by its first
    # unit's own date that day (Refund's v2.4 part, released at 23:59 on
    # Dec 12, began on Dec 13, though its first day is named Dec 14).
    since_date = None
    if since_day is not None and member_dates.get(since_day):
        since_date = min(member_dates[since_day])[:10]
    if (
        days
        and since_day is not None
        and since_day > first_day
        and since_day < len(days)
    ):
        label_day = _day_label(since_date or days[since_day])
        if label_day:
            bits.append(f"since {label_day}")

    return {
        "id": lobe_id,
        "name": name,
        "centroid": centroid,
        "radius": _r3(radius),
        "size": int(round(weight)),
        "dots": len(here),
        "outcome_mix": {bucket: int(round(mix[bucket])) for bucket in OUTCOMES},
        "top_attrs": top_attrs,
        "since_day": since_day,
        "since_date": since_date,
        "why": " · ".join(bits),
        "whole": found.whole,
        "whole_share": _r3(found.share) if found.whole else None,
        "scattered": scattered,
        "rule": {"source": source, "key": key, "v": value},
        # Read and removed by map_read, which tags points by id.
        "unit_ids": unit_ids,
    }


def _extra_rows(
    found: _Found,
    points: list[dict],
    week: list[int],
    banned: set[str],
    lens_dots: int,
    lens_value_dots: Counter,
) -> list[dict]:
    """Up to four more attribute values that are over-represented in the
    lobe: against the rest of the group for a part, and against the rest of
    the lens for a whole group."""
    here = sorted(found.members)
    if not here:
        return []
    here_counts: Counter = Counter()
    for i in here:
        for key, value in set(_attr_values(points[i], banned)):
            here_counts[(key, value)] += 1
    rest_idx = [i for i in week if i not in found.members]
    rest_counts: Counter = Counter()
    for i in rest_idx:
        for key, value in set(_attr_values(points[i], banned)):
            rest_counts[(key, value)] += 1
    if found.whole:
        cluster_counts: Counter = Counter()
        for i in week:
            for key, value in set(_attr_values(points[i], banned)):
                cluster_counts[(key, value)] += 1
        rest_n = lens_dots - len(week)
    else:
        rest_n = len(rest_idx)

    rows = []
    for (key, value), count in here_counts.items():
        if ("attr", key, value) == found.cand:
            continue
        share = count / len(here)
        if found.whole:
            outside = (
                lens_value_dots[("attr", key, value)] - cluster_counts[(key, value)]
            )
            rest = outside / rest_n if rest_n > 0 else 0.0
        else:
            rest = rest_counts[(key, value)] / rest_n if rest_n > 0 else 0.0
        lift = _lift(share, rest)
        pure = share >= EXTRA_PURE - EPS and share - rest >= EXTRA_PURE_GAP - EPS
        if share < EXTRA_SHARE - EPS or (lift < EXTRA_LIFT - EPS and not pure):
            continue
        rows.append(
            {
                "key": key,
                "label": _key_label(key),
                "v": value,
                "v_label": _value_label(key, value),
                "share": _r3(share),
                "rest": _r3(rest),
                "lift": lift,
            }
        )
    rows.sort(key=lambda r: (-r["lift"], -r["share"], str(r["key"]), str(r["v"])))
    kept = rows[:EXTRA_ROWS]
    # The value on most of the part keeps its row, so it can lead its fact.
    purest = _purest(rows)
    if purest is not None and purest not in kept:
        kept[-1] = purest
    return kept


def _purest(rows: list[dict]) -> dict | None:
    """The row on the largest share of the part, when it is on nearly all of
    it (ties: the higher lift, then key and value); None otherwise."""
    pure = [r for r in rows if r["share"] >= EXTRA_PURE - EPS]
    if not pure:
        return None
    return min(
        pure, key=lambda r: (-r["share"], -r["lift"], str(r["key"]), str(r["v"]))
    )


# ─── regions_for ─────────────────────────────────────────────────────────────
def regions_for(clusters: list[dict]) -> dict[str, str]:
    """cluster_id → region for "What the AI did" groups. A group whose
    behaviour was given a region when it was named (the private ``_region``
    map_read adds) keeps it. Otherwise the first rule wins: it said done when
    it wasn't (failed_quietly), a hand-over, a loop (re-asked or corrected),
    a dead end (left midway or no tool), a quiet failure by outcome, mostly
    unresolved (dead_ends), then worked. Reads the private per-cluster keys
    map_read adds (_signals, _silent_share, _failure_share, _no_tool_share);
    missing keys count as 0. Groups that match no rule, and Other, are left
    out."""
    out: dict[str, str] = {}
    for cluster in clusters or []:
        if not isinstance(cluster, dict) or cluster.get("kind") == "other":
            continue
        cid = cluster.get("id")
        if cid is None or str(cid) == OTHER:
            continue
        declared = cluster.get("_region")
        if declared in REGIONS:
            out[str(cid)] = str(declared)
            continue
        n = cluster.get("size") or 0
        mix = cluster.get("outcome_mix") or {}

        def rate(bucket: str, _mix=mix, _n=n) -> float:
            return (_mix.get(bucket) or 0) / _n if _n else 0.0

        unresolved = rate("unresolved")
        esc = rate("escalated")
        bad = unresolved + esc
        ok = rate("resolved") + 0.5 * rate("partial")
        sig = cluster.get("_signals") or {}
        silent = cluster.get("_silent_share") or 0.0
        fail = cluster.get("_failure_share") or 0.0
        notool = cluster.get("_no_tool_share") or 0.0

        if silent >= 0.3:
            region = "failed_quietly"
        elif esc >= 0.4 or (sig.get("asked_human") or 0) >= 0.4:
            region = "hand_over"
        elif (sig.get("reasked") or 0) >= 0.3 or (sig.get("corrected") or 0) >= 0.3:
            region = "loops"
        elif (sig.get("left_mid") or 0) >= 0.3 or notool >= 0.3:
            region = "dead_ends"
        elif fail >= 0.3 and unresolved >= 0.3 and esc < 0.2:
            region = "failed_quietly"
        elif unresolved >= 0.5:
            region = "dead_ends"
        elif ok >= 0.6 and bad < 0.2:
            region = "worked"
        else:
            continue
        out[str(cid)] = region
    return out


# ─── highlights ──────────────────────────────────────────────────────────────
def _usable(cluster: dict) -> bool:
    flags = cluster.get("flags") or {}
    return (
        cluster.get("kind") != "other"
        and str(cluster.get("id")) != OTHER
        and not cluster.get("merged_into")
        and not flags.get("merged")
        and not flags.get("hidden")
    )


def _size(cluster: dict) -> int:
    return int(cluster.get("size") or 0)


def _unresolved_share(cluster: dict) -> float:
    size = _size(cluster)
    return (
        ((cluster.get("outcome_mix") or {}).get("unresolved") or 0) / size
        if size
        else 0.0
    )


def _with_since(text: str, since) -> str:
    return f"{text} · since {since}" if since else text


def highlights(model: dict) -> list[dict]:
    """At most three "Show me" links for the map, one per group:
    ``[{id, kind, label, cluster_id, lobe_id, text}]``. The order follows
    SPEC §10: on What users want (and custom lenses) the failing part, a new
    topic, a suggested group, then a group that mostly ends unresolved; on
    Where it falls short the failing part then that group; on How it feels
    the frustrated link then the failing part; on What the AI did the
    largest group of each failing region."""
    model = model or {}
    meta = model.get("meta") or {}
    lens = meta.get("lens") or "want"
    unit = (meta.get("unit_label") or {}).get("many") or "sessions"
    clusters = [
        c for c in model.get("clusters") or [] if isinstance(c, dict) and _usable(c)
    ]
    out: list[dict] = []
    used: set[str] = set()

    def add(item: dict | None) -> None:
        if item is None or item["cluster_id"] in used or len(out) >= MAX_HIGHLIGHTS:
            return
        used.add(item["cluster_id"])
        out.append(item)

    def lobe_item() -> dict | None:
        best = None
        for cluster in clusters:
            if str(cluster.get("id")) in used:
                continue
            # A hand-over is how a "Talk to a human" group should end.
            handoff = bool((cluster.get("flags") or {}).get("handoff_expected"))
            for lobe in cluster.get("lobes") or []:
                mix = lobe.get("outcome_mix") or {}
                failing = (mix.get("unresolved") or 0) + (
                    0 if handoff else (mix.get("escalated") or 0)
                )
                rank = (-failing, str(cluster.get("id")), str(lobe.get("id")))
                if best is None or rank < best[0]:
                    best = (rank, cluster, lobe)
        if best is None:
            return None
        _, cluster, lobe = best
        if lens == "want":
            label = f"{cluster.get('name')}: failing part"
        else:
            label = f"{cluster.get('short_name') or cluster.get('name')}: {lobe.get('name')}"
        text = f"{int(lobe.get('size') or 0):,} {unit}"
        if lobe.get("why"):
            text = f"{text} · {lobe['why']}"
        return {
            "id": f"h-{lobe.get('id')}",
            "kind": "lobe",
            "label": label,
            "cluster_id": str(cluster.get("id")),
            "lobe_id": str(lobe.get("id")),
            "text": text,
        }

    def largest(pred) -> dict | None:
        pool = [c for c in clusters if str(c.get("id")) not in used and pred(c)]
        pool.sort(key=lambda c: (-_size(c), str(c.get("id"))))
        return pool[0] if pool else None

    def new_item() -> dict | None:
        cluster = largest(
            lambda c: c.get("kind") == "topic" and (c.get("flags") or {}).get("new")
        )
        if cluster is None:
            return None
        return {
            "id": f"h-new-{cluster['id']}",
            "kind": "new",
            "label": f"New: {cluster.get('name')}",
            "cluster_id": str(cluster["id"]),
            "lobe_id": None,
            "text": _with_since(f"{_size(cluster):,} {unit}", cluster.get("since")),
        }

    def emerging_item() -> dict | None:
        cluster = largest(lambda c: c.get("kind") == "emerging")
        if cluster is None:
            return None
        return {
            "id": f"h-em-{cluster['id']}",
            "kind": "emerging",
            "label": f"Suggested: {cluster.get('name')}",
            "cluster_id": str(cluster["id"]),
            "lobe_id": None,
            "text": _with_since(f"{_size(cluster):,} {unit}", cluster.get("since")),
        }

    def bad_item() -> dict | None:
        pool = [
            c
            for c in clusters
            if str(c.get("id")) not in used
            and c.get("kind") == "topic"
            and (c.get("share") or 0) >= 0.01
            and _unresolved_share(c) >= 0.4
        ]
        if not pool:
            return None
        pool.sort(
            key=lambda c: (
                not (c.get("flags") or {}).get("no_tool"),
                -_unresolved_share(c),
                -_size(c),
                str(c.get("id")),
            )
        )
        cluster = pool[0]
        return {
            "id": f"h-bad-{cluster['id']}",
            "kind": "island-bad",
            "label": str(cluster.get("name")),
            "cluster_id": str(cluster["id"]),
            "lobe_id": None,
            "text": f"{_pct(_unresolved_share(cluster))} unresolved",
        }

    def behaviour_item(region: str) -> dict | None:
        cluster = largest(lambda c: c.get("region") == region)
        if cluster is None:
            return None
        text = f"{_size(cluster):,} {unit}"
        links = cluster.get("links") or []
        if links:
            text = f"{text} · {_pct(links[0].get('share') or 0)} {links[0].get('name')}"
        lobes = cluster.get("lobes") or []
        return {
            "id": f"h-beh-{cluster['id']}",
            "kind": "behaviour",
            "label": str(cluster.get("short_name") or cluster.get("name")),
            "cluster_id": str(cluster["id"]),
            "lobe_id": str(lobes[0]["id"]) if lobes and lobes[0].get("id") else None,
            "text": text,
        }

    def feel_item() -> dict | None:
        for cluster in sorted(clusters, key=lambda c: (-_size(c), str(c.get("id")))):
            name = str(cluster.get("name") or "").strip().lower()
            links = cluster.get("links") or []
            if name == "frustrated" and links and str(cluster.get("id")) not in used:
                top = links[0]
                return {
                    "id": "h-feel",
                    "kind": "behaviour",
                    "label": f"Frustrated: {top.get('name')}",
                    "cluster_id": str(cluster["id"]),
                    "lobe_id": None,
                    "text": f"{_pct(top.get('share') or 0)} of frustrated",
                }
        return None

    if lens == "short":
        add(lobe_item())
        add(bad_item())
    elif lens == "feel":
        add(feel_item())
        add(lobe_item())
    elif lens == "did":
        for region in BEHAVIOUR_ORDER:
            add(behaviour_item(region))
    else:
        add(lobe_item())
        add(new_item())
        add(emerging_item())
        if len(out) < MAX_HIGHLIGHTS:
            add(bad_item())
    return out[:MAX_HIGHLIGHTS]
