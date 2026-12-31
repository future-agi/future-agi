"""User filters of the shared span filter compiler, on stored rows.

A span names its user by id; the name, the type and the hash are kept in
``curated_end_users``. The catalog offers them on spans and on sessions, and
both read them through this compiler.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics.scope import _window_item
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.filters import TrajectDbFilterCompiler
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilderV2
from tracer.services.trajectdb.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _filter(column, op, value=None):
    config = {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": op}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": column, "filter_config": config}


@pytest.fixture
def users():
    """A session each for bob (hashed), carol (no hash) and nobody."""
    project, org = str(uuid.uuid4()), str(uuid.uuid4())
    known = {
        "bob": CuratedEndUser(
            project_id=project,
            organization_id=org,
            end_user_id=uuid.uuid4(),
            user_id="bob",
            user_id_type="email",
            user_id_hash="hash-abc",
        ),
        "carol": CuratedEndUser(
            project_id=project,
            organization_id=org,
            end_user_id=uuid.uuid4(),
            user_id="carol",
            user_id_type="custom",
        ),
    }
    get_trajectdb_client().insert_rows(
        "curated_end_users",
        [end_user_row(user, version_ns=1, first_seen=START) for user in known.values()],
    )
    sessions = {name: str(uuid.uuid4()) for name in (*known, "nobody")}
    seed_spans(
        {
            "project_id": project,
            "trace_id": f"{project}-{name}",
            "id": f"{project}-{name}",
            "observation_type": "llm",
            "name": "call",
            "trace_session_id": session,
            "end_user_id": str(known[name].end_user_id) if name in known else None,
            "status": "OK",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
        }
        for name, session in sessions.items()
    )
    return project, sessions


CASES = [
    (_filter("user", "in", ["bob", "carol"]), {"bob", "carol"}),
    (_filter("user", "is_null"), {"nobody"}),
    (_filter("user_id_type", "equals", "email"), {"bob"}),
    (_filter("user_id_type", "not_equals", "email"), {"carol"}),
    (_filter("user_id_type", "is_null"), {"nobody"}),
    (_filter("user_id_type", "is_not_null"), {"bob", "carol"}),
    (_filter("user_id_hash", "equals", "hash-abc"), {"bob"}),
    (_filter("user_id_hash", "contains", "abc"), {"bob"}),
    # A negation, or having no hash, is of a user the span has.
    (_filter("user_id_hash", "not_in", ["hash-abc"]), {"carol"}),
    (_filter("user_id_hash", "is_null"), {"carol"}),
    (_filter("user_id_hash", "is_not_null"), {"bob"}),
]


@pytest.mark.django_db
@pytest.mark.parametrize("item, kept", CASES)
def test_a_user_filter_reads_the_users_own_row(users, item, kept):
    project, sessions = users
    predicate, params = TrajectDbFilterCompiler(alias="").compile([item], strict=True)
    rows = get_trajectdb_client().query(
        "SELECT session_id FROM spans WHERE project_id = {project_id:String} "  # noqa: S608
        f"AND is_deleted = 0 AND ({predicate})",
        {"project_id": project, **params},
    )
    names = {session: name for name, session in sessions.items()}
    assert {names[str(row[0])] for row in rows.rows} == kept


@pytest.mark.django_db
@pytest.mark.parametrize("unit", ["traces", "spans"])
@pytest.mark.parametrize("item, kept", CASES)
def test_the_lists_agree_on_a_user_filter(users, unit, item, kept):
    project, sessions = users
    window = _window_item(START - timedelta(hours=1), START + timedelta(hours=1))

    def picked(row_type):
        view = rows_service.view_rows(project, row_type, [item, window])
        batches = view.id_batches(deadline=rows_service.view_deadline())
        return {one for ids in batches for one in ids}

    if unit == "spans" and item["column_id"] == "user_id_hash":
        assert picked("sessions") == {sessions[name] for name in kept}
    assert picked(unit) == {f"{project}-{name}" for name in kept}


def test_no_filter_keeps_every_span():
    assert TrajectDbFilterCompiler().translate(filters=[]) == ("1 = 1", {})


@pytest.mark.parametrize(
    "builder_class", [SpanListQueryBuilderV2, TraceListQueryBuilderV2]
)
def test_the_list_builders_read_the_curated_users(builder_class):
    sql, params = builder_class(
        project_id="p1", filters=[_filter("user", "in", ["bob", "carol"])]
    ).build()
    assert "curated_end_users" in sql
    assert "bob" not in sql
    assert ["bob", "carol"] in list(map(list, filter(_is_list, params.values())))


def _is_list(value) -> bool:
    return isinstance(value, (list, tuple))
