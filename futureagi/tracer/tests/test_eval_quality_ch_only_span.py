"""An eval row whose span lives only in ClickHouse is still scored.

The eval row's span foreign key has no database constraint, so a span can be
stored only in ClickHouse. The late-span exclusion used to join the Postgres
span; once a queryset also filtered the span column (``observation_span_id``
= or __in), Django made that join INNER and silently dropped such rows. These
tests pin that the scored and not-assessed filters keep a ClickHouse-only
span's row in every shape, and still exclude a late span that is in Postgres.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace import Trace
from tracer.services.eval_quality import pg_not_assessed_q, pg_scored_q
from tracer.services.eval_tasks.gates import UPSTREAM_IN_FLIGHT, upstream_gate
from tracer.utils.late_span import LATE_SPAN_KEY
from tracer.views.observation_span import fetch_evals_count

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _pg_span(project, trace, **attributes):
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="pg-span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "hi"}]},
        output={"choices": [{"message": {"content": "yo"}}]},
        status="OK",
        span_attributes=attributes,
    )


def _eval(trace, config, span_id, *, task_id=None, **fields):
    """Insert the way the materializer does: bulk_create skips full_clean, so
    a span id with no Postgres row is accepted."""
    row = EvalLogger(
        target_type=EvalTargetType.SPAN,
        observation_span_id=span_id,
        trace=trace,
        custom_eval_config=config,
        eval_task_id=task_id or str(uuid.uuid4()),
        status=fields.pop("status", EvalEntryStatus.COMPLETED),
        **fields,
    )
    EvalLogger.objects.bulk_create([row])
    return row


@pytest.fixture
def scene(project, custom_eval_config):
    trace = Trace.objects.create(project=project, name="t")
    ch_span_id = f"ch-{uuid.uuid4().hex[:16]}"
    assert not ObservationSpan._base_manager.filter(id=ch_span_id).exists()
    pg = _pg_span(project, trace)
    late = _pg_span(project, trace, **{LATE_SPAN_KEY: True})
    return SimpleNamespace(
        trace=trace,
        config=custom_eval_config,
        ch_span_id=ch_span_id,
        pg_span_id=pg.id,
        late_span_id=late.id,
    )


def _span_filtered(scene, span_id, task_id, q):
    """The upstream gate's queryset shape: the span column, then the filter."""
    return EvalLogger.objects.filter(
        eval_task_id=task_id,
        custom_eval_config_id=scene.config.id,
        target_type=EvalTargetType.SPAN,
        observation_span_id=span_id,
    ).filter(q)


class TestSpanColumnShape:
    def test_a_clickhouse_only_span_row_is_scored(self, scene):
        row = _eval(scene.trace, scene.config, scene.ch_span_id, output_float=0.5)

        scored = _span_filtered(
            scene, scene.ch_span_id, row.eval_task_id, pg_scored_q("observation_span__")
        )

        assert list(scored.values_list("id", flat=True)) == [row.id]

    def test_a_clickhouse_only_span_row_is_not_marked_not_assessed(self, scene):
        row = _eval(scene.trace, scene.config, scene.ch_span_id, output_float=0.5)

        omitted = _span_filtered(
            scene,
            scene.ch_span_id,
            row.eval_task_id,
            pg_not_assessed_q("observation_span__"),
        )

        assert not omitted.exists()

    def test_a_late_postgres_span_is_still_not_assessed(self, scene):
        row = _eval(scene.trace, scene.config, scene.late_span_id, output_float=0.5)

        scored = _span_filtered(
            scene,
            scene.late_span_id,
            row.eval_task_id,
            pg_scored_q("observation_span__"),
        )
        omitted = _span_filtered(
            scene,
            scene.late_span_id,
            row.eval_task_id,
            pg_not_assessed_q("observation_span__"),
        )

        assert not scored.exists()
        assert list(omitted.values_list("id", flat=True)) == [row.id]

    def test_a_postgres_span_row_is_scored(self, scene):
        row = _eval(scene.trace, scene.config, scene.pg_span_id, output_float=0.5)

        scored = _span_filtered(
            scene, scene.pg_span_id, row.eval_task_id, pg_scored_q("observation_span__")
        )

        assert list(scored.values_list("id", flat=True)) == [row.id]


class TestEvalCounts:
    def test_counts_include_a_clickhouse_only_span_and_omit_a_late_one(self, scene):
        _eval(scene.trace, scene.config, scene.ch_span_id, output_float=0.5)
        _eval(scene.trace, scene.config, scene.ch_span_id, output_float=0.7)
        _eval(scene.trace, scene.config, scene.pg_span_id, output_float=0.9)
        _eval(scene.trace, scene.config, scene.late_span_id, output_float=0.1)

        counts = fetch_evals_count(
            [scene.ch_span_id, scene.pg_span_id, scene.late_span_id]
        )

        assert counts[scene.ch_span_id] == {
            "total_evals_count": 2,
            "not_assessed_count": 0,
        }
        assert counts[scene.pg_span_id] == {
            "total_evals_count": 1,
            "not_assessed_count": 0,
        }
        assert counts[scene.late_span_id] == {
            "total_evals_count": 0,
            "not_assessed_count": 1,
        }


class TestUpstreamGate:
    def _gate(self, scene, upstream_task_id, **upstream):
        _eval(
            scene.trace,
            scene.config,
            scene.ch_span_id,
            task_id=upstream_task_id,
            **upstream,
        )
        task = SimpleNamespace(
            run_condition={
                "task_id": upstream_task_id,
                "eval_config_id": str(scene.config.id),
                "operator": "eq",
                "value": True,
            }
        )
        entry = SimpleNamespace(
            target_type=EvalTargetType.SPAN, observation_span_id=scene.ch_span_id
        )
        return upstream_gate(task, entry, attempt=1, wait_in_flight=True)

    @pytest.mark.parametrize(
        "status", [EvalEntryStatus.PENDING, EvalEntryStatus.RUNNING]
    )
    def test_an_in_flight_clickhouse_only_upstream_is_waited_on(self, scene, status):
        gate = self._gate(scene, str(uuid.uuid4()), status=status)

        assert gate == UPSTREAM_IN_FLIGHT

    def test_a_matching_completed_clickhouse_only_upstream_lets_the_entry_run(
        self, scene
    ):
        assert self._gate(scene, str(uuid.uuid4()), output_bool=True) is None

    def test_a_failing_completed_clickhouse_only_upstream_stops_the_entry(self, scene):
        gate = self._gate(scene, str(uuid.uuid4()), output_bool=False)

        assert gate == "upstream condition not met"
