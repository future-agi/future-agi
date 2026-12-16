"""The sampling statement reads its eligible ids from the ``sampling_source`` CTE.

A CTE is not a physical table, so ClickHouse rejects ``PREWHERE`` on it
("Invalid column ... in PREWHERE ... sampling_source"). Preview and run
statements for every row type must plan and return the seeded population.

Real CH25 integration, run on the test sidecar guarded by conftest.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.eval_sampling import EvalSamplingMember
from tracer.models.eval_task import EvalTask, RunType
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks.reconciler import reconcile
from tracer.services.eval_tasks.sampling.service import preview_policy
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def immediate_closed_freeze(settings):
    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = 0


def seed_sessions(project, count=2):
    spans = []
    for index in range(count):
        session = TraceSession.objects.create(project=project, name=f"cte-{index}")
        for _turn in range(2):
            trace = Trace.objects.create(
                project=project, session=session, name=f"trace-{uuid.uuid4()}"
            )
            root = uuid.uuid4().hex[:16]
            for identity, parent in ((root, None), (uuid.uuid4().hex[:16], root)):
                spans.append(
                    ObservationSpan.objects.create(
                        id=identity,
                        project=project,
                        trace=trace,
                        parent_span_id=parent,
                        name="cte-scope",
                        observation_type="llm",
                        start_time=timezone.now() - timedelta(minutes=5),
                    )
                )
    seed_ch_spans(spans)
    return spans


def make_task(project, row_type, policy, run_type=RunType.HISTORICAL):
    return EvalTask.objects.create(
        project=project,
        row_type=row_type,
        run_type=run_type,
        filters={},
        sampling_policy=policy,
    )


def closed_policy(**overrides):
    now = timezone.now()
    return {
        "version": 1,
        "sampling_unit": "session",
        "mode": "closed",
        "window": {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now - timedelta(minutes=1)).isoformat(),
        },
        "default": {"target_n": 1},
        **overrides,
    }


@pytest.mark.parametrize("row_type", ["spans", "traces", "sessions"])
def test_closed_preview_counts_every_row_type(project, ch_seed, row_type):
    seed_sessions(project)
    preview = preview_policy(make_task(project, row_type, closed_policy()))
    assert [
        (cell["eligible_units"], cell["selected_units"]) for cell in preview["strata"]
    ] == [(2, 1)]


def test_live_preview_counts_incoming_spans(project, ch_seed):
    seed_sessions(project)
    policy = closed_policy(
        mode="live",
        window={
            "start": (timezone.now() - timedelta(hours=1)).isoformat(),
            "end": None,
        },
        default={"rate": 100},
    )
    preview = preview_policy(
        make_task(project, "spans", policy, run_type=RunType.CONTINUOUS)
    )
    assert preview["strata"][0]["eligible_units"] == 2
    assert preview["strata"][0]["selected_units"] == 2
    assert preview["strata"][0]["selected_rows"] == 8


def test_run_selects_whole_sessions_through_the_same_statement(
    project, custom_eval_config, ch_seed
):
    spans = seed_sessions(project)
    task = make_task(project, "spans", closed_policy())
    task.evals.add(custom_eval_config)
    reconcile(task)
    members = EvalSamplingMember.objects.filter(cohort__task=task, selected=True)
    assert members.count() == 1
    logged = set(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", flat=True
        )
    )
    assert len(logged) == 4
    assert logged <= {span.id for span in spans}
