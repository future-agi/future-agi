"""Keep the Topics picker equivalent to the general session picker."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from tracer.services import instant_eval_rows as rows
from tracer.services.topics import session_source as picker
from tracer.services.topics.sweep import window_filter
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.span_reader import SESSION_REMAP
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_span

START = datetime(2026, 11, 1, 12, 13, 14, 111111, tzinfo=UTC)
END = START + timedelta(days=1)
WINDOW = window_filter(START, END)


@pytest.mark.parametrize(
    "unit, filters",
    [
        ("traces", [WINDOW]),
        ("sessions", []),
        ("sessions", [WINDOW]),
        ("sessions", [WINDOW, {"column_id": "model"}]),
        ("sessions", [{**WINDOW, "unknown": "filter"}]),
        ("sessions", [{"column_id": "created_at", "filter_config": None}]),
        ("sessions", [window_filter(END, START)]),
    ],
)
def test_every_scope_is_picked_as_instant_eval_picks_it(monkeypatch, unit, filters):
    sentinel = [("session", 9)]
    calls = []

    def general(project, kind, scope, **args):
        calls.append((project, kind, scope, args))
        return sentinel

    monkeypatch.setattr(rows, "pick_rows", general)
    assert picker.pick_rows("p", unit, filters, n=100, after=5) is sentinel
    assert calls == [("p", unit, filters, {"n": 100, "after": 5})]


@pytest.mark.integration
@pytest.mark.django_db
def test_the_store_gives_observes_sessions_a_cursor_and_who_began(observe_project):
    project = observe_project
    pid, other = str(project.id), str(uuid4())
    # The smaller id of a merged session is the one it is shown under.
    first, resumed, latest, deleted, outside, exact_end, rootless = (
        uuid4() for _ in range(7)
    )
    canonical, alias = sorted((uuid4(), uuid4()), key=str)
    get_trajectdb_client().insert_rows(
        SESSION_REMAP,
        [
            {
                "old_id": str(one),
                "new_id": f"merged-{canonical}",
                "project_id": pid,
                "version": 1,
            }
            for one in (canonical, alias)
        ],
    )

    def insert(key, sid, when, *, project=pid, parent=None, model=None):
        seed_span(
            {
                "project_id": project,
                "observation_type": "llm",
                "service_name": "support",
                "name": key,
                "status": "OK",
                "start_time": when,
                "end_time": when,
                "trace_id": f"{pid}-{key}",
                "id": f"{pid}-{key}",
                "parent_span_id": parent,
                "trace_session_id": sid and str(sid),
                "model": model,
            }
        )

    insert("a", first, START)
    insert("a2", first, START + timedelta(seconds=1))
    insert("prior", resumed, START - timedelta(microseconds=1))
    insert("canonical", canonical, START)
    insert("alias", alias, START)
    insert("rewrite", outside, START)
    insert("rewrite", latest, START)
    insert("deleted", deleted, START)
    delete_spans([(pid, f"{pid}-deleted", f"{pid}-deleted")])
    insert("nil", UUID(int=0), START)
    insert("missing", None, START)
    # Its root is not stored: the list shows a session by any of its spans.
    insert("child", rootless, START, parent="other")
    insert("foreign", outside, START, project=other)
    insert("end", exact_end, END)
    insert("before", outside, START - timedelta(microseconds=1))

    def compare(expected):
        every = rows.pick_rows(pid, "sessions", [WINDOW], n=100, after=None)
        assert {rid for rid, _ in every} == {str(sid) for sid in expected}
        assert [hashed for _, hashed in every] == sorted(h for _, h in every)
        for after in (None, every[0][1], every[-1][1]):
            left = [row for row in every if after is None or row[1] > after]
            page = picker.pick_rows(pid, "sessions", [WINDOW], n=2, after=after)
            assert page == left[:2]

    compare({first, canonical, latest, rootless})
    insert("resumed", resumed, END - timedelta(microseconds=1))
    compare({first, canonical, latest, rootless, resumed})

    # Active in the window is not begun in it: the resumed session had a
    # turn before, and so has the canonical one under its other id.
    def started(*more):
        return picker.count_started(pid, "sessions", [WINDOW, *more], START)

    assert started() == 4
    insert("older alias", alias, START - timedelta(days=40))
    assert started() == 3
    # So it is under filters: two sessions match, and one of them began in
    # the window.
    insert("matches", first, START, model="gpt-x")
    insert("matches too", resumed, START, model="gpt-x")
    model = {
        "column_id": "model",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gpt-x",
        },
    }
    assert started(model) == 1
    assert started() == 3


def test_a_count_stops_at_its_own_deadline(monkeypatch):
    """A page waits for it: past COUNT_MS it is not known."""
    asked = []

    def deadline(cap_ms):
        asked.append(cap_ms)
        raise TimeoutError

    monkeypatch.setattr(rows, "view_deadline", deadline)
    with pytest.raises(TimeoutError):
        picker.count_started("p", "sessions", [WINDOW], START)
    assert asked == [picker.COUNT_MS]


def test_a_count_of_traces_is_the_lists_own(monkeypatch):
    monkeypatch.setattr(
        rows,
        "count_population",
        lambda *args: rows.Population(7, False, None, None, []),
    )
    assert picker.count_started("p", "traces", [WINDOW], START) == 7
