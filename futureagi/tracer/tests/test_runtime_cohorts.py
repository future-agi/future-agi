"""Opaque runtime drilldown sets never widen on expiry or project changes."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.core.cache import cache

from tracer.serializers.filters import FilterListField
from tracer.services.read_deadlines.runtime_cohorts import LATENCY_DESC, cohort_filter
from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError as UnsupportedFilterShapeError,
)
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    TraceViewListBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.tests._tdb_seed import seed_spans

START, END = (datetime(2026, 11, day, tzinfo=UTC) for day in (1, 2))
WINDOW = tuple(int(moment.timestamp()) * 1_000_000 for moment in (START, END))


def _list(project, item):
    """The trace list with this filter."""
    date = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }
    return TraceViewListBuilder(project_id=project, filters=[date, item])


@pytest.fixture
def no_skills(monkeypatch):
    """A project whose loads need no lookup of their identities."""
    monkeypatch.setattr(
        "tracer.services.trajectdb.query_builders.trace_view_helpers"
        ".verified_skill_identities",
        lambda project: [],
    )


def test_bounded_handle_roundtrip_and_project_scope(no_skills):
    project = str(uuid4())
    ids = [str(uuid4()) for _ in range(1000)]
    item = cohort_filter(project, ids)
    assert len(json.dumps(item)) < 300
    assert FilterListField().run_validation([item]) == [item]
    _, params = _list(project, item).build()
    held = [value for value in params.values() if isinstance(value, (list, tuple))]
    assert set(ids) in [set(value) for value in held]
    assert cohort_filter(project, reversed(ids)) == item
    with pytest.raises(
        UnsupportedFilterShapeError, match="outside the selected project"
    ):
        _list(str(uuid4()), item).build()
    cache.delete(f"runtime-cohort:{item['filter_config']['filter_value']}")
    with pytest.raises(UnsupportedFilterShapeError, match="expired"):
        _list(project, item).build()


def test_load_via_denylist_change_retires_the_handle(settings, no_skills):
    project = str(uuid4())
    ids = [str(uuid4())]

    def translate(item):
        return _list(project, item).build()

    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    before = cohort_filter(project, ids)
    translate(before)
    # The set was chosen from loads the new entry denies: never reuse it.
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.claude-code"]}
    with pytest.raises(UnsupportedFilterShapeError, match="Reopen the Runtime card"):
        translate(before)
    during = cohort_filter(project, ids)
    assert during != before
    translate(during)
    # Lifting the entry retires the sets minted while it was in force.
    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    with pytest.raises(UnsupportedFilterShapeError, match="Reopen the Runtime card"):
        translate(during)
    assert cohort_filter(project, ids) == before
    translate(before)


@pytest.mark.django_db
def test_a_cohort_lists_its_traces_only_and_an_empty_one_none(observe_project):
    project = str(observe_project.id)
    chosen, other = str(uuid4()), str(uuid4())
    seed_spans(
        {
            "project_id": project,
            "trace_id": trace,
            "id": f"{trace}-root",
            "name": "root",
            "observation_type": "chain",
            "status": "OK",
            "start_time": START + timedelta(hours=1),
            "end_time": START + timedelta(hours=1),
        }
        for trace in (chosen, other)
    )

    def listed(ids):
        statement = _list(project, cohort_filter(project, ids)).build()
        rows = TrajectDbQueryService().execute(*statement).as_dicts()
        return {row["trace_id"] for row in rows}

    assert listed([chosen, str(uuid4())]) == {chosen}
    assert listed([]) == set()


def test_cohort_bound_is_not_a_truncation():
    with pytest.raises(ValueError):
        cohort_filter(str(uuid4()), [str(index) for index in range(20001)])


def test_latency_sort_requires_the_measured_window(no_skills):
    project = str(uuid4())

    def page(cohort):
        return _list(project, cohort).sorted_query(LATENCY_DESC)

    with pytest.raises(UnsupportedFilterShapeError, match="window changed"):
        page(cohort_filter(project, [str(uuid4())]))  # not a latency measurement
    page(cohort_filter(project, [str(uuid4())], latency_window=WINDOW))
