"""A sessions view filtered by what the call list shows of a call.

Status, ended reason, cost, ... are read from the root of a voice call. A
session is kept when any of its calls meets the filter, as its trace is.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import scope
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 12, 1, 9, tzinfo=UTC)
WINDOW = (START - timedelta(hours=1), START + timedelta(hours=1))
DONE, DROPPED, MIXED, CHAT = (str(uuid.UUID(int=n)) for n in range(1, 5))


def _call(project, session, trace, *, kind="conversation", child=False, **attributes):
    root = f"{trace}-root"
    return {
        "project_id": str(project.id),
        "trace_id": trace,
        "id": f"{trace}-child" if child else root,
        "parent_span_id": root if child else None,
        "observation_type": kind,
        "name": "call",
        "trace_session_id": session,
        "status": "OK",
        "start_time": START,
        "end_time": START + timedelta(seconds=60),
        "span_attributes": attributes,
    }


@pytest.fixture
def calls(observe_project):
    def call(session, name, status, reason, turns, **extra):
        return _call(
            observe_project,
            session,
            f"{observe_project.id}-{name}",
            **{
                "call.status": status,
                "ended_reason": reason,
                "call.total_turns": turns,
            },
            **extra,
        )

    seed_spans(
        [
            call(DONE, "done", "ended", "customer-hung-up", 8),
            call(DROPPED, "dropped", "cancelled", "silence", 2),
            call(MIXED, "mixed-1", "done", "assistant-ended", 5),
            call(MIXED, "mixed-2", "no-answer", "no-answer", 0),
            # Neither the root of a call nor a call: it has no status to show.
            call(CHAT, "chat", "ended", "silence", 9, kind="llm"),
            call(CHAT, "under", "ended", "silence", 9, child=True),
        ]
    )
    return str(observe_project.id)


def _item(column, op, value, kind="text"):
    return {
        "column_id": column,
        "property_id": f"system_attribute:voice_calls:{column}",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


@pytest.mark.parametrize(
    "item, kept",
    [
        (_item("call_status", "in", ["completed"]), {DONE, MIXED}),
        (_item("call_status", "equals", "dropped"), {DROPPED}),
        (_item("call_status", "in", ["dropped", "not-connected"]), {DROPPED, MIXED}),
        # One of its calls is something else.
        (_item("call_status", "not_equals", "completed"), {DROPPED, MIXED}),
        (_item("ended_reason", "contains", "hung"), {DONE}),
        (_item("turn_count", "greater_than", 4, "number"), {DONE, MIXED}),
        (_item("turn_count", "between", [1, 5], "number"), {DROPPED, MIXED}),
    ],
)
def test_a_session_is_kept_by_any_of_its_calls(calls, item, kept):
    assert scope.matching_unit_ids(calls, "sessions", [item], WINDOW) == kept


def test_another_projects_calls_keep_nothing(calls):
    item = _item("call_status", "in", ["completed"])
    other = str(uuid.uuid4())
    assert scope.matching_unit_ids(other, "sessions", [item], WINDOW) == set()


def test_a_value_of_no_call_is_still_refused(calls):
    with pytest.raises(rows_service.PopulationUnavailable):
        rows_service.view_rows(calls, "sessions", [_item("call_stat", "equals", "x")])
