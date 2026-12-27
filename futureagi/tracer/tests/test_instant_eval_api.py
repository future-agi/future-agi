"""Instant eval on Sessions and Users: History's runs and their answer
split, and the session transcript input."""

import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.utils.eval import (
    render_session_full_transcript,
    render_session_transcript,
    render_trace_tree,
)
from tracer.views import instant_eval

RUNS = "/tracer/instant-eval/runs/"


@pytest.fixture
def question(observe_project, eval_template):
    return CustomEvalConfig.objects.create(
        name="Did the customer get what they came for?",
        project=observe_project,
        eval_template=eval_template,
        config={
            "instant_eval": {"question": "q", "reads": "transcript", "unit": "sessions"}
        },
        mapping={"transcript": "transcript"},
        filters={},
    )


@pytest.fixture
def session_task(observe_project, question):
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · q",
        filters={},
        sampling_rate=100,
        spans_limit=10,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SESSIONS,
    )
    task.evals.add(question)
    return task


def log(task, config, session_id, label=None, *, error=False, confidence=0.9):
    return EvalLogger(
        target_type=EvalTargetType.SESSION,
        trace_session_id=session_id,
        eval_task_id=str(task.id),
        custom_eval_config=config,
        output_str_list=[label] if label else [],
        error=error,
        output_metadata={"jev": {"confidence": confidence}},
    )


@pytest.fixture
def sessions():
    """Three sessions a run names."""
    return [str(uuid.uuid4()) for _ in range(3)]


def test_transcript_renders_ordered_turns_and_keeps_the_ends_when_long():
    traces = [
        SimpleNamespace(
            input=(
                '[{"role": "user", "content": "where is order 1?"}]'
                if i == 0
                else f"q{i}"
            ),
            output=f"a{i}",
        )
        for i in range(3)
    ]
    text = render_session_transcript(traces)
    assert text.startswith("[Turn 1] User: where is order 1?\nAssistant: a0")
    assert "[Turn 3] User: q2\nAssistant: a2" in text

    long = [SimpleNamespace(input="x" * 3900, output="y" * 3900) for _ in range(30)]
    clipped = render_session_transcript(long)
    assert len(clipped) <= 60000 + 200
    assert clipped.startswith("[Turn 1]") and "[Turn 30]" in clipped
    assert "turns omitted" in clipped


def _span(n, *, parent=None, status="OK", size=1500, kind="llm"):
    return SimpleNamespace(
        id=f"s{n}",
        parent_span_id=parent,
        observation_type=kind,
        name=f"step {n}",
        model=None,
        latency_ms=None,
        status=status,
        status_message="refund_declined" if status == "ERROR" else "",
        input="i" * size,
        output="o" * size,
    )


def test_a_whole_session_keeps_every_turn_of_a_long_one():
    """A 30-turn session over the budget lost its latest turns to a cut at
    60,000 characters, with nothing to say they were gone. The latest turn's
    failed tool call is what decides "was it resolved?"."""
    traces = [SimpleNamespace(n=i) for i in range(30)]

    def spans_of(trace):
        last = trace.n == 29
        return [
            _span(1),
            _span(2, parent="s1", kind="tool", status="ERROR" if last else "OK"),
            _span(3, parent="s1"),
        ]

    text = render_session_full_transcript(traces, spans_of)
    assert len(text) <= 60000
    assert "[Turn 30]" in text and "ERROR: refund_declined" in text
    assert "cut to fit" not in text and "turns omitted" not in text


def test_a_trace_over_budget_shrinks_its_fields_then_marks_every_span_left_out():
    spans = [_span(i, parent="s0" if i else None) for i in range(40)]
    # Shorter fields fit every span.
    shrunk = render_trace_tree(spans, max_chars=40 * 400)
    assert shrunk.count("] llm · step") == 40 and "omitted" not in shrunk

    spans[20] = _span(20, parent="s0", kind="tool", status="ERROR")
    kept = render_trace_tree(spans, max_chars=6000)
    assert len(kept) <= 6000
    # The first and latest spans and the errored one stay; each gap says so.
    assert "[1] llm · step 0" in kept and "[40] llm · step 39" in kept
    assert "[21] tool · step 20 · ERROR: refund_declined" in kept
    assert kept.count("spans omitted") == 2
    assert "cut to fit" not in kept

    # Past every step, the cut is marked too.
    cut = render_trace_tree(spans, max_chars=500)
    assert len(cut) <= 500 and cut.endswith("[… cut to fit …]")


