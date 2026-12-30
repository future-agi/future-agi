"""Stable evaluator comparison identities across per-experiment bindings."""

import uuid

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.evaluator_comparison_identity import (
    _comparison as sealed_comparison,
)
from model_hub.services.evaluator_comparison_identity import (
    finalize_comparison_identities,
    with_comparison_identity,
)
from model_hub.tests.recorded_experiments import (
    make_code_eval,
    make_dataset,
    make_experiment,
)

pytestmark = pytest.mark.django_db


def _metric(dataset, template, user, name="Qa2 score", config=None):
    return UserEvalMetric.no_workspace_objects.create(
        id=uuid.uuid4(),
        name=name,
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        config=config or {"config": {"threshold": 0.5}},
        user=user,
    )


def _pin(metric, version):
    return {
        "metric_id": str(metric.id),
        "evaluator_version_id": str(version.id),
        "template_id": str(version.eval_template_id),
        "version_number": version.version_number,
        "binding_config": metric.config,
        "binding_model": metric.model,
        "config_snapshot": version.config_snapshot,
        "criteria": version.criteria,
        "model": version.model,
        "output_type_normalized": version.output_type_normalized,
        "pass_threshold": version.pass_threshold,
        "choice_scores": version.choice_scores,
    }


def test_equivalent_per_experiment_metrics_use_one_comparison_key(
    organization, workspace, user
):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison identity",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    DatasetVersion.no_workspace_objects.create(dataset=dataset)
    template = EvalTemplate.no_workspace_objects.create(
        name=f"comparison-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"prompt": "same"},
    )
    first = _metric(dataset, template, user)
    second = _metric(dataset, template, user)

    first_key = with_comparison_identity(_pin(first, version), first, version, dataset)[
        "comparison"
    ]["metric_id"]
    second_key = with_comparison_identity(
        _pin(second, version), second, version, dataset
    )["comparison"]["metric_id"]

    # The oldest equivalent binding is the shared key, whatever the ids are.
    assert first_key == second_key == str(first.id)


def test_different_eval_config_does_not_share_comparison_key(
    organization, workspace, user
):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison identity distinct",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"comparison-distinct-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"prompt": "same"},
    )
    first = _metric(dataset, template, user, config={"config": {"threshold": 0.5}})
    second = _metric(dataset, template, user, config={"config": {"threshold": 0.9}})

    first_key = with_comparison_identity(_pin(first, version), first, version, dataset)[
        "comparison"
    ]["metric_id"]
    second_key = with_comparison_identity(
        _pin(second, version), second, version, dataset
    )["comparison"]["metric_id"]

    assert first_key != second_key


@pytest.fixture
def two_experiments(organization, workspace, user, prompt_version):
    """Two experiments on one dataset: each has its own copy of every column."""
    dataset = make_dataset(organization, workspace, user)
    template = make_code_eval(organization, workspace)
    first = make_experiment(dataset, user, prompt_version, name="first")
    second = make_experiment(dataset, user, prompt_version, name="second")
    assert first.columns["expected"].id != second.columns["expected"].id
    return dataset, template, first, second


def _comparison(dataset, metric):
    version = metric.template.versions.get()
    return with_comparison_identity(_pin(metric, version), metric, version, dataset)[
        "comparison"
    ]


def test_copied_columns_of_one_name_are_one_evaluator(two_experiments):
    dataset, template, first, second = two_experiments
    # A later binding with a lower id must not move the shared key.
    one = first.attach_eval(template, id=uuid.UUID(int=2**128 - 1))
    two = second.attach_eval(template, id=uuid.UUID(int=1))
    assert one.config["mapping"] != two.config["mapping"]

    before = _comparison(dataset, one)

    assert before["metric_id"] == str(one.id)
    assert _comparison(dataset, two) == before


def test_copied_columns_of_another_dataset_are_one_evaluator(
    two_experiments, organization, workspace, user, prompt_version
):
    dataset, template, first, _ = two_experiments
    other_dataset = make_dataset(organization, workspace, user)
    other = make_experiment(other_dataset, user, prompt_version, name="other")
    one = first.attach_eval(template)
    # One route stores the copied column, another the dataset's own column.
    copied = other.attach_eval(template)
    direct = other.attach_eval(
        template,
        dataset=other_dataset,
        config={
            "mapping": {"output": "output", "expected": other_dataset.column_order[1]},
            "reason_column": True,
        },
    )
    assert len({m.config["mapping"]["expected"] for m in (one, copied, direct)}) == 3

    assert _comparison(dataset, one)["metric_id"] == str(one.id)
    assert _comparison(other_dataset, copied) == _comparison(dataset, one)
    assert _comparison(other_dataset, direct) == _comparison(dataset, one)


