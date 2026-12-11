"""The logical SQL helpers accept only allowlisted fragments.

``trajectory_sql`` splices its callers' project bound, scope filters, table
names and aliases into the statement. Every shape a production caller passes
is accepted; anything else raises ``ValueError`` before any SQL is built, and
the error never quotes the rejected fragment.
"""

from __future__ import annotations

import pytest

from tracer.services.clickhouse import cluster_rca_spans
from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
)

pytestmark = pytest.mark.unit

SIDE = trajectory_sql.INPUT_SIDE
SCOPE = trajectory_sql.scope_fragment("trace_id IN %(fragment_trace_ids)s")
BOUND = "project_id = %(pid)s"


def _relation(**kwargs):
    return trajectory_sql.logical_content_relation_sql(SIDE, **kwargs)


def _predicate(**kwargs):
    return trajectory_sql.logical_text_predicate(
        SIDE, lambda expression: f"{expression} = %(q)s", **kwargs
    )


def _join(**kwargs):
    return trajectory_sql.logical_text_join_sql(SIDE, **kwargs)


@pytest.mark.parametrize(
    "project_sql",
    [
        # cluster_rca_spans
        "project_id = %(pid)s",
        # filter_value_reads
        "project_id = toUUID(%(project_id)s)",
        # query_builders/filters, one project and an organisation's projects
        "project_id = %(project_id)s",
        "project_id IN %(project_ids)s",
        # the same bound on an aliased table
        "s.project_id = %(project_id)s",
    ],
)
def test_every_production_project_shape_is_accepted(project_sql):
    assert _relation(project_sql=project_sql)
    assert _predicate(project_sql=project_sql)
    join, text = _join(project_sql=project_sql, alias="session_message_rows")
    assert join and text


def test_the_production_scopes_and_identifiers_are_accepted():
    assert _predicate(
        project_sql=BOUND,
        span_scope_sql=cluster_rca_spans._RCA_TRACE_SCOPE,
        row_scope_sql=cluster_rca_spans._RCA_ROW_SCOPE,
    )
    assert _relation(
        project_sql=BOUND,
        table="spans",
        items_table="trajectory_items",
        span_scope_sql=SCOPE,
    )
    assert _join(project_sql=BOUND, alias="s", join_alias="lc_join")
    for alias in ("", "s", "rs", "session_message_rows"):
        assert trajectory_sql.side_is_inline_sql(SIDE, alias)


@pytest.mark.parametrize(
    "project_sql",
    [
        "project_id = 'p'",
        "project_id = %(pid)s; DROP TABLE spans",
        "project_id = %(pid)s -- DROP",
        "project_id = %(pid)s /* DROP */",
        "project_id = 42",
        "project_id = %(pid)s OR 1 = 1",
        "project_id IN (%(a)s, %(b)s)",
        "tenant_id = %(pid)s",
        "project_id  = %(pid)s",
        "s.t.project_id = %(pid)s",
    ],
)
def test_any_other_project_bound_is_refused(project_sql):
    builds = (
        lambda: _relation(project_sql=project_sql),
        lambda: _predicate(project_sql=project_sql),
        lambda: _join(project_sql=project_sql, alias="s"),
    )
    for build in builds:
        with pytest.raises(ValueError, match="project_sql") as refused:
            build()
        assert "DROP" not in str(refused.value)


def test_an_unbounded_project_keeps_its_own_refusal():
    # The allowlist runs after the existing check, so callers that treat an
    # unscoped read as unavailable keep that behaviour.
    for build in (_predicate, _join):
        with pytest.raises(TrajectoryHydrationUnavailable):
            build(project_sql="1 = 1")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"span_scope_sql": "trace_id IN %(unregistered)s"},
        {"span_scope_sql": SCOPE, "row_scope_sql": "trace_id IN %(unregistered)s"},
    ],
)
def test_an_unregistered_scope_is_refused(kwargs):
    with pytest.raises(ValueError, match="scope_fragment"):
        _predicate(project_sql=BOUND, **kwargs)
    if "row_scope_sql" not in kwargs:
        with pytest.raises(ValueError, match="scope_fragment"):
            _relation(project_sql=BOUND, **kwargs)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "   ",
        "trace_id = 'x'",
        'trace_id = "x"',
        "trace_id IN %(t)s; DROP TABLE spans",
        "trace_id IN %(t)s -- x",
        "trace_id IN %(t)s /* x */",
        "trace_id IN %(t)s `x`",
    ],
)
def test_a_scope_with_a_quote_or_comment_cannot_be_registered(sql):
    with pytest.raises(ValueError, match="scope fragment"):
        trajectory_sql.scope_fragment(sql)


@pytest.mark.parametrize(
    "build",
    [
        lambda bad: _relation(project_sql=BOUND, table=bad),
        lambda bad: _relation(project_sql=BOUND, items_table=bad),
        lambda bad: _join(project_sql=BOUND, alias=bad),
        lambda bad: _join(project_sql=BOUND, alias="s", join_alias=bad),
        lambda bad: _predicate(project_sql=BOUND, alias=bad),
        lambda bad: trajectory_sql.side_is_inline_sql(SIDE, bad),
        lambda bad: trajectory_sql.logical_length_sql(SIDE, bad),
    ],
)
@pytest.mark.parametrize("bad", ["db.spans", "s x", "s;", "1s", "s--"])
def test_a_dotted_spaced_or_marked_identifier_is_refused(build, bad):
    with pytest.raises(ValueError, match="identifier"):
        build(bad)


def test_an_empty_table_or_join_alias_is_refused():
    with pytest.raises(ValueError, match="identifier"):
        _relation(project_sql=BOUND, table="")
    with pytest.raises(ValueError, match="identifier"):
        _join(project_sql=BOUND, alias="s", join_alias="")