# ─── History: one run by id, its pending rows ────────────────────────────────


@pytest.fixture
def named_task(observe_project, question, sessions):
    """A run that named its three sessions outright, as the Ask page does."""
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · q",
        filters={"project_id": str(observe_project.id), "session_id": sessions},
        sampling_rate=100,
        spans_limit=len(sessions),
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.RUNNING,
        row_type=RowType.SESSIONS,
    )
    task.evals.add(question)
    return task


@pytest.mark.django_db
def test_runs_opens_one_run_by_id_with_its_pending_rows(
    auth_client, observe_project, named_task, session_task, question, sessions
):
    EvalLogger.objects.bulk_create([log(named_task, question, sessions[0], "Yes")])
    runs = auth_client.get(
        RUNS,
        {
            "project_id": str(observe_project.id),
            "task_id": str(named_task.id),
        },
    ).json()["result"]["runs"]
    assert [r["task_id"] for r in runs] == [str(named_task.id)]
    # Named rows without a log yet are pending; it isn't finished.
    assert (runs[0]["rows"], runs[0]["answered"], runs[0]["pending"]) == (3, 1, 2)
    assert runs[0]["finished_at"] is None

    EvalLogger.objects.bulk_create(
        [
            log(named_task, question, sessions[1], "No"),
            log(named_task, question, sessions[2], "No"),
        ]
    )
    done = auth_client.get(
        RUNS,
        {
            "project_id": str(observe_project.id),
            "task_id": str(named_task.id),
        },
    ).json()["result"]["runs"][0]
    assert done["pending"] == 0
    assert done["finished_at"]


@pytest.mark.django_db
def test_history_leaves_out_a_keep_answering_task(
    auth_client, observe_project, session_task, question
):
    """A "Keep answering" task never finishes: listed, it would keep History
    polling and cut its pages short."""
    live = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval (live) · q",
        filters={"project_id": str(observe_project.id)},
        sampling_rate=100,
        spans_limit=10,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
        row_type=RowType.SESSIONS,
    )
    live.evals.add(question)
    EvalLogger.objects.bulk_create([log(live, question, str(uuid.uuid4()), "Yes")])
    project = str(observe_project.id)
    page = auth_client.get(RUNS, {"project_id": project, "page_size": 1}).json()[
        "result"
    ]
    # The newest task is the live one; the page holds the run before it.
    assert [r["task_id"] for r in page["runs"]] == [str(session_task.id)]
    assert page["has_more"] is False
    assert (
        auth_client.get(RUNS, {"project_id": project, "task_id": str(live.id)}).json()[
            "result"
        ]["runs"]
        == []
    )
    # A task from before run types were recorded is still a run.
    EvalTask.objects.filter(id=session_task.id).update(run_type=None)
    runs = auth_client.get(RUNS, {"project_id": project}).json()["result"]["runs"]
    assert [r["task_id"] for r in runs] == [str(session_task.id)]


@pytest.mark.django_db
def test_live_lists_only_the_questions_still_answered_live(
    auth_client, observe_project, session_task, question
):
    """The hub's "Always on" cards: the "Keep answering" tasks still
    answering, with what they answered so far, and never a run."""

    def live_task(status):
        task = EvalTask.objects.create(
            project=observe_project,
            name="Instant eval (live) · q",
            filters={"project_id": str(observe_project.id)},
            sampling_rate=100,
            spans_limit=10,
            run_type=RunType.CONTINUOUS,
            status=status,
            row_type=RowType.SESSIONS,
        )
        task.evals.add(question)
        return task

    running = live_task(EvalTaskStatus.RUNNING)
    paused = live_task(EvalTaskStatus.PAUSED)
    EvalLogger.objects.bulk_create(
        [
            log(running, question, str(uuid.uuid4()), "Yes"),
            log(running, question, str(uuid.uuid4()), "No"),
            log(paused, question, str(uuid.uuid4()), "Yes"),
        ]
    )
    project = str(observe_project.id)
    runs = auth_client.get(RUNS, {"project_id": project, "live": "true"}).json()[
        "result"
    ]["runs"]
    assert [r["task_id"] for r in runs] == [str(running.id)]
    (line,) = runs
    assert line["run_type"] == "continuous"
    assert line["answered"] == 2
    assert line["counts"][str(question.id)] == {"Yes": 1, "No": 1}
    # History itself still lists the run only.
    history = auth_client.get(RUNS, {"project_id": project}).json()["result"]["runs"]
    assert [r["task_id"] for r in history] == [str(session_task.id)]


