"""What one group, failing part or lasso selection on the conversation map
means (E34, POST /tracer/topics/map/explain/).

``explain`` reads the lens's map model (E33, through ``map_read``) and
describes one target in the E34 shape of the buildout contract:

- what sets it apart: contrastive words and phrases from the dot summaries;
- what stands out: attribute values over-represented in it, or that fail
  more often inside it;
- typical members and edge cases, each edge case with a short reason;
- the nearest groups and how they differ;
- links to the paired grouping (What users want and What the AI did);
- the actions its panel offers.

It is deterministic and calls no model: every sort ends on an id, so the
same model and target always give the same answer. The panel always reads
the 14 days ending now (the map's default window).
"""

from __future__ import annotations

import math
import re
import uuid
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any, cast

from django.utils import timezone

OTHER = "other"
# The groupings: a failing part named after a group of one is not an
# attribute.
LENS_KEYS = frozenset({"want", "short", "feel", "did"})
OUTCOMES = ("resolved", "partial", "escalated", "unresolved", "unclear")
BAD = frozenset({"unresolved", "escalated"})
BAD_LABEL = "Unresolved or Escalated"
OUTCOME_LABEL = {
    "resolved": "Resolved",
    "partial": "Partly",
    "escalated": "Escalated",
    "unresolved": "Unresolved",
    "unclear": "Unclear",
}
REGION_LABEL = {
    "worked": "Worked",
    "failed_quietly": "Failed quietly",
    "loops": "Loops",
    "dead_ends": "Dead ends",
    "hand_over": "Hand-over",
}
SYSTEM_LABELS = {
    "model": "Model",
    "provider": "Provider",
    "prompt_version": "Prompt version",
    "service_version": "Service version",
    "environment": "Environment",
    "user_id": "User",
    "tool_name": "Tool",
}
ANNOTATION_PREFIX = "annotation."
# Groups with no topic page of their own.
NOT_A_TOPIC_PAGE = ("behaviour", "emerging", "other")
DEFAULT_UNIT_LABEL = {"one": "session", "many": "sessions"}
WINDOWS = ("this", "last", "both")
DAYS = 14
WEEK = 7
MAX_POINTS = 6000
DEFAULT_THIS = (7, 13)
DEFAULT_LAST = (0, 6)

# Keywords (map.js:395-442, API-v9.md:569, :599).
KEYWORDS_K = 5
NEIGHBOUR_KEYWORDS_K = 2
MIN_DF = 2
MIN_DF_SHARE = 0.1
LENS_COMMON_MAX = 0.2
LIFT_MIN = 1.4
LIFT_PAD = 0.02
SMOOTH = 0.01
BIGRAM_BOOST = 1.15
NO_REST_LIFT = 99.0
NEAREST = 3
COMPARE_MIN_DOTS = 20

# What stands out (API-v9.md:535-537, :570).
STANDS_OUT_MAX = 4
MORE_SHARE = 0.15
MORE_LIFT = 1.3
MORE_Z = 3.0
REST_FLOOR = 0.02
# A selection's value must be this much more common than in the rest.
SELECTION_GAP = 0.05
FAILS_RATIO = 1.5
FAILS_POINTS = 0.15
FAILS_Z = 2.5
FAILS_MIN_DOTS = 10

# Typical and edge cases (API-v9.md:600-606).
TYPICAL_N = 3
EDGE_N = 2
QUOTES_N = 2
SUMMARY_KEY_CHARS = 48
DEPTH_WEIGHT = 0.6
WANT_TYPICAL_SHARE = 0.25
WANT_TYPICAL_MAX = 2
WANT_LEAD = 2.0
WANT_MINOR = 0.12
STORY_SHARE = 0.9
RARE_OUTCOME = 0.2
# The edge-case reason when nothing more telling holds.
FAR_REASON = "Far from the centre"

WHOLE_SHARE = 0.9
DEFINITION_CHARS = 80
LINKS_TOP = 3
SPLIT_TOP = 3
MOSTLY = 0.5
# A selection's name may say a phrase it holds ("…: next week"), or how it
# ends ("…: escalated"), when that is at least this much more of it than of
# the rest of its group.
PART_OUTCOME_LEAD = 0.2
CHANGE_FLAT = 0.005
MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

# The prototype's stop words (map.js:396), verbatim.
STOP = frozenset(
    """a an and or the to of for in on at by with from into onto about after
    before over under again then than but not no yes so as is was were be been
    being it its it's this that these those they them their there here he she
    his her him we our you your i me my mine one two three all any some more
    most less only just still also very really when where what which who whom
    how why while if else do did does done doing can could would should will
    shall may might must have has had having get got gets getting go went goes
    come came user users customer customers caller callers developer agent
    agents assistant ai bot asked asks ask said says say told tell wanted wants
    want need needs needed session sessions run runs call calls chat message
    messages reply replied replies answer answered answers back out up down off
    same other another each every both own new old way thing things time times
    day days week help helped please thanks thank okay ok sure via per like got
    let lets put set make made took take""".split()
)

_NON_WORD = re.compile(r"[^\w]+")
_DIGIT = re.compile(r"\d")
_SENTENCE = re.compile(r"^.*?[.!?](?=\s|$)")
_DROP_APOSTROPHES = str.maketrans("", "", "’'")


class TargetGone(Exception):
    """The group, failing part or dots asked about are not on the map now."""


class MapUnavailable(Exception):
    """The lens has no map to explain yet."""


# ─── Small helpers ───────────────────────────────────────────────────────────
def _half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def pct(value) -> str:
    """0.31 → "31%" (rounded half up, as the browser rounds)."""
    return f"{_half_up((float(value or 0)) * 100)}%"


def day_label(iso) -> str:
    """A day as people read it: 2026-11-24 → Nov 24 (empty when unreadable)."""
    text = str(iso or "")
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return ""
    month, day = int(match.group(2)), int(match.group(3))
    if not 1 <= month <= 12:
        return ""
    return f"{MONTHS[month - 1]} {day}"


def attr_label(key: str | None) -> str:
    """The name a person reads for an attribute key."""
    key = str(key or "")
    if key in SYSTEM_LABELS:
        return SYSTEM_LABELS[key]
    if key.startswith(ANNOTATION_PREFIX):
        return key[len(ANNOTATION_PREFIX) :] or key
    last = key.rsplit(".", 1)[-1].replace("_", " ").strip()
    return (last[:1].upper() + last[1:]) if last else key


