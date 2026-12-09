"""A composite runs each child's error localizer as the child is set up."""

from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    OwnerChoices,
)
from model_hub.utils.composite_execution import execute_composite_children_sync


def _child(name, organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score", "eval_type_id": "DeterministicEvaluator"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )


@pytest.fixture
def composite_links(db, organization, workspace):
    parent = EvalTemplate.no_workspace_objects.create(
        name="localizer-parent",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    localized = _child("localized-child", organization, workspace)
    plain = _child("plain-child", organization, workspace)
    CompositeEvalChild.objects.create(
        parent=parent,
        child=localized,
        order=0,
        weight=1.0,
        config={"run_config": {"error_localizer_enabled": True}},
    )
    CompositeEvalChild.objects.create(
        parent=parent,
        child=plain,
        order=1,
        weight=1.0,
        config={"run_config": {"error_localizer_enabled": False}},
    )
    links = list(
        CompositeEvalChild.objects.filter(parent=parent)
        .select_related("child")
        .order_by("order")
    )
    return parent, links


def _run(parent, links, organization, *, error_localizer=False):
    calls = {}

    def fake_run_eval_func(_config, _mapping, template, *_args, **kwargs):
        calls[template.name] = kwargs
        return {
            "output": 0.2,
            "reason": f"{template.name} reason",
            "output_type": "score",
            "model": "turing_large",
            "metadata": {},
            "log_id": f"log-{template.name}",
        }

    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        side_effect=fake_run_eval_func,
    ):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=links,
            mapping={"input": "hello"},
            config={},
            org=organization,
            error_localizer=error_localizer,
            usage_step={"evaluated": "row-1", "run": "run-1", "evaluator": "parent"},
        )
    return outcome, calls


@pytest.mark.django_db
def test_child_with_its_own_localizer_gets_it(composite_links, organization):
    parent, links = composite_links

    outcome, calls = _run(parent, links, organization)

    assert [result.status for result in outcome.child_results] == [
        "completed",
        "completed",
    ]
    assert calls["localized-child"]["error_localizer"] is True
    localized_step = calls["localized-child"]["usage_step"]
    assert localized_step["evaluator"] == ("parent", str(links[0].child_id))


@pytest.mark.django_db
def test_child_without_its_own_localizer_gets_none(composite_links, organization):
    parent, links = composite_links

    _outcome, calls = _run(parent, links, organization)

    assert calls["plain-child"]["error_localizer"] is False


@pytest.mark.django_db
def test_composite_localizer_still_reaches_every_child(composite_links, organization):
    parent, links = composite_links

    _outcome, calls = _run(parent, links, organization, error_localizer=True)

    assert calls["localized-child"]["error_localizer"] is True
    assert calls["plain-child"]["error_localizer"] is True