@pytest.mark.django_db
def test_live_counts_are_kept_briefly(
    auth_client, observe_project, question, monkeypatch
):
    """A rail reads the live tasks every 30 s: their answers are counted
    once, then kept for a minute."""
    kept = {}

    class Cache:
        def get(self, key):
            return kept.get(key)

        def set(self, key, value, timeout):
            kept[key] = value
            assert timeout == instant_eval.LIVE_TALLY_TTL

    monkeypatch.setattr(instant_eval, "cache", Cache())
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval (live) · q",
        filters={"project_id": str(observe_project.id)},
        sampling_rate=100,
        spans_limit=10,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
        row_type=RowType.SESSIONS,
    )
    task.evals.add(question)
    counted = []
    real = instant_eval._history_rows

    def rows(page, billed, tallied=None):
        counted.append(len(page))
        return real(page, billed, tallied)

    monkeypatch.setattr(instant_eval, "_history_rows", rows)
    params = {"project_id": str(observe_project.id), "live": "true"}
    first = auth_client.get(RUNS, params).json()["result"]
    again = auth_client.get(RUNS, params).json()["result"]
    assert first == again
    assert [r["task_id"] for r in first["runs"]] == [str(task.id)]
    assert counted == [1]


class _FakeCursor:
    """Every run on the page stored three rows."""

    def __init__(self):
        self.tasks = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params):
        self.tasks = params["tasks"]

    def fetchall(self):
        return [(tid, 3) for tid in self.tasks]


def test_a_finished_runs_history_line_is_kept_a_month(monkeypatch):
    kept = {}

    class Cache:
        def get_many(self, keys):
            return {}

        def set(self, key, value, timeout):
            kept[key] = timeout

    monkeypatch.setattr(instant_eval, "cache", Cache())
    monkeypatch.setattr("django.db.connection", SimpleNamespace(cursor=_FakeCursor))
    monkeypatch.setattr(
        instant_eval,
        "_answer_tally",
        lambda ids, out: [out.setdefault(i, [0, 3, None, {}, 0]) for i in ids],
    )
    stamp = datetime(2026, 10, 20, 9)
    done = SimpleNamespace(id="t-done", status="completed", updated_at=stamp)
    live = SimpleNamespace(id="t-live", status="running", updated_at=stamp)
    run = SimpleNamespace(
        answers_version=2, cancelled_at=None, answers_synced=True, unit="traces"
    )
    tally = instant_eval._history_tally([(done, run, ["c1"]), (live, run, ["c1"])])
    assert set(tally) == {"t-done", "t-live"}
    # Only the finished run is kept, and not for good.
    assert kept == {
        f"ie-history:v2:t-done:2:{stamp.timestamp()}": instant_eval.HISTORY_TALLY_TTL
    }
    assert instant_eval.HISTORY_TALLY_TTL == 30 * 24 * 60 * 60


def test_a_kept_history_line_the_cache_wont_give_back_is_counted_again(monkeypatch):
    """A copy signed with a key since replaced reads as None, not as a copy."""
    kept = {}

    class Cache:
        def get_many(self, keys):
            return dict.fromkeys(keys)

        def set(self, key, value, timeout):
            kept[key] = value

    monkeypatch.setattr(instant_eval, "cache", Cache())
    monkeypatch.setattr("django.db.connection", SimpleNamespace(cursor=_FakeCursor))
    monkeypatch.setattr(
        instant_eval,
        "_answer_tally",
        lambda ids, out: [out.setdefault(i, [0, 3, None, {}, 0]) for i in ids],
    )
    stamp = datetime(2026, 10, 20, 9)
    done = SimpleNamespace(id="t-done", status="completed", updated_at=stamp)
    run = SimpleNamespace(
        answers_version=2, cancelled_at=None, answers_synced=True, unit="traces"
    )
    tally = instant_eval._history_tally([(done, run, ["c1"])])
    assert tally["t-done"][:2] == (3, 3)
    assert list(kept) == [f"ie-history:v2:t-done:2:{stamp.timestamp()}"]


