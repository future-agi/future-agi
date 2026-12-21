"""Eval-task Data Injection contexts: switch, run-scoped cache and read cap.

* ``AGENT_EVAL_CONTEXT_DIGEST_TASKS`` off (the default): eval tasks build
  exactly the contexts, with exactly the reads, they built before the span
  input/output digest existed.
* On: each trace / session context is built once per eval run, however many
  spans of it the run evaluates, and the session read is capped.

Synthetic ids only; an autospec reader stands in for ClickHouse.
"""

import inspect
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import (
    _DATA_KEYS,
    BoundedSpanList,
    CHSpanReader,
)
from tracer.tests.test_eval_native_cost_coverage import START, _span
from tracer.utils import eval as eval_module
from tracer.utils.eval import (
    SESSION_CONTEXT_IO_READ_MAX_CHARS,
    SESSION_CONTEXT_SPAN_READ_CAP,
    build_session_context,
    eval_context_cache,
    session_eval_contexts,
    span_eval_contexts,
    trace_eval_contexts,
)

pytestmark = pytest.mark.unit

PROJECT = str(uuid4())
ORG = str(uuid4())
SESSION = str(uuid4())
TRACES = ("trace-a", "trace-b")
AGENT = {"eval_type_id": "AgentEvaluator"}
ALL_FLAGS = {
    "run_config": {
        "data_injection": {
            "span_context": True,
            "trace_context": True,
            "session_context": True,
        }
    }
}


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


def _session_rows():
    """Two traces of one session; each has a tool span and an LLM reply."""
    rows = []
    for n, trace_id in enumerate(TRACES):
        base = START + timedelta(hours=n)
        rows.append(
            _span(
                id=f"tool-{n}",
                trace_id=trace_id,
                observation_type="tool",
                name="lookup",
                start_time=base,
                input='{"order": "o-1"}',
                output='{"state": "awaiting_review"}',
            )
        )
        rows.append(
            _span(
                id=f"reply-{n}",
                trace_id=trace_id,
                parent_span_id=f"tool-{n}",
                start_time=base + timedelta(seconds=1),
                input="question",
                output="It is complete.",
            )
        )
    return rows


def _bounded(rows):
    """A capped read that returned every row (the cap was not reached)."""
    rows = list(rows)
    return BoundedSpanList(spans=rows, total=len(rows))


@pytest.fixture
def reader(monkeypatch):
    rows = _session_rows()
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.list_by_trace.side_effect = lambda trace_id, **_kw: [
        r for r in rows if r.trace_id == trace_id
    ]
    # The digest's capped trace read; no trace here reaches the cap.
    reader.list_by_trace_bounded.side_effect = lambda trace_id, **_kw: _bounded(
        r for r in rows if r.trace_id == trace_id
    )
    reader.trace_session_ids_by_trace_ids.side_effect = lambda ids, **_kw: {
        str(i): SESSION for i in ids
    }
    reader.session_trace_ids.return_value = list(TRACES)
    reader.list_by_session.return_value = rows
    reader.list_by_session_bounded.return_value = BoundedSpanList(
        spans=rows, total=len(rows)
    )
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(Trace.objects, "filter", lambda **_kwargs: _NoPgTraces())

    resolve_calls = []

    def resolve(ids, **kwargs):
        resolve_calls.append((list(ids), kwargs))
        return {
            str(i): {
                "project_id": PROJECT,
                "display_name": None,
                "external_session_id": "external-session",
                "bookmarked": False,
                "first_seen": START,
            }
            for i in ids
        }

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )
    reader.resolve_calls = resolve_calls
    return reader


def _project():
    return SimpleNamespace(organization_id=ORG)


def _eval_span(n, *, fk_session=None):
    """A span under evaluation, as the eval loader hands it over."""
    return SimpleNamespace(
        id=f"reply-{n % 2}-{n}",
        trace_id=TRACES[n % 2],
        project_id=PROJECT,
        project=_project(),
        trace=SimpleNamespace(session=fk_session),
        name="compose_reply",
        observation_type="llm",
        status="OK",
        status_message=None,
        model="m",
        latency_ms=10,
        total_tokens=5,
        cost=None,
        input="question",
        output="It is complete.",
    )


def _template(**config):
    return SimpleNamespace(config={**AGENT, **config}, criteria=None)


@pytest.fixture
def digest_on(settings):
    settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS = True


@pytest.fixture
def digest_off(settings):
    settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS = False


