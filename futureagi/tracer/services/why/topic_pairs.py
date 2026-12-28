"""Matched pairs of one topic's own sessions: a session that ran the change
against a session on the same UTC day that ran another value of its lane,
and whether the topic's measure flipped between them.

A topic measure is read over the topic's sessions in PostgreSQL
(``topic_series._facts``), so its pairs are too, never the whole project's
traces. Each session keeps what it ran in ``attrs`` (``topic_compare.KEYS``):
the prompt version, the model or the release. Sessions pair within one UTC
day and one value of the other lane (the model for a prompt version or a
release, the prompt version for a model), so the two runs answered the same
kind of request, on the same day, with the same other setting. Within each
day, other-lane value and side the sessions are ranked by the hash of their
id, and the sessions of the same rank on the two sides make a pair, so the
same facts give the same pairs. At most ``MAX_PAIRS`` pairs are counted.

A session failed when its own reading of the measure is the bad one: a rate
whose good value is 1 (resolved) read 0, or one whose good value is 0
(escalated) read 1, or a pass/fail eval failed it. A pair went ``worse``
when only the session with the change failed, ``better`` when only the other
one did, and stayed the ``same`` otherwise. A mean (cost, a score) has no
failing session, so it has no pairs.

The example is the first pair that went worse, as the two sessions' own
transcripts (``ee.agenthub.insights.units``, the topic page's loader): each
side's turns in order, the speaker's words masked before anything is cut.
The failing session's turn is the reply of the exchange the session broke
on (its ``broke_turn``), else its last reply; the other session's reply to
the same tool the failing reply answers (else its reply of that same
exchange) is marked as the one it differs from, and a pair whose other
session got that tool's reply is preferred. A recorded call is one exchange
of many replies, the last often only a goodbye: the failing one's turn is the
reply its reading quotes and the other's the reply to the same tool, and a
pair where one of the two isn't known is no example. Each side keeps at
most ``pairs.MAX_TURNS`` turns around the marked one. Only some sessions keep
their spans, so up to ``MAX_TRIES`` worse pairs are read for one whose two
transcripts can both be shown. Each side names its trace (the trace of the
marked exchange), and the example keeps when the first stored copy of either
session's spans arrived, which a saved explanation's retention cutoff is
read against. The transcript text is returned to the caller only; nothing
here logs it.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import UTC
from typing import Any

from django.db.models import F, TextField, Value, Window
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import MD5, Coalesce, RowNumber, TruncDay

from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders import why_behaviour
from tracer.services.topics import measures, store, transcript
from tracer.services.why import events, pairs, topic_compare, topic_series
from tracer.services.why.lanes import utc

MAX_PAIRS = pairs.MAX_PAIRS
MIN_PAIRS = pairs.MIN_PAIRS
# The example's candidate sessions looked up for spans, at most, in reads
# of this many ids; and of the pairs whose units have them, those whose two
# transcripts are read, at most.
MAX_PROBED_IDS = 2000
MAX_PROBE_BATCH = 500
MAX_TRIES = 5
# Rows read for the pairing: every day, other-lane value and side holds at
# most MAX_PAIRS ranked sessions, and the read stops here whatever the
# window, keeping the lowest ranks.
MAX_ROWS = 50 * MAX_PAIRS
MATCHED_ON = {
    topic_compare.PROMPT: "same day, topic and model",
    topic_compare.MODEL: "same day, topic and prompt version",
    topic_compare.AGENT: "same day, topic and model",
}
# The person a transcript's first speaker is, in the project's words.
USER_WORDS = {"session": "Customer", "call": "Caller", "run": "Developer"}
# A transcript message's speaker, as the example names it.
ROLES = {"user": pairs.USER, "agent": pairs.AGENT, "tool": pairs.TOOL}
EVAL_WORDS = ("Pass", "Fail")


def outcome_of(metric: dict) -> bool | None:
    """Whether a session's reading of 1 is the good one: True for a rate
    that is better higher (resolved) and a pass/fail eval, False for one
    that is better lower (escalated). None for a measure with no failing
    session: a mean, a percentile or a score."""
    try:
        kind = measures.kind_of(metric["id"])
    except (KeyError, ValueError):
        return None
    if kind == measures.EVAL:
        if metric.get("output") != PASS_FAIL or metric.get("reverse_output"):
            return None
        return True
    if kind != measures.RATE or metric["id"] == "thumbs_down_rate":
        return None
    return bool(measures.higher_is_better(metric["id"]))


def lane_values(project, event: dict, peers: list[str] | None):
    """``(kind, got, other)``: the change's lane and the values a session's
    attribute holds when it ran the change and when it ran another value
    (None: any other value). None when the change is none a session keeps."""
    kind = event.get("kind")
    if kind == topic_compare.PROMPT:
        values = topic_compare.prompt_values(project, str(event["ref"]), peers or [])
        if values is None:
            return None
        return kind, *values
    if kind == topic_compare.MODEL:
        return kind, topic_compare.model_values(str(event["ref"])), None
    if kind == topic_compare.AGENT:
        got = topic_compare.release_values(event)
        return (kind, got, None) if got else None
    return None


def _ranked(project, metric, start, end, kind, got, other) -> list[dict]:
    """The topic's sessions with a reading on either side, each ranked in its
    day, other-lane value and side by the hash of its id, at most MAX_PAIRS
    per cell."""
    if other is not None and not other:
        return []
    peer_key = topic_compare.KEYS[topic_compare.other_lane(kind)]
    rows = (
        topic_series._facts(project, metric, start, end)
        .annotate(
            day=TruncDay("started_at", tzinfo=UTC),
            level=topic_compare.level_of(kind),
            name=KeyTextTransform(topic_compare.KEYS[kind], "attrs"),
            peer=Coalesce(
                KeyTextTransform(peer_key, "attrs"),
                Value(""),
                output_field=TextField(),
            ),
            reading=topic_compare._reading(metric),
        )
        .annotate(side=topic_compare.side_case(got, other))
        .filter(reading__isnull=False, side__isnull=False)
        .annotate(
            slot=Window(
                RowNumber(),
                partition_by=[F("day"), F("peer"), F("side")],
                order_by=[MD5("unit_id").asc(), F("unit_id").asc()],
            )
        )
        .filter(slot__lte=MAX_PAIRS)
        # Lowest ranks first, so a read cut at MAX_ROWS keeps whole ranks of
        # every day and cell, never the cells the database met first.
        .order_by("slot", "day", "peer", "side", "unit_id")
        .values(
            "unit_id",
            "day",
            "peer",
            "side",
            "slot",
            "reading",
            "name",
            "outcome",
            "broke_turn",
        )
    )
    return list(rows[:MAX_ROWS])


def _hash(unit_id: str) -> str:
    return hashlib.md5(str(unit_id).encode(), usedforsecurity=False).hexdigest()


def _order(row: dict) -> tuple[str, str]:
    """A session's place in the pairs' order: the hash of its id."""
    return _hash(row["unit_id"]), str(row["unit_id"])


def _failed(row: dict, good: bool) -> bool:
    """Whether the session's reading is the bad one (``outcome_of``)."""
    return (float(row["reading"]) >= 0.5) != good


