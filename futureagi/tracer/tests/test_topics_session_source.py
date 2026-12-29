"""Keep the Topics picker equivalent to the general session picker."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from tracer.services import instant_eval_rows as rows
from tracer.services.topics import session_source as picker
from tracer.services.topics.sweep import window_filter

START = datetime(2026, 11, 1, 12, 13, 14, 111111, tzinfo=UTC)
END = START + timedelta(days=1)
WINDOW = window_filter(START, END)


@pytest.mark.parametrize(
    "unit, filters",
    [
        ("traces", [WINDOW]),
        ("sessions", []),
        ("sessions", [WINDOW, {"column_id": "model"}]),
        ("sessions", [{**WINDOW, "unknown": "filter"}]),
        ("sessions", [{"column_id": "created_at", "filter_config": None}]),
        ("sessions", [window_filter(END, START)]),
    ],
)
def test_preserves_non_date_and_unsupported_scopes(monkeypatch, unit, filters):
    sentinel = [("session", 9)]
    calls = []

    def legacy(project, kind, scope, **args):
        calls.append((project, kind, scope, args))
        return sentinel

    monkeypatch.setattr(rows, "pick_rows", legacy)
    assert picker.pick_rows("p", unit, filters, n=100, after=5) is sentinel
    assert calls == [("p", unit, filters, {"n": 100, "after": 5})]


def test_underfilled_prefix_repeats_whole_page_from_same_cursor(monkeypatch):
    calls = []

    def execute(sql, params):
        calls.append(params)
        return (
            [{"rid": "a", "h": 14}]
            if "ceiling" in params
            else [{"rid": "a", "h": 14}, {"rid": "b", "h": picker.HASH_MAX}]
        )

    monkeypatch.setattr(rows, "_ch", execute)
    assert picker.pick_rows("p", "sessions", [WINDOW], n=2, after=7) == [
        ("a", 14),
        ("b", picker.HASH_MAX),
    ]
    assert calls[0]["ceiling"] == 7 + picker.PREFIX
    assert calls[0]["after_hash"] == calls[1]["after_hash"] == 7
    assert "ceiling" not in calls[1]


@pytest.mark.integration
def test_real_clickhouse_matches_observe_membership_cursor_and_resumption(monkeypatch):
    from conftest import _ch_test_native_client, _ch_test_owned_database
    from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import (
        _REMAP_DDL,
        _SPANS_DDL,
    )

    pid, other = uuid4(), uuid4()
    first, resumed, alias, canonical, latest, deleted, outside, exact_end = [
        UUID(int=i) for i in range(1, 9)
    ]

    with (
        _ch_test_owned_database("test_topics_picker_") as db,
        _ch_test_native_client(database=db) as ch,
    ):
        ch.execute(_SPANS_DDL)
        ch.execute(_REMAP_DDL)
        ch.execute(
            "INSERT INTO trace_session_id_remap (old_id,new_id) VALUES",
            [(canonical, alias)],
        )

        def insert(
            key, sid, when, *, project=pid, parent="", version=1, gone=0, model=""
        ):
            ch.execute(
                "INSERT INTO spans (project_id,observation_type,service_name,start_time,end_time,"
                "trace_id,id,parent_span_id,trace_session_id,_version,is_deleted,model) VALUES",
                [
                    (
                        project,
                        "llm",
                        "support",
                        when,
                        when,
                        key,
                        key,
                        parent,
                        sid,
                        version,
                        gone,
                        model,
                    )
                ],
            )

        def execute(sql, params):
            result, columns = ch.execute(sql, params, with_column_types=True)
            return [
                dict(zip((c[0] for c in columns), row, strict=True)) for row in result
            ]

        monkeypatch.setattr(rows, "_ch", execute)
        insert("a", first, START)
        insert("a2", first, START + timedelta(seconds=1))
        insert("prior", resumed, START - timedelta(microseconds=1))
        insert("canonical", canonical, START)
        insert("alias", alias, START)
        insert("rewrite", outside, START)
        insert("rewrite", latest, START, version=2)
        insert("deleted", deleted, START)
        insert("deleted", deleted, START, version=2, gone=1)
        insert("nil", UUID(int=0), START)
        insert("missing", None, START)
        insert("child", outside, START, parent="other")
        insert("foreign", outside, START, project=other)
        insert("end", exact_end, END)
        insert("before", outside, START - timedelta(microseconds=1))

        def compare(expected):
            legacy = rows.pick_rows(str(pid), "sessions", [WINDOW], n=100, after=None)
            assert {rid for rid, _ in legacy} == {str(sid) for sid in expected}
            assert (
                picker.pick_rows(str(pid), "sessions", [WINDOW], n=100, after=None)
                == legacy
            )
            for after in (None, legacy[0][1], legacy[-1][1]):
                assert picker.pick_rows(
                    str(pid), "sessions", [WINDOW], n=2, after=after
                ) == rows.pick_rows(str(pid), "sessions", [WINDOW], n=2, after=after)

        compare({first, canonical, latest})
        insert("resumed", resumed, END - timedelta(microseconds=1))
        compare({first, canonical, latest, resumed})

        # Active in the window is not begun in it: the resumed session had a
        # turn before, and so has the canonical one under its other id.
        def execute_capped(sql, params, *, cap_ms=None):
            assert cap_ms == picker.COUNT_MS
            return execute(sql, params)

        monkeypatch.setattr(rows, "_ch", execute_capped)

        def started(*more):
            return picker.count_started(str(pid), "sessions", [WINDOW, *more], START)

        assert started() == 3
        insert("older alias", alias, START - timedelta(days=40))
        assert started() == 2
        # So it is under filters, which take the list's own query: two sessions
        # match, and one of them began in the window.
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
        assert started() == 2


def test_a_count_of_traces_is_the_lists_own(monkeypatch):
    monkeypatch.setattr(
        rows,
        "count_population",
        lambda *args: rows.Population(7, False, None, None, []),
    )
    assert picker.count_started("p", "traces", [WINDOW], START) == 7
