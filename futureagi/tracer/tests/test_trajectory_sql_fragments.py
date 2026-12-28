"""The logical SQL helpers accept only allowlisted fragments.

``trajectory_sql`` splices its callers' project bound, scope filters, guard
predicates, table names, aliases and sides into the statement. Every shape a
production caller passes is accepted; anything else raises ``ValueError``
before any SQL is built, and the error never quotes the rejected fragment.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from tracer.services.clickhouse import cluster_rca_spans
from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
)

pytestmark = pytest.mark.unit

SIDE = trajectory_sql.INPUT_SIDE
SCOPE = trajectory_sql.scope_fragment("trace_id IN %(fragment_trace_ids)s")
NESTED_OR = trajectory_sql.scope_fragment(
    "(trace_id IN %(fragment_a)s OR trace_id IN %(fragment_b)s)"
)
BOUND = "project_id = %(pid)s"


class _Text(str):
    """A str subclass: every check requires exactly str."""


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
    assert trajectory_sql.inline_scope_guard_sql(
        SIDE, "input = %(q)s", project_sql=project_sql, compiled=True
    )


def test_the_production_scopes_predicates_and_identifiers_are_accepted():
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
    assert _relation(project_sql=BOUND, span_scope_sql=NESTED_OR)
    assert _join(project_sql=BOUND, alias="s", join_alias="lc_join")
    assert _join(
        project_sql=BOUND,
        alias=cluster_rca_spans._RCA_ROWS,
        join_alias="lc_in",
        span_scope_sql=cluster_rca_spans._RCA_TRACE_SCOPE,
        row_scope_sql=cluster_rca_spans._RCA_ROW_SCOPE,
    )
    for alias in ("", "s", "rs", "session_message_rows"):
        assert trajectory_sql.side_is_inline_sql(SIDE, alias)
    # The RCA dev predicates must be registered: the guard takes them as
    # constants, without compiled=True.
    for side, predicate in (
        (trajectory_sql.INPUT_SIDE, cluster_rca_spans._RCA_DEV_INPUT_PRED),
        (trajectory_sql.OUTPUT_SIDE, cluster_rca_spans._RCA_DEV_OUTPUT_PRED),
    ):
        assert trajectory_sql.inline_scope_guard_sql(side, predicate, project_sql=BOUND)
    # System-metric content filters unwrap JSON-encoded input/output scalars
    # via the fixed _CONTENT_VALUE_EXPRS helpers.
    for expr, _col in trajectory_sql._CONTENT_VALUE_EXPRS:
        predicate = f"positionUTF8(toString(({expr})), toString(%(expr_1)s)) > 0"
        assert trajectory_sql.inline_scope_guard_sql(
            SIDE, predicate, project_sql=BOUND, compiled=True
        )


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
        "PROJECT_ID = %(pid)s",
        "project_id\t= %(pid)s",
        "s.t.project_id = %(pid)s",
        _Text("project_id = %(pid)s"),
    ],
)
def test_any_other_project_bound_is_refused(project_sql):
    builds = (
        lambda: _relation(project_sql=project_sql),
        lambda: _predicate(project_sql=project_sql),
        lambda: _join(project_sql=project_sql, alias="s"),
        lambda: trajectory_sql.inline_scope_guard_sql(
            SIDE, "input = %(q)s", project_sql=project_sql, compiled=True
        ),
    )
    for build in builds:
        with pytest.raises(ValueError, match="project_sql") as refused:
            build()
        assert "DROP" not in str(refused.value)


def test_an_unbounded_project_keeps_its_own_refusal():
    # The allowlist runs after the existing check, so callers that treat an
    # unscoped read as unavailable keep that behaviour.
    with pytest.raises(TrajectoryHydrationUnavailable):
        _predicate(project_sql="1 = 1")
    with pytest.raises(TrajectoryHydrationUnavailable):
        _join(project_sql="1 = 1", alias="s")
    with pytest.raises(TrajectoryHydrationUnavailable):
        trajectory_sql.inline_scope_guard_sql(
            SIDE, "input = %(q)s", project_sql="1 = 1", compiled=True
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"span_scope_sql": "trace_id IN %(unregistered)s"},
        {"span_scope_sql": SCOPE, "row_scope_sql": "trace_id IN %(unregistered)s"},
        {"span_scope_sql": _Text(SCOPE)},
    ],
)
def test_an_unregistered_scope_is_refused(kwargs):
    with pytest.raises(ValueError, match="scope_fragment"):
        _predicate(project_sql=BOUND, **kwargs)
    with pytest.raises(ValueError, match="scope_fragment"):
        _join(project_sql=BOUND, alias="s", **kwargs)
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
        "trace_id IN %(t)s # x",
        "trace_id IN $$x$$",
        "trace_id IN %(t)s\nAND 1",
        "trace_id IN %(t)s\rAND 1",
        "trace_id LIKE %",
        # unbalanced: it would close the helper's own parenthesis
        "1) OR (1",
        "trace_id IN (%(t)s",
        # a top-level OR would widen the helper's filter
        "trace_id IN %(t)s OR 1 = 1",
        "(trace_id IN %(t)s) or (1 = 1)",
        _Text("trace_id IN %(t)s"),
    ],
)
def test_a_scope_of_another_shape_cannot_be_registered(sql):
    with pytest.raises(ValueError, match="scope fragment") as refused:
        trajectory_sql.scope_fragment(sql)
    assert "DROP" not in str(refused.value)


def test_unpaired_scopes_are_refused_before_any_predicate_is_compiled():
    compiled = []

    def compile_predicate(expression):
        compiled.append(expression)
        return f"{expression} = %(q)s"

    with pytest.raises(ValueError, match="go together"):
        trajectory_sql.logical_text_predicate(
            SIDE, compile_predicate, project_sql=BOUND, span_scope_sql=SCOPE
        )
    assert compiled == []


def test_a_scope_is_checked_again_at_use(monkeypatch):
    # A registry entry that skipped registration's check is refused at use.
    widened = "trace_id IN %(t)s OR 1 = 1"
    monkeypatch.setattr(
        trajectory_sql, "_SCOPE_FRAGMENTS", {*trajectory_sql._SCOPE_FRAGMENTS, widened}
    )
    with pytest.raises(ValueError, match="scope_fragment"):
        _relation(project_sql=BOUND, span_scope_sql=widened)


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
@pytest.mark.parametrize("bad", ["db.spans", "s x", "s;", "1s", "s--", _Text("s")])
def test_a_dotted_spaced_or_marked_identifier_is_refused(build, bad):
    with pytest.raises(ValueError, match="identifier"):
        build(bad)


def test_an_empty_table_items_table_or_join_alias_is_refused():
    with pytest.raises(ValueError, match="identifier"):
        _relation(project_sql=BOUND, table="")
    with pytest.raises(ValueError, match="identifier"):
        _relation(project_sql=BOUND, items_table="")
    with pytest.raises(ValueError, match="identifier"):
        _join(project_sql=BOUND, alias="s", join_alias="")


def test_only_the_two_sides_are_accepted():
    other = replace(SIDE, column="input) OR (1")
    builds = (
        lambda: trajectory_sql.logical_content_relation_sql(other, project_sql=BOUND),
        lambda: trajectory_sql.logical_text_predicate(
            other, lambda e: f"{e} = %(q)s", project_sql=BOUND
        ),
        lambda: trajectory_sql.logical_text_join_sql(
            other, project_sql=BOUND, alias="s"
        ),
        lambda: trajectory_sql.side_is_inline_sql(other),
        lambda: trajectory_sql.side_key_sql(other),
        lambda: trajectory_sql.logical_length_sql(other),
        lambda: trajectory_sql.inline_scope_guard_text_sql(other),
        lambda: trajectory_sql.inline_scope_guard_sql(
            other, "input = %(q)s", project_sql=BOUND, compiled=True
        ),
    )
    for build in builds:
        with pytest.raises(ValueError, match="side"):
            build()


def test_a_constant_guard_predicate_must_be_registered():
    with pytest.raises(ValueError, match="predicate_fragment"):
        trajectory_sql.inline_scope_guard_sql(
            SIDE, "input = %(unregistered)s", project_sql=BOUND
        )


def test_a_compiled_guard_predicate_keeps_its_or_inside_its_parentheses():
    predicate = "input = %(a)s OR input = %(b)s"
    guard = trajectory_sql.inline_scope_guard_sql(
        SIDE, predicate, project_sql=BOUND, compiled=True
    )
    assert guard.startswith(f"((({predicate}) + throwIf(")


@pytest.mark.parametrize(
    "predicate",
    [
        "input = %(a)s) OR (1",
        "(input = %(a)s",
        "input = %(a)s -- x",
        "input = %(a)s /* x */",
        "input = 'x'",
        "input = %(a)s; DROP TABLE spans",
        "input = %(a)s # x",
        "input = $$x$$",
        "input = %(a)s\nAND 1",
        "input LIKE %",
        "",
        _Text("input = %(a)s"),
    ],
)
def test_a_compiled_guard_predicate_of_another_shape_is_refused(predicate):
    with pytest.raises(ValueError, match="compiled guard predicate"):
        trajectory_sql.inline_scope_guard_sql(
            SIDE, predicate, project_sql=BOUND, compiled=True
        )
    with pytest.raises(ValueError, match="predicate fragment"):
        trajectory_sql.predicate_fragment(predicate)
