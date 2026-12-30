"""Evaluators of one name on a leaderboard say which experiment they ran in."""

import pytest

from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun
from model_hub.services.external_metrics import ExternalMetricBinding
from model_hub.tests.test_dataset_row_runs import experiment, metric, run_of, tried
from model_hub.tests.test_leaderboards import URL, create
from model_hub.tests.test_results_launch_reads import result, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def world(organization, workspace, user):
    dataset, version, examples = seed(organization, workspace, user, 1)
    return {
        "dataset": dataset,
        "version": version,
        "items": dict(enumerate(examples)),
        "user": user,
        "first": metric(dataset, user),
    }


def own_copy(binding):
    """A distinct configuration of the same template and name on another experiment."""
    source = binding.metric
    copy = UserEvalMetric.no_workspace_objects.create(
        name=source.name,
        template=source.template,
        dataset=source.dataset,
        config={**(source.config or {}), "pass_threshold": 0.8},
        pinned_version=source.pinned_version,
        user=source.user,
        organization=source.organization,
        workspace=source.workspace,
    )
    return ExternalMetricBinding(copy, binding.version, created=True)


def scored(world, binding, ordinal, value, exp=None):
    run = run_of(world["version"], world["items"], world["user"], binding, exp)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(ordinal=ordinal)
    tried(run, world["items"][0], binding, value)
    return run


def board(client, world, *bindings):
    keys = [str(b.metric.id) for b in bindings]
    read = create(client, (world["dataset"],), columns=[{"key": k} for k in keys])
    assert [c["key"] for c in read["columns"]] == keys
    return read


@pytest.mark.parametrize("stored", ["now", "before aliases"])
def test_two_experiments_evaluators_of_one_name_are_told_apart(
    auth_client, world, stored
):
    first, second = world["first"], own_copy(world["first"])
    prompts, endpoints = (
        experiment(world["dataset"], world["user"], name)
        for name in ("Prompt versions", "Two endpoints")
    )
    runs = [
        scored(world, first, 1, 1, prompts),
        scored(world, second, 2, 0, endpoints),
    ]
    if stored == "before aliases":
        for run in runs:
            pins = [
                {k: v for k, v in pin.items() if k != "comparison"}
                for pin in run.evaluator_versions
            ]
            ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(
                evaluator_versions=pins
            )

    # What the editor reads: its options carry the runs, the runs their experiment.
    catalog = result(
        auth_client.get(
            f"/model-hub/datasets/{world['dataset'].id}/runs/",
            {"include": "metrics,config"},
        )
    )
    names = {r["run_id"]: r["experiment_name"] for r in catalog["results"]}
    assert {
        d["key"]: (d["name"], [names[i] for i in d["runs"]])
        for d in catalog["metric_defs"]
    } == {
        str(first.metric.id): ("Correct", ["Prompt versions"]),
        str(second.metric.id): ("Correct", ["Two endpoints"]),
    }

    both = board(auth_client, world, first, second)
    assert [(c["name"], c["label"], c["ran_in"]) for c in both["columns"]] == [
        ("Correct", "Correct", "Prompt versions"),
        ("Correct", "Correct", "Two endpoints"),
    ]
    # A board with one of them still says which one it ranks by.
    one = board(auth_client, world, first)
    assert one["columns"][0]["ran_in"] == "Prompt versions"
    assert [r["experiment_name"] for r in one["rows"]] == ["Prompt versions"]
    assert [r["experiment_name"] for r in one["unranked"]] == ["Two endpoints"]
    # The leaderboards list reads the names with limit=1.
    listed = result(auth_client.get(f"{URL}{one['definition']['id']}/", {"limit": 1}))
    assert listed["columns"][0]["ran_in"] == "Prompt versions"


def test_an_evaluator_with_a_name_of_its_own_is_left_as_it_is(auth_client, world):
    for ordinal, name in enumerate(("Prompt versions", "Two endpoints"), 1):
        exp = experiment(world["dataset"], world["user"], name)
        scored(world, world["first"], ordinal, 1, exp)
    read = board(auth_client, world, world["first"])
    assert "ran_in" not in read["columns"][0]
    assert len(read["rows"]) == 2


def test_uploaded_runs_without_an_experiment_go_by_their_number(auth_client, world):
    first, second = world["first"], own_copy(world["first"])
    scored(world, first, 1, 1)
    scored(world, second, 2, 1)
    read = board(auth_client, world, first, second)
    assert [c["ran_in"] for c in read["columns"]] == ["#1", "#2"]


@pytest.mark.parametrize("name, before", [("Baseline", "Baseline, "), (None, "")])
def test_two_datasets_name_the_dataset_too(
    auth_client, organization, workspace, user, world, name, before
):
    """Each dataset has experiment names and run numbers of its own."""
    dataset, version, examples = seed(organization, workspace, user, 1)
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(name="Second set")
    other = {
        "dataset": dataset,
        "version": version,
        "items": dict(enumerate(examples)),
        "user": user,
        "first": metric(dataset, user),
    }
    copy = own_copy(world["first"])
    first, second = (
        name and experiment(one["dataset"], user, name) for one in (world, other)
    )
    scored(world, world["first"], 1, 1, first)
    scored(world, copy, 2, 1, first)
    scored(other, other["first"], 1, 1, second)

    keys = [str(b.metric.id) for b in (world["first"], copy, other["first"])]
    read = create(
        auth_client,
        (world["dataset"],),
        dataset_ids=[str(one["dataset"].id) for one in (world, other)],
        columns=[{"key": key} for key in keys],
    )
    assert [(c["key"], c["name"], c["ran_in"]) for c in read["columns"]] == [
        (keys[0], "Correct", f"{before}Results contract, #1"),
        (keys[1], "Correct", f"{before}Results contract, #2"),
        (keys[2], "Correct", f"{before}Second set"),
    ]


def test_the_run_number_follows_where_the_experiment_is_the_same():
    from model_hub.services.leaderboards import tell_apart

    runs = [
        {"run_id": str(n), "experiment_name": name, "label": f"#{n}"}
        for n, name in ((5, "A"), (4, "B"), (3, "A"), (2, "B"), (1, None))
    ]
    definitions = {
        key: {"key": key, "name": name, "kind": kind}
        for key, name, kind in (
            ("ops:cost", "Cost", "system"),
            ("cost", "Cost", "eval"),
            ("shared", "short_answer", "eval"),
            ("replaced", "Short answer", "eval"),
            ("added", "Short answer", "eval"),
            ("upload", "Short answer", "eval"),
        )
    }
    carriers = {
        "cost": ["5"],
        "shared": ["5", "4", "3"],
        "replaced": ["4", "2"],
        "added": ["2"],
        "upload": ["1"],
    }
    tell_apart(definitions, carriers, runs)
    assert {key: d.get("ran_in") for key, d in definitions.items()} == {
        "ops:cost": None,
        "cost": None,
        "shared": "A and 1 more",
        "replaced": "B, #4 and 1 more",
        "added": "B, #2",
        "upload": None,
    }
