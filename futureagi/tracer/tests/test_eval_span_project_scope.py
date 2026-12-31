"""The eval span loader reads a span only in the project it is given.

A span id comes from the client, so a caller can hold a span whose id equals
a span in another organization's project. ``get_observation_span`` therefore
reads TrajectDB by the project as well as the id. It has no second source: a
span that is not there, or a read that fails, is never answered from Postgres,
whichever project's row Postgres holds under that id. A call without a project
is refused before anything is read.

The tag-triggered runner (``eval_observation_span_runner``) takes the project
from the span's own Postgres row only, never from the configs a version's
client-set eval tags name.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.choices import StatusType
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.services.trajectdb import eval_loader
from tracer.services.trajectdb.errors import TrajectDbConnectionError
from tracer.services.trajectdb.eval_loader import (
    EvalTelemetryReadError,
    get_observation_span,
)
from tracer.services.trajectdb.span_reader import UnscopedSpanReadError
from tracer.tests._tdb_seed import seed_span
from tracer.utils import eval as eval_module

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


class _RecordingReader:
    """The real reader, with the span reads it was asked for."""

    def __init__(self):
        self.calls = []
        self._reader = eval_loader.TrajectDbSpanReader()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, span_id, **kwargs):
        self.calls.append((span_id, kwargs))
        return self._reader.get(span_id, **kwargs)


class _FailingReader(_RecordingReader):
    def get(self, span_id, **kwargs):
        self.calls.append((span_id, kwargs))
        raise TrajectDbConnectionError("trajectdb unavailable")


@pytest.fixture
def reader(monkeypatch):
    reader = _RecordingReader()
    monkeypatch.setattr(eval_loader, "get_reader", lambda: reader)
    return reader


@pytest.fixture
def other_org_span(db, project):
    """A span in another organization's project, in Postgres only."""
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


def _stored(span_id, project, name):
    """A span of ``project`` in TrajectDB, with no Postgres row."""
    now = timezone.now()
    seed_span(
        {
            "id": span_id,
            "project_id": str(project.id),
            "org_id": str(project.organization_id),
            "trace_id": str(uuid.uuid4()),
            "name": name,
            "observation_type": "llm",
            "start_time": now - timedelta(seconds=5),
            "end_time": now,
            "input": {"question": f"question of {name}"},
            "output": {"answer": f"answer of {name}"},
        }
    )


class TestStoredSpan:
    def test_span_in_another_organizations_project_is_not_found(
        self, reader, project, other_org_span
    ):
        seed_span(other_org_span)
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(project.id))
        assert reader.calls == [(other_org_span.id, {"project_id": str(project.id)})]

    def test_span_is_found_in_its_own_project(self, reader, project, other_org_span):
        seed_span(other_org_span)
        obj = get_observation_span(
            other_org_span.id,
            select_related=("project", "project__organization"),
            project_id=str(other_org_span.project_id),
        )
        assert obj.pk == other_org_span.pk
        assert str(obj.project_id) == str(other_org_span.project_id)
        assert obj.input == other_org_span.input

    def test_a_shared_id_is_read_in_the_requested_project_without_postgres(
        self, reader, project, other_org_span, django_assert_num_queries
    ):
        """Both projects hold a span with this id, and Postgres only the other
        organization's."""
        seed_span(other_org_span)
        _stored(other_org_span.id, project, "caller")
        own_project_id = str(project.id)

        with django_assert_num_queries(0):
            obj = get_observation_span(other_org_span.id, project_id=own_project_id)

        assert obj.id == other_org_span.id
        assert str(obj.project_id) == own_project_id
        assert obj.input == {"question": "question of caller"}
        assert reader.calls == [(other_org_span.id, {"project_id": own_project_id})]


class TestNoPostgresFallback:
    """The span has a Postgres row; it is not used, in any project."""

    @pytest.mark.parametrize("asked", ["own", "foreign"])
    def test_a_span_that_is_not_stored_is_not_found(
        self, reader, project, other_org_span, asked
    ):
        owner = other_org_span.project if asked == "own" else project
        with pytest.raises(ObservationSpan.DoesNotExist):
            get_observation_span(other_org_span.id, project_id=str(owner.id))
        assert reader.calls == [(other_org_span.id, {"project_id": str(owner.id)})]

    @pytest.mark.parametrize("asked", ["own", "foreign"])
    def test_a_failed_read_is_an_error_and_not_a_missing_span(
        self, monkeypatch, project, other_org_span, asked
    ):
        reader = _FailingReader()
        monkeypatch.setattr(eval_loader, "get_reader", lambda: reader)
        owner = other_org_span.project if asked == "own" else project
        with pytest.raises(EvalTelemetryReadError):
            get_observation_span(other_org_span.id, project_id=str(owner.id))
        assert reader.calls == [(other_org_span.id, {"project_id": str(owner.id)})]


@pytest.mark.parametrize("project_id", [None, ""])
def test_a_read_without_a_project_is_refused_unread(reader, other_org_span, project_id):
    seed_span(other_org_span)
    with pytest.raises(UnscopedSpanReadError):
        get_observation_span(other_org_span.id, project_id=project_id)
    assert reader.calls == []


def test_runner_does_not_score_another_organizations_span_named_by_eval_tags(
    reader, monkeypatch, project, eval_template
):
    """A version's eval tags name a config in another organization's project.

    The caller (organization A, project PA) sets its version's eval tags to
    name config CB of organization B's project PB. The scheduler dispatched
    the caller's span X (Postgres row in PA) with those tags, and the row was
    deleted before the runner read it. Organization B holds a span with the
    same client-chosen id X in TrajectDB under PB. The runner must not read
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
    _stored(span_id, other_project, "other organization")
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
    seed_span(own_span)
    eval_module.eval_observation_span_runner._original_func(own_span.id, own_tags)

    assert reader.calls == [(own_span.id, {"project_id": str(project.id)})]
    assert evaluated == [(own_span.id, str(own_config.id), str(project.id))]
    own_span.refresh_from_db()
    assert own_span.eval_status == StatusType.COMPLETED.value
