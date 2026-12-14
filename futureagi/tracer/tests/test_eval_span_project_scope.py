"""The eval span loader reads a span only in the project it is given.

A span id comes from the client, so a caller can hold a span whose id equals
a span in another organization's project. ``get_observation_span`` therefore
filters every Postgres read by the project as well as the id: in the postgres
source, in an unknown source, and in the non-forced ClickHouse mode when the
ClickHouse row is missing or the read fails and it falls back to Postgres. A
ClickHouse hit is read in the given project with no Postgres read. A call
without a project is refused before anything is read, in every source.

Postgres span ids are a unique primary key, so the shared id is modelled as:
the other organization's span exists in Postgres with id X, and the caller's
project is passed with span id X.

The tag-triggered runner (``eval_observation_span_runner``) takes the project
from the span's own Postgres row only, never from the configs a version's
client-set eval tags name.
"""

import uuid
from contextlib import nullcontext
from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.choices import StatusType
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.eval_loader import (
    eval_read_source,
    get_observation_span,
)
from tracer.services.clickhouse.v2.span_reader import CHSpan, UnscopedSpanReadError
from tracer.utils import eval as eval_module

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


class _OneRowReader(_MissingRowReader):
    """ClickHouse reader stand-in holding one span row in one project."""

    def __init__(self, row):
        super().__init__()
        self._row = row

    def get(self, span_id, **kwargs):
        self.calls.append((span_id, kwargs))
        in_project = kwargs.get("project_id") == self._row.project_id
        return self._row if span_id == self._row.id and in_project else None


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


@pytest.fixture
def unknown_source(monkeypatch):
    monkeypatch.setattr(settings, "EVAL_SPAN_READ_SOURCE", "bogus", raising=False)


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


class TestUnknownSource:
    """An unrecognised source falls back to Postgres, still in the project."""

    def test_span_in_another_organizations_project_is_not_found(
        self, unknown_source, monkeypatch, project, other_org_span
    ):
        reader = _MissingRowReader()
        _use_reader(monkeypatch, reader)
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(project.id))
        assert reader.calls == []

    def test_span_is_found_in_its_own_project(
        self, unknown_source, monkeypatch, project, other_org_span
    ):
        reader = _MissingRowReader()
        _use_reader(monkeypatch, reader)
        obj = get_observation_span(
            other_org_span.id, project_id=str(other_org_span.project_id)
        )
        assert obj.pk == other_org_span.pk
        assert obj.project_id == other_org_span.project_id
        assert reader.calls == []


@pytest.mark.parametrize(
    "source",
    ["postgres", "clickhouse", "forced_clickhouse"],
    ids=["postgres", "clickhouse", "forced-clickhouse"],
)
@pytest.mark.parametrize("project_id", [None, "", 0], ids=["none", "empty", "zero"])
def test_read_without_project_is_refused_before_any_read(
    monkeypatch, other_org_span, project_id, source, django_assert_num_queries
):
    """No project, in any source: refused before any ClickHouse or Postgres
    read. Forced mode is the per-run ``eval_read_source`` override, set over
    the default postgres setting."""
    reader = _MissingRowReader()
    _use_reader(monkeypatch, reader)
    forced = source == "forced_clickhouse"
    monkeypatch.setattr(
        settings,
        "EVAL_SPAN_READ_SOURCE",
        "postgres" if forced else source,
        raising=False,
    )
    scope = eval_read_source("clickhouse") if forced else nullcontext()
    with scope, django_assert_num_queries(0):
        with pytest.raises(UnscopedSpanReadError):
            get_observation_span(other_org_span.id, project_id=project_id)
    assert reader.calls == []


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


def _ch_row(span_id, project_id, trace_id, org_id):
    now = timezone.now()
    return CHSpan(
        id=span_id,
        project_id=project_id,
        trace_id=trace_id,
        parent_span_id="",
        name="Synthetic span",
        observation_type="llm",
        operation_name="chat",
        start_time=now - timedelta(seconds=5),
        end_time=now,
        latency_ms=5000,
        model="synthetic-model",
        provider="synthetic",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.0,
        status="OK",
        status_message="",
        org_id=org_id,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input='{"question": "synthetic question"}',
        output='{"answer": "synthetic answer"}',
        tags="[]",
        span_events="",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
    )


