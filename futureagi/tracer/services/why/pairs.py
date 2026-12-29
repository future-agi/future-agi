"""Matched pairs: a run that had a change against a run that did not, on the
same UTC day and in the same cell, and whether the outcome flipped between
them.

A cell is the run's service, the name of its root span and the name of its
first tool span; it says nothing about what the user asked. Within each day,
cell and side the runs are ranked by the hash of their trace id and the runs
of the same rank pair up, so the same spans give the same pairs. At most
``MAX_PAIRS`` pairs are counted.

A run failed when one of its spans errored or, for a pass/fail eval, when that
eval failed it. A pair went ``worse`` when only the run with the change
failed, ``better`` when only the other run did, and stayed the ``same``
otherwise. Under ``MIN_PAIRS`` pairs there are no counts, only a reason; when
a side has fewer runs than that, nothing is read.

The example is the first pair that went worse, as two short transcripts: the
user's message to the first LLM call, then each LLM reply and tool reply in
start order, at most ``MAX_TURNS`` turns a side. Each turn is read by its
speaker: the user's message from a user message (a structured input with none,
such as a system prompt alone, gives no user turn), the LLM's reply from its
output and the tool's from a tool message or the tool's output. Credentials are
masked before anything is compared or cut. The first turn past the user's
where the two runs differ is marked on both sides, compared on the text read,
and then every turn is cut to ``MAX_TURN_CHARS`` characters; the marked turn's
excerpt starts near the first difference when a cut from its start would hide
it. There is no example when either run's trace or session was deleted, or
that cannot be checked.

While the trajectory store is readable, a deduplicated span stores only a
short preview of its text: the transcript read then selects content refs,
and each turn's text is rebuilt from the span's items, cut as the read cuts
inline text (``trajectory_refs.hydrate_ref_prefixes``). A side that cannot
be rebuilt (its items are gone, the kill switch) is marked unavailable on
its span; a run whose turns would need such a side gives no example, so a
preview is never shown or compared as a run's words, and neither is an
empty turn in its place. The example also keeps when the first stored copy of
any span of its two runs arrived (``source_created_at``), however often a
span was updated since, which a saved explanation's retention cutoff is read
against; the behaviour API leaves it out (``shown``). The transcript text is
returned to the caller only; nothing here logs it.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from os.path import commonprefix
from typing import Any
from uuid import UUID

import structlog

from simulate.services.hosted_harness_diagnostics import redact_log_text
from tracer.services.analysis_retention import (
    AnalysisSourceExpired,
    deleted_source_ids,
    source_time,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders import why_behaviour
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    pinned_read_state,
    read_state_snapshot,
)
from tracer.services.instant_eval_rows import (
    _MESSAGE_ROLES,
    _USER_CONTENT,
    _USER_ROLES,
    _as_message,
    _chat_messages,
    agent_text,
    message_text,
)
from tracer.services.why.lanes import utc

logger = structlog.get_logger(__name__)

# Pairs a comparison needs for its counts to say anything.
MIN_PAIRS = 20
MAX_PAIRS = why_behaviour.MAX_PAIRS
TOO_FEW_PAIRS = "too_few_pairs"
# The eval is not pass/fail, so a run has no pass to flip.
NOT_PASS_FAIL = "not_pass_fail"
# The pairs read ran out of budget or could not reach the cluster; the rows
# and path still stand.
UNREADABLE = "pairs_unreadable"
REASONS = (TOO_FEW_PAIRS, NOT_PASS_FAIL, UNREADABLE)
WORSE = "worse"
BETTER = "better"
SAME = "same"
MATCHED_ON = "same day, service, entry span and first tool"
USER = "user"
AGENT = "assistant"
TOOL = "tool"
ROLES = (USER, AGENT, TOOL)
# The roles of a tool's reply in a chat message.
TOOL_ROLES = ("tool", "function")
MAX_TURNS = 6
MAX_TURN_CHARS = 280
# Characters kept before the first difference when an excerpt starts there.
LEAD_CHARS = 40
ELLIPSIS = "…"
# How each side of the example names its run's outcome: (passed, failed).
ERROR_WORDS = ("no error", "error")
EVAL_WORDS = ("pass", "fail")
# A run that starts late in its day may go on past midnight.
TRANSCRIPT_SPAN = timedelta(days=2)
# Where the example keeps when the first stored copy of a span of its runs
# arrived.
ARRIVED = "source_created_at"
# The surface a transcript's rebuilt sides are reported under.
SURFACE = "why_example"
# A span side whose full text could not be rebuilt: its ``*_text`` is ""
# and this flag is set, so no turn is read from it.
UNAVAILABLE = {"input": "input_unavailable", "output": "output_unavailable"}
# An items query callback: one statement and its params, dict rows back.
ItemsQuery = Callable[[str, dict[str, Any]], list[dict[str, Any]]]


def eval_outcome(config_id, pass_fail: bool) -> dict:
    """The outcome of an eval the caller has checked belongs to the project:
    its config id and whether it is a pass/fail eval."""
    return {"config_id": str(config_id), "pass_fail": pass_fail}


def flips_on_pass(metric: dict) -> bool:
    """Whether a saved eval metric has a failing side its pass reads: a
    pass/fail eval whose verdict is not reversed."""
    return metric.get("output") == PASS_FAIL and not metric.get("reverse_output")


def outcome_for_metric(metric: dict) -> dict:
    """The behaviour outcome of a saved eval metric the caller has checked
    belongs to the project."""
    return eval_outcome(metric["id"], flips_on_pass(metric))


def _flip(row) -> str:
    before, after = bool(row["a_failed"]), bool(row["b_failed"])
    if before == after:
        return SAME
    return WORSE if after else BETTER


def _content(content) -> str:
    """A message's content as text: nothing when it is null, and its JSON
    when ingest parsed it into an object or an array."""
    if content is None:
        return ""
    return content if isinstance(content, str) else json.dumps(content)


def _said_by(parsed, roles) -> str | None:
    """The content of the last message from one of ``roles`` when ``parsed``
    is one chat message or a chat (a message role among its messages);
    nothing when it is a chat with no message from them; None when it is not
    a chat."""
    if isinstance(parsed, dict) and "messages" not in parsed:
        single = _as_message(parsed)
        messages = None if single is None else [single]
    else:
        messages = _chat_messages(parsed)
    if not messages or not any(role in _MESSAGE_ROLES for role, _ in messages):
        return None
    for role, content in reversed(messages):
        if role in roles:
            return _content(content)
    return ""


def _user_text(value) -> str:
    """The user's message in an LLM call's input. Plain text is the message.
    A chat gives its last user message, or nothing with none (a system prompt
    alone); input the read cut mid-JSON gives the user message found in it,
    or nothing; any other object gives the text field ``message_text`` finds
    in it, or nothing."""
    text = str(value or "")
    stripped = text.strip()
    if stripped[:1] not in ("[", "{"):
        return text
    try:
        parsed = json.loads(stripped)
    except ValueError:
        match = _USER_CONTENT.search(stripped)
        if match is None:
            return ""
        try:
            return str(json.loads(f'"{match.group(1)}"'))
        except ValueError:
            return match.group(1)
    said = _said_by(parsed, _USER_ROLES)
    if said is not None:
        return said
    found = message_text(stripped)
    return "" if found is stripped else found


def _tool_text(value) -> str:
    """A tool span's reply. A tool message, or a chat holding one, gives the
    last tool message's content, and a chat with none gives nothing, so no
    other speaker's words read as the tool's; anything else, plain text or a
    result object, reads as a reply does (``agent_text``)."""
    text = str(value or "")
    stripped = text.strip()
    if stripped[:1] in ("[", "{"):
        try:
            said = _said_by(json.loads(stripped), TOOL_ROLES)
        except ValueError:
            said = None
        if said is not None:
            return said
    return agent_text(text)


def _read(extract, value) -> str:
    """A span's text as ``extract`` finds it, on one line and with
    credentials masked; nothing when it cannot be read."""
    try:
        text = extract(value)
    except (ValueError, TypeError, RecursionError):
        return ""
    return redact_log_text(" ".join(str(text or "").replace("\x00", " ").split()))


def _cut(text: str, at: int = 0) -> str:
    """``text`` cut to MAX_TURN_CHARS characters. When ``at``, where it first
    differs from the other run's turn, is past what a cut from its start
    shows, the excerpt starts LEAD_CHARS before it, so the difference shows."""
    if len(text) <= MAX_TURN_CHARS:
        return text
    if at < MAX_TURN_CHARS - LEAD_CHARS:
        return text[: MAX_TURN_CHARS - 1].rstrip() + ELLIPSIS
    rest = text[at - LEAD_CHARS :]
    if len(rest) < MAX_TURN_CHARS:
        return ELLIPSIS + rest
    return ELLIPSIS + rest[: MAX_TURN_CHARS - 2].rstrip() + ELLIPSIS


def _side(span, side: str, extract) -> str | None:
    """One side of a span read by ``extract`` (``_read``); None when its full
    text could not be rebuilt (``UNAVAILABLE``)."""
    if span.get(UNAVAILABLE[side]):
        return None
    return _read(extract, span[f"{side}_text"])


def _turns(spans) -> list[dict] | None:
    """A run's turns from its LLM and tool spans in start order: the user's
    message to the first LLM call, then each reply, up to MAX_TURNS, their
    text whole. None when one of those turns would be read from a side whose
    full text could not be rebuilt: the run's words are not known."""
    calls = [span for span in spans if span["observation_type"] == "llm"]
    said = [(USER, _side(calls[0], "input", _user_text))] if calls else []
    for span in spans:
        if span["observation_type"] == "llm":
            said.append((AGENT, _side(span, "output", agent_text)))
        else:
            said.append((TOOL, _side(span, "output", _tool_text)))
    kept = [(role, text) for role, text in said if text is None or text]
    kept = kept[:MAX_TURNS]
    if any(text is None for _, text in kept):
        return None
    return [{"role": role, "text": text, "differs": False} for role, text in kept]