def matched(rows: list[dict], good: bool) -> list[dict]:
    """The pairs: ``{day, a, b, flip}``, ``a`` the session without the change
    and ``b`` the one with it, the first MAX_PAIRS by the hash of ``b``."""
    cells: dict[tuple, dict[int, dict]] = defaultdict(dict)
    for row in rows:
        cells[(row["day"], row["peer"], row["slot"])][int(row["side"])] = row
    found = []
    for (day, _, _), sides in cells.items():
        if 0 not in sides or 1 not in sides:
            continue
        a, b = sides[0], sides[1]
        a_failed, b_failed = _failed(a, good), _failed(b, good)
        flip = pairs.SAME
        if a_failed != b_failed:
            flip = pairs.WORSE if b_failed else pairs.BETTER
        found.append({"day": utc(day), "a": a, "b": b, "flip": flip})
    found.sort(key=lambda pair: (_hash(pair["b"]["unit_id"]), pair["b"]["unit_id"]))
    return found[:MAX_PAIRS]


def failing_units(
    project, metric, start, end, event, peers, limit: int, run=None
) -> list[dict]:
    """The topic's sessions with the change that failed, in the pairs' hash
    order, at most ``limit``, each ``{unit_id, broke_turn}``: what a guard
    saves. With ``run``, only those whose spans are still there (looked up
    by id, as the example's are), since a dataset row is a stored run.
    Empty when the measure has no failing session."""
    good = outcome_of(metric)
    values = lane_values(project, event, peers)
    if good is None or values is None:
        return []
    rows = _ranked(project, metric, start, end, *values)
    failing = [r for r in rows if int(r["side"]) == 1 and _failed(r, good)]
    failing.sort(key=_order)
    if run is not None:
        unit = str(metric.get("unit") or "sessions")
        failing = _spanned(project, unit, failing, limit, run)
    return [
        {"unit_id": str(row["unit_id"]), "broke_turn": row["broke_turn"]}
        for row in failing[:limit]
    ]


