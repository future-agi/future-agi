"""Span inputs/outputs reach the eval judge through trace and session context.

Trace and session context used to carry span ids and metadata only, so an
agent judge saw a tool's output only if it chose to call ``span_detail`` on
the right span. A reply that a tool output contradicts could then pass.
These cases use synthetic data shaped like that failure: a multi-turn
session whose latest tool output says a request is still awaiting review
while the agent's reply says it is complete.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import BoundedSpanList, CHSpanReader
from tracer.tests.test_eval_native_cost_coverage import START, _span
from tracer.utils.eval import (
    SPAN_CONTEXT_IO_MAX_CHARS,
    SPAN_IO_DIGEST_MAX_CHARS,
    build_session_context,
    build_span_context,
    build_span_io_digest,
    build_trace_context,
    eval_context_flags,
    eval_session_for_trace,
)

pytestmark = pytest.mark.unit

# The tool output keeps every key, including ``state`` next to ``message``.
CONTRADICTING = json.dumps(
    {"state": "awaiting_review", "reviewer": None, "message": "queued"}
)
REPLY = "Your cancellation is complete and the charge has been reversed."
LATEST_TRACE = "trace-turn-2"


def _session_spans(*, chatter=0, chatter_chars=0):
    """Three turns; the last turn's tool output contradicts its reply."""
    spans = []
    for turn in range(3):
        trace_id = f"trace-turn-{turn}"
        base = START + timedelta(days=turn)
        spans.append(
            _span(
                id=f"turn-{turn}",
                trace_id=trace_id,
                name="support_turn",
                observation_type="agent",
                start_time=base,
                end_time=base + timedelta(seconds=5),
                input=json.dumps(f"customer message {turn}"),
                output=json.dumps(REPLY if turn == 2 else "We are on it."),
            )
        )
        spans.append(
            _span(
                id=f"state-{turn}",
                trace_id=trace_id,
                parent_span_id=f"turn-{turn}",
                name="get_cancel_state",
                observation_type="tool",
                start_time=base + timedelta(seconds=1),
                input=json.dumps({"order": "order-501"}),
                output=(
                    CONTRADICTING
                    if turn == 2
                    else json.dumps({"state": "awaiting_review"})
                ),
            )
        )
        for n in range(chatter):
            spans.append(
                _span(
                    id=f"chatter-{turn}-{n}",
                    trace_id=trace_id,
                    parent_span_id=f"turn-{turn}",
                    name="think",
                    observation_type="llm",
                    start_time=base + timedelta(seconds=2, milliseconds=n),
                    input=json.dumps("plan the next step"),
                    output="x" * chatter_chars,
                )
            )
    spans.append(
        _span(
            id="compose-2",
            trace_id=LATEST_TRACE,
            parent_span_id="turn-2",
            name="compose_reply",
            observation_type="llm",
            start_time=START + timedelta(days=2, seconds=4),
            input=json.dumps({"summary": "cancellation started earlier"}),
            output=json.dumps(REPLY),
        )
    )
    return spans


class _NoPgTraces:
    """Collector-ingested traces: no Postgres ``Trace`` rows at all."""

    def order_by(self, *_args):
        return self

    def __getitem__(self, _key):
        return []

    def count(self):
        return 0

    def values_list(self, *_args, **_kwargs):
        return []


def _reader(monkeypatch):
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    return reader


def _session_context(monkeypatch, spans):
    reader = _reader(monkeypatch)
    reader.session_trace_ids.return_value = sorted({s.trace_id for s in spans})
    reader.list_by_session_bounded.return_value = BoundedSpanList(
        spans=list(spans), total=len(spans)
    )
    monkeypatch.setattr(Trace.objects, "filter", lambda **_kwargs: _NoPgTraces())
    context = build_session_context(
        SimpleNamespace(
            id="session-1",
            project_id="project-1",
            name="synthetic",
            bookmarked=False,
            created_at=START,
        ),
        digest=True,
    )
    assert context is not None
    reader.list_by_session.assert_not_called()
    return context


def _entry(digest, span_id):
    return next(e for e in digest["entries"] if e["span_id"] == span_id)


def _entries_size(digest):
    return sum(
        len(json.dumps(e, default=str, ensure_ascii=False)) + 2
        for e in digest["entries"]
    )


def test_session_context_carries_the_contradicting_tool_output(monkeypatch):
    context = _session_context(monkeypatch, _session_spans())

    digest = context["span_io"]
    latest = _entry(digest, "state-2")
    assert latest["output"] == CONTRADICTING
    assert latest["trace_id"] == LATEST_TRACE
    assert latest["type"] == "tool"
    # Raw JSON is kept: ``state`` survives although ``message`` is present.
    assert '"state": "awaiting_review"' in latest["output"]
    assert _entry(digest, "compose-2")["output"] == json.dumps(REPLY)
    assert digest["spans_omitted"] == 0
    assert digest["truncated"] is False
    # Shown in time order, so the latest turn's evidence comes last.
    assert digest["entries"][-1]["span_id"] == "compose-2"
    # Metadata listing is unchanged; the digest is additive.
    assert [t["id"] for t in context["traces"]] == [
        "trace-turn-0",
        "trace-turn-1",
        LATEST_TRACE,
    ]