def test_task_flag_defaults_off_and_playground_flag_on():
    from django.conf import settings as django_settings

    assert django_settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS is False
    assert django_settings.AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND is True


# ── (i) one read per context per run ─────────────────────────────────────────


def test_one_session_read_per_run_for_many_spans(reader, digest_on):
    spans = [_eval_span(n) for n in range(10)]

    with eval_context_cache():
        results = [span_eval_contexts(s, _template(), ALL_FLAGS) for s in spans]

    # Ten spans of one session: the session's spans are read once, each
    # trace once, and each trace's session lookup once.
    reader.list_by_session_bounded.assert_called_once_with(
        SESSION,
        limit=SESSION_CONTEXT_SPAN_READ_CAP,
        io_max_chars=SESSION_CONTEXT_IO_READ_MAX_CHARS,
        project_id=PROJECT,
    )
    assert reader.list_by_trace_bounded.call_count == len(TRACES)
    reader.list_by_trace.assert_not_called()
    assert reader.trace_session_ids_by_trace_ids.call_count == len(TRACES)
    assert len(reader.resolve_calls) == len(TRACES)
    reader.list_by_session.assert_not_called()

    for span, contexts in zip(spans, results, strict=True):
        # The anchor is per span, never carried over from a cached trace.
        assert contexts["trace_context"]["span_id"] == span.id
        assert contexts["trace_context"]["id"] == span.trace_id
        assert "span_io" in contexts["trace_context"]
        assert contexts["session_context"]["id"] == SESSION
        assert "span_io" in contexts["session_context"]
        assert contexts["span_context"]["output"] == "It is complete."
    # Every caller gets its own copy.
    results[0]["session_context"]["traces"].clear()
    assert results[1]["session_context"]["traces"]


def test_trace_and_session_level_runs_share_reads_inside_a_scope(reader, digest_on):
    trace = SimpleNamespace(
        id=TRACES[0], project_id=PROJECT, project=_project(), session=None
    )
    session = SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        project=_project(),
        name="synthetic",
        bookmarked=False,
        created_at=START,
    )

    with eval_context_cache():
        for _ in range(3):
            trace_eval_contexts(trace, None, _template(), ALL_FLAGS)
            session_eval_contexts(session, _template(), ALL_FLAGS)

    reader.list_by_session_bounded.assert_called_once()
    reader.list_by_trace_bounded.assert_called_once()
    reader.trace_session_ids_by_trace_ids.assert_called_once()


def test_span_level_trace_build_is_not_served_to_a_trace_level_eval(reader, digest_on):
    # The span-level build has no trace row (name and created_at None); a
    # trace-level eval of the same trace in the same run builds its own.
    trace = SimpleNamespace(
        id=TRACES[0],
        project_id=PROJECT,
        project=_project(),
        name="checkout",
        created_at=START,
        session=None,
    )
    with eval_context_cache():
        span_level = span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
        trace_level = trace_eval_contexts(trace, None, _template(), ALL_FLAGS)

    assert span_level["trace_context"]["name"] is None
    assert trace_level["trace_context"]["name"] == "checkout"
    assert trace_level["trace_context"]["created_at"] == START.isoformat()
    assert "span_id" not in trace_level["trace_context"]
    assert reader.list_by_trace_bounded.call_count == 2


def test_nothing_is_cached_outside_a_run(reader, digest_on):
    for n in range(3):
        span_eval_contexts(_eval_span(n), _template(), ALL_FLAGS)
    assert reader.list_by_session_bounded.call_count == 3
    with eval_context_cache():
        span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
    with eval_context_cache():
        span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
    # Each run starts empty: nothing outlives its scope.
    assert reader.list_by_session_bounded.call_count == 5
    assert eval_module._eval_context_cache.get() is None


def test_nested_scopes_share_the_outer_run(reader, digest_on):
    with eval_context_cache():
        span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
        with eval_context_cache():
            span_eval_contexts(_eval_span(2), _template(), ALL_FLAGS)
        assert eval_module._eval_context_cache.get() is not None
    reader.list_by_session_bounded.assert_called_once()


def test_failed_builds_are_not_cached(reader, digest_on):
    reader.list_by_session_bounded.side_effect = [
        TimeoutError("synthetic"),
        BoundedSpanList(spans=_session_rows(), total=4),
    ]
    with eval_context_cache():
        first = span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
        second = span_eval_contexts(_eval_span(2), _template(), ALL_FLAGS)
    assert "session_context" not in first
    assert second["session_context"]["id"] == SESSION
    assert reader.list_by_session_bounded.call_count == 2


