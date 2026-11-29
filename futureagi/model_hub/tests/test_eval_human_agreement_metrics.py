"""Known-matrix and population tests for the per-evaluator agreement report."""

from collections import Counter
from datetime import UTC, datetime

import pytest

from model_hub.models.score import Score
from model_hub.services.human_agreement import SLICE_DIMENSIONS, eval_human_agreement
from model_hub.tests.test_judge_human_agreement_integration import (
    _make_custom_eval_config,
    _make_eval_row,
    _make_eval_template,
    _make_label,
    _make_project,
    _make_queue,
    _make_queue_item,
    _make_span,
    _make_trace,
    _make_user,
)
from model_hub.utils.agreement_metrics import AgreementCounts
from model_hub.utils.annotation_queue_helpers import _cohens_kappa
from tracer.models.observation_span import EvalLogger


@pytest.mark.parametrize(
    "matrix,accuracy,kappa",
    [
        ({("a", "a"): 1, ("a", "b"): 3, ("b", "a"): 3, ("b", "b"): 1}, 0.25, -0.5),
        ({("a", "a"): 3, ("a", "b"): 1, ("b", "b"): 1}, 0.8, 6 / 11),
        ({("same", "same"): 2}, 1.0, 1.0),
        ({}, None, None),
    ],
)
def test_sparse_matrix_matches_hand_calculation_and_queue_kappa(
    matrix, accuracy, kappa
):
    counts = AgreementCounts()
    pairs = {}
    for (judge, human), n in matrix.items():
        for _ in range(n):
            counts.add(judge, human, None)
            pairs[len(pairs), "label"] = [("judge", judge), ("reference", human)]
    counts.add(None, None, "no_majority")
    report = counts.report()
    assert report["accuracy"] == accuracy
    assert report["kappa"] == kappa == _cohens_kappa(pairs, "label")
    assert report["n"] == sum(matrix.values())
    assert report["excluded"] == {"no_majority": 1}
    assert {
        (r["judge"], r["human"]): r["count"] for r in report["confusion_matrix"]
    } == matrix


@pytest.mark.django_db
def test_each_dimension_partitions_pairs_and_exclusions_across_queues(
    organization, workspace
):
    project = _make_project(organization, workspace)
    trace = _make_trace(project)
    config = _make_custom_eval_config(
        project, _make_eval_template(organization, workspace)
    )
    active = _make_queue(organization, workspace, None, config, status="active")
    complete = _make_queue(organization, workspace, project, config)
    label = _make_label(organization, workspace)
    star = _make_label(organization, workspace, name="stars", type="star")
    jan_7 = datetime(2026, 1, 7, tzinfo=UTC)
    jan_14 = datetime(2026, 1, 14, tzinfo=UTC)

    def item(queue, verdict, created, status="completed"):
        span = _make_span(project, trace)
        row = _make_eval_row(span, trace, config, output_bool=verdict)
        EvalLogger.objects.filter(pk=row.pk).update(created_at=created)
        queue_item = _make_queue_item(queue, span, organization, project=project)
        if status != "completed":
            type(queue_item).objects.filter(pk=queue_item.pk).update(status=status)
        return queue_item

    def vote(qi, choice, **kwargs):
        return Score.objects.create(
            queue_item=qi,
            label=label,
            organization=organization,
            value={"selected": [choice]},
            **kwargs,
        )

    # 2 observations in distinct weeks and queues, plus one incompatible label
    # and one tied reference. None of those exclusions are disagreements.
    first = item(active, True, jan_7)
    vote(first, "pass")
    second = item(complete, False, jan_14)
    vote(second, "PASS")
    Score.objects.create(
        queue_item=second, label=star, organization=organization, value={"rating": 5}
    )
    tied = item(active, True, jan_14)
    vote(tied, "pass", annotator=_make_user(organization))
    vote(tied, "fail", annotator=_make_user(organization))
    vote(item(complete, False, jan_7, status="pending"), "fail")

    expected_n = {
        "project": {str(project.pk): 2},
        "queue": {str(active.pk): 1, str(complete.pk): 1},
        "week": {"2026-01-05": 1, "2026-01-12": 1},
        "label": {str(label.pk): 2, str(star.pk): 0},
        "judge_verdict": {"pass": 1, "fail": 1},
    }
    for dimension in SLICE_DIMENSIONS:
        report = eval_human_agreement(
            config, organization_id=organization.pk, slice_by=dimension
        )
        assert report["accuracy"] == 0.5
        assert report["kappa"] == 0
        assert report["n"] == 2
        assert report["excluded"] == {"no_majority": 1, "incompatible_label": 1}
        assert {s["value"]: s["n"] for s in report["slices"]} == expected_n[dimension]
        assert (
            sum((Counter(s["excluded"]) for s in report["slices"]), Counter())
            == report["excluded"]
        )
    filtered = eval_human_agreement(
        config, organization_id=organization.pk, label_id=label.pk, since=jan_14
    )
    assert filtered["n"] == 1
    assert filtered["accuracy"] == 0
    assert filtered["excluded"] == {"no_majority": 1}
