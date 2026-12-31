"""An experiment keeps the error localizer and composite weights it was given.

The API and the Manage evaluations drawer send composite weights on the entry;
the experiment wizard sends them inside the entry's config. Both must reach
UserEvalMetric.composite_weight_overrides, which the composite runner reads.
"""

import re
from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.composite_weights import (
    WEIGHTS_UNSET,
    entry_weight_overrides,
    metric_weight_overrides,
)

KEY = "composite_weight_overrides"
CREATE = "/model-hub/experiments/v2/"


@pytest.fixture(autouse=True)
def no_workflow():
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow", return_value="wf-1"
    ):
        yield


@pytest.fixture
def template(db, organization, workspace):
    def create(name, **fields):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            **fields,
        )

    return create


@pytest.fixture
def composite(template):
    parent = template(
        "stored-weights-composite",
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    for order, name in enumerate(("stored-weights-a", "stored-weights-b")):
        CompositeEvalChild.objects.create(
            parent=parent,
            child=template(name, config={"output": "score"}),
            order=order,
        )
    return parent


@pytest.fixture
def weights(composite):
    children = CompositeEvalChild.objects.filter(parent=composite).order_by("order")
    return {str(link.child_id): n for link, n in zip(children, (3, 0.5), strict=True)}


@pytest.fixture
def dataset(db, organization, workspace):
    dataset = Dataset.objects.create(
        name="Stored weights",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    Cell.objects.create(
        dataset=dataset,
        column=column,
        row=Row.objects.create(dataset=dataset, order=0),
        value="an answer",
        status=CellStatus.PASS.value,
    )
    return dataset


@pytest.fixture
def create_experiment(auth_client, dataset, organization, workspace, user):
    prompt = PromptTemplate.objects.create(
        name="Stored weights prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = PromptVersion.objects.create(
        original_template=prompt,
        template_version="v1",
        prompt_config_snapshot=[
            {
                "messages": [{"role": "user", "content": "Hello"}],
                "configuration": {"model": "gpt-4o-mini"},
            }
        ],
    )

    def create(*entries):
        return auth_client.post(
            CREATE,
            {
                "name": "Stored weights run",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [
                    {
                        "name": "Prompt",
                        "prompt_id": str(prompt.id),
                        "prompt_version": str(version.id),
                        "model": "gpt-4o-mini",
                    }
                ],
                "user_eval_metrics": list(entries),
            },
            format="json",
        )

    return create


def _entry(composite, *, config=None, **fields):
    return {
        "template_id": str(composite.id),
        "name": "Weighted",
        "config": {"mapping": {"output": "output"}, **(config or {})},
        **fields,
    }


def _created(response):
    assert response.status_code in (200, 201), response.data
    found = re.search(r"experiment_id=([0-9a-f-]+)", str(response.data))
    assert found is not None
    experiment = ExperimentsTable.objects.get(id=found.group(1))
    return experiment, experiment.user_eval_template_ids.get()


def _add_eval(client, experiment, entry):
    with patch("model_hub.views.experiments.ExperimentRunner"):
        return client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/", entry, format="json"
        )


@pytest.fixture
def experiment(dataset):
    return ExperimentsTable.objects.create(
        name="Stored weights experiment",
        dataset=dataset,
        status=StatusType.COMPLETED.value,
    )


# Every place a caller states the weights, as extra fields of its entry.
PLACES = {
    "entry": lambda weights: {KEY: weights},
    "config": lambda weights: {"config": {KEY: weights}},
    "config.config": lambda weights: {"config": {"config": {KEY: weights}}},
    "config.run_config": lambda weights: {"config": {"run_config": {KEY: weights}}},
}


@pytest.mark.parametrize("sent", [True, False, None])
def test_add_eval_stores_the_error_localizer(auth_client, experiment, template, sent):
    entry = {
        "name": "Localized",
        "template_id": str(template("localized").id),
        "config": {"mapping": {"output": "output"}},
    }
    if sent is not None:
        entry["error_localizer"] = sent

    response = _add_eval(auth_client, experiment, entry)

    assert response.status_code == 200, response.data
    metric = UserEvalMetric.objects.get(id=response.data["result"]["eval_id"])
    assert metric.error_localizer is bool(sent)


@pytest.mark.parametrize("place", PLACES)
def test_create_stores_the_weights_the_runner_reads(
    create_experiment, composite, weights, place
):
    _, metric = _created(create_experiment(_entry(composite, **PLACES[place](weights))))

    assert metric.composite_weight_overrides == weights
    assert metric_weight_overrides(metric) == weights
    # The wizard reads them back from the config, which names them once.
    assert metric.config[KEY] == weights
    assert KEY not in (metric.config.get("config") or {})
    assert KEY not in (metric.config.get("run_config") or {})


@pytest.mark.parametrize("place", PLACES)
def test_add_eval_stores_the_weights_the_runner_reads(
    auth_client, experiment, composite, weights, place
):
    response = _add_eval(
        auth_client, experiment, _entry(composite, **PLACES[place](weights))
    )

    assert response.status_code == 200, response.data
    metric = UserEvalMetric.objects.get(id=response.data["result"]["eval_id"])
    assert metric.composite_weight_overrides == weights
    assert metric.config[KEY] == weights


def test_no_weights_leaves_the_template_weights(create_experiment, composite):
    _, metric = _created(create_experiment(_entry(composite)))

    assert metric.composite_weight_overrides is None
    assert KEY not in metric.config


@pytest.mark.parametrize("bad", [["a", 1], {"a": "heavy"}, {"a": True}])
@pytest.mark.parametrize("place", ["entry", "config"])
def test_weights_that_are_not_numbers_are_refused_before_a_write(
    auth_client, create_experiment, experiment, composite, place, bad
):
    entry = _entry(composite, **PLACES[place](bad))

    for response in (
        create_experiment(entry),
        _add_eval(auth_client, experiment, entry),
    ):
        assert response.status_code == 400
        assert re.search(r"Weight for|composite_weight_overrides", str(response.data))
    assert not ExperimentsTable.objects.filter(name="Stored weights run").exists()
    assert not UserEvalMetric.objects.filter(template=composite).exists()


def test_an_edit_changes_keeps_and_clears_the_weights(
    auth_client, create_experiment, composite, weights
):
    experiment, metric = _created(
        create_experiment(_entry(composite, **{KEY: weights}))
    )

    def edit(**fields):
        """Save the evaluation; whether the run it starts scores it again."""
        # A run that is still in progress queues a wait-then-rerun Temporal
        # workflow (#17895) rather than starting an immediate rerun.
        ExperimentsTable.objects.filter(id=experiment.id).update(
            status=StatusType.COMPLETED.value
        )
        with patch(
            "tfc.temporal.experiments.start_experiment_v2_workflow",
            return_value="wf-2",
        ) as workflow:
            response = auth_client.put(
                f"{CREATE}{experiment.id}/",
                {"user_eval_metrics": [_entry(composite, id=str(metric.id), **fields)]},
                format="json",
            )
        assert response.status_code == 200, response.data
        metric.refresh_from_db()
        return workflow.called

    # An entry that names no weights is not an edit of them.
    assert edit() is False
    assert metric.composite_weight_overrides == weights

    # The entry wins over the older weights its config still holds.
    swapped = dict(zip(weights, reversed(weights.values()), strict=True))
    assert edit(config={KEY: weights}, **{KEY: swapped}) is True
    assert metric.composite_weight_overrides == swapped
    assert metric.config[KEY] == swapped

    assert edit(config={KEY: swapped}) is False

    assert edit(config={KEY: swapped}, **{KEY: {}}) is True
    assert metric.composite_weight_overrides is None
    assert KEY not in metric.config


def test_only_a_composite_reads_weights(template):
    entry = {KEY: {"a": 1}, "config": {KEY: {"a": 1}}}

    assert entry_weight_overrides(entry, template("single")) is WEIGHTS_UNSET