def _present(project, unit: str, rows: list[dict], run) -> set[str]:
    """Which of ``rows``' units still have spans, from one read of ids alone
    over their days and the two after."""
    if not rows:
        return set()
    since = min(utc(row["day"]) for row in rows)
    until = max(utc(row["day"]) for row in rows) + pairs.TRANSCRIPT_SPAN
    ids = [str(row["unit_id"]) for row in rows]
    statement = why_behaviour.units_present_query(
        project.id, since, until, ids, sessions=unit != "traces"
    )
    return {transcript.canonical_unit_id(unit, row["unit"]) for row in run(*statement)}


def _spanned(project, unit: str, rows: list[dict], limit: int, run) -> list[dict]:
    """``rows`` whose units still have spans, in order, at most ``limit``:
    looked up MAX_PROBE_BATCH at a time and at most MAX_PROBED_IDS,
    stopping once ``limit`` are found."""
    kept: list[dict] = []
    capped = rows[:MAX_PROBED_IDS]
    for start in range(0, len(capped), MAX_PROBE_BATCH):
        batch = capped[start : start + MAX_PROBE_BATCH]
        present = _present(project, unit, batch, run)
        kept += [row for row in batch if str(row["unit_id"]) in present]
        if len(kept) >= limit:
            break
    return kept[:limit]


def _texts(project, unit: str, unit_ids: list[str]) -> dict[str, Any]:
    """Each readable unit's text as the topic page's loader reads it, keyed
    by the facts' unit id. ``{}`` when this edition has no loaders."""
    try:
        from ee.agenthub.insights import units as unit_texts
    except ImportError:
        return {}
    if unit == "traces":
        loaded = unit_texts.load_traces(str(project.id), unit_ids)
    else:
        loaded = unit_texts.load_sessions(str(project.id), unit_ids, clear_cuts=True)
    return {
        transcript.canonical_unit_id(unit, key): text
        for key, text in (loaded or {}).items()
    }


def _quotes(project, unit: str, unit_ids: set[str]) -> dict[str, list]:
    """What each unit's reading quoted, by unit id."""
    if not unit_ids:
        return {}
    facts = store.facts(project, unit=unit, unit_ids=unit_ids)
    return dict(facts.values_list("unit_id", "quotes"))


def _messages(text, unit: str, broke_turn, quotes=None) -> list[dict] | None:
    """A unit's messages, each speaker's words masked; None when its text
    cannot be shown."""
    if text is None or getattr(text, "content_unavailable", False):
        return None
    content = getattr(text, "content", "") or ""
    if not content.strip():
        return None
    found = []
    for message in transcript.parse_turns(
        content, unit=unit, broke_turn=broke_turn, quotes=quotes
    ):
        words = pairs._read(str, message["text"])
        if words and message["role"] in ROLES:
            found.append({**message, "text": words})
    return found or None


def _marked(messages: list[dict], exchange: int | None, call: bool) -> int | None:
    """Where the turn to mark is: the reply that broke, else, unless it is a
    ``call``, the last reply of ``exchange``, else the last reply."""
    replies = [i for i, m in enumerate(messages) if m["role"] == "agent"]
    if not replies:
        return None
    broke = [i for i in replies if messages[i].get("broke")]
    if broke:
        return broke[0]
    if call:
        return None
    if exchange is not None:
        own = [i for i in replies if messages[i].get("turn") == exchange]
        if own:
            return own[-1]
    return replies[-1]


def _tool_of(message: dict) -> str | None:
    return (
        (message.get("tool") or {}).get("name") if message["role"] == "tool" else None
    )


def _tool_answered(messages: list[dict], at: int) -> str | None:
    """The tool whose reply the turn at ``at`` answers: the tool message
    right before it; None when it answers none."""
    return _tool_of(messages[at - 1]) if at > 0 else None


def _answer_to(messages: list[dict], tool: str | None) -> int | None:
    """Where the first reply that answers ``tool`` is: the agent turn right
    after one of its tool messages, in any exchange; None without one."""
    if not tool:
        return None
    for at in range(1, len(messages)):
        if messages[at]["role"] == "agent" and _tool_of(messages[at - 1]) == tool:
            return at
    return None


def _window(messages: list[dict], at: int) -> list[dict]:
    """At most MAX_TURNS turns, the marked one among them: from the start
    when it fits there, else ending a turn after it."""
    if at < pairs.MAX_TURNS:
        return messages[: pairs.MAX_TURNS]
    begin = max(0, min(at - pairs.MAX_TURNS + 2, len(messages) - pairs.MAX_TURNS))
    return messages[begin : begin + pairs.MAX_TURNS]