def _mark(before: list[dict], after: list[dict]) -> int:
    """Marks, on both sides, the first turn where the runs differ in role or
    text, or one has no turn, and returns where the two texts first differ:
    0 when their roles do or one side has no turn. The user's turns are left
    out: two runs are two users, so their words say nothing of the change."""
    sides = [
        [turn for turn in side if turn["role"] != USER] for side in (before, after)
    ]
    for index in range(max(len(side) for side in sides)):
        pair = [side[index] if index < len(side) else None for side in sides]
        first, second = pair
        at = 0
        if first is not None and second is not None:
            if (first["role"], first["text"]) == (second["role"], second["text"]):
                continue
            if first["role"] == second["role"]:
                at = len(commonprefix([first["text"], second["text"]]))
        for turn in pair:
            if turn is not None:
                turn["differs"] = True
        return at
    return 0


def _spellings(value) -> set[str]:
    """An id as given, and as a UUID with and without dashes when it is
    one."""
    try:
        parsed = UUID(str(value))
    except ValueError:
        return {str(value)}
    return {str(value), str(parsed), parsed.hex}


def _deleted(project_id, traces, spans) -> bool:
    """Whether either run's trace, or a session its spans record, was
    deleted, or that cannot be checked."""
    sessions = {
        str(span["trace_session_id"]) for span in spans if span.get("trace_session_id")
    }
    try:
        gone_traces, gone_sessions = deleted_source_ids(project_id, traces, sessions)
    except AnalysisSourceExpired:
        return True
    asked = [*traces, *sessions]
    gone = gone_traces | gone_sessions
    return any(_spellings(value) & gone for value in asked)


