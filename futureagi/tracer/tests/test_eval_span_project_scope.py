"""The eval span loader reads a span only in the project it is given.

A span id comes from the client, so a caller can hold a span whose id equals
a span in another organization's project. ``get_observation_span`` therefore
filters every Postgres read by the project as well as the id: in the postgres
source, and in the non-forced ClickHouse mode when the ClickHouse row is
missing or the read fails and it falls back to Postgres. A call without a
project is refused before anything is read.

Postgres span ids are a unique primary key, so the shared id is modelled as:
the other organization's span exists in Postgres with id X, and the caller's
project is passed with span id X.
"""

import uuid
from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from accounts.models.organization import Organization
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.eval_loader import get_observation_span
from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


class _MissingRowReader:
    """ClickHouse reader stand-in: the span row is not there."""

    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, span_id, **kwargs):
        self.calls.append((span_id, kwargs))
        return None


class _FailingReader(_MissingRowReader):
    """ClickHouse reader stand-in: the point read raises."""

    def get(self, span_id, **kwargs):
        self.calls.append((span_id, kwargs))
        raise RuntimeError("clickhouse unavailable")


@pytest.fixture
def other_org_span(db, project):
    """A Postgres span in another organization's project."""
    other_org = Organization.objects.create(name="Other span organization")
    other_project = Project.objects.create(
        name="Other span project",
        organization=other_org,
        model_type=project.model_type,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=other_project, name="other trace")
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=other_project,
        trace=trace,
        name="Other span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "synthetic question"}]},
        output={"choices": [{"message": {"content": "synthetic answer"}}]},
        status="OK",
    )


@pytest.fixture
def postgres_source(monkeypatch):
    monkeypatch.setattr(settings, "EVAL_SPAN_READ_SOURCE", "postgres", raising=False)


@pytest.fixture
def clickhouse_source(monkeypatch):
    # Set through settings, not ``eval_read_source``: the per-run override is
    # the forced mode, which never falls back to Postgres.
    monkeypatch.setattr(settings, "EVAL_SPAN_READ_SOURCE", "clickhouse", raising=False)


def _use_reader(monkeypatch, reader):
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)


class TestPostgresSource:
    def test_span_in_another_organizations_project_is_not_found(
        self, postgres_source, project, other_org_span
    ):
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(project.id))

    def test_span_is_found_in_its_own_project(
        self, postgres_source, project, other_org_span
    ):
        obj = get_observation_span(
            other_org_span.id,
            select_related=("project", "project__organization"),
            project_id=str(other_org_span.project_id),
        )
        assert obj.pk == other_org_span.pk
        assert obj.project_id == other_org_span.project_id

    @pytest.mark.parametrize("project_id", [None, ""], ids=["none", "empty"])
    def test_read_without_project_is_refused_before_any_query(
        self, postgres_source, other_org_span, project_id, django_assert_num_queries
    ):
        with django_assert_num_queries(0):
            with pytest.raises(UnscopedSpanReadError):
                get_observation_span(other_org_span.id, project_id=project_id)


class TestClickhouseMissFallback:
    def test_fallback_does_not_return_another_organizations_span(
        self, clickhouse_source, monkeypatch, project, other_org_span
    ):
        reader = _MissingRowReader()
        _use_reader(monkeypatch, reader)
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(project.id))
        # The ClickHouse read ran, in the requested project, before the fallback.
        assert reader.calls == [(other_org_span.id, {"project_id": str(project.id)})]

    def test_fallback_returns_the_span_in_its_own_project(
        self, clickhouse_source, monkeypatch, project, other_org_span
    ):
        reader = _MissingRowReader()
        _use_reader(monkeypatch, reader)
        own_project_id = str(other_org_span.project_id)
        obj = get_observation_span(other_org_span.id, project_id=own_project_id)
        assert obj.pk == other_org_span.pk
        assert reader.calls == [(other_org_span.id, {"project_id": own_project_id})]


class TestClickhouseFailureFallback:
    def test_fallback_does_not_return_another_organizations_span(
        self, clickhouse_source, monkeypatch, project, other_org_span
    ):
        reader = _FailingReader()
        _use_reader(monkeypatch, reader)
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(project.id))
        assert reader.calls == [(other_org_span.id, {"project_id": str(project.id)})]

    def test_fallback_returns_the_span_in_its_own_project(
        self, clickhouse_source, monkeypatch, project, other_org_span
    ):
        reader = _FailingReader()
        _use_reader(monkeypatch, reader)
        own_project_id = str(other_org_span.project_id)
        obj = get_observation_span(other_org_span.id, project_id=own_project_id)
        assert obj.pk == other_org_span.pk
        assert reader.calls == [(other_org_span.id, {"project_id": own_project_id})]