def test_a_column_named_inside_a_setting_is_compared_by_name(two_experiments):
    dataset, template, first, second = two_experiments
    one, two = (
        world.attach_eval(
            template,
            config={
                "mapping": {"output": f"{world.columns['expected'].id}.answer"},
                "config": {"rule_prompt": f"Match {{{{{world.columns['input'].id}}}}}"},
            },
        )
        for world in (first, second)
    )

    assert _comparison(dataset, two) == _comparison(dataset, one)


def test_another_column_is_another_evaluator(two_experiments):
    dataset, template, first, second = two_experiments
    one = first.attach_eval(template)
    two = second.attach_eval(
        template,
        config={
            "mapping": {
                "output": "output",
                "expected": str(second.columns["input"].id),
            },
            "reason_column": True,
        },
    )

    assert _comparison(dataset, two)["metric_id"] == str(two.id)
    assert _comparison(dataset, one)["metric_id"] == str(one.id)


def test_two_columns_of_one_name_stay_two_evaluators(
    organization, workspace, user, prompt_version
):
    dataset = make_dataset(organization, workspace, user)
    twin = Column.no_workspace_objects.create(
        dataset=dataset, name="expected", data_type="text", source="OTHERS"
    )
    template = make_code_eval(organization, workspace)
    worlds = [
        make_experiment(dataset, user, prompt_version, name=name)
        for name in ("first", "second")
    ]

    def mapped(world, source_id):
        copied = Column.no_workspace_objects.get(
            dataset=world.snapshot, source_id=str(source_id)
        )
        return world.attach_eval(
            template,
            config={"mapping": {"output": "output", "expected": str(copied.id)}},
        )

    expected_id = dataset.column_order[1]
    one, same = (mapped(world, expected_id) for world in worlds)
    other = mapped(worlds[1], twin.id)

    assert _comparison(dataset, same) == _comparison(dataset, one)
    assert _comparison(dataset, other)["metric_id"] == str(other.id)


def test_runs_keep_the_key_after_its_evaluator_is_edited_or_deleted(two_experiments):
    dataset, template, first, second = two_experiments
    one = first.attach_eval(template)
    run = first.record_run(["a1", "a2"], scores=[1, 1])
    key = run.evaluator_versions[0]["comparison"]["metric_id"]
    assert key == str(one.id)
    UserEvalMetric.no_workspace_objects.filter(pk=one.pk).update(deleted=True)

    second.attach_eval(template)
    later = second.record_run(["a1", "a2"], scores=[1, 1])

    assert later.evaluator_versions[0]["comparison"]["metric_id"] == key


def test_every_pin_of_a_run_gets_its_own_key():
    def pin(metric_id, key):
        return {
            "metric_id": metric_id,
            "comparison": {"metric_id": key, "identity": {}},
        }

    def keys(*pins, taken=()):
        return [
            sealed["comparison"]["metric_id"]
            for sealed in finalize_comparison_identities(list(pins), taken=taken)
        ]

    assert keys(pin("a", "x"), pin("b", "y")) == ["x", "y"]
    assert keys(pin("a", "x"), pin("b", "x")) == ["a", "b"]
    assert keys(pin("a", "x"), taken={"x"}) == ["a"]
    # "b" falls back to its own id, which is also the alias "a" was given.
    assert keys(pin("a", "b"), pin("b", "x"), pin("c", "x")) == ["a", "b", "c"]


def test_sealing_a_sealed_pin_again_keeps_it_valid():
    """An evaluation that joins a finished run is sealed, then sealed for that run."""
    identity = {"schema": 1, "eval_name": "Later"}
    pin = {
        "metric_id": "own",
        "binding_config": {"sha256": "0" * 64},
        "comparison": {"metric_id": "shared", "identity": identity},
    }
    (sealed,) = finalize_comparison_identities([pin])
    assert sealed_comparison(sealed) == pin["comparison"]

    (again,) = finalize_comparison_identities([sealed], taken={"another"})
    assert again == sealed

    (renamed,) = finalize_comparison_identities([sealed], taken={"shared"})
    assert sealed_comparison(renamed) == {"metric_id": "own", "identity": identity}