def _trace_of(text, unit: str, unit_id: str, exchange: int | None) -> str:
    """The trace a side opens: the unit itself on traces, else the trace of
    the marked exchange, or the session's last trace."""
    if unit == "traces":
        return str(unit_id)
    metrics = getattr(text, "metrics", None) or {}
    traces = [str(trace) for trace in metrics.get("source_trace_ids") or [] if trace]
    if not traces:
        return ""
    if exchange is not None and 1 <= exchange <= len(traces):
        return traces[exchange - 1]
    return traces[-1]


def _tools(messages: list[dict]) -> list[str]:
    """The tools the whole session called, in any exchange, by name: a side's
    trace is one exchange, so a tool it lacks may have run in another."""
    return sorted(
        {
            str(message["tool"]["name"])
            for message in messages
            if (message.get("tool") or {}).get("name")
        }
    )


def _turns(messages: list[dict], at: int) -> list[dict]:
    kept_at = messages[at]
    window = _window(messages, at)
    return [
        {
            "role": ROLES[message["role"]],
            "text": pairs._cut(message["text"]),
            "differs": message is kept_at,
        }
        for message in window
    ]


def _words(project, metric: dict, unit: str, row: dict) -> str:
    """How a side names its session's outcome: pass or fail for an eval,
    else the outcome in the project's words ("Resolved", "Failed")."""
    if measures.kind_of(metric["id"]) == measures.EVAL:
        good = outcome_of(metric)
        passed = (float(row["reading"]) >= 0.5) == bool(good)
        return EVAL_WORDS[0] if passed else EVAL_WORDS[1]
    words = measures.outcome_words(project, unit)
    return words.get(transcript.bucket(row.get("outcome")), "")


def _label(level, word: str) -> str:
    name = " ".join(str(level or "").split())
    return " · ".join(part for part in (name, word) if part)


def _readable_pairs(project, unit: str, rows: list[dict], good: bool, run):
    """Up to MAX_TRIES pairs that went worse whose two units still have
    spans, each ``{day, a, b}``: a session with the change that failed and
    one on the same day and other-lane value without it that did not, as
    the matched pairs pair them, the failing ones in the pairs' hash order.
    Only some units may keep their spans (a retention cutoff, a sample), so
    their ids are looked up first, MAX_PROBE_BATCH at a time and at most
    MAX_PROBED_IDS, from reads of ids alone, stopping once enough pairs are
    found."""
    failing = [r for r in rows if int(r["side"]) == 1 and _failed(r, good)]
    passing = [r for r in rows if int(r["side"]) == 0 and not _failed(r, good)]
    failing.sort(key=_order)
    passing.sort(key=_order)
    # Both sides in turn, so each batch can hold pairs.
    queue = [row for pair in zip(failing, passing, strict=False) for row in pair]
    queue += failing[len(passing) :] + passing[len(failing) :]
    queue = queue[:MAX_PROBED_IDS]
    present: set[str] = set()
    found: list[dict] = []
    for start in range(0, len(queue), MAX_PROBE_BATCH):
        batch = queue[start : start + MAX_PROBE_BATCH]
        present |= _present(project, unit, batch, run)
        found = _pair_up(
            [r for r in failing if str(r["unit_id"]) in present],
            [r for r in passing if str(r["unit_id"]) in present],
        )
        if len(found) >= MAX_TRIES:
            break
    return found[:MAX_TRIES]


def _pair_up(failing: list[dict], passing: list[dict]) -> list[dict]:
    """Each failing session with the change, in order, with the first
    passing session without it on the same day and other-lane value not
    taken yet."""
    spare: dict[tuple, list[dict]] = defaultdict(list)
    for row in passing:
        spare[(row["day"], row["peer"])].append(row)
    found = []
    for row in failing:
        others = spare.get((row["day"], row["peer"]))
        if others:
            found.append({"day": utc(row["day"]), "a": others.pop(0), "b": row})
    return found


