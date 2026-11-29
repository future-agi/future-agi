"""Exercise the routed evaluator agreement API with real database rows."""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.score import Score
from model_hub.tests.test_judge_human_agreement_integration import (
    _make_custom_eval_config,
    _make_eval_row,
    _make_eval_template,
    _make_label,
    _make_queue_item,
    _make_span,
    _make_trace,
)
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _url(config):
    return f"/tracer/custom-eval-config/{config.pk}/human-agreement/"


def _report(client, config, **params):
    response = client.get(_url(config), params)
    assert response.status_code == 200, response.content
    payload = response.json()
    assert payload["status"] is True
    return payload["result"]


@pytest.fixture
def agreement_rows(observe_project, organization, workspace):
    project = observe_project
    template = _make_eval_template(organization, workspace)
    config = _make_custom_eval_config(project, template)
    other_config = _make_custom_eval_config(project, template, name="Other evaluator")
    trace = _make_trace(project)
    primary = _make_label(organization, workspace, name="Primary verdict")
    secondary = _make_label(organization, workspace, name="Secondary verdict")
    now = timezone.now()

    def queue(name, evaluator, status):
        return AnnotationQueue.objects.create(
            name=name,
            custom_eval_config=evaluator,
            organization=organization,
            workspace=workspace,
            status=status,
        )

    def pair(queue, label, *, age, judge, human):
        span = _make_span(project, trace)
        evaluation = _make_eval_row(
            span, trace, queue.custom_eval_config, output_bool=judge
        )
        EvalLogger.objects.filter(pk=evaluation.pk).update(
            created_at=now - timedelta(days=age)
        )
        item = _make_queue_item(queue, span, organization, project=project)
        Score.objects.create(
            queue_item=item,
            label=label,
            organization=organization,
            value={"selected": [human]},
        )

    active = queue("Active review", config, "active")
    completed = queue("Completed review", config, "completed")
    unrelated = queue("Other evaluator review", other_config, "active")
    pair(active, primary, age=2, judge=True, human="pass")
    pair(active, secondary, age=5, judge=False, human="pass")
    pair(completed, primary, age=10, judge=False, human="fail")
    pair(unrelated, primary, age=2, judge=True, human="fail")
    return config, primary, active, completed


def test_human_agreement_returns_only_the_requested_evaluators_pairs(
    auth_client, agreement_rows
):
    config, _, _, _ = agreement_rows
    report = _report(auth_client, config)
    assert report == {
        "n": 3,
        "accuracy": pytest.approx(2 / 3),
        "kappa": pytest.approx(0.4),
        "confusion_matrix": [
            {"judge": "fail", "human": "fail", "count": 1},
            {"judge": "fail", "human": "pass", "count": 1},
            {"judge": "pass", "human": "pass", "count": 1},
        ],
        "excluded": {},
        "slice_by": None,
        "slices": [],
    }


def test_human_agreement_slices_across_linked_queues(auth_client, agreement_rows):
    config, _, active, completed = agreement_rows
    report = _report(auth_client, config, slice_by="queue")
    assert report["slice_by"] == "queue"
    assert report["n"] == 3
    assert {row["value"]: (row["n"], row["accuracy"]) for row in report["slices"]} == {
        str(active.pk): (2, 0.5),
        str(completed.pk): (1, 1.0),
    }


@pytest.mark.parametrize(
    "window,filter_label,expected_cells",
    [
        ("7d", False, {("pass", "pass"), ("fail", "pass")}),
        ("1w", False, {("pass", "pass"), ("fail", "pass")}),
        (None, True, {("pass", "pass"), ("fail", "fail")}),
        ("1w", True, {("pass", "pass")}),
        ("1d", False, set()),
    ],
)
def test_human_agreement_filters_by_judge_observation_window_and_label(
    auth_client, agreement_rows, window, filter_label, expected_cells
):
    config, primary, _, _ = agreement_rows
    params = {}
    if window is not None:
        params["window"] = window
    if filter_label:
        params.update(label_id=str(primary.pk), slice_by="label")
    report = _report(auth_client, config, **params)
    assert report["n"] == len(expected_cells)
    assert report["excluded"] == {}
    assert {
        (cell["judge"], cell["human"]): cell["count"]
        for cell in report["confusion_matrix"]
    } == dict.fromkeys(expected_cells, 1)
    if filter_label:
        assert report["slice_by"] == "label"
        overall = {k: v for k, v in report.items() if k not in {"slice_by", "slices"}}
        assert report["slices"] == [{"value": str(primary.pk), **overall}]
    if not expected_cells:
        assert report["accuracy"] is None
        assert report["kappa"] is None


@pytest.mark.parametrize("foreign_org", [False, True], ids=["sibling", "foreign"])
def test_human_agreement_hides_evaluators_outside_the_request_workspace(
    auth_client, user, observe_project, foreign_org
):
    organization = (
        Organization.objects.create(name="Foreign agreement organization")
        if foreign_org
        else observe_project.organization
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Other agreement workspace",
        organization=organization,
        created_by=user,
        is_active=True,
    )
    project = Project.no_workspace_objects.create(
        name="Out-of-scope agreement project",
        workspace=workspace,
        organization=organization,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    config = _make_custom_eval_config(
        project, _make_eval_template(organization, workspace)
    )

    response = auth_client.get(_url(config))
    assert response.status_code == 404, response.content


@pytest.mark.parametrize(
    "field,value",
    [
        ("slice_by", "workspace"),
        ("window", "0d"),
        ("window", "7h"),
        ("label_id", "not-a-uuid"),
        ("workspace_id", "other-workspace"),
    ],
)
def test_human_agreement_rejects_invalid_query_fields(
    auth_client, custom_eval_config, field, value
):
    response = auth_client.get(_url(custom_eval_config), {field: value})
    assert response.status_code == 400, response.content
    assert field in response.json()["details"]