def test_paused_and_cancelled_runs_with_in_flight_answers_are_not_cached(monkeypatch):
    kept = {}
    counts_by_call = [
        [0, 2, None, {"c1": {"Yes": 2}}, 0],
        [0, 5, None, {"c1": {"Yes": 5}}, 0],
    ]
    calls = {"n": 0}

    class Cache:
        def get_many(self, keys):
            return {k: kept[k] for k in keys if k in kept}

        def set(self, key, value, timeout):
            kept[key] = value

    def fake_answer_tally(ids, out):
        idx = min(calls["n"], len(counts_by_call) - 1)
        calls["n"] += 1
        for tid in ids:
            out[tid] = list(counts_by_call[idx])

    monkeypatch.setattr(instant_eval, "cache", Cache())
    monkeypatch.setattr("django.db.connection", SimpleNamespace(cursor=_FakeCursor))
    monkeypatch.setattr(instant_eval, "_answer_tally", fake_answer_tally)
    monkeypatch.setattr(
        instant_eval,
        "_unsettled_paused_ids",
        lambda page: {"t-paused", "t-cancelled"},
    )

    stamp = datetime(2026, 10, 20, 9)
    paused = SimpleNamespace(id="t-paused", status="paused", updated_at=stamp)
    cancelled = SimpleNamespace(id="t-cancelled", status="paused", updated_at=stamp)
    run_paused = SimpleNamespace(
        answers_version=2, cancelled_at=None, answers_synced=True, unit="traces"
    )
    run_cancelled = SimpleNamespace(
        answers_version=2, cancelled_at=stamp, answers_synced=True, unit="traces"
    )
    page = [(paused, run_paused, ["c1"]), (cancelled, run_cancelled, ["c1"])]

    first = instant_eval._history_tally(page)
    second = instant_eval._history_tally(page)

    assert first["t-paused"][1] == 2
    assert second["t-paused"][1] == 5
    assert first["t-cancelled"][1] == 2
    assert second["t-cancelled"][1] == 5
    assert kept == {}


def test_settled_paused_run_is_cached_and_status_reflects_in_flight(monkeypatch):
    kept = {}

    class Cache:
        def get_many(self, keys):
            return {}

        def set(self, key, value, timeout):
            kept[key] = timeout

    monkeypatch.setattr(instant_eval, "cache", Cache())
    monkeypatch.setattr("django.db.connection", SimpleNamespace(cursor=_FakeCursor))
    monkeypatch.setattr(
        instant_eval,
        "_answer_tally",
        lambda ids, out: [out.setdefault(i, [0, 4, None, {}, 0]) for i in ids],
    )
    monkeypatch.setattr(instant_eval, "_unsettled_paused_ids", lambda page: set())

    stamp = datetime(2026, 10, 20, 9)
    paused = SimpleNamespace(id="t-settled", status="paused", updated_at=stamp)
    run_paused = SimpleNamespace(
        answers_version=3, cancelled_at=None, answers_synced=True, unit="traces"
    )
    run_cancelled = SimpleNamespace(
        answers_version=3, cancelled_at=stamp, answers_synced=True, unit="traces"
    )

    instant_eval._history_tally([(paused, run_paused, ["c1"])])
    assert kept == {
        f"ie-history:v2:t-settled:3:{stamp.timestamp()}": instant_eval.HISTORY_TALLY_TTL
    }
    assert (
        instant_eval._history_status(paused, run_paused, 5, in_flight=True) == "pausing"
    )
    assert (
        instant_eval._history_status(paused, run_paused, 5, in_flight=False) == "paused"
    )
    assert (
        instant_eval._history_status(paused, run_cancelled, 0, in_flight=True)
        == "cancelled"
    )


def test_a_kept_history_line_the_cache_wont_give_back_is_counted_again(monkeypatch):
    """A copy signed with a key since replaced reads as None, not as a copy."""
    kept = {}

    class Cache:
        def get_many(self, keys):
            return dict.fromkeys(keys)

        def set(self, key, value, timeout):
            kept[key] = value

    monkeypatch.setattr(instant_eval, "cache", Cache())
    monkeypatch.setattr("django.db.connection", SimpleNamespace(cursor=_FakeCursor))
    monkeypatch.setattr(
        instant_eval,
        "_answer_tally",
        lambda ids, out: [out.setdefault(i, [0, 3, None, {}, 0]) for i in ids],
    )
    stamp = datetime(2026, 10, 20, 9)
    done = SimpleNamespace(id="t-done", status="completed", updated_at=stamp)
    run = SimpleNamespace(
        answers_version=2, cancelled_at=None, answers_synced=True, unit="traces"
    )
    tally = instant_eval._history_tally([(done, run, ["c1"])])
    assert tally["t-done"][:2] == (3, 3)
    assert list(kept) == [f"ie-history:v2:t-done:2:{stamp.timestamp()}"]