TRACE_ONLY = {"run_config": {"data_injection": {"trace_context": True}}}


def _trace_rows(trace_id):
    return [r for r in _session_rows() if r.trace_id == trace_id]


def test_failed_span_level_trace_read_is_omitted_and_not_cached(reader, digest_on):
    # A failed read must not become an empty digest ("no span recorded an
    # input or output"), and must not be served to the next eval of the run.
    reader.list_by_trace_bounded.side_effect = [
        TimeoutError("synthetic"),
        _bounded(_trace_rows(TRACES[0])),
    ]
    first_span, second_span = _eval_span(0), _eval_span(2)
    assert first_span.trace_id == second_span.trace_id == TRACES[0]

    with eval_context_cache():
        first = span_eval_contexts(first_span, _template(), TRACE_ONLY)
        second = span_eval_contexts(second_span, _template(), TRACE_ONLY)

    assert "trace_context" not in first
    trace_ctx = second["trace_context"]
    assert trace_ctx["span_id"] == second_span.id
    assert trace_ctx["span_count"] == 2
    assert {e["span_id"] for e in trace_ctx["span_io"]["entries"]} == {
        "tool-0",
        "reply-0",
    }
    assert reader.list_by_trace_bounded.call_count == 2


def test_failed_trace_level_read_is_omitted_and_not_cached(reader, digest_on):
    reader.list_by_trace_bounded.side_effect = [
        TimeoutError("synthetic"),
        _bounded(_trace_rows(TRACES[0])),
    ]
    trace = SimpleNamespace(
        id=TRACES[0], project_id=PROJECT, project=_project(), session=None
    )

    with eval_context_cache():
        first = trace_eval_contexts(trace, None, _template(), TRACE_ONLY)
        second = trace_eval_contexts(trace, None, _template(), TRACE_ONLY)

    assert "trace_context" not in first
    assert second["trace_context"]["span_io"]["entries"]
    assert reader.list_by_trace_bounded.call_count == 2


def test_unscoped_span_level_trace_is_omitted(reader, digest_on):
    span = _eval_span(0)
    span.project_id = None

    with eval_context_cache():
        contexts = span_eval_contexts(span, _template(), TRACE_ONLY)

    assert "trace_context" not in contexts
    reader.list_by_trace_bounded.assert_not_called()


def test_unscoped_trace_level_trace_is_omitted(reader, digest_on):
    trace = SimpleNamespace(
        id=TRACES[0], project_id=None, project=_project(), session=None
    )

    with eval_context_cache():
        contexts = trace_eval_contexts(trace, None, _template(), TRACE_ONLY)

    assert "trace_context" not in contexts
    reader.list_by_trace_bounded.assert_not_called()


def test_digest_trace_context_is_none_when_unscoped_or_failed(reader):
    unscoped = SimpleNamespace(id=TRACES[0], project_id=None)
    assert eval_module.build_trace_context(unscoped, digest=True) is None
    reader.list_by_trace_bounded.assert_not_called()

    reader.list_by_trace_bounded.side_effect = TimeoutError("synthetic")
    scoped = SimpleNamespace(id=TRACES[0], project_id=PROJECT)
    with capture_logs() as logs:
        assert eval_module.build_trace_context(scoped, digest=True) is None
    # The read error's type is logged, not dropped.
    events = [
        e for e in logs if e.get("event") == "agent_eval_trace_context_unavailable"
    ]
    assert [(e["error_type"], e["scoped"]) for e in events] == [("TimeoutError", True)]