def value_key(value) -> str:
    """One string per attribute value, spelled as the browser spells it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def value_label(value) -> str:
    if value is True:
        return "Yes"
    if value is False:
        return "No"
    return str(value)


def definition_line(text, max_chars: int = DEFINITION_CHARS) -> str:
    """The first sentence of ``text`` without its full stop, at most
    ``max_chars`` characters, cut on a word with "…"."""
    whole = " ".join(str(text or "").split())
    if not whole:
        return ""
    match = _SENTENCE.match(whole)
    sentence = (match.group(0) if match else whole).rstrip(".").rstrip()
    if len(sentence) <= max_chars:
        return sentence
    cut = sentence[: max_chars - 1]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return f"{cut.rstrip(' ,;:·-')}…"


def _lower_first(name: str) -> str:
    return name[:1].lower() + name[1:] if name else name


def _phrase_name(words: list[dict]) -> str | None:
    """A name from what a set of dots says most: its first phrase (or word),
    capitalised ("Price match")."""
    if not words:
        return None
    term = str(words[0].get("term") or "").strip()
    return term[:1].upper() + term[1:] if term else None


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _weight(point: dict) -> float:
    try:
        value = float(point.get("sessions") or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 else 1.0


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _xyz(values) -> tuple[float, float, float]:
    items = list(values or [])[:3]
    items += [0.0] * (3 - len(items))
    return _num(items[0]), _num(items[1]), _num(items[2])


def _mean_centre(points: list[dict]) -> tuple[float, float, float]:
    if not points:
        return 0.0, 0.0, 0.0
    n = len(points)
    return (
        sum(_num(p.get("x")) for p in points) / n,
        sum(_num(p.get("y")) for p in points) / n,
        sum(_num(p.get("z")) for p in points) / n,
    )


def _mix_of(points: list[dict]) -> tuple[dict, float]:
    mix = dict.fromkeys(OUTCOMES, 0.0)
    total = 0.0
    for point in points:
        weight = _weight(point)
        total += weight
        outcome = point.get("outcome")
        mix[outcome if outcome in mix else "unclear"] += weight
    return mix, total


def _rounded(mix: dict) -> dict:
    return {key: _half_up(_num(mix.get(key))) for key in OUTCOMES}


def _full_mix(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {key: int(_num(raw.get(key))) for key in OUTCOMES}


def _bad_share(mix: dict) -> float:
    total = sum(_num(mix.get(key)) for key in OUTCOMES)
    if total <= 0:
        return 0.0
    return round((_num(mix.get("unresolved")) + _num(mix.get("escalated"))) / total, 4)


def _share_of(mix: dict, key: str) -> float:
    total = sum(_num(mix.get(k)) for k in OUTCOMES)
    return _num(mix.get(key)) / total if total > 0 else 0.0


def _z(k1: float, n1: float, k2: float, n2: float) -> float:
    """Two-proportion z of k1/n1 against k2/n2 (0 when either is empty)."""
    if n1 <= 0 or n2 <= 0:
        return 0.0
    pooled = (k1 + k2) / (n1 + n2)
    variance = pooled * (1 - pooled) * (1 / n1 + 1 / n2)
    if variance <= 0:
        return 0.0
    return (k1 / n1 - k2 / n2) / math.sqrt(variance)


# ─── Keywords ────────────────────────────────────────────────────────────────
def tokens(text) -> list[str | None]:
    """Lower-case words of ``text``; a short word, one with a digit or a stop
    word becomes a gap (None), so phrases never span it."""
    words = _NON_WORD.split(str(text or "").lower().translate(_DROP_APOSTROPHES))
    return [
        None if len(word) < 3 or _DIGIT.search(word) or word in STOP else word
        for word in words
    ]


def terms_of(text) -> frozenset[str]:
    """The words of ``text`` plus the two-word phrases of adjacent words."""
    found = set()
    words = tokens(text)
    for index, word in enumerate(words):
        if not word:
            continue
        found.add(word)
        following = words[index + 1] if index + 1 < len(words) else None
        if following:
            found.add(f"{word} {following}")
    return frozenset(found)


def _summary_terms(point: dict) -> frozenset[str]:
    return terms_of(point.get("summary"))


def keywords(
    in_pts: list[dict],
    out_pts: list[dict],
    exclude,
    k: int = KEYWORDS_K,
    *,
    lens_df: Counter | None = None,
    lens_n: int = 0,
    terms=None,
) -> list[dict]:
    """Words and phrases common in ``in_pts``' summaries and rare in
    ``out_pts``': ``[{term, here, rest, lift}]``, best first.

    A term is kept when at least max(2, 10%) of the set holds it, no word of
    it is a word of ``exclude`` (the group's name), at most 20% of the lens's
    other dots hold it (``lens_df`` counts every in-window dot of the lens),
    and ``here ≥ 1.4 × rest + 0.02``. Ranked by log-odds lift × coverage, a
    phrase counting 1.15×; a word already shown, or a phrase of words already
    shown, is skipped."""
    if not in_pts:
        return []
    terms = terms or _summary_terms
    banned = {word for name in (exclude or ()) for word in tokens(name) if word}
    df_in: Counter = Counter()
    for point in in_pts:
        df_in.update(terms(point))
    df_out: Counter = Counter()
    for point in out_pts:
        df_out.update(terms(point))
    n_in = len(in_pts)
    n_out = max(1, len(out_pts))
    min_df = max(MIN_DF, math.ceil(MIN_DF_SHARE * n_in))
    n_outside = (lens_n - n_in) if lens_df is not None else 0
    candidates = []
    for term, df in df_in.items():
        if df < min_df:
            continue
        parts = term.split(" ")
        if any(part in banned for part in parts):
            continue
        if n_outside > 0 and lens_df is not None:
            outside = max(0, lens_df.get(term, 0) - df)
            if outside / n_outside > LENS_COMMON_MAX:
                continue
        here = df / n_in
        rest = df_out.get(term, 0) / n_out
        if here < LIFT_MIN * rest + LIFT_PAD:
            continue
        score = math.log((here + SMOOTH) / (rest + SMOOTH)) * math.sqrt(here)
        if len(parts) > 1:
            score *= BIGRAM_BOOST
        candidates.append((score, term, here, rest))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    used: set[str] = set()
    found: list[dict] = []
    for _, term, here, rest in candidates:
        if len(found) >= k:
            break
        parts = term.split(" ")
        if len(parts) == 1 and term in used:
            continue
        if len(parts) > 1 and all(part in used for part in parts):
            continue
        found.append(
            {
                "term": term,
                "here": round(here, 4),
                "rest": round(rest, 4),
                "lift": round(here / rest, 4) if rest else NO_REST_LIFT,
            }
        )
        used.update(parts)
    return found


def top_term(in_pts: list[dict], out_pts: list[dict], exclude, *, terms=None):
    """The word or phrase most common in ``in_pts``' summaries against
    ``out_pts``', with no floor on its lift: what a neighbour's row says
    when no term clears ``keywords``' bar, so every row has one. Held by at
    least MIN_DF of ``in_pts``, no word of ``exclude``; ranked by how much
    more of ``in_pts`` holds it, then by how many. None when no term is held
    that often."""
    terms = terms or _summary_terms
    banned = {word for name in (exclude or ()) for word in tokens(name) if word}
    df_in: Counter = Counter()
    for point in in_pts:
        df_in.update(terms(point))
    df_out: Counter = Counter()
    for point in out_pts:
        df_out.update(terms(point))
    n_in = max(1, len(in_pts))
    n_out = max(1, len(out_pts))
    ranked = sorted(
        (
            (df / n_in - df_out.get(term, 0) / n_out, df, term)
            for term, df in df_in.items()
            if df >= MIN_DF and not any(part in banned for part in term.split(" "))
        ),
        key=lambda item: (-item[0], -item[1], item[2]),
    )
    return ranked[0][2] if ranked else None


# ─── The model ───────────────────────────────────────────────────────────────
def _load_model(project, lens: str) -> dict:
    """The lens's map for the 14 days ending at the next whole hour, as the
    hub reads it, so a panel reads the map the page already built instead of
    building its own. Tests replace this function."""
    from tracer.services.topics.map_read import map_model

    now = timezone.now()
    end = now.replace(minute=0, second=0, microsecond=0)
    if end < now:
        end += timedelta(hours=1)
    return map_model(
        project,
        lens,
        window=(end - timedelta(days=WEEK), end),
        unit_ids=None,
        topic_id=None,
        max_points=MAX_POINTS,
        compare=False,
    )


def _span(meta: dict, window: str, day_count: int) -> tuple[int, int]:
    if window == "both":
        return 0, max(0, day_count - 1)
    weeks = meta.get("window") or {}
    fallback = DEFAULT_LAST if window == "last" else DEFAULT_THIS
    value = weeks.get(window) if isinstance(weeks, dict) else None
    if isinstance(value, list | tuple) and len(value) == 2:
        try:
            return int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return fallback
    return fallback


def _day_of(point: dict) -> int | None:
    day = point.get("day")
    if isinstance(day, bool) or not isinstance(day, int | float):
        return None
    return int(day)


class _Context:
    """One explain call: the model's in-window dots, its clusters and the
    lookups the sections share (each read at most once)."""

    def __init__(self, project, lens: str, model: dict, window: str):
        self.project = project
        self.lens = lens
        self.window = window
        self.meta = model.get("meta") or {}
        self.days = list(self.meta.get("days") or [])
        self.span = _span(self.meta, window, len(self.days) or DAYS)
        self.clusters = sorted(
            (
                c
                for c in model.get("clusters") or []
                if isinstance(c, dict) and c.get("id") is not None
            ),
            key=lambda c: str(c["id"]),
        )
        self.cluster_by_id = {str(c["id"]): c for c in self.clusters}
        low, high = self.span
        self.points = []
        for point in model.get("points") or []:
            if not isinstance(point, dict) or point.get("id") is None:
                continue
            day = _day_of(point)
            if day is not None and low <= day <= high:
                self.points.append(point)
        self.by_cluster: dict[str, list[dict]] = defaultdict(list)
        for point in self.points:
            self.by_cluster[str(point.get("cluster_id"))].append(point)
        label = self.meta.get("unit_label")
        self.unit_label = (
            label
            if isinstance(label, dict) and label.get("many")
            else DEFAULT_UNIT_LABEL
        )
        self.attr_keys = [str(k) for k in self.meta.get("attr_keys") or []]
        self.story_key = self.meta.get("story_key") or None
        self._terms: dict[int, frozenset] = {}
        self._lens_df: Counter | None = None
        self._topics: dict[str, dict | None] = {}

    # -- words
    def terms(self, point: dict) -> frozenset[str]:
        key = id(point)
        found = self._terms.get(key)
        if found is None:
            found = _summary_terms(point)
            self._terms[key] = found
        return found

    def lens_df(self) -> Counter:
        if self._lens_df is None:
            counts: Counter = Counter()
            for point in self.points:
                counts.update(self.terms(point))
            self._lens_df = counts
        return self._lens_df

    def keywords(self, in_pts, out_pts, exclude, k=KEYWORDS_K) -> list[dict]:
        return keywords(
            in_pts,
            out_pts,
            exclude,
            k,
            lens_df=self.lens_df(),
            lens_n=len(self.points),
            terms=self.terms,
        )

    # -- lookups
    def topics(self, ids) -> dict[str, dict]:
        """Topic rows of this project by id (name and description)."""
        wanted = {str(i) for i in ids if i and _is_uuid(i)}
        missing = wanted - set(self._topics)
        if missing:
            from tracer.models.topics import Topic

            rows = Topic.no_workspace_objects.filter(
                project=self.project, id__in=sorted(missing)
            ).values("id", "name", "description", "lens")
            for row in rows:
                # values() yields plain dicts; the stubs type them as TypedDicts.
                self._topics[str(row["id"])] = cast("dict[str, Any]", row)
            for topic_id in missing:
                self._topics.setdefault(topic_id, None)
        return {i: topic for i in wanted if (topic := self._topics.get(i))}

    def names(self, ids) -> dict[str, str]:
        return {i: str(row.get("name") or "") for i, row in self.topics(ids).items()}

    def review_item(self, review_id):
        if not review_id or not _is_uuid(review_id):
            return None
        from tracer.models.topics import TopicReviewItem

        return TopicReviewItem.no_workspace_objects.filter(
            project=self.project, id=str(review_id)
        ).first()

    def day_label(self, index) -> str:
        if index is None or not 0 <= int(index) < len(self.days):
            return ""
        return day_label(self.days[int(index)])

    # -- geometry
    def nearest(self, cluster: dict, k: int = NEAREST) -> list[dict]:
        """The nearest groups with dots in the window: the cluster's own
        neighbours first, then by 3D distance between centres. Never itself,
        Other, a suggestion or a merged group."""
        own_id = str(cluster["id"])
        centre = _xyz(cluster.get("centroid"))
        eligible = {}
        for other in self.clusters:
            other_id = str(other["id"])
            if other_id in (own_id, OTHER) or other.get("kind") in (OTHER, "emerging"):
                continue
            if (other.get("flags") or {}).get("merged"):
                continue
            if not self.by_cluster.get(other_id):
                continue
            eligible[other_id] = other

        def distance(other):
            x, y, z = _xyz(other.get("centroid"))
            return math.hypot(x - centre[0], y - centre[1], z - centre[2])

        preferred = [
            eligible[str(i)]
            for i in cluster.get("neighbors") or []
            if str(i) in eligible
        ]
        by_distance = sorted(
            eligible.values(), key=lambda c: (distance(c), str(c["id"]))
        )
        found, taken = [], set()
        for other in preferred + by_distance:
            other_id = str(other["id"])
            if other_id in taken:
                continue
            taken.add(other_id)
            found.append(other)
            if len(found) >= k:
                break
        return found

    def closer_to(self, point: dict, host: dict) -> dict | None:
        """The group whose 2D halo the dot sits deeper inside than its own,
        measured in each group's radii; None when its own is nearest."""
        hx, hy, _ = _xyz(host.get("centroid"))
        own = math.hypot(_num(point.get("x")) - hx, _num(point.get("y")) - hy) / (
            _num(host.get("radius"), 1.0) or 1.0
        )
        best, best_value = None, own
        for other in self.clusters:
            other_id = str(other["id"])
            if other_id in (str(host["id"]), OTHER) or other.get("kind") == OTHER:
                continue
            if (other.get("flags") or {}).get("merged"):
                continue
            if not (other.get("dots") or other.get("size")):
                continue
            ox, oy, _ = _xyz(other.get("centroid"))
            value = math.hypot(_num(point.get("x")) - ox, _num(point.get("y")) - oy) / (
                _num(other.get("radius"), 1.0) or 1.0
            )
            if value < best_value:
                best, best_value = other, value
        if best is None:
            return None
        return {"cluster_id": str(best["id"]), "name": str(best.get("name") or "")}


# ─── What stands out ─────────────────────────────────────────────────────────
def stands_out(
    in_pts: list[dict],
    cmp_pts: list[dict],
    keys: list[str],
    *,
    story_key: str | None = None,
    story_first: bool = False,
    selection: bool = False,
) -> list[dict]:
    """Attribute values that set the dots apart, at most one per key:

    - ``more``: the value's share here is at least 15%, 1.3× its share in
      the comparison set, with z ≥ 3 on dot counts;
    - ``fails``: inside the set, dots with the value end badly (unresolved
      or escalated) at least 1.5× and 15 points more often than dots
      without it, z ≥ 2.5, with at least 10 dots holding it.

    A value that qualifies both ways is a ``fails`` row. Fails come first,
    then by lift × √share.

    For a ``selection`` the rows read "Prompt v2.4 · 100% vs 85% overall":
    a value stands out when it is at least 5 points more common here than in
    the rest of the map (z ≥ 3), however common it is there, and a value no
    more common here never shows, whatever its failures."""
    if not in_pts or not keys:
        return []
    w_in = sum(_weight(p) for p in in_pts)
    w_cmp = sum(_weight(p) for p in cmp_pts)
    n_in, n_cmp = len(in_pts), len(cmp_pts)
    bad_n_all = sum(1 for p in in_pts if p.get("outcome") in BAD)
    bad_w_all = sum(_weight(p) for p in in_pts if p.get("outcome") in BAD)
    rows: list[dict[str, Any]] = []
    for key in keys:
        here: dict[str, dict] = {}
        for point in in_pts:
            value = (point.get("attrs") or {}).get(key)
            if value is None or isinstance(value, dict | list):
                continue
            vk = value_key(value)
            entry = here.setdefault(
                vk, {"raw": value, "n": 0, "w": 0.0, "bad_n": 0, "bad_w": 0.0}
            )
            weight = _weight(point)
            entry["n"] += 1
            entry["w"] += weight
            if point.get("outcome") in BAD:
                entry["bad_n"] += 1
                entry["bad_w"] += weight
        there_n: Counter = Counter()
        there_w: dict[str, float] = defaultdict(float)
        for point in cmp_pts:
            value = (point.get("attrs") or {}).get(key)
            if value is None or isinstance(value, dict | list):
                continue
            vk = value_key(value)
            there_n[vk] += 1
            there_w[vk] += _weight(point)
        for vk in sorted(here):
            entry = here[vk]
            share = entry["w"] / w_in if w_in else 0.0
            rest = there_w[vk] / w_cmp if w_cmp else 0.0
            lift = share / max(rest, REST_FLOOR)
            if selection and share - rest < SELECTION_GAP - 1e-9:
                continue
            more = (
                share >= MORE_SHARE
                and (selection or lift >= MORE_LIFT)
                and _z(entry["n"], n_in, there_n[vk], n_cmp) >= MORE_Z
            )
            without_n = n_in - entry["n"]
            without_w = w_in - entry["w"]
            bad_here = entry["bad_w"] / entry["w"] if entry["w"] else 0.0
            bad_rest = (
                (bad_w_all - entry["bad_w"]) / without_w if without_w > 0 else 0.0
            )
            fails = (
                entry["n"] >= FAILS_MIN_DOTS
                and without_n > 0
                and bad_here >= FAILS_RATIO * bad_rest
                and bad_here - bad_rest >= FAILS_POINTS
                and _z(
                    entry["bad_n"], entry["n"], bad_n_all - entry["bad_n"], without_n
                )
                >= FAILS_Z
            )
            if not (more or fails):
                continue
            rows.append(
                {
                    "key": key,
                    "label": attr_label(key),
                    "v": vk,
                    "v_label": value_label(entry["raw"]),
                    "share": round(share, 4),
                    "rest": round(rest, 4),
                    "lift": round(lift, 4),
                    "bad_here": round(bad_here, 4) if fails else None,
                    "bad_rest": round(bad_rest, 4) if fails else None,
                    "kind": "fails" if fails else "more",
                }
            )
    rows.sort(
        key=lambda r: (
            0 if r["kind"] == "fails" else 1,
            -(r["lift"] * math.sqrt(r["share"])),
            r["key"],
            r["v"],
        )
    )
    if story_first and story_key:
        story = [r for r in rows if r["key"] == story_key][:1]
        rows = story + [r for r in rows if r not in story]
    found, seen = [], set()
    for row in rows:
        if row["key"] in seen:
            continue
        seen.add(row["key"])
        found.append(row)
        if len(found) >= STANDS_OUT_MAX:
            break
    return found


# ─── Typical members and edge cases ──────────────────────────────────────────
def _is_whole(lobe: dict, host_dots: int, lobe_dots: int) -> bool:
    """A failing part that is most of its group (90% of its dots or more):
    the map's own flag when it sends one, else the dot counts."""
    if lobe.get("whole") is not None:
        return bool(lobe.get("whole"))
    dots = int(_num(lobe.get("dots"))) if lobe.get("dots") is not None else lobe_dots
    return host_dots > 0 and dots / host_dots >= WHOLE_SHARE


def _want_of(point: dict) -> str | None:
    want = (point.get("links") or {}).get("want")
    if not want or want == OTHER:
        return None
    return str(want)


def _want_shares(points: list[dict]) -> dict[str, float]:
    weights: dict[str, float] = defaultdict(float)
    total = sum(_weight(p) for p in points)
    for point in points:
        want = _want_of(point)
        if want:
            weights[want] += _weight(point)
    return {want: w / total for want, w in weights.items()} if total else {}


def _row(ctx: _Context, point: dict) -> dict:
    return {
        "unit_id": str(point.get("id") or ""),
        "summary": str(point.get("summary") or ""),
        "outcome": point.get("outcome")
        if point.get("outcome") in OUTCOMES
        else "unclear",
        "day": _day_of(point) or 0,
        "day_label": ctx.day_label(_day_of(point)),
    }


def _seen_as(point: dict, why: str | None = None) -> tuple:
    """What a member's row shows: its summary, its outcome's dot and, for an
    edge case, its reason (the day is only in its tooltip). Two dots that
    agree on these would read as the same row twice."""
    outcome = point.get("outcome") if point.get("outcome") in OUTCOMES else "unclear"
    summary = str(point.get("summary") or "")[:SUMMARY_KEY_CHARS]
    return summary, outcome, why


def _quote_rows(ctx: _Context, quotes) -> list[dict]:
    last = len(ctx.days) - 1 if ctx.days else DAYS - 1
    rows = []
    for quote in quotes or []:
        if isinstance(quote, dict):
            text = str(quote.get("quote") or quote.get("text") or "").strip()
            unit_id = str(quote.get("session_id") or quote.get("unit_id") or "")
        else:
            text, unit_id = str(quote or "").strip(), ""
        if not text:
            continue
        rows.append(
            {
                "unit_id": unit_id,
                "summary": f"“{text}”",
                "outcome": "unclear",
                "day": last,
                "day_label": ctx.day_label(last),
            }
        )
        if len(rows) >= QUOTES_N:
            break
    return rows


def _examples(
    ctx: _Context,
    in_pts: list[dict],
    centre,
    *,
    kind: str,
    host: dict | None,
    non_whole: dict[str, dict],
    quotes=(),
) -> tuple[list[dict], list[dict]]:
    """(typical rows, edge rows). Typical: the in-window dots nearest the
    centre, one per summary, skipping edge dots and (for a group) dots in a
    failing part that is not the whole group; on a lens other than What users
    want, the nearest dot of each big want first. Edge: the other dots,
    edge dots first, then by how telling their reason is, then farthest."""
    cx, cy, cz = _xyz(centre)

    def distance(point):
        return math.hypot(
            _num(point.get("x")) - cx,
            _num(point.get("y")) - cy,
            DEPTH_WEIGHT * (_num(point.get("z")) - cz),
        )

    scored = sorted(
        ((distance(p), str(p["id"]), p) for p in in_pts), key=lambda t: (t[0], t[1])
    )

    def is_core(point):
        if point.get("edge"):
            return False
        lobe_id = point.get("lobe_id")
        return not (kind == "cluster" and lobe_id and str(lobe_id) in non_whole)

    core = [item for item in scored if is_core(item[2])]
    typical: list[dict] = []
    seen_summaries: set[str] = set()

    def take(point) -> bool:
        key = str(point.get("summary") or "")[:SUMMARY_KEY_CHARS]
        if key in seen_summaries:
            return False
        seen_summaries.add(key)
        typical.append(point)
        return True

    want_shares = _want_shares(in_pts) if ctx.lens != "want" else {}
    if want_shares:
        big = sorted(
            (
                (share, want)
                for want, share in want_shares.items()
                if share >= WANT_TYPICAL_SHARE
            ),
            key=lambda item: (-item[0], item[1]),
        )[:WANT_TYPICAL_MAX]
        for _, want in big:
            for _, _, point in core:
                if _want_of(point) == want and take(point):
                    break
    for _, _, point in core:
        if len(typical) >= TYPICAL_N:
            break
        take(point)
    # Summaries written from one template repeat word for word: then the
    # next nearest dots that still read differently (another outcome) fill
    # the rows, rather than leaving one.
    shown = {_seen_as(p) for p in typical}
    for _, _, point in core:
        if len(typical) >= TYPICAL_N:
            break
        if any(point is p for p in typical) or _seen_as(point) in shown:
            continue
        shown.add(_seen_as(point))
        typical.append(point)
    typical = typical[:TYPICAL_N]

    # Reasons an edge dot is odd, most telling first (API-v9.md:600-605).
    want_names = ctx.names(want_shares) if want_shares else {}
    ranked_wants = sorted(want_shares.items(), key=lambda item: (-item[1], item[0]))
    leader = None
    if ranked_wants:
        second = ranked_wants[1][1] if len(ranked_wants) > 1 else 0.0
        if ranked_wants[0][1] >= WANT_LEAD * second:
            leader = ranked_wants[0][0]
    top_two = {want for want, _ in ranked_wants[:2]}
    typical_lobes = {str(p.get("lobe_id")) for p in typical if p.get("lobe_id")}
    mix, _ = _mix_of(in_pts)
    story_vk = None
    if ctx.story_key and in_pts:
        story_weights: dict[str, float] = defaultdict(float)
        total = sum(_weight(p) for p in in_pts)
        for point in in_pts:
            value = (point.get("attrs") or {}).get(ctx.story_key)
            if value is not None and not isinstance(value, dict | list):
                story_weights[value_key(value)] += _weight(point)
        for vk, weight in sorted(story_weights.items()):
            if total and weight / total >= STORY_SHARE:
                story_vk = vk
                break

    def reason(point, closer):
        want = _want_of(point)
        if want and want in want_names:
            odd = (
                want != leader
                if leader
                else (want not in top_two and want_shares.get(want, 0) < WANT_MINOR)
            )
            if odd:
                return 1, f"Wanted: {want_names[want]}"
        lobe_id = str(point.get("lobe_id") or "")
        if kind == "cluster" and lobe_id in non_whole and lobe_id not in typical_lobes:
            return (
                2,
                f"In the failing part: {non_whole[lobe_id].get('name') or 'failing part'}",
            )
        if story_vk is not None:
            value = (point.get("attrs") or {}).get(ctx.story_key)
            if (
                value is not None
                and not isinstance(value, dict | list)
                and value_key(value) != story_vk
            ):
                return 3, f"{attr_label(ctx.story_key)} is {value_label(value)}"
        if closer:
            return 4, f"Sits nearer {closer['name']}"
        outcome = (
            point.get("outcome") if point.get("outcome") in OUTCOMES else "unclear"
        )
        if _share_of(mix, outcome) < RARE_OUTCOME:
            return 5, f"{OUTCOME_LABEL[outcome]}, unlike most here"
        return 6, FAR_REASON

    chosen = {id(p) for p in typical}
    candidates = []
    for dist, point_id, point in scored:
        if id(point) in chosen:
            continue
        closer = ctx.closer_to(point, host) if host is not None else None
        rank, why = reason(point, closer)
        candidates.append(
            (0 if point.get("edge") else 1, rank, -dist, point_id, point, closer, why)
        )
    candidates.sort(key=lambda item: item[:4])
    edge = []
    taken: set[int] = set()

    def add_edge(index, point, closer, why):
        taken.add(index)
        row = _row(ctx, point)
        row["closer_to"] = closer
        row["reason"] = why
        edge.append(row)

    # An edge case reads as another conversation: never one a typical row
    # (or an earlier edge case) already says word for word.
    told = {str(p.get("summary") or "")[:SUMMARY_KEY_CHARS] for p in typical}
    typical_said = set(told)
    for index, (_, _, _, _, point, closer, why) in enumerate(candidates):
        if len(edge) >= EDGE_N:
            break
        said = str(point.get("summary") or "")[:SUMMARY_KEY_CHARS]
        if said in told:
            continue
        told.add(said)
        add_edge(index, point, closer, why)
    # When the summaries repeat, the next odd dots that still read
    # differently fill the rows: another reason first, then another outcome.
    shown = {_seen_as(p) for p in typical}
    shown.update(_seen_as(candidates[i][4], candidates[i][6]) for i in taken)
    for new_reason in (True, False):
        for index, (_, _, _, _, point, closer, why) in enumerate(candidates):
            if len(edge) >= EDGE_N:
                break
            if index in taken or _seen_as(point, why) in shown:
                continue
            # A sentence a typical row already reads comes back only with a
            # reason that tells it apart (in the failing part, nearer another
            # group, another outcome), never as just "far from the centre";
            # unless every typical row reads that one sentence.
            said = str(point.get("summary") or "")[:SUMMARY_KEY_CHARS]
            if said in typical_said and why == FAR_REASON and len(typical_said) > 1:
                continue
            if new_reason and any(row["reason"] == why for row in edge):
                continue
            shown.add(_seen_as(point, why))
            add_edge(index, point, closer, why)

    rows = [_row(ctx, p) for p in typical]
    if quotes:
        rows = (_quote_rows(ctx, quotes) + rows)[:TYPICAL_N]
    return rows, edge


# ─── Neighbours, links and actions ───────────────────────────────────────────
def _neighbours(
    ctx: _Context, near: list[dict], in_pts: list[dict], mix: dict, rows: list[dict]
) -> list[dict]:
    here_unresolved = _share_of(mix, "unresolved")
    first = rows[0] if rows else None
    found = []
    for other in near:
        other_pts = ctx.by_cluster.get(str(other["id"]), [])
        other_mix, other_total = _mix_of(other_pts)
        # This week, a group's own exact mix, as its own panel shows it; the
        # dots only stand in for another window.
        exact = _full_mix(other.get("outcome_mix"))
        if ctx.window == "this" and sum(exact.values()) > 0:
            there = _share_of(exact, "unresolved")
        else:
            there = _share_of(other_mix, "unresolved")
        diff = [
            {
                "label": OUTCOME_LABEL["unresolved"],
                "here": pct(here_unresolved),
                "there": pct(there),
            }
        ]
        if first is not None:
            holding = 0.0
            for point in other_pts:
                value = (point.get("attrs") or {}).get(first["key"])
                if value is not None and value_key(value) == first["v"]:
                    holding += _weight(point)
            diff.append(
                {
                    "label": first["v_label"],
                    "here": pct(first["share"]),
                    "there": pct(holding / other_total if other_total else 0.0),
                }
            )
        exclude = [other.get("name") or ""]
        words = [
            w["term"]
            for w in ctx.keywords(other_pts, in_pts, exclude, NEIGHBOUR_KEYWORDS_K)
        ]
        if not words:
            # No term clears the bar: the one most common there against
            # here, so every row names one.
            fallback = top_term(other_pts, in_pts, exclude, terms=ctx.terms)
            words = [fallback] if fallback else []
        found.append(
            {
                "cluster_id": str(other["id"]),
                "name": str(other.get("name") or ""),
                "sessions": int(_num(other.get("size"))),
                "diff": diff,
                "keywords": words,
            }
        )
    return found


def _links(ctx: _Context, cluster: dict, in_pts: list[dict]) -> list[dict]:
    """The group's top groups in the paired grouping (What the AI did on What
    users want, What users want elsewhere): the map's own links when they pair
    that way, else a tally of the dots' links."""
    pair = "did" if ctx.lens == "want" else "want"
    own = [
        link
        for link in cluster.get("links") or []
        if isinstance(link, dict)
        and link.get("lens") == pair
        and link.get("cluster_id") not in (None, "", OTHER)
    ]
    if own:
        return [
            {
                "lens": pair,
                "cluster_id": str(link["cluster_id"]),
                "name": str(link.get("name") or ""),
                "share": round(_num(link.get("share")), 4),
            }
            for link in own[:LINKS_TOP]
        ]
    tally: dict[str, float] = defaultdict(float)
    total = 0.0
    for point in in_pts:
        target = (point.get("links") or {}).get(pair)
        if not target or target == OTHER:
            continue
        weight = _weight(point)
        tally[str(target)] += weight
        total += weight
    if not tally:
        return []
    names = ctx.names(tally)
    found = []
    for target, weight in sorted(tally.items(), key=lambda item: (-item[1], item[0])):
        if target not in names:
            continue
        found.append(
            {
                "lens": pair,
                "cluster_id": target,
                "name": names[target],
                "share": round(weight / total, 4),
            }
        )
        if len(found) >= LINKS_TOP:
            break
    return found


def _part(name: str, points: list[dict]) -> dict:
    return {
        "name": name,
        "unit_ids": sorted(str(p["id"]) for p in points),
        "sessions": _half_up(sum(_weight(p) for p in points)),
    }


def _route(ctx: _Context, cluster: dict) -> dict | None:
    if cluster.get("topic_id") and cluster.get("kind") not in NOT_A_TOPIC_PAGE:
        return {"lens": ctx.lens, "topic_id": str(cluster["topic_id"])}
    return None


def _no_actions() -> dict:
    return {
        "topic_route": None,
        "why_query": None,
        "can_rename": False,
        "can_split": False,
        "can_merge": False,
        "split": [],
        "merge_targets": [],
    }


def _cluster_actions(
    ctx: _Context,
    cluster: dict,
    in_pts: list[dict],
    lobes: list[dict],
    near: list[dict],
) -> dict:
    kind = cluster.get("kind") or "topic"
    topic_id = cluster.get("topic_id")
    flags = cluster.get("flags") or {}
    name = str(cluster.get("name") or "")
    route = _route(ctx, cluster)
    actions = _no_actions()
    actions["topic_route"] = route
    if route is not None:
        actions["why_query"] = {
            "metric": "ended_badly" if ctx.lens == "short" else "resolution_rate",
            "topic_id": str(topic_id),
            "lens": ctx.lens,
        }
    actions["can_rename"] = (
        bool(topic_id) and kind not in (OTHER, "emerging") and not flags.get("merged")
    )
    actions["can_merge"] = bool(topic_id) and kind not in (OTHER, "added", "emerging")

    split = []
    if lobes:
        lobe_id = str(lobes[0]["id"])
        inside = [p for p in in_pts if str(p.get("lobe_id") or "") == lobe_id]
        outside = [p for p in in_pts if str(p.get("lobe_id") or "") != lobe_id]
        split = [
            _part(str(lobes[0].get("name") or ""), inside),
            _part(f"Rest of {name}", outside),
        ]
    else:
        subs: dict[str, float] = defaultdict(float)
        for point in in_pts:
            sub = point.get("sub_topic_id")
            if sub:
                subs[str(sub)] += _weight(point)
        if len(subs) >= 2:
            names = ctx.names(subs)
            ranked = [
                s
                for s, _ in sorted(subs.items(), key=lambda item: (-item[1], item[0]))
                if s in names
            ]
            split = [
                _part(
                    names[sub],
                    [p for p in in_pts if str(p.get("sub_topic_id") or "") == sub],
                )
                for sub in ranked[:SPLIT_TOP]
            ]
    split = [part for part in split if part["unit_ids"]]
    actions["split"] = split
    actions["can_split"] = len(split) >= 2 and kind != "emerging" and bool(topic_id)

    targets, taken = [], set()
    merge_into = (
        (cluster.get("emerging") or {}).get("merge_into")
        if kind == "emerging"
        else None
    )
    if isinstance(merge_into, dict) and merge_into.get("topic_id"):
        target_id = str(merge_into["topic_id"])
        known = ctx.cluster_by_id.get(target_id) or {}
        targets.append(
            {
                "cluster_id": target_id,
                "topic_id": target_id,
                "name": str(merge_into.get("name") or known.get("name") or ""),
                "sessions": int(_num(known.get("size"))),
                "suggested": True,
            }
        )
        taken.add(target_id)
    for other in near:
        if not other.get("topic_id") or str(other["id"]) in taken:
            continue
        taken.add(str(other["id"]))
        targets.append(
            {
                "cluster_id": str(other["id"]),
                "topic_id": str(other["topic_id"]),
                "name": str(other.get("name") or ""),
                "sessions": int(_num(other.get("size"))),
                "suggested": not targets,
            }
        )
    actions["merge_targets"] = targets
    return actions


def _chip(cluster: dict) -> str | None:
    kind = cluster.get("kind")
    flags = cluster.get("flags") or {}
    if kind == "emerging":
        return "New group"
    if kind == "added" or flags.get("sorting"):
        return "Sorting"
    if kind == "behaviour":
        return "Map only"
    if flags.get("new"):
        return "New"
    if flags.get("no_tool"):
        return "No tool"
    if flags.get("hidden"):
        return "Hidden"
    return None


def _cluster_definition(ctx: _Context, cluster: dict) -> str:
    kind = cluster.get("kind") or "topic"
    if kind == OTHER or str(cluster.get("id")) == OTHER:
        return "Fits no group yet"
    if kind == "behaviour":
        region = REGION_LABEL.get(cluster.get("region") or "", "Agent behaviour")
        return f"{region} · the agent’s own steps"
    if kind == "emerging":
        item = ctx.review_item((cluster.get("emerging") or {}).get("review_id"))
        return definition_line(
            getattr(item, "description", "") if item is not None else ""
        )
    topic = ctx.topics([cluster.get("topic_id")]).get(str(cluster.get("topic_id")))
    text = definition_line((topic or {}).get("description"))
    if not text and kind == "added":
        return "Sorting into this new topic"
    return text


def _change(cluster: dict) -> dict | None:
    flags = cluster.get("flags") or {}
    if flags.get("new"):
        return {"label": "New", "dir": "new"}
    size = _num(cluster.get("size"))
    prev = _num(cluster.get("prev_size"))
    if prev <= 0:
        return None
    change = (size - prev) / prev
    # More than in the part of last week there is says nothing.
    if abs(change) < CHANGE_FLAT or (change > 0 and flags.get("part_before")):
        return None
    sign = "+" if change > 0 else "−"
    return {
        "label": f"{sign}{_half_up(abs(change) * 100)}%",
        "dir": "up" if change > 0 else "down",
    }


def _when(ctx: _Context, in_pts: list[dict]) -> dict | None:
    days = [d for d in (_day_of(p) for p in in_pts) if d is not None]
    if not days:
        return None
    first = min(days)
    if first <= ctx.span[0]:
        return None
    return {"first_day": first, "label": f"since {ctx.day_label(first)}"}


def _share(ctx: _Context, sessions: float) -> float:
    if ctx.window == "this":
        total = _num(ctx.meta.get("total"))
    else:
        total = sum(_weight(p) for p in ctx.points)
    return round(sessions / total, 4) if total > 0 else 0.0


def _result(ctx: _Context, **fields) -> dict:
    mix = fields["outcome_mix"]
    sessions = fields["sessions"]
    many = ctx.unit_label.get("many") or "sessions"
    bad = _bad_share(mix)
    base = {
        "kind": fields["kind"],
        "cluster_id": fields.get("cluster_id"),
        "lobe_id": fields.get("lobe_id"),
        "name": fields["name"],
        "chip": fields.get("chip"),
        "definition": fields.get("definition") or "",
        "sessions": int(sessions),
        "dots": int(fields["dots"]),
        "share": _share(ctx, sessions),
        "change": fields.get("change"),
        "keywords": fields.get("keywords") or [],
        "stands_out": fields.get("stands_out") or [],
        "outcome_mix": mix,
        "bad_share": bad,
        "bad_label": BAD_LABEL,
        "when": fields.get("when"),
        "typical": fields.get("typical") or [],
        "edge_cases": fields.get("edge_cases") or [],
        "neighbors": fields.get("neighbors") or [],
        "links": fields.get("links") or [],
        "lobe": fields.get("lobe"),
        "clusters": fields.get("clusters") or [],
        "actions": fields.get("actions") or _no_actions(),
        "suggested_name": fields.get("suggested_name") or fields["name"],
        "text": fields.get("text") or f"{int(sessions):,} {many} · {pct(bad)} failed",
    }
    return base


def _lobe_ref(lobe: dict, in_pts: list[dict]) -> dict:
    size = lobe.get("size")
    sessions = (
        int(_num(size))
        if size is not None
        else _half_up(sum(_weight(p) for p in in_pts))
    )
    return {
        "lobe_id": str(lobe["id"]),
        "name": str(lobe.get("name") or ""),
        "sessions": sessions,
        "why": str(lobe.get("why") or ""),
    }


def _lobe_standing(lobe: dict, rows: list[dict]) -> list[dict]:
    """What stands out in a failing part: the values its map row found on
    more of it than the rest of its group ("Prompt v2.4" on all of it), with
    the dots' own rows, failures first. A paired grouping's group (a part
    named after one) is not an attribute and is left out. The map row keeps
    a value on nearly all of the part even when it is common in the rest of
    the group too (Prompt v2.4 on all of the part, 85% overall), which the
    lift rule alone drops. At most one row per key."""
    dots = {(r["key"], r["v"]): r for r in rows}
    own = []
    for row in lobe.get("top_attrs") or []:
        if not isinstance(row, dict):
            continue
        key, value = row.get("key"), row.get("v")
        if key is None or value is None or key in LENS_KEYS:
            continue
        # The dots' own row when they found it too; a map row with no share
        # says nothing to compare.
        if (str(key), value_key(value)) in dots:
            own.append(dots[(str(key), value_key(value))])
            continue
        if not _num(row.get("share")):
            continue
        own.append(
            {
                "key": str(key),
                "label": str(row.get("label") or attr_label(str(key))),
                "v": value_key(value),
                "v_label": str(row.get("v_label") or value_label(value)),
                "share": round(_num(row.get("share")), 4),
                "rest": round(_num(row.get("rest")), 4),
                "lift": round(_num(row.get("lift")), 4),
                "bad_here": None,
                "bad_rest": None,
                "kind": "more",
            }
        )
    fails = [r for r in rows if r.get("kind") == "fails"]
    more = [r for r in rows if r.get("kind") != "fails"]
    found, seen = [], set()
    for row in [*fails, *own, *more]:
        if row["key"] in seen:
            continue
        seen.add(row["key"])
        found.append(row)
        if len(found) >= STANDS_OUT_MAX:
            break
    return found


def _non_whole(ctx: _Context, cluster: dict, lobes: list[dict]) -> dict[str, dict]:
    host_dots = int(_num(cluster.get("dots"))) or len(
        ctx.by_cluster.get(str(cluster["id"]), [])
    )
    found = {}
    for lobe in lobes:
        lobe_id = str(lobe["id"])
        lobe_dots = sum(
            1
            for p in ctx.by_cluster.get(str(cluster["id"]), [])
            if str(p.get("lobe_id") or "") == lobe_id
        )
        if not _is_whole(lobe, host_dots, lobe_dots):
            found[lobe_id] = lobe
    return found


# ─── Targets ─────────────────────────────────────────────────────────────────
def _explain_cluster(ctx: _Context, cluster_id: str) -> dict:
    cluster = ctx.cluster_by_id.get(cluster_id)
    if cluster is None:
        raise TargetGone(cluster_id)
    kind = cluster.get("kind") or "topic"
    name = str(cluster.get("name") or "")
    in_pts = ctx.by_cluster.get(cluster_id, [])
    rest_lens = [p for p in ctx.points if str(p.get("cluster_id")) != cluster_id]
    lobes = [
        lobe
        for lobe in cluster.get("lobes") or []
        if isinstance(lobe, dict) and lobe.get("id")
    ]
    near = ctx.nearest(cluster)

    if ctx.window == "this":
        sessions = int(_num(cluster.get("size")))
        mix = _full_mix(cluster.get("outcome_mix"))
    elif ctx.window == "last":
        sessions = int(_num(cluster.get("prev_size")))
        dot_mix, dot_total = _mix_of(in_pts)
        factor = sessions / dot_total if dot_total else 0.0
        mix = _rounded({key: value * factor for key, value in dot_mix.items()})
    else:
        dot_mix, dot_total = _mix_of(in_pts)
        sessions = _half_up(dot_total)
        mix = _rounded(dot_mix)

    compare = [p for other in near for p in ctx.by_cluster.get(str(other["id"]), [])]
    if len(compare) < COMPARE_MIN_DOTS:
        compare = rest_lens
    words = ctx.keywords(in_pts, compare, [name])
    standing = stands_out(in_pts, rest_lens, ctx.attr_keys)
    non_whole = _non_whole(ctx, cluster, lobes)
    quotes: list[Any] | tuple[()] = ()
    if kind == "emerging":
        item = ctx.review_item((cluster.get("emerging") or {}).get("review_id"))
        quotes = list(getattr(item, "quotes", None) or []) if item is not None else ()
    centre = cluster.get("centroid") or _mean_centre(in_pts)
    typical, edge = _examples(
        ctx,
        in_pts,
        centre,
        kind="cluster",
        host=cluster,
        non_whole=non_whole,
        quotes=quotes,
    )
    lobe_ref = None
    if lobes:
        first_lobe = str(lobes[0]["id"])
        lobe_ref = _lobe_ref(
            lobes[0], [p for p in in_pts if str(p.get("lobe_id") or "") == first_lobe]
        )
    return _result(
        ctx,
        kind="cluster",
        cluster_id=cluster_id,
        lobe_id=None,
        name=name,
        chip=_chip(cluster),
        definition=_cluster_definition(ctx, cluster),
        sessions=sessions,
        dots=len(in_pts),
        change=_change(cluster) if ctx.window == "this" else None,
        keywords=words,
        stands_out=standing,
        outcome_mix=mix,
        when=_when(ctx, in_pts),
        typical=typical,
        edge_cases=edge,
        neighbors=_neighbours(ctx, near, in_pts, mix, standing),
        links=_links(ctx, cluster, in_pts),
        lobe=lobe_ref,
        clusters=[
            {
                "cluster_id": cluster_id,
                "name": name,
                "sessions": int(sessions),
                "share": 1.0,
            }
        ],
        actions=_cluster_actions(ctx, cluster, in_pts, lobes, near),
        suggested_name=name,
    )


def _explain_lobe(ctx: _Context, lobe_id: str) -> dict:
    host, lobe = None, None
    for cluster in ctx.clusters:
        for candidate in cluster.get("lobes") or []:
            if isinstance(candidate, dict) and str(candidate.get("id")) == lobe_id:
                host, lobe = cluster, candidate
                break
        if host is not None:
            break
    if host is None or lobe is None:
        raise TargetGone(lobe_id)
    host_id = str(host["id"])
    host_name = str(host.get("name") or "")
    name = str(lobe.get("name") or "")
    host_pts = ctx.by_cluster.get(host_id, [])
    in_pts = [p for p in host_pts if str(p.get("lobe_id") or "") == lobe_id]
    rest = [p for p in host_pts if str(p.get("lobe_id") or "") != lobe_id]

    if ctx.window == "this" and lobe.get("size") is not None:
        sessions = int(_num(lobe.get("size")))
        if isinstance(lobe.get("outcome_mix"), dict):
            mix = _full_mix(lobe.get("outcome_mix"))
        else:
            dot_mix, _ = _mix_of(in_pts)
            mix = _rounded(dot_mix)
    else:
        dot_mix, dot_total = _mix_of(in_pts)
        sessions = _half_up(dot_total)
        mix = _rounded(dot_mix)

    centre = lobe.get("centroid") or (
        _mean_centre(in_pts) if in_pts else host.get("centroid")
    )
    typical, edge = _examples(ctx, in_pts, centre, kind="lobe", host=host, non_whole={})
    actions = _no_actions()
    route = _route(ctx, host)
    actions["topic_route"] = route
    split = [
        part
        for part in (_part(name, in_pts), _part(f"Rest of {host_name}", rest))
        if part["unit_ids"]
    ]
    actions["split"] = split
    actions["can_split"] = (
        len(split) >= 2
        and host.get("kind") != "emerging"
        and bool(host.get("topic_id"))
    )
    return _result(
        ctx,
        kind="lobe",
        cluster_id=host_id,
        lobe_id=lobe_id,
        name=name,
        chip=None,
        definition=f"Failing part of {host_name}",
        sessions=sessions,
        dots=len(in_pts),
        change=None,
        keywords=ctx.keywords(in_pts, rest, [host_name, name]),
        stands_out=_lobe_standing(
            lobe,
            stands_out(
                in_pts, rest, ctx.attr_keys, story_key=ctx.story_key, story_first=True
            ),
        ),
        outcome_mix=mix,
        when=_when(ctx, in_pts),
        typical=typical,
        edge_cases=edge,
        neighbors=[],
        links=[],
        lobe=_lobe_ref(lobe, in_pts),
        clusters=[
            {
                "cluster_id": host_id,
                "name": host_name,
                "sessions": int(sessions),
                "share": 1.0,
            }
        ],
        actions=actions,
        suggested_name=name,
    )


def _part_of(
    ctx: _Context,
    top: dict,
    top_pts: list[dict],
    chosen: set[str],
    named: list[str],
    dot_mix: dict,
) -> str:
    """The name a selection mostly inside one group gets when no failing
    part, standout value or keyword names it: the phrase its summaries hold
    more than the rest of that group's ("Book an appointment: next week"),
    else the outcome it ends with more than the group does ("Book an
    appointment: escalated"); '(part)' only when neither does."""
    rest = [
        p
        for p in ctx.by_cluster.get(top["cluster_id"], [])
        if str(p["id"]) not in chosen
    ]
    if rest:
        term = top_term(top_pts, rest, named, terms=ctx.terms)

        def held(points: list[dict]) -> float:
            return sum(term in ctx.terms(p) for p in points) / max(1, len(points))

        if term and held(top_pts) - held(rest) >= PART_OUTCOME_LEAD:
            return f"{top['name']}: {term}"
        group_mix, _ = _mix_of(rest)
        # An ending that names a part: partly, escalated or unresolved, in
        # the project's own words ("transferred" on calls).
        endings = ("partial", "escalated", "unresolved")
        gain = {k: _share_of(dot_mix, k) - _share_of(group_mix, k) for k in endings}
        lead = max(endings, key=lambda k: (gain[k], k))
        words = {**OUTCOME_LABEL, **(ctx.meta.get("outcome_labels") or {})}
        if gain[lead] >= PART_OUTCOME_LEAD and words.get(lead):
            return f"{top['name']}: {str(words[lead]).lower()}"
    # Else the subtopic that holds most of it ("Return an item: wrong
    # size"): the design names a selection by what it holds before falling
    # back (mapdata.js suggestNameOf).
    sub = _main_subtopic(ctx, top_pts)
    if sub:
        return f"{top['name']}: {_lower_first(sub)}"
    return f"{top['name']} (part)"


def _main_subtopic(ctx: _Context, top_pts: list[dict]) -> str | None:
    """The name of the subtopic holding half or more of a selection's units
    (by weight), or None."""
    subs: dict[str, float] = defaultdict(float)
    total = 0.0
    for point in top_pts:
        weight = _weight(point)
        total += weight
        if point.get("sub_topic_id"):
            subs[str(point["sub_topic_id"])] += weight
    if not subs or not total:
        return None
    sub, weight = sorted(subs.items(), key=lambda item: (-item[1], item[0]))[0]
    if weight / total < MOSTLY:
        return None
    return ctx.names([sub]).get(sub) or None


def _explain_selection(ctx: _Context, unit_ids: list[str]) -> dict:
    chosen = {str(u) for u in unit_ids}
    in_pts = [p for p in ctx.points if str(p["id"]) in chosen]
    if not in_pts:
        raise TargetGone("selection")
    rest = [p for p in ctx.points if str(p["id"]) not in chosen]
    dot_mix, total = _mix_of(in_pts)
    sessions = _half_up(total)
    mix = _rounded(dot_mix)
    bad = _bad_share(mix)

    by_cluster: dict[str, float] = defaultdict(float)
    for point in in_pts:
        by_cluster[str(point.get("cluster_id"))] += _weight(point)
    ranked = sorted(by_cluster.items(), key=lambda item: (-item[1], item[0]))
    rows: list[dict[str, Any]] = []
    for cluster_id, weight in ranked:
        cluster = ctx.cluster_by_id.get(cluster_id) or {}
        rows.append(
            {
                "cluster_id": cluster_id,
                "name": str(
                    cluster.get("name") or ("Other" if cluster_id == OTHER else "")
                ),
                "sessions": _half_up(weight),
                "share": round(weight / total, 4) if total else 0.0,
            }
        )
    top = rows[0]
    top_share = by_cluster[top["cluster_id"]] / total if total else 0.0
    standing = stands_out(in_pts, rest, ctx.attr_keys, selection=True)
    # What the dots have in common, apart from the names of the groups they
    # are in (a selection across Login and Refund status has nothing in
    # common in "refund status").
    named = [row["name"] for row in rows if row["name"]]
    words = ctx.keywords(in_pts, rest, named)

    if top_share >= MOSTLY and top["cluster_id"] != OTHER:
        top_pts = [p for p in in_pts if str(p.get("cluster_id")) == top["cluster_id"]]
        top_weight = sum(_weight(p) for p in top_pts)
        lobe_weights: dict[str, float] = defaultdict(float)
        for point in top_pts:
            if point.get("lobe_id"):
                lobe_weights[str(point["lobe_id"])] += _weight(point)
        lobe_name = None
        if lobe_weights:
            lobe_id, weight = sorted(
                lobe_weights.items(), key=lambda item: (-item[1], item[0])
            )[0]
            if top_weight and weight / top_weight >= MOSTLY:
                host = ctx.cluster_by_id.get(top["cluster_id"]) or {}
                lobe = next(
                    (
                        item
                        for item in host.get("lobes") or []
                        if isinstance(item, dict) and str(item.get("id")) == lobe_id
                    ),
                    None,
                )
                lobe_name = str((lobe or {}).get("name") or "") or None
        more = next((r for r in standing if r["kind"] == "more"), None)
        if lobe_name:
            suggested = f"{top['name']}: {_lower_first(lobe_name)}"
        elif more is not None:
            suggested = f"{top['name']}: {more['v_label']}"
        elif words:
            suggested = f"{top['name']}: {words[0]['term']}"
        else:
            suggested = _part_of(ctx, top, top_pts, chosen, named, dot_mix)
        definition = f"Mostly {top['name']} · {pct(bad)} failed"
        scope = f"mostly {top['name']}"
    elif top_share >= MOSTLY:
        # Mostly units that fit no group: named by what they say, never
        # "Other".
        suggested = _phrase_name(words) or "New group"
        definition = f"Mostly Other · {pct(bad)} failed"
        scope = "mostly Other"
    else:
        # Across groups, only a phrase names it ("Price match"); one word
        # ("Item") says less than where it lies.
        phrases = [w for w in words if " " in str(w.get("term") or "").strip()]
        suggested = _phrase_name(phrases) or f"Across {len(rows)} groups"
        definition = f"Across {len(rows)} groups · {pct(bad)} failed"
        scope = f"across {len(rows)} groups"

    many = ctx.unit_label.get("many") or "sessions"
    typical, edge = _examples(
        ctx, in_pts, _mean_centre(in_pts), kind="selection", host=None, non_whole={}
    )
    return _result(
        ctx,
        kind="selection",
        cluster_id=None,
        lobe_id=None,
        name=suggested,
        chip=None,
        definition=definition,
        sessions=sessions,
        dots=len(in_pts),
        change=None,
        keywords=words,
        stands_out=standing,
        outcome_mix=mix,
        when=_when(ctx, in_pts),
        typical=typical,
        edge_cases=edge,
        neighbors=[],
        links=[],
        lobe=None,
        clusters=rows,
        actions=_no_actions(),
        suggested_name=suggested,
        text=f"{sessions:,} {many} · {scope} · {pct(bad)} failed",
    )


def explain(project, lens: str, target: dict, *, window: str) -> dict:
    """What one target on the lens's map means (E34). ``target`` holds one of
    ``cluster_id``, ``lobe_id`` or ``unit_ids``; ``window`` is this, last or
    both weeks. Raises MapUnavailable while the lens has no map and
    TargetGone when the target is not on it."""
    model = _load_model(project, lens) or {}
    state = (model.get("meta") or {}).get("state")
    if not model or state in ("no_layout", "sorting"):
        raise MapUnavailable(state or "no_model")
    ctx = _Context(project, lens, model, window if window in WINDOWS else "this")
    target = target or {}
    if target.get("cluster_id"):
        return _explain_cluster(ctx, str(target["cluster_id"]))
    if target.get("lobe_id"):
        return _explain_lobe(ctx, str(target["lobe_id"]))
    if target.get("unit_ids"):
        return _explain_selection(ctx, [str(u) for u in target["unit_ids"]])
    raise TargetGone("no target")
