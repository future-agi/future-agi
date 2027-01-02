"""A new historical span task is refused when an evaluator's mapping reads
nothing on the spans the task targets.

The project attribute list is a union over every span, so a path that only
appears on one span type passes evaluator creation and then reads empty on
the type a task is scoped to. Spans are seeded into ClickHouse only, the
store both the run and the check read.
"""

import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, RunType
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.eval_tasks import mapping_preflight

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

_CREATE = "/tracer/eval-task/"


@pytest.fixture(autouse=True)
def starter(monkeypatch):
    start = Mock(return_value="synthetic-workflow")
    monkeypatch.setattr("tracer.views.eval_task.start_eval_task_workflow_sync", start)
    return start


@pytest.fixture
def seeded(project, ch_seed):
    """Agent spans carry content in input/output; llm spans carry it only in
    ``raw.*`` attributes. Both kinds live in the same project."""
    trace = Trace.objects.create(project=project, name="t")
    now = timezone.now()
    spans = []
    for i in range(3):
        spans.append(
            ObservationSpan(
                id=f"agent-{i}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="support.conversation",
                observation_type="agent",
                start_time=now - timedelta(seconds=10 + i),
                end_time=now - timedelta(seconds=9 + i),
                created_at=now,
                input={"value": "where is my booking"},
                output={"value": "it departs at 09:40"},
                span_attributes={},
                status="OK",
            )
        )
        spans.append(
            ObservationSpan(
                id=f"llm-{i}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="ChatCompletion",
                observation_type="llm",
                start_time=now - timedelta(seconds=20 + i),
                end_time=now - timedelta(seconds=19 + i),
                created_at=now,
                span_attributes={"raw": {"input": "[...]", "output": "{...}"}},
                status="OK",
            )
        )
    ch_seed(spans)
    return project


def _config(project, workspace, name, mapping, *, custom_eval=False):
    template = EvalTemplate.objects.create(
        name=f"tmpl-{name}-{uuid.uuid4().hex[:6]}",
        organization=project.organization,
        workspace=workspace,
        config={
            "type": "pass_fail",
            "criteria": "Test criteria",
            "required_keys": list(mapping),
            "custom_eval": custom_eval,
        },
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping=mapping,
        filters={},
    )


def _payload(project, config, **overrides):
    return {
        "project": str(project.pk),
        "evals": [str(config.pk)],
        "name": f"task-{uuid.uuid4().hex[:6]}",
        "run_type": RunType.HISTORICAL,
        "spans_limit": 100,
        "sampling_rate": 100,
        "filters": {},
        **overrides,
    }


def _post(auth_client, project, config, **overrides):
    return auth_client.post(
        _CREATE, _payload(project, config, **overrides), format="json"
    )


def test_a_mapping_that_resolves_is_allowed(auth_client, seeded, workspace):
    cfg = _config(seeded, workspace, "body-config", {"input": "input"})
    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["agent"]})
    assert response.status_code == 200, response.content


def test_a_mapping_that_resolves_on_nothing_is_refused(
    auth_client, seeded, workspace, starter
):
    cfg = _config(
        seeded,
        workspace,
        "raw-config",
        {"input": "raw.input", "output": "raw.output"},
    )
    before = EvalTask.all_objects.filter(project=seeded).count()

    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["agent"]})

    assert response.status_code == 400, response.content
    body = response.content.decode()
    assert "raw-config" in body
    assert "raw.input" in body
    assert "`agent` spans" in body
    assert EvalTask.all_objects.filter(project=seeded).count() == before
    starter.assert_not_called()


def test_the_same_mapping_is_allowed_on_the_spans_that_carry_it(
    auth_client, seeded, workspace
):
    cfg = _config(
        seeded,
        workspace,
        "raw-config-llm",
        {"input": "raw.input", "output": "raw.output"},
    )
    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["llm"]})
    assert response.status_code == 200, response.content


def test_a_partly_empty_custom_mapping_is_allowed(auth_client, seeded, workspace):
    """A custom eval runs a row with some inputs empty, with a warning."""
    cfg = _config(
        seeded,
        workspace,
        "partial-config",
        {"input": "input", "output": "raw.output"},
        custom_eval=True,
    )
    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["agent"]})
    assert response.status_code == 200, response.content