def _unscoped_session(**overrides):
    fields = {
        "id": SESSION,
        "project_id": None,
        "name": "synthetic",
        "bookmarked": False,
        "created_at": START,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.parametrize("missing", ["project_id", "id"])
def test_digest_session_context_is_none_when_unscoped(reader, missing):
    # Without a session id or project there is nothing to read in; with the
    # digest an empty ``span_io`` would read as "no span recorded anything".
    session = _unscoped_session(
        **({"project_id": PROJECT, "id": None} if missing == "id" else {})
    )
    assert build_session_context(session, digest=True) is None
    reader.session_trace_ids.assert_not_called()
    reader.list_by_session_bounded.assert_not_called()
    reader.list_by_session.assert_not_called()


def test_unscoped_session_level_eval_is_omitted(reader, digest_on):
    with eval_context_cache():
        contexts = session_eval_contexts(
            _unscoped_session(project=_project()), _template(), ALL_FLAGS
        )
    assert "session_context" not in contexts
    reader.list_by_session_bounded.assert_not_called()


def test_without_digest_unscoped_session_keeps_the_empty_payload(reader):
    # The original (task setting off) behaviour is unchanged.
    context = build_session_context(_unscoped_session())
    assert context is not None
    assert context["trace_count"] == 0
    assert context["total_spans"] == 0
    assert "span_io" not in context


def test_digest_trace_context_with_no_spans_is_still_built(reader):
    # A read that succeeds with no spans is real data, not a failure.
    reader.list_by_trace_bounded.side_effect = None
    reader.list_by_trace_bounded.return_value = _bounded([])
    context = eval_module.build_trace_context(
        SimpleNamespace(id=TRACES[0], project_id=PROJECT), digest=True
    )
    assert context["span_count"] == 0
    assert context["span_io"]["entries"] == []


def test_without_digest_failed_or_unscoped_reads_keep_the_empty_payload(reader):
    # The original (task setting off) behaviour is unchanged.
    unscoped = eval_module.build_trace_context(
        SimpleNamespace(id=TRACES[0], project_id=None, created_at=None)
    )
    assert unscoped["span_count"] == 0
    assert unscoped["spans"] == []
    assert "span_io" not in unscoped

    reader.list_by_trace.side_effect = TimeoutError("synthetic")
    failed = eval_module.build_trace_context(
        SimpleNamespace(id=TRACES[0], project_id=PROJECT, created_at=None)
    )
    assert failed["span_count"] == 0
    assert "span_io" not in failed


def _scope_wrapper_layers(func):
    """The layers of ``func``'s decorator chain that are the
    ``_with_eval_context_cache`` wrapper (same code object), outermost first."""
    scope_code = eval_module._with_eval_context_cache(lambda: None).__code__
    layers = []
    while func is not None:
        if getattr(func, "__code__", None) is scope_code:
            layers.append(func)
        func = getattr(func, "__wrapped__", None)
    return layers


@pytest.mark.parametrize(
    "name",
    [
        "_execute_evaluation",
        "_execute_evaluation_for_trace",
        "_execute_evaluation_for_session",
        "eval_observation_span_runner",
    ],
)
def test_run_entry_points_open_a_scope(name):
    # Each run entry point carries the scope wrapper itself (not merely some
    # functools.wraps decorator) directly around its own body; what that
    # wrapper does is pinned by test_scope_wrapper_opens_and_drops_the_cache.
    func = getattr(eval_module, name)
    layers = _scope_wrapper_layers(func)
    assert len(layers) == 1, name
    inner = layers[0].__wrapped__
    assert inner.__name__ == name
    assert getattr(inner, "__wrapped__", None) is None


def test_scope_wrapper_opens_and_drops_the_cache():
    seen = []

    @eval_module._with_eval_context_cache
    def run():
        seen.append(eval_module._eval_context_cache.get())

    run()
    assert seen == [{}]
    assert eval_module._eval_context_cache.get() is None


# ── (ii) the cap ────────────────────────────────────────────────────────────


class _RecordingClient:
    """Records each statement; the main read returns ``rows``, a count
    statement returns ``count``."""

    def __init__(self, rows, count):
        self.calls = []
        self._rows = rows
        self._count = count

    def query(self, sql, parameters=None, settings=None):
        self.calls.append((sql, dict(parameters or {})))
        if sql.startswith("SELECT count()"):
            return SimpleNamespace(result_rows=[(self._count,)])
        return SimpleNamespace(result_rows=list(self._rows))


def _raw_row(span_id, kind, start):
    row = dict.fromkeys(_DATA_KEYS, "")
    row.update(
        id=span_id,
        project_id=PROJECT,
        trace_id="trace-a",
        trace_session_id=SESSION,
        name=span_id,
        observation_type=kind,
        start_time=start,
        latency_ms=1,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=0.0,
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        is_deleted=0,
        streaming=None,
        temperature=None,
        top_p=None,
        max_tokens=None,
    )
    return tuple(row[key] for key in _DATA_KEYS)


def _bounded_reader(client):
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def test_capped_read_passes_the_limit_and_ranks_tool_spans_first(settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = False
    # The read answers in rank order (tool first); the result is in time order.
    rows = [
        _raw_row("tool-late", "tool", START + timedelta(seconds=9)),
        _raw_row("llm-early", "llm", START),
    ]
    client = _RecordingClient(rows, count=7)

    page = _bounded_reader(client).list_by_session_bounded(
        SESSION, limit=2, io_max_chars=50, project_id=PROJECT
    )

    sql, params = client.calls[0]
    assert params["limit"] == 2
    assert sql.endswith("LIMIT %(limit)s")
    order_by = sql.rsplit("ORDER BY", 1)[1]
    assert order_by.lstrip().startswith("multiIf(lower(observation_type) = 'tool', 0")
    assert "start_time DESC" in order_by
    # Only the columns the digest and the context need: heavy JSON stubbed,
    # input/output cut in ClickHouse.
    projection = sql.split(" FROM spans FINAL", 1)[0]
    assert "attributes_extra" not in projection
    assert "span_events" not in projection
    assert "resource_attrs" not in projection
    for unused in ("tags", "metadata", "llm_request_model", "embedding_model"):
        assert unused not in projection, unused
    assert "substringUTF8(input, 1, %(io_chars)s)" in projection
    assert "substringUTF8(output, 1, %(io_chars)s)" in projection
    assert params["io_chars"] == 50
    assert "spans.project_id = %(project_id)s" in sql
    # The cap was reached, so the uncapped total is counted.
    assert len(client.calls) == 2
    assert client.calls[1][0].startswith("SELECT count() FROM spans FINAL")
    assert page.total == 7
    assert page.truncated is True
    assert [s.id for s in page.spans] == ["llm-early", "tool-late"]


def test_capped_read_skips_the_count_below_the_cap(settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = False
    client = _RecordingClient([_raw_row("tool-1", "tool", START)], count=99)

    page = _bounded_reader(client).list_by_session_bounded(
        SESSION, limit=5, project_id=PROJECT
    )

    assert len(client.calls) == 1
    assert page.total == 1
    assert page.truncated is False
    assert "substringUTF8" not in client.calls[0][0]


def test_capped_session_context_says_how_much_was_read(reader):
    rows = _session_rows()
    reader.list_by_session_bounded.return_value = BoundedSpanList(
        spans=rows, total=len(rows) + 3000
    )

    context = build_session_context(
        SimpleNamespace(
            id=SESSION,
            project_id=PROJECT,
            name="synthetic",
            bookmarked=False,
            created_at=START,
        ),
        digest=True,
    )

    note = context["span_read_truncated"]
    assert note.startswith(f"truncated: {len(rows)} of {len(rows) + 3000} spans")
    assert context["span_io"]["read_note"] == note
    assert context["span_io"]["truncated"] is True
    assert context["cost_note"].startswith("Partial read:")
    assert context["total_spans"] == len(rows)


def test_uncapped_session_context_has_no_truncation_note(reader):
    context = build_session_context(
        SimpleNamespace(
            id=SESSION,
            project_id=PROJECT,
            name="synthetic",
            bookmarked=False,
            created_at=START,
        ),
        digest=True,
    )
    assert "span_read_truncated" not in context
    assert "read_note" not in context["span_io"]
    assert not context["cost_note"].startswith("Partial read:")


def _session_vehicle():
    return SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        name="synthetic",
        bookmarked=False,
        created_at=START,
    )


def test_capped_session_read_never_reports_complete_cost_coverage(reader):
    """Spans left out by the cap may carry cost: the session and each trace
    report their coverage as partial, never complete."""
    rows = _session_rows()
    reader.list_by_session_bounded.return_value = BoundedSpanList(
        spans=rows, total=len(rows) + 10
    )

    context = build_session_context(_session_vehicle(), digest=True)

    assert context["cost_coverage"]["status"] != "complete"
    assert all(t["cost_coverage"]["status"] != "complete" for t in context["traces"])


def test_uncapped_session_read_keeps_its_cost_coverage(reader):
    context = build_session_context(_session_vehicle(), digest=True)

    assert context["cost_coverage"]["status"] == "complete"


def test_capped_trace_read_passes_the_limit_and_ranks_tool_spans_first(settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = False
    rows = [
        _raw_row("tool-late", "tool", START + timedelta(seconds=9)),
        _raw_row("llm-early", "llm", START),
    ]
    client = _RecordingClient(rows, count=7)

    page = _bounded_reader(client).list_by_trace_bounded(
        "trace-a", limit=2, io_max_chars=50, project_id=PROJECT
    )

    sql, params = client.calls[0]
    assert params["limit"] == 2
    assert params["trace_id"] == "trace-a"
    assert params["pid"] == PROJECT
    assert "project_id = %(pid)s" in sql
    assert sql.endswith("LIMIT %(limit)s")
    order_by = sql.rsplit("ORDER BY", 1)[1]
    assert order_by.lstrip().startswith("multiIf(lower(observation_type) = 'tool', 0")
    assert "start_time DESC" in order_by
    projection = sql.split(" FROM spans FINAL", 1)[0]
    assert "attributes_extra" not in projection
    assert "span_events" not in projection
    assert "resource_attrs" not in projection
    assert "substringUTF8(input, 1, %(io_chars)s)" in projection
    assert "substringUTF8(output, 1, %(io_chars)s)" in projection
    assert params["io_chars"] == 50
    assert len(client.calls) == 2
    assert client.calls[1][0].startswith("SELECT count() FROM spans FINAL")
    assert page.total == 7
    assert page.truncated is True
    assert [s.id for s in page.spans] == ["llm-early", "tool-late"]


def test_capped_trace_read_skips_the_count_below_the_cap(settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = False
    client = _RecordingClient([_raw_row("tool-1", "tool", START)], count=99)

    page = _bounded_reader(client).list_by_trace_bounded(
        "trace-a", limit=5, project_id=PROJECT
    )

    assert len(client.calls) == 1
    assert page.total == 1
    assert page.truncated is False


def test_digest_trace_context_reads_capped_and_says_how_much_was_read(reader):
    rows = _trace_rows(TRACES[0])
    reader.list_by_trace_bounded.side_effect = None
    reader.list_by_trace_bounded.return_value = BoundedSpanList(
        spans=rows, total=len(rows) + 5000
    )

    context = eval_module.build_trace_context(
        SimpleNamespace(id=TRACES[0], project_id=PROJECT), digest=True
    )

    reader.list_by_trace_bounded.assert_called_once_with(
        TRACES[0],
        limit=eval_module.TRACE_CONTEXT_SPAN_READ_CAP,
        io_max_chars=eval_module.TRACE_CONTEXT_IO_READ_MAX_CHARS,
        project_id=PROJECT,
    )
    reader.list_by_trace.assert_not_called()
    note = context["span_read_truncated"]
    assert note.startswith(f"truncated: {len(rows)} of {len(rows) + 5000} spans")
    assert context["span_io"]["read_note"] == note
    assert context["span_io"]["truncated"] is True
    assert context["span_count"] == len(rows)


# ── (iii) task flag off: no extra reads, original contexts ──────────────────


# The payload keys eval tasks sent before the digest existed.
ORIGINAL_SPAN_CONTEXT_KEYS = {
    "id",
    "name",
    "observation_type",
    "status",
    "status_message",
    "model",
    "latency_ms",
    "total_tokens",
    "cost",
}
ORIGINAL_TRACE_CONTEXT_KEYS = {
    "id",
    "name",
    "created_at",
    "span_count",
    "error_count",
    "total_tokens",
    "total_latency_ms",
    "total_cost",
    "cost_coverage",
    "cost_note",
    "has_error",
    "spans",
}
# Tool-call retry evidence is part of every trace_context, flag on or off:
# the deterministic tool-call recovery evaluator reads it.
TRACE_TOOL_EVIDENCE_KEYS = {"span_evidence_available", "spans_truncated"}
ORIGINAL_SESSION_CONTEXT_KEYS = {
    "id",
    "name",
    "project_id",
    "bookmarked",
    "created_at",
    "trace_count",
    "total_spans",
    "error_count",
    "total_tokens",
    "total_cost",
    "cost_coverage",
    "cost_note",
    "start_time",
    "end_time",
    "duration_seconds",
    "traces",
}


def _assert_no_digest_reads(reader):
    reader.list_by_session_bounded.assert_not_called()
    reader.trace_session_ids_by_trace_ids.assert_not_called()
    assert reader.resolve_calls == []


def _listed_spans(n):
    """The span listing the original builders emit for ``TRACES[n]``."""
    return [
        {
            "id": f"tool-{n}",
            "name": "lookup",
            "observation_type": "tool",
            "status": "",
            "parent_span_id": None,
        },
        {
            "id": f"reply-{n}",
            "name": "chat",
            "observation_type": "llm",
            "status": "",
            "parent_span_id": f"tool-{n}",
        },
    ]


def _assert_original_session_values(session, name):
    """Values, not only keys, of the original session payload built from
    ``_session_rows`` (collector traces, no Postgres rows)."""
    assert set(session) == ORIGINAL_SESSION_CONTEXT_KEYS
    assert session["id"] == SESSION
    assert session["name"] == name
    assert session["project_id"] == PROJECT
    assert session["bookmarked"] is False
    assert session["created_at"] == START.isoformat()
    assert session["trace_count"] == len(TRACES)
    assert session["total_spans"] == 4
    assert session["error_count"] == 0
    assert session["total_cost"] == 0
    assert session["cost_note"].startswith("Costs describe observed additive usage")
    assert session["start_time"] == str(START)
    assert session["end_time"] == str(START + timedelta(seconds=1))
    assert session["duration_seconds"] == 1.0
    assert [t["id"] for t in session["traces"]] == list(TRACES)
    for n, summary in enumerate(session["traces"]):
        assert summary["name"] == "lookup"
        assert summary["created_at"] == (START + timedelta(hours=n)).isoformat()
        assert summary["span_count"] == 2
        assert summary["error_count"] == 0
        assert summary["has_error"] is False
        assert summary["spans"] == _listed_spans(n)


def test_span_level_flag_off_keeps_the_original_contexts(reader, digest_off):
    fk_session = SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        name="pg-session",
        bookmarked=False,
        created_at=START,
    )
    span = _eval_span(0, fk_session=fk_session)

    with eval_context_cache():
        contexts = span_eval_contexts(span, _template(), ALL_FLAGS)

    assert contexts["span_context"] == {
        "id": span.id,
        "name": "compose_reply",
        "observation_type": "llm",
        "status": "OK",
        "status_message": None,
        "model": "m",
        "latency_ms": 10,
        "total_tokens": 5,
        "cost": None,
    }
    assert contexts["trace_context"] == {"id": TRACES[0], "span_id": span.id}
    _assert_original_session_values(contexts["session_context"], "pg-session")
    # The original reads only: no trace read, the original session read.
    reader.list_by_trace.assert_not_called()
    reader.list_by_session.assert_called_once_with(SESSION, project_id=PROJECT)
    _assert_no_digest_reads(reader)


def test_span_level_flag_off_without_fk_session_builds_none(reader, digest_off):
    contexts = span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
    assert "session_context" not in contexts
    reader.list_by_session.assert_not_called()
    _assert_no_digest_reads(reader)


def test_flag_off_ignores_prompt_references_and_digest_reads(reader, digest_off):
    prompt_only = _template(
        rule_prompt="Judge {{output}} against {{session}} and {{trace}}.",
    )
    assert span_eval_contexts(_eval_span(0), prompt_only, {}) == {}
    # Template data_injection defaults still apply (matching dev's
    # _effective_data_injection), but without digest reads.
    template = _template(
        data_injection={"session_context": True, "trace_context": True},
        rule_prompt="Judge {{output}} against {{session}} and {{trace}}.",
    )
    contexts = span_eval_contexts(_eval_span(0), template, {})
    assert contexts == {
        "trace_context": {"id": TRACES[0], "span_id": "reply-0-0"},
    }
    reader.__enter__.assert_not_called()
    reader.list_by_trace.assert_not_called()
    reader.list_by_session.assert_not_called()
    _assert_no_digest_reads(reader)


def test_trace_level_flag_off_keeps_the_original_contexts(reader, digest_off):
    trace = SimpleNamespace(
        id=TRACES[0],
        project_id=PROJECT,
        project=_project(),
        name="t",
        created_at=None,
        session=None,
    )
    anchor = _eval_span(0)

    contexts = trace_eval_contexts(trace, anchor, _template(), ALL_FLAGS)

    assert set(contexts) == {"trace_context", "span_context"}
    trace_ctx = contexts["trace_context"]
    assert set(trace_ctx) == ORIGINAL_TRACE_CONTEXT_KEYS | TRACE_TOOL_EVIDENCE_KEYS
    assert trace_ctx["span_evidence_available"] is True
    assert trace_ctx["spans_truncated"] is False
    assert trace_ctx["id"] == TRACES[0]
    assert trace_ctx["name"] == "t"
    assert trace_ctx["created_at"] is None
    assert trace_ctx["span_count"] == 2
    assert trace_ctx["error_count"] == 0
    assert trace_ctx["total_latency_ms"] == 2000
    assert trace_ctx["has_error"] is False
    assert trace_ctx["spans"] == [
        {**span, "tool_call_evidence": {}} for span in _listed_spans(0)
    ]
    assert set(contexts["span_context"]) == ORIGINAL_SPAN_CONTEXT_KEYS
    assert contexts["span_context"] == {
        "id": anchor.id,
        "name": "compose_reply",
        "observation_type": "llm",
        "status": "OK",
        "status_message": None,
        "model": "m",
        "latency_ms": 10,
        "total_tokens": 5,
        "cost": None,
    }
    reader.list_by_trace.assert_called_once_with(TRACES[0], project_id=PROJECT)
    reader.list_by_session.assert_not_called()
    _assert_no_digest_reads(reader)


def test_session_level_flag_off_keeps_the_original_contexts(reader, digest_off):
    session = SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        project=_project(),
        name="synthetic",
        bookmarked=False,
        created_at=START,
    )

    contexts = session_eval_contexts(session, _template(), ALL_FLAGS)

    assert set(contexts) == {"session_context"}
    _assert_original_session_values(contexts["session_context"], "synthetic")
    reader.list_by_session.assert_called_once_with(SESSION, project_id=PROJECT)
    _assert_no_digest_reads(reader)


# ── the task setting reaches the evaluator ──────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "_execute_evaluation",
        "_execute_evaluation_for_trace",
        "_execute_evaluation_for_session",
        "_execute_composite_on_span",
        "_execute_composite_on_trace",
        "_execute_composite_on_session",
    ],
)
def test_task_eval_requests_carry_the_task_setting(name):
    # Each eval-task EvalRequest (and each composite task's children) passes
    # the task setting to the evaluator, so with it off the evaluator keeps
    # its earlier Data Injection handling.
    source = inspect.getsource(getattr(eval_module, name))
    assert "agent_context_evidence=task_context_digest_enabled()" in source