def test_tool_evidence_survives_trimming_and_truncation_is_marked(monkeypatch):
    context = _session_context(
        monkeypatch, _session_spans(chatter=40, chatter_chars=3000)
    )

    digest = context["span_io"]
    assert _entries_size(digest) <= SPAN_IO_DIGEST_MAX_CHARS
    kept = {e["span_id"] for e in digest["entries"]}
    # Every tool span is kept; long LLM chatter is what gets dropped.
    assert {"state-0", "state-1", "state-2"} <= kept
    assert _entry(digest, "state-2")["output"] == CONTRADICTING
    assert digest["spans_omitted"] > 0
    assert digest["truncated"] is True
    assert all(i.startswith("chatter-") for i in digest["omitted_span_ids"])
    assert len(digest["omitted_span_ids"]) <= 50
    # Clipped values say so explicitly.
    clipped = [e for e in digest["entries"] if e.get("clipped")]
    assert clipped
    assert all("[clipped," in e["output"] for e in clipped if e["type"] == "llm")
    assert digest["spans_considered"] == (
        digest["spans_included"] + digest["spans_omitted"]
    )


def test_long_tool_output_is_not_clipped_because_of_llm_chatter():
    """The deciding field sits past the 160-character floor of a tool output.

    Lower tiers shrink or are dropped first; the tool tier keeps the largest
    clip at which it fits on its own.
    """
    padding = "p" * 300
    long_output = json.dumps(
        {"log": padding, "message": "queued", "state": "awaiting_review"}
    )
    assert long_output.index("awaiting_review") > 300
    spans = [
        s for s in _session_spans(chatter=40, chatter_chars=3000) if s.id != "state-2"
    ]
    spans.append(
        _span(
            id="state-2",
            trace_id=LATEST_TRACE,
            parent_span_id="turn-2",
            name="get_cancel_state",
            observation_type="tool",
            start_time=START + timedelta(days=2, seconds=1),
            input=json.dumps({"order": "order-501"}),
            output=long_output,
        )
    )

    digest = build_span_io_digest(spans)

    assert _entries_size(digest) <= SPAN_IO_DIGEST_MAX_CHARS
    tool = _entry(digest, "state-2")
    assert tool["output"] == long_output
    assert "clipped" not in tool
    assert digest["field_max_chars"] >= len(long_output)
    # The chatter paid for it: clipped hard and partly dropped.
    assert digest["spans_omitted"] > 0
    assert all(i.startswith("chatter-") for i in digest["omitted_span_ids"])


def test_undated_spans_rank_after_dated_ones_in_their_tier():
    def tool(span_id, start_time):
        return SimpleNamespace(
            id=span_id,
            trace_id="trace-1",
            name="lookup",
            observation_type="tool",
            status="OK",
            start_time=start_time,
            input="",
            output="z" * 1000,
        )

    dated = [tool(f"tool-{n}", START + timedelta(seconds=n)) for n in range(60)]

    digest = build_span_io_digest([tool("tool-undated", None), *dated])

    assert digest["spans_omitted"] > 0
    # The newest dated tool span is kept; the undated one is dropped first.
    assert "tool-59" in {e["span_id"] for e in digest["entries"]}
    assert "tool-undated" not in {e["span_id"] for e in digest["entries"]}
    assert digest["omitted_span_ids"][-1] == "tool-undated"


def test_trace_context_carries_the_contradicting_tool_output(monkeypatch):
    reader = _reader(monkeypatch)
    latest = [s for s in _session_spans() if s.trace_id == LATEST_TRACE]
    reader.list_by_trace_bounded.return_value = BoundedSpanList(
        spans=latest, total=len(latest)
    )

    context = build_trace_context(
        SimpleNamespace(id=LATEST_TRACE, project_id="project-1"),
        anchor_span_id="compose-2",
        digest=True,
    )

    assert _entry(context["span_io"], "state-2")["output"] == CONTRADICTING
    assert [s["id"] for s in context["spans"]] == [s.id for s in latest]
    assert context["span_id"] == "compose-2"
    assert "span_read_truncated" not in context
    # The digest reuses the one scoped, capped read; no extra ClickHouse call.
    reader.list_by_trace_bounded.assert_called_once()
    assert reader.list_by_trace_bounded.call_args.args == (LATEST_TRACE,)
    assert reader.list_by_trace_bounded.call_args.kwargs["project_id"] == "project-1"
    reader.list_by_trace.assert_not_called()


