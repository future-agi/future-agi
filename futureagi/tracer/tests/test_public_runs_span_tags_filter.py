"""Span-level tags filtering on the public runs API."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.expression import PublicQueryError
from tracer.services.public_query.fields import (
    RUNS,
    SPAN_OWN_TAGS_COLUMN,
    TRACES,
    parse_order,
)
from tracer.services.public_query.translator import compile_public_filter
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 12, 1, 9, tzinfo=UTC)


@pytest.mark.unit
def test_public_runs_tags_compiles_to_span_tags_while_traces_keeps_native_tags():
    run_filters = compile_public_filter(RUNS, 'contains(tags, "vip")')
    trace_filters = compile_public_filter(TRACES, 'contains(tags, "vip")')

    assert run_filters[0]["column_id"] == SPAN_OWN_TAGS_COLUMN
    assert trace_filters[0]["column_id"] == "tags"


@pytest.mark.unit
@pytest.mark.parametrize("operator", ["eq", "neq", "gt"])
def test_span_tags_rejects_non_contains_operators(operator):
    with pytest.raises(PublicQueryError):
        compile_public_filter(RUNS, f'{operator}(tags, "vip")')


@pytest.mark.django_db
def test_a_run_is_kept_by_its_own_tags_only(observe_project):
    trace = str(uuid.uuid4())
    seed_spans(
        {
            "project_id": str(observe_project.id),
            "trace_id": trace,
            "id": name,
            "parent_span_id": parent,
            "name": name,
            "observation_type": "chain",
            "status": "OK",
            "start_time": START,
            "end_time": START,
            "tags": tags,
        }
        for name, parent, tags in (
            ("root", None, ["vip", "beta"]),
            ("child", "root", ["vip-2"]),
            ("plain", "root", []),
        )
    )

    def runs(tag):
        builder = PublicObserveQueryBuilder(
            project_id=str(observe_project.id),
            filters=compile_public_filter(
                RUNS,
                f'contains(tags, "{tag}")',
                start_time=START - timedelta(hours=1),
                end_time=START + timedelta(hours=1),
            ),
        )
        statement = builder.build_page(
            order=parse_order(RUNS, "-start_time"),
            keyset=None,
            limit=10,
            roots_only=False,
        )
        rows = TrajectDbQueryService().execute(*statement).as_dicts()
        return {row["span_id"] for row in rows}

    assert runs("vip") == {"root"}
    assert runs("vip-2") == {"child"}
    assert runs("nobody") == set()
