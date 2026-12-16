# ruff: noqa: F811
"""Public trace delete API, round 6.

- The durable cascade retry carries the deletion time as a cutoff: a trace
  that is sent again after it was deleted never loses its new rows to the
  retry.
- A score kept on a span of a deleted trace (its ``trace`` left empty) is
  retired too, on the Postgres path and on the ClickHouse-only path, and also
  when the retry finishes the cascade.

ClickHouse is the in-memory fake of the earlier rounds.
"""

import uuid

import pytest
from rest_framework import status

from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    BASE,
    _pg_trace,
    key_client,
    world,
)
from tracer.tests.test_public_trace_delete_r3 import pch  # noqa: F401
from tracer.tests.test_public_trace_delete_r4 import (  # noqa: F401
    _deleted,
    attached,
    rch,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def span_score(user, organization, workspace, world):
    """A human score on one span whose ``trace`` is left empty."""
    from model_hub.models.choices import (
        AnnotationTypeChoices,
        QueueItemSourceType,
        ScoreSource,
    )
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score

    def make(span_id, project=None):
        project = project or world.project
        label = AnnotationsLabels.no_workspace_objects.create(
            name=f"Span quality {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        return Score.no_workspace_objects.create(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_id,
            label=label,
            value={"value": 4},
            annotator=user,
            score_source=ScoreSource.HUMAN.value,
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )

    return make


def _span_ids(fake, trace_id):
    return [
        row["id"]
        for (_p, _i), (row, _v) in fake.rows.items()
        if row["trace_id"] == trace_id
    ]


class TestSpanLevelScores:
    def test_a_score_on_a_span_of_a_deleted_postgres_trace_is_retired(
        self, key_client, world, span_score, django_capture_on_commit_callbacks
    ):
        from tracer.models.observation_span import ObservationSpan

        pg = _pg_trace(world.project)
        span = ObservationSpan.no_workspace_objects.filter(trace=pg).first()
        score = span_score(span.id)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{pg.id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(score) == [True]

    def test_a_score_on_a_span_of_another_trace_survives(
        self, key_client, world, span_score, django_capture_on_commit_callbacks
    ):
        from tracer.models.observation_span import ObservationSpan

        gone = _pg_trace(world.project)
        kept = _pg_trace(world.project)
        kept_span = ObservationSpan.no_workspace_objects.filter(trace=kept).first()
        score = span_score(kept_span.id)

        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{gone.id}")

        assert _deleted(score) == [False]

    def test_a_score_on_a_span_of_a_deleted_ch_only_trace_is_retired(
        self, key_client, world, rch, span_score, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=2)
        scores = [span_score(span_id) for span_id in _span_ids(rch, trace_id)]

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(*scores) == [True, True]

    def test_a_span_score_of_another_project_with_the_same_span_id_survives(
        self, key_client, world, rch, span_score, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=1)
        [span_id] = _span_ids(rch, trace_id)
        theirs = span_score(span_id, project=world.other)

        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert _deleted(theirs) == [False]


class TestRetryCutoff:
    def _failing_first_cascade(self, monkeypatch):
        from tracer.services import analysis_retention
        from tracer.tasks import trace_delete_cascade

        real = analysis_retention.retire_analysis_sources
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("lock timeout")
            return real(**kwargs)

        queued = []
        monkeypatch.setattr(analysis_retention, "retire_analysis_sources", flaky)
        monkeypatch.setattr(
            trace_delete_cascade.retire_ch_only_dependents_task,
            "delay",
            lambda *args, **kwargs: queued.append((args, kwargs)),
        )
        return queued

    def _run_retry(self, queued):
        from tracer.tasks import trace_delete_cascade

        args, kwargs = queued[0]
        trace_delete_cascade.retire_ch_only_dependents_task._original_func(
            *args, **kwargs
        )

    def test_rows_written_after_the_deletion_survive_the_retry(
        self,
        key_client,
        world,
        rch,
        attached,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        queued = self._failing_first_cascade(monkeypatch)
        trace_id = rch.seed(world.project, n_spans=2)
        old = attached(trace_id)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert queued

        # The client sends the same trace id again and it is scored.
        new = attached(trace_id)
        self._run_retry(queued)

        assert _deleted(*old) == [True, True, True]
        assert _deleted(*new) == [False, False, False]

    def test_the_retry_retires_span_scores_too(
        self,
        key_client,
        world,
        rch,
        span_score,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        queued = self._failing_first_cascade(monkeypatch)
        trace_id = rch.seed(world.project, n_spans=2)
        scores = [span_score(span_id) for span_id in _span_ids(rch, trace_id)]

        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")
        assert _deleted(*scores) == [False, False]

        self._run_retry(queued)

        assert _deleted(*scores) == [True, True]

    def test_a_retry_queued_before_this_round_still_runs_by_ids_only(
        self, world, attached
    ):
        from tracer.tasks import trace_delete_cascade

        trace_id = str(uuid.uuid4())
        rows = attached(trace_id)

        trace_delete_cascade.retire_ch_only_dependents_task._original_func(
            str(world.project.id), [trace_id]
        )

        assert _deleted(*rows) == [True, True, True]