class TestClickhouseHit:
    def test_row_is_read_in_the_requested_project_without_postgres(
        self,
        clickhouse_source,
        monkeypatch,
        project,
        other_org_span,
        django_assert_num_queries,
    ):
        """ClickHouse holds the caller's span X in the caller's project, while
        Postgres holds another organization's span with the same id X. The
        span comes from ClickHouse in the caller's project, with no Postgres
        read."""
        caller_project_id = str(project.id)
        reader = _OneRowReader(
            _ch_row(
                other_org_span.id,
                caller_project_id,
                str(uuid.uuid4()),
                str(project.organization_id),
            )
        )
        _use_reader(monkeypatch, reader)
        with django_assert_num_queries(0):
            obj = get_observation_span(other_org_span.id, project_id=caller_project_id)
        assert obj.id == other_org_span.id
        assert str(obj.project_id) == caller_project_id
        assert reader.calls == [(other_org_span.id, {"project_id": caller_project_id})]


def test_runner_does_not_score_another_organizations_span_named_by_eval_tags(
    clickhouse_source, monkeypatch, project, eval_template
):
    """A version's eval tags name a config in another organization's project.

    The caller (organization A, project PA) sets its version's eval tags to
    name config CB of organization B's project PB. The scheduler dispatched
    the caller's span X (Postgres row in PA) with those tags, and the row was
    deleted before the runner read it. Organization B holds a span with the
    same client-chosen id X in ClickHouse under PB. The runner must not read
    X in PB or score it with CB: it treats X as missing.

    Control: the caller's own live span with the caller's own config is read
    in PA and evaluated.
    """
    # The scheduled worker runs without a request's workspace context.
    clear_workspace_context()

    other_org = Organization.objects.create(name="Other runner organization")
    other_project = Project.objects.create(
        name="Other runner project",
        organization=other_org,
        model_type=project.model_type,
        trace_type="observe",
    )
    other_config = CustomEvalConfig.objects.create(
        name="other-org-check",
        project=other_project,
        eval_template=eval_template,
        mapping={"input": "input", "output": "output"},
    )
    other_trace = Trace.objects.create(project=other_project, name="other trace")

    span_id = f"span_{uuid.uuid4().hex[:16]}"
    version = ProjectVersion.objects.create(
        project=project,
        name="caller run",
        version="v1",
        eval_tags=[
            {
                "type": "OBSERVATION_SPAN_TYPE",
                "value": "llm",
                "custom_eval_config_id": str(other_config.id),
            }
        ],
    )
    trace = Trace.objects.create(project=project, name="caller trace")
    ObservationSpan.objects.create(
        id=span_id,
        project=project,
        project_version=version,
        trace=trace,
        name="Caller span",
        observation_type="llm",
        eval_status=StatusType.RUNNING.value,
        start_time=timezone.now() - timedelta(seconds=5),
    )
    # Deleted after dispatch: the runner's own-row read no longer finds it.
    ObservationSpan.all_objects.filter(pk=span_id).update(deleted=True)

    reader = _OneRowReader(
        _ch_row(span_id, str(other_project.id), str(other_trace.id), str(other_org.id))
    )
    _use_reader(monkeypatch, reader)
    evaluated = []

    def _record_evaluation(evaluated_span_id, config_id, project_id=None, **_kw):
        evaluated.append((evaluated_span_id, str(config_id), str(project_id)))
        return True

    monkeypatch.setattr(eval_module, "evaluate_observation_span", _record_evaluation)

    with pytest.raises(ObservationSpan.DoesNotExist):
        eval_module.eval_observation_span_runner._original_func(
            span_id, version.eval_tags
        )

    assert reader.calls == []
    assert evaluated == []
    assert not EvalLogger.all_objects.filter(observation_span_id=span_id).exists()
    assert not EvalLogger.all_objects.filter(custom_eval_config=other_config).exists()

    # Control: the caller's own span and own config are read in PA and scored.
    own_config = CustomEvalConfig.objects.create(
        name="caller-check",
        project=project,
        eval_template=eval_template,
        mapping={"input": "input", "output": "output"},
    )
    own_tags = [
        {
            "type": "OBSERVATION_SPAN_TYPE",
            "value": "llm",
            "custom_eval_config_id": str(own_config.id),
        }
    ]
    own_span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Caller live span",
        observation_type="llm",
        eval_status=StatusType.RUNNING.value,
        start_time=timezone.now() - timedelta(seconds=5),
    )
    eval_module.eval_observation_span_runner._original_func(own_span.id, own_tags)

    assert reader.calls == [(own_span.id, {"project_id": str(project.id)})]
    assert evaluated == [(own_span.id, str(own_config.id), str(project.id))]
    own_span.refresh_from_db()
    assert own_span.eval_status == StatusType.COMPLETED.value