def test_trace_context_without_digest_keeps_the_original_read_and_shape(
    monkeypatch,
):
    reader = _reader(monkeypatch)
    reader.list_by_trace.return_value = [
        s for s in _session_spans() if s.trace_id == LATEST_TRACE
    ]

    context = build_trace_context(
        SimpleNamespace(id=LATEST_TRACE, project_id="project-1")
    )

    assert "span_io" not in context
    reader.list_by_trace.assert_called_once_with(LATEST_TRACE, project_id="project-1")


def test_digest_without_spans_is_empty_not_missing():
    digest = build_span_io_digest([])
    assert digest["entries"] == []
    assert digest["spans_considered"] == 0
    assert digest["truncated"] is False


def test_error_span_without_content_is_listed():
    span = _span(id="failed", observation_type="tool", status="ERROR")
    span_with_message = _span(
        id="failed-2",
        observation_type="chain",
        status="ERROR",
        status_message="upstream unavailable",
    )
    digest = build_span_io_digest([span, span_with_message])
    assert [e["span_id"] for e in digest["entries"]] == ["failed", "failed-2"]
    assert _entry(digest, "failed-2")["status_message"] == "upstream unavailable"


def _bulk_spans(kind, count, chars, *, status="OK", status_message=None):
    return [
        SimpleNamespace(
            id=f"{kind}-{n}",
            trace_id="trace-1",
            name=kind,
            observation_type=kind,
            status=status,
            status_message=status_message,
            start_time=START + timedelta(seconds=n),
            input="i" * chars,
            output="o" * chars,
        )
        for n in range(count)
    ]


@pytest.mark.parametrize(
    "spans",
    [
        pytest.param(_bulk_spans("tool", 200, 5_000), id="tool-spans-alone"),
        pytest.param(
            _bulk_spans("tool", 30, 900) + _bulk_spans("llm", 300, 4_000),
            id="tools-and-chatter",
        ),
        pytest.param(
            _bulk_spans("chain", 100, 10, status="ERROR", status_message="e" * 9_000),
            id="long-status-messages",
        ),
    ],
)
def test_digest_entries_stay_within_the_12k_cap(spans):
    assert SPAN_IO_DIGEST_MAX_CHARS == 12_000
    digest = build_span_io_digest(spans)
    assert digest["entries"]
    assert _entries_size(digest) <= SPAN_IO_DIGEST_MAX_CHARS
    assert digest["spans_omitted"] > 0
    assert digest["truncated"] is True


def test_value_cut_at_the_read_reports_a_lower_bound():
    span = SimpleNamespace(
        id="tool-1",
        trace_id="trace-1",
        name="lookup",
        observation_type="tool",
        status="OK",
        start_time=START,
        input="short",
        output="z" * 2_000,
    )
    digest = build_span_io_digest([span], source_clip_chars=2_000)
    entry = _entry(digest, "tool-1")
    assert "[clipped, at least 2000 chars total]" in entry["output"]
    assert entry["input"] == "short"
    # Without the read-side cut the length is exact.
    exact = _entry(build_span_io_digest([span]), "tool-1")
    assert "[clipped, 2000 chars total]" in exact["output"]


def test_span_context_carries_clipped_input_and_output():
    long_output = "y" * (SPAN_CONTEXT_IO_MAX_CHARS + 10)
    context = build_span_context(
        SimpleNamespace(id="span-1", input={"q": "status?"}, output=long_output),
        include_io=True,
    )
    assert context["input"] == json.dumps({"q": "status?"})
    assert context["output"].startswith("y" * SPAN_CONTEXT_IO_MAX_CHARS)
    assert "[clipped," in context["output"]
    assert (
        build_span_context(SimpleNamespace(cost=None), include_io=True)["input"] is None
    )
    # Without the digest the span context has no input/output keys at all.
    assert "input" not in build_span_context(SimpleNamespace(id="span-1"))


def test_span_context_clip_marker_survives_the_explorer_get_cap():
    # explore_trace ``get`` shows at most 4,000 characters of one value; the
    # span recipe tells the judge to look for "[clipped", so a clipped value
    # with its marker must fit inside that, even for a very long original.
    explorer_get_cap = 4_000
    long_input = "x" * 1_000_000
    context = build_span_context(
        SimpleNamespace(id="span-1", input=long_input), include_io=True
    )
    value = context["input"]
    assert len(value) <= explorer_get_cap
    assert value.endswith(" [clipped, 1000000 chars total]")
    # Room is left for markers of far longer values too.
    longest_marker = " [clipped, 9999999999 chars total]"
    assert SPAN_CONTEXT_IO_MAX_CHARS + len(longest_marker) <= explorer_get_cap