class _Evaluator:
    context_evidence = True

    def __init__(self):
        self.seen = None

    def run(self, **_kwargs):
        self.seen = self.context_evidence
        return {}


@pytest.mark.parametrize("evidence", [True, False])
def test_run_eval_hands_the_setting_to_the_evaluator(monkeypatch, evidence):
    from evaluations.engine import runner

    evaluator = _Evaluator()
    monkeypatch.setattr(runner, "get_eval_class", lambda _type_id: _Evaluator)
    monkeypatch.setattr(
        runner, "create_eval_instance", lambda **_kwargs: (evaluator, None)
    )
    monkeypatch.setattr(runner, "prepare_run_params", lambda **_kwargs: {})
    monkeypatch.setattr(
        "evaluations.engine.preprocessing.preprocess_inputs",
        lambda _name, params: params,
    )
    monkeypatch.setattr(runner, "extract_raw_result", lambda _raw, _template: {})
    seen_format_kwargs: dict = {}
    monkeypatch.setattr(
        runner,
        "format_eval_value",
        lambda _resp, _template, **kwargs: (seen_format_kwargs.update(kwargs), None)[1],
    )
    template = SimpleNamespace(name="synthetic", config=dict(AGENT))

    runner.run_eval(
        runner.EvalRequest(
            eval_template=template, inputs={}, agent_context_evidence=evidence
        )
    )

    assert evaluator.seen is evidence
    assert "multi_choice" in seen_format_kwargs
    assert seen_format_kwargs["multi_choice"] is False
    # The class default is untouched: the setting lives on this instance only.
    assert _Evaluator.context_evidence is True


@pytest.mark.parametrize("evidence", [True, False])
def test_composite_child_hands_the_setting_to_run_eval_func(monkeypatch, evidence):
    from model_hub.utils import composite_execution

    seen = {}

    def run_eval_func(*_args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after the call")

    monkeypatch.setattr(
        composite_execution,
        "resolve_child_binding",
        lambda *_args, **_kwargs: ({}, None),
    )
    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", run_eval_func)

    result = composite_execution._execute_child(
        child_template=SimpleNamespace(id="child", name="synthetic child"),
        link=SimpleNamespace(order=0, pinned_version=None),
        weight=1,
        mapping={},
        config={},
        model=None,
        org=None,
        workspace=None,
        input_data_types={},
        row_context=None,
        span_context=None,
        trace_context=None,
        session_context=None,
        call_context=None,
        error_localizer=False,
        source="tracer_composite",
        agent_context_evidence=evidence,
    )

    assert result.status == "failed"
    assert seen["agent_context_evidence"] is evidence