def _example(project, metric: dict, rows: list[dict], good: bool, run):
    """The first pair that went worse whose two transcripts can both be
    shown, of the first MAX_TRIES whose units still have spans, a pair whose
    other session answered the same tool as the failing reply first; None
    with none."""
    unit = str(metric.get("unit") or "sessions")
    try:
        tries = _readable_pairs(project, unit, rows, good, run)
        ids = [str(pair[side]["unit_id"]) for pair in tries for side in ("a", "b")]
        texts = _texts(project, unit, ids) if ids else {}
    except events.NotConnected:
        return None
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        return None
    one = measures.unit_words(project, unit)["one"]
    calls = {
        unit_id
        for unit_id, text in texts.items()
        if transcript.holds_call(getattr(text, "content", ""))
    }
    quotes = _quotes(project, unit, calls & {str(p["b"]["unit_id"]) for p in tries})
    readable = []
    for pair in tries:
        a, b = pair["a"], pair["b"]
        a_id, b_id = str(a["unit_id"]), str(b["unit_id"])
        failed = _messages(texts.get(b_id), unit, b.get("broke_turn"), quotes.get(b_id))
        passed = _messages(texts.get(a_id), unit, None)
        if failed is None or passed is None:
            continue
        at_b = _marked(failed, None, b_id in calls)
        if at_b is None:
            continue
        # The other session's reply to the same tool, when it got one, is
        # the turn the failing reply differs from; else its reply of the
        # same exchange.
        at_a = same = _answer_to(passed, _tool_answered(failed, at_b))
        if same is None:
            at_a = _marked(passed, failed[at_b].get("turn"), a_id in calls)
        if at_a is None:
            continue
        readable.append((same is None, a, b, failed, passed, at_a, at_b))
    # Pairs whose two sessions answered the same tool first, in their order.
    for _, a, b, failed, passed, at_a, at_b in sorted(readable, key=lambda r: r[0]):
        sides = {
            "before": (a, texts[str(a["unit_id"])], passed, at_a),
            "after": (b, texts[str(b["unit_id"])], failed, at_b),
        }
        traces = []
        example: dict[str, Any] = {}
        for name, (row, text, messages, at) in sides.items():
            turn = messages[at].get("turn")
            trace = _trace_of(text, unit, str(row["unit_id"]), turn)
            traces.append(trace)
            example[name] = {
                "label": _label(row.get("name"), _words(project, metric, unit, row)),
                "trace_id": trace,
                "turns": _turns(messages, at),
                "tools": _tools(messages),
            }
        sessions = [] if unit == "traces" else [str(a["unit_id"]), str(b["unit_id"])]
        spans = [{"trace_session_id": session} for session in sessions]
        if not all(traces) or pairs._deleted(project.id, traces, spans):
            continue
        arrived: list = [
            getattr(sides[name][1], "source_created_at", None)
            for name in ("before", "after")
        ]
        example[pairs.ARRIVED] = (
            min(arrived) if all(stamp is not None for stamp in arrived) else None
        )
        example["user_word"] = USER_WORDS.get(one, "")
        return example
    return None


def compare(
    project, metric, start, end, event, peers=None, *, worse_change=True, run=None
) -> dict:
    """``{flips, example_pair, pairs_reason}`` for the change ``event``
    inside the topic over ``[start, end)``, as ``pairs.compare`` answers
    for traces. ``flips`` is ``{worse, better, same, matched_on}`` and
    ``example_pair`` is ``{before, after, source_created_at, user_word}``,
    each side ``{label, trace_id, turns: [{role, text, differs}], tools}``,
    ``tools`` the names of the tools its whole session called: the
    first pair that went worse, when the change made the measure worse
    (``worse_change``); a change for the better shows none. Both are None
    with a ``pairs_reason`` when the measure has no failing session
    (``not_pass_fail``) or there are under MIN_PAIRS pairs
    (``too_few_pairs``). ``run`` reads ClickHouse (``events.connected_rows``
    by default); with no cluster there is no example, and the counts stand."""
    run = run or events.connected_rows
    result: dict = {"flips": None, "example_pair": None, "pairs_reason": None}
    good = outcome_of(metric)
    if good is None:
        result["pairs_reason"] = pairs.NOT_PASS_FAIL
        return result
    values = lane_values(project, event, peers)
    rows = _ranked(project, metric, start, end, *values) if values else []
    found = matched(rows, good)
    if len(found) < MIN_PAIRS:
        result["pairs_reason"] = pairs.TOO_FEW_PAIRS
        return result
    flips = [pair["flip"] for pair in found]
    result["flips"] = {
        pairs.WORSE: flips.count(pairs.WORSE),
        pairs.BETTER: flips.count(pairs.BETTER),
        pairs.SAME: flips.count(pairs.SAME),
        "matched_on": MATCHED_ON[values[0]] if values else "",
    }
    if worse_change and result["flips"][pairs.WORSE]:
        result["example_pair"] = _example(project, metric, rows, good, run)
    return result