def _arrived(rows, traces) -> datetime | None:
    """When the earlier of ``traces`` first arrived, from the arrival read's
    ``rows``; None when one of them has no row or its arrival is not
    known."""
    first = {str(row["trace_id"]): source_time(row.get("arrived")) for row in rows}
    stamps = [first.get(trace) for trace in traces]
    known = [stamp for stamp in stamps if stamp is not None]
    if not stamps or len(known) < len(stamps):
        return None
    return min(known)


def shown(found: dict) -> dict:
    """A behaviour read as the behaviour API answers it: its example without
    when the runs arrived, which only a saved explanation keeps."""
    example = found.get("example_pair")
    if not isinstance(example, dict):
        return found
    kept = {
        key: (
            {
                name: value
                for name, value in side.items()
                if name not in {"session_id", "session_ids"}
            }
            if isinstance(side, dict)
            else side
        )
        for key, side in example.items()
        if key != ARRIVED
    }
    return {**found, "example_pair": kept} if kept != example else found


def _items_query() -> ItemsQuery:
    """The items read that rebuilds a transcript's sides: bounded statements
    on the CH25 cluster (``trajectory_refs.analytics_items_query``)."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trajectory_refs import analytics_items_query

    return analytics_items_query(V2AnalyticsQueryService())


def _hydrate(spans: list[dict], state) -> None:
    """Each content ref of the transcript read turned back into text, in
    place, under ``state`` (the state the read was built with): the first
    ``MAX_TEXT_CHARS`` characters of the side's full text, as the read cuts
    inline text, from batched items reads that stop once each cut is whole.

    Only the sides a run's turns read are rebuilt: the input of each trace's
    first LLM span and every span's output. Any other input is never read,
    so it becomes "" unread. A side that cannot be rebuilt becomes "" and is
    marked (``UNAVAILABLE``), never left as its preview. Raises
    ``TrajectoryHydrationUnavailable`` when the items cannot be read now."""
    from tracer.services.clickhouse.v2.trajectory_refs import (
        UNIT_CHARS,
        hydrate_ref_prefixes,
        is_content_ref,
    )

    first_calls: set[int] = set()
    seen: set[str] = set()
    for index, span in enumerate(spans):
        trace = str(span["trace_id"])
        if span["observation_type"] == "llm" and trace not in seen:
            seen.add(trace)
            first_calls.add(index)
    query: ItemsQuery | None = None
    for side in ("input", "output"):
        key = f"{side}_text"
        wanted: list[dict] = []
        for index, span in enumerate(spans):
            if not is_content_ref(span.get(key)):
                continue
            if side == "input" and index not in first_calls:
                span[key] = ""
                continue
            wanted.append(span)
        if not wanted:
            continue
        if query is None:
            query = _items_query()
        with pinned_read_state(state):
            texts = hydrate_ref_prefixes(
                [span[key] for span in wanted],
                column=side,
                limit=why_behaviour.MAX_TEXT_CHARS,
                unit=UNIT_CHARS,
                query_fn=query,
                state=state,
                surface=SURFACE,
            )
        for span, text in zip(wanted, texts, strict=True):
            if text.missing:
                span[key] = ""
                span[UNAVAILABLE[side]] = True
            else:
                span[key] = text.text


def _transcript(project_id, since, until, traces, run) -> list[dict]:
    """The transcript read of ``traces``: while the trajectory store is
    readable it selects content refs, rebuilt here (``_hydrate``) under the
    one read state the statement was built with."""
    with read_state_snapshot() as state:
        refs = state.projects_pointers
        statement = why_behaviour.transcript_query(
            project_id, since, until, traces, refs=refs
        )
        spans: list[dict] = run(*statement)
        if refs:
            spans = [dict(span) for span in spans]
            _hydrate(spans, state)
    return spans


def _example(project_id, start, end, pair, labels, words, run) -> dict | None:
    """The pair's two transcripts and when the first stored copy of a span
    of either run arrived (``ARRIVED``, from one read over both runs), or
    None when a side has no turn, a read is over its budget, a turn's full
    text cannot be read (now, or at all), or either run's trace or session
    was deleted."""
    day = utc(pair["day"])
    since = max(utc(start), day)
    until = min(utc(end), day + TRANSCRIPT_SPAN)
    traces = (str(pair["a_trace"]), str(pair["b_trace"]))
    try:
        spans = _transcript(project_id, since, until, traces, run)
    except TrajectoryHydrationUnavailable as exc:
        logger.warning(
            "why_example_text_unreadable", project_id=str(project_id), code=exc.code
        )
        return None
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        return None
    before, after = (
        _turns([span for span in spans if str(span["trace_id"]) == trace])
        for trace in traces
    )
    if before is None or after is None:
        # A turn's full text is gone: no example rather than a preview.
        logger.warning("why_example_text_unavailable", project_id=str(project_id))
        return None
    if not before or not after or _deleted(project_id, traces, spans):
        return None
    try:
        arrivals = run(*why_behaviour.arrival_query(project_id, since, until, traces))
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        return None
    at = _mark(before, after)
    for turn in (*before, *after):
        turn["text"] = _cut(turn["text"], at if turn["differs"] else 0)
    example: dict = {
        side: {
            "label": f"{label} · {word}",
            "trace_id": trace,
            "session_ids": list(
                dict.fromkeys(
                    str(span["trace_session_id"])
                    for span in spans
                    if str(span.get("trace_id")) == trace
                    and span.get("trace_session_id")
                )
            ),
            "turns": turns,
        }
        for side, label, word, trace, turns in (
            ("before", labels[0], words[0], traces[0], before),
            ("after", labels[1], words[1], traces[1], after),
        )
    }
    example[ARRIVED] = _arrived(arrivals, traces)
    return example


def compare(
    project_id, start, end, candidate, days, labels, run, outcome=None, most=None
) -> dict:
    """``{flips, example_pair, pairs_reason}``.

    ``flips`` is ``{worse, better, same, matched_on}`` over the matched pairs
    on ``days``, and ``example_pair`` is ``{before, after, source_created_at}``,
    each side ``{label, trace_id, turns: [{role, text, differs}]}``, for the
    first pair that went worse, or None. ``labels`` names side a and side b. ``outcome``
    is None for the error flag, or ``eval_outcome``. ``most`` is the runs of
    the smaller side, which no count of pairs can pass. Both are None with a
    ``pairs_reason`` when the eval is not pass/fail (``not_pass_fail``,
    nothing read), the pairs read is over its budget (``pairs_unreadable``)
    or there are under MIN_PAIRS pairs (``too_few_pairs``; nothing read when
    ``most`` is under it).
    """
    result: dict = {"flips": None, "example_pair": None, "pairs_reason": None}
    config_id, words = None, ERROR_WORDS
    if outcome is not None:
        if not outcome["pass_fail"]:
            result["pairs_reason"] = NOT_PASS_FAIL
            return result
        config_id, words = outcome["config_id"], EVAL_WORDS
    if most is not None and most < MIN_PAIRS:
        result["pairs_reason"] = TOO_FEW_PAIRS
        return result
    query = why_behaviour.pairs_query(
        project_id, start, end, candidate, days, config_id
    )
    try:
        read = run(*query)
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        result["pairs_reason"] = UNREADABLE
        return result
    rows = sorted(read, key=lambda row: (int(row["pair_hash"]), row["b_trace"]))
    if len(rows) < MIN_PAIRS:
        result["pairs_reason"] = TOO_FEW_PAIRS
        return result
    flips = [_flip(row) for row in rows]
    result["flips"] = {
        WORSE: flips.count(WORSE),
        BETTER: flips.count(BETTER),
        SAME: flips.count(SAME),
        "matched_on": MATCHED_ON,
    }
    if WORSE in flips:
        worse = rows[flips.index(WORSE)]
        result["example_pair"] = _example(
            project_id, start, end, worse, labels, words, run
        )
    return result