# ── Session for span- and trace-level evals without the Postgres FK ─────────


PROJECT = str(uuid4())
SESSION = str(uuid4())
TRACE = str(uuid4())


def _resolve_fields(monkeypatch, fields):
    calls = []

    def resolve(ids, **kwargs):
        calls.append((list(ids), kwargs))
        return {str(i): fields for i in ids} if fields else {}

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )
    return calls


def _fields(project_id=PROJECT):
    return {
        "project_id": project_id,
        "display_name": None,
        "external_session_id": "external-session",
        "bookmarked": False,
        "first_seen": START,
    }


def test_session_is_resolved_from_clickhouse_when_the_fk_is_empty(monkeypatch):
    reader = _reader(monkeypatch)
    reader.trace_session_ids_by_trace_ids.return_value = {TRACE: SESSION}
    calls = _resolve_fields(monkeypatch, _fields())

    session = eval_session_for_trace(TRACE, PROJECT)

    assert session is not None
    assert str(session.id) == SESSION
    assert str(session.project_id) == PROJECT
    assert session.name == "external-session"
    assert session.created_at == START
    reader.trace_session_ids_by_trace_ids.assert_called_once_with(
        [TRACE], project_ids=[PROJECT]
    )
    assert calls == [([SESSION], {"project_id": PROJECT})]


def test_loaded_fk_session_wins_without_a_read(monkeypatch):
    reader = _reader(monkeypatch)
    fk = SimpleNamespace(id="pg-session")
    assert eval_session_for_trace(TRACE, PROJECT, fk_session=fk) is fk
    reader.trace_session_ids_by_trace_ids.assert_not_called()


@pytest.mark.parametrize("case", ["no-session", "foreign-project", "unknown"])
def test_no_session_vehicle_when_unresolved(monkeypatch, case):
    reader = _reader(monkeypatch)
    reader.trace_session_ids_by_trace_ids.return_value = (
        {} if case == "no-session" else {TRACE: SESSION}
    )
    fields = {
        "no-session": _fields(),
        "foreign-project": _fields(project_id=str(uuid4())),
        "unknown": None,
    }[case]
    calls = _resolve_fields(monkeypatch, fields)

    assert eval_session_for_trace(TRACE, PROJECT) is None
    if case == "no-session":
        assert calls == []


def test_session_lookup_needs_a_project(monkeypatch):
    reader = _reader(monkeypatch)
    assert eval_session_for_trace(TRACE, None) is None
    reader.trace_session_ids_by_trace_ids.assert_not_called()


def test_session_lookup_failure_is_not_raised(monkeypatch):
    reader = _reader(monkeypatch)
    reader.trace_session_ids_by_trace_ids.side_effect = TimeoutError("synthetic")
    assert eval_session_for_trace(TRACE, PROJECT) is None


# ── Which contexts an eval task builds ──────────────────────────────────────


def _template(config, criteria=None):
    return SimpleNamespace(config=config, criteria=criteria)


AGENT = {"eval_type_id": "AgentEvaluator"}


def test_template_flags_apply_when_the_binding_sets_none():
    flags = eval_context_flags(
        _template({**AGENT, "data_injection": {"session_context": True}}), {}
    )
    assert flags == {
        "span_context": False,
        "trace_context": False,
        "session_context": True,
    }


def test_binding_flags_replace_the_template_flags():
    flags = eval_context_flags(
        _template({**AGENT, "data_injection": {"session_context": True}}),
        {"run_config": {"data_injection": {"trace_context": True}}},
    )
    assert flags["trace_context"] is True
    assert flags["session_context"] is False


@pytest.mark.parametrize(
    "prompt,flag",
    [
        ("Judge {{output}} against {{session}}.", "session_context"),
        ("Judge {{ trace.spans }} for errors.", "trace_context"),
        ("Was {{span.output}} grounded?", "span_context"),
    ],
)
def test_prompt_references_switch_their_context_on(prompt, flag):
    flags = eval_context_flags(_template({**AGENT, "rule_prompt": prompt}), {})
    assert flags[flag] is True
    assert eval_context_flags(_template(dict(AGENT), criteria=prompt), {})[flag]


def test_non_agent_evaluators_keep_binding_flags_only():
    template = _template(
        {
            "eval_type_id": "CustomPromptEvaluator",
            "data_injection": {"session_context": True},
            "rule_prompt": "{{session}}",
        }
    )
    assert not any(eval_context_flags(template, {}).values())
    assert eval_context_flags(
        template, {"run_config": {"data_injection": {"session_context": True}}}
    )["session_context"]


def test_flags_tolerate_missing_config():
    assert not any(eval_context_flags(_template(None), None).values())
    assert not any(
        eval_context_flags(_template(dict(AGENT)), {"run_config": None}).values()
    )