def test_an_all_empty_custom_mapping_is_refused(auth_client, seeded, workspace):
    cfg = _config(
        seeded,
        workspace,
        "custom-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["agent"]})
    assert response.status_code == 400, response.content
    assert "custom-raw-config" in response.content.decode()


def test_no_spans_to_sample_means_no_opinion(auth_client, project, workspace, ch_seed):
    cfg = _config(project, workspace, "empty-config", {"input": "anything.at.all"})
    response = _post(auth_client, project, cfg, filters={"observation_type": ["agent"]})
    assert response.status_code == 200, response.content


def _seed_five_agent_then_five_llm(project, ch_seed):
    """Five newest spans are agent (no raw.input); five older are llm (with raw.input)."""
    trace = Trace.objects.create(project=project, name="t-multi-type")
    now = timezone.now()
    spans = []
    for i in range(5):
        spans.append(
            ObservationSpan(
                id=f"newest-agent-{i}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="support.conversation",
                observation_type="agent",
                start_time=now - timedelta(seconds=10 + i),
                end_time=now - timedelta(seconds=9 + i),
                created_at=now,
                input={"value": "where is my booking"},
                output={"value": "it departs at 09:40"},
                span_attributes={},
                status="OK",
            )
        )
    for i in range(5):
        spans.append(
            ObservationSpan(
                id=f"older-llm-{i}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="ChatCompletion",
                observation_type="llm",
                start_time=now - timedelta(seconds=100 + i),
                end_time=now - timedelta(seconds=99 + i),
                created_at=now - timedelta(seconds=90),
                span_attributes={"raw": {"input": "[...]", "output": "{...}"}},
                status="OK",
            )
        )
    ch_seed(spans)
    return project


def test_unscoped_task_is_allowed_when_older_span_type_carries_mapping(
    auth_client, project, workspace, ch_seed
):
    _seed_five_agent_then_five_llm(project, ch_seed)
    cfg = _config(
        project,
        workspace,
        "unscoped-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    response = _post(auth_client, project, cfg, filters={})
    assert response.status_code == 200, response.content


def test_multi_observation_type_task_is_allowed_when_older_type_carries_mapping(
    auth_client, project, workspace, ch_seed
):
    _seed_five_agent_then_five_llm(project, ch_seed)
    cfg = _config(
        project,
        workspace,
        "multi-type-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    response = _post(
        auth_client,
        project,
        cfg,
        filters={"observation_type": ["agent", "llm"]},
    )
    assert response.status_code == 200, response.content


def test_older_spans_of_the_same_type_may_carry_the_mapping(
    auth_client, project, workspace, ch_seed
):
    """The newest spans say nothing about older ones the task also reads."""
    trace = Trace.objects.create(project=project, name="t-same-type")
    now = timezone.now()
    ch_seed(
        [
            ObservationSpan(
                id=f"llm-{i}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="ChatCompletion",
                observation_type="llm",
                start_time=now - timedelta(seconds=10 + i),
                end_time=now - timedelta(seconds=9 + i),
                created_at=now,
                span_attributes={"raw": {"input": "[...]"}} if i == 5 else {},
                status="OK",
            )
            for i in range(6)
        ]
    )
    cfg = _config(project, workspace, "older-raw-config", {"input": "raw.input"})
    response = _post(auth_client, project, cfg, filters={"observation_type": ["llm"]})
    assert response.status_code == 200, response.content


def test_a_dated_task_reads_spans_that_started_in_the_window(
    auth_client, project, workspace, ch_seed
):
    """The run takes spans by start time, so one that arrived late counts too."""
    trace = Trace.objects.create(project=project, name="t-late")
    now = timezone.now()
    ch_seed(
        [
            ObservationSpan(
                id=f"{name}-{uuid.uuid4().hex[:8]}",
                project=project,
                trace=trace,
                name="ChatCompletion",
                observation_type="llm",
                start_time=now - timedelta(minutes=90),
                end_time=now - timedelta(minutes=89),
                created_at=arrived,
                span_attributes=attributes,
                status="OK",
            )
            for name, arrived, attributes in (
                ("on-time", now - timedelta(minutes=88), {}),
                ("late", now, {"raw": {"input": "[...]"}}),
            )
        ]
    )
    cfg = _config(project, workspace, "late-raw-config", {"input": "raw.input"})
    window = [
        (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        for minutes in (120, 60)
    ]
    response = _post(
        auth_client,
        project,
        cfg,
        filters={"observation_type": ["llm"], "date_range": window},
    )
    assert response.status_code == 200, response.content


@pytest.mark.parametrize("second_mapping", [{"input": "input"}, {}])
def test_one_evaluator_that_can_run_is_enough(
    auth_client, seeded, workspace, second_mapping
):
    blocked = _config(seeded, workspace, "blocked-config", {"input": "raw.input"})
    runs = _config(seeded, workspace, "running-config", second_mapping)
    response = _post(
        auth_client,
        seeded,
        blocked,
        evals=[str(blocked.pk), str(runs.pk)],
        filters={"observation_type": ["agent"]},
    )
    assert response.status_code == 200, response.content


def test_a_task_whose_evaluators_all_read_nothing_is_refused(
    auth_client, seeded, workspace
):
    configs = [
        _config(seeded, workspace, name, {"input": "raw.input"})
        for name in ("blocked-one", "blocked-two")
    ]
    response = _post(
        auth_client,
        seeded,
        configs[0],
        evals=[str(config.pk) for config in configs],
        filters={"observation_type": ["agent"]},
    )
    assert response.status_code == 400, response.content
    body = response.content.decode()
    assert "blocked-one" in body and "blocked-two" in body


def test_single_string_observation_type_is_still_checked(
    auth_client, seeded, workspace
):
    cfg = _config(
        seeded,
        workspace,
        "single-str-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    response = _post(auth_client, seeded, cfg, filters={"observation_type": "agent"})
    assert response.status_code == 400, response.content
    assert "single-str-raw-config" in response.content.decode()


def test_dated_task_with_iso_z_strings_is_still_checked(auth_client, seeded, workspace):
    now = timezone.now()
    start_iso = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    end_iso = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cfg = _config(
        seeded,
        workspace,
        "dated-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    r_range = _post(
        auth_client,
        seeded,
        cfg,
        filters={
            "observation_type": ["agent"],
            "date_range": [start_iso, end_iso],
        },
    )
    assert r_range.status_code == 400, r_range.content

    r_created = _post(
        auth_client,
        seeded,
        cfg,
        filters={
            "observation_type": ["agent"],
            "created_at": start_iso,
        },
    )
    assert r_created.status_code == 400, r_created.content


def test_reuse_existing_returns_live_task_before_mapping_refusal(
    auth_client, seeded, workspace, monkeypatch
):
    cfg = _config(
        seeded,
        workspace,
        "reuse-raw-config",
        {"input": "raw.input"},
        custom_eval=True,
    )
    existing_id = str(uuid.uuid4())
    monkeypatch.setattr(
        "tracer.views.eval_task._locked_matching_live_task",
        lambda *_args, **_kwargs: (existing_id, "running"),
    )

    response = _post(
        auth_client,
        seeded,
        cfg,
        name="existing-live-task",
        filters={"observation_type": ["agent"]},
        reuse_existing=True,
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        "id": existing_id,
        "matched_status": "running",
    }

    # When no matching live task exists, reuse_existing=True still refuses.
    monkeypatch.setattr(
        "tracer.views.eval_task._locked_matching_live_task",
        lambda *_args, **_kwargs: None,
    )
    miss = _post(
        auth_client,
        seeded,
        cfg,
        name="missing-live-task",
        filters={"observation_type": ["agent"]},
        reuse_existing=True,
    )
    assert miss.status_code == 400, miss.content


def test_a_continuous_task_is_not_checked(auth_client, seeded, workspace):
    """A continuous task reads spans that do not exist yet."""
    cfg = _config(seeded, workspace, "raw-continuous", {"input": "raw.input"})
    response = _post(
        auth_client,
        seeded,
        cfg,
        run_type=RunType.CONTINUOUS,
        filters={"observation_type": ["agent"]},
    )
    assert response.status_code == 200, response.content


def test_filters_the_sample_cannot_apply_mean_no_opinion(
    auth_client, seeded, workspace
):
    cfg = _config(seeded, workspace, "raw-filtered", {"input": "raw.input"})
    response = _post(
        auth_client,
        seeded,
        cfg,
        filters={
            "observation_type": ["agent"],
            "filters": [
                {
                    "column_id": "name",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "support.conversation",
                    },
                }
            ],
        },
    )
    assert response.status_code == 200, response.content


def test_a_sample_that_cannot_be_read_means_no_opinion(
    auth_client, seeded, workspace, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise RuntimeError("clickhouse unavailable")

    monkeypatch.setattr(mapping_preflight, "_sample_spans", unavailable)
    cfg = _config(seeded, workspace, "raw-unreadable", {"input": "raw.input"})
    response = _post(auth_client, seeded, cfg, filters={"observation_type": ["agent"]})
    assert response.status_code == 200, response.content
