"""S1 analysis contracts; real database/auth integration, not execution receipts."""

import copy
import json
import uuid

import pytest
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.results_analysis import (
    ResultsAnalysisQuerySerializer,
    ResultsAnalysisResponseSerializer,
)
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_writes import _digest
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.services.results_analysis import AnalysisUnavailable, build_analysis
from model_hub.tests.recorded_experiments import (
    make_code_eval,
    make_dataset,
    make_experiment,
)


@pytest.fixture
def analysis_fixture(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="S1 analysis",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            input={"case": n},
        )
        for n in range(3)
    ]
    # Persist a real same-dataset template/version without executing an evaluator.
    external = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="quality",
            output_type="numeric",
            source_hash="a" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    )
    runs = []
    for values in ([0.0, 1.0], [1.0, 0.5]):
        run = create_experiment_run(
            run_id=uuid.uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            evaluator_metrics=[external.metric],
            expected_items=[(example.example_id, 1) for example in examples],
        )
        # Seed the same read fixture: completed header, one unrecorded planned row.
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
        run.refresh_from_db()
        binding = run.evaluator_versions[0]
        for example, value in zip(examples, values, strict=False):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                score_refs=[
                    {
                        "metric_id": binding["metric_id"],
                        "evaluator_version_id": binding["evaluator_version_id"],
                        "status": "assessed",
                        "value": value,
                    }
                ],
            )
        runs.append(run)
    selection = {
        "example_ids": [str(e.example_id) for e in examples],
        "examples_total": 3,
        "complete": True,
    }
    query = {"baseline": str(runs[0].id), "include": "root_causes"}
    return dataset, runs, selection, query


@pytest.mark.django_db
def test_nested_contract_and_exact_denominators(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    result = build_analysis(dataset, runs, selection, query)
    contract = ResultsAnalysisResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors
    assert result["examples_total"] == result["examples_in_view"] == 3
    metric = result["metrics"][0]
    assert [p["value"] for p in metric["per_run"]] == [0.5, 0.75]
    assert [p["n"] for p in metric["per_run"]] == [2, 2]
    assert [p["expected_n"] for p in metric["per_run"]] == [3, 3]
    pair = metric["vs_baseline"][0]
    assert pair["n"] == 2 and pair["delta"] == 0.25
    assert pair["ci95"] is None and pair["p_value"] is None
    assert pair["significant"] is None
    assert result["root_causes"] is None
    assert result["availability"]["root_causes"]["reason"]
    assert result["observed_failures"]["groups"][0]["causal"] is False


@pytest.mark.django_db
def test_filter_selection_is_not_visible_page(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    selection["example_ids"] = selection["example_ids"][:1]
    result = build_analysis(dataset, runs, selection, query)
    assert result["examples_in_view"] == 1 and result["examples_total"] == 3
    assert result["metrics"][0]["vs_baseline"][0]["delta"] == 1
    selection["complete"] = False
    with pytest.raises(AnalysisUnavailable):
        build_analysis(dataset, runs, selection, query)


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["version", "plan", "evaluator", "config"])
def test_incompatible_pins_never_invent_comparison(analysis_fixture, change):
    dataset, runs, selection, query = analysis_fixture
    candidate = runs[1]
    if change == "version":
        candidate.dataset_version = DatasetVersion.no_workspace_objects.create(
            dataset=dataset
        )
    elif change == "plan":
        candidate.metadata = copy.deepcopy(candidate.metadata)
        plan = candidate.metadata["_futureagi_run_write"]["plan"]
        # Plans sort UUIDs; the unrecorded row is last in selection, not plan.
        missing_id = selection["example_ids"][-1]
        assert not ExperimentRunItem.no_workspace_objects.filter(
            run=candidate,
            example_id=missing_id,
            deleted=False,
        ).exists()
        plan["identities"] = [
            identity
            for identity in plan["identities"]
            if identity["example_id"] != missing_id
        ]
        assert len(plan["identities"]) == 2
        plan["plan_hash"] = _digest(plan["identities"])
    else:
        candidate.evaluator_versions = copy.deepcopy(candidate.evaluator_versions)
        binding = candidate.evaluator_versions[0]
        if change == "evaluator":
            binding["evaluator_version_id"] = str(uuid.uuid4())
        else:
            binding["config_snapshot"] = {"temperature": 1}
    result = build_analysis(dataset, runs, selection, query)
    pair = result["metrics"][0]["vs_baseline"][0]
    assert pair["delta"] is None and pair["n"] == 0
    assert pair["availability"]["state"] == "incompatible"
    assert result["verdicts"][0]["status"] == "unavailable"


@pytest.mark.django_db
def test_none_zero_evidence_and_running_are_distinct(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    query["baseline"] = "none"
    ExperimentRunItem.no_workspace_objects.filter(run__in=runs).delete()
    runs[1].status = "running"
    result = build_analysis(dataset, runs, selection, query)
    assert result["baseline_run_id"] is None and result["candidate_run_id"] is None
    assert result["verdicts"] == [] and result["running"] is True
    assert result["metrics"][0]["vs_baseline"] == []
    for value in result["metrics"][0]["per_run"]:
        assert value["value"] is None and value["n"] == 0
        assert value["unavailable_reason"] == "No assessed trials in this scope."


@pytest.mark.parametrize(
    "extra",
    [
        {"runs": "not-a-uuid"},
        {"filters": "{}"},
        {"filters": "[NaN]"},
        {"include": "anything"},
        {"group_by": "arbitrary"},
        {"tenant_id": "x"},
        {"runs": ",".join([str(uuid.uuid4())] * 9)},
    ],
)
def test_invalid_query_fails_explicitly(extra):
    data = {"runs": str(uuid.uuid4()), **extra}
    assert not ResultsAnalysisQuerySerializer(data=data).is_valid()


def _url(dataset):
    return reverse("dataset-results-analysis", kwargs={"dataset_id": dataset.id})


def _params(runs, **extra):
    return {"runs": ",".join(str(r.id) for r in runs), **extra}


@pytest.mark.django_db
def test_real_api_envelope_and_read_only(auth_client, analysis_fixture):
    dataset, runs, _, _ = analysis_fixture
    before = (
        ExperimentRun.no_workspace_objects.count(),
        ExperimentRunItem.no_workspace_objects.count(),
    )
    response = auth_client.get(_url(dataset), _params(runs, baseline="none"))
    assert response.status_code == 200, response.content
    contract = ResultsAnalysisResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    assert response.json()["result"]["baseline_run_id"] is None
    assert before == (
        ExperimentRun.no_workspace_objects.count(),
        ExperimentRunItem.no_workspace_objects.count(),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("reference", ["runs", "baseline", "cand"])
def test_foreign_reference_rejects_whole_response(
    auth_client, analysis_fixture, reference
):
    dataset, runs, _, _ = analysis_fixture
    # A separate organization is real data: no auth or tenancy monkeypatch.
    foreign = type(dataset.organization).objects.create(
        name="Other analysis organization"
    )
    other = Dataset.no_workspace_objects.create(
        name="Foreign",
        organization=foreign,
        user=dataset.user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=other)
    foreign_run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    params = _params(runs)
    params[reference] = (params["runs"] + "," if reference == "runs" else "") + str(
        foreign_run.id
    )
    response = auth_client.get(_url(dataset), params)
    assert response.status_code == 404
    assert "examples_total" not in json.dumps(response.json())
    assert "Foreign" not in json.dumps(response.json())


@pytest.mark.django_db
def test_deleted_run_and_unknown_metric(auth_client, analysis_fixture):
    dataset, runs, _, _ = analysis_fixture
    response = auth_client.get(_url(dataset), _params(runs, bmetric="unknown"))
    assert response.status_code == 400
    runs[1].deleted = True
    runs[1].save(update_fields=["deleted"])
    response = auth_client.get(_url(dataset), _params(runs))
    assert response.status_code == 404


@pytest.mark.django_db
def test_dataset_in_another_organization_is_not_found(auth_client, analysis_fixture):
    dataset, runs, _, _ = analysis_fixture
    foreign = type(dataset.organization).objects.create(
        name="Other analysis dataset organization"
    )
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(organization=foreign)
    response = auth_client.get(_url(dataset), _params(runs))
    assert response.status_code == 404
    assert "examples_total" not in json.dumps(response.json())


# Shared with P11 through ANALYSIS-CONTRACT.json.representativeResponse.
# Synthetic serializer fixture ONLY; not an execution or tenant acceptance receipt.
ANALYSIS_REPRESENTATIVE_JSON = r"""{
  "status": true,
  "result": {
    "dataset_id": "00000000-0000-4000-8000-000000000001", "running": false,
    "runs": [{"run_id": "00000000-0000-4000-8000-000000000002", "dataset_id": "00000000-0000-4000-8000-000000000001", "experiment_id": null, "dataset_version_id": "00000000-0000-4000-8000-000000000003", "task_kind": "external", "label": "#1", "name": null, "status": "completed", "planned_trials": 3, "recorded_trials": 2, "missing_trials": 1, "cost_total": null, "cost_n": 0, "cost_expected_n": 2}],
    "metrics": [{"key": "00000000-0000-4000-8000-000000000004", "name": "00000000-0000-4000-8000-000000000004", "family": "eval", "aggregation": "assessed_trial_mean", "denominator_unit": "example_trial", "higher_is_better": true, "pass_threshold": 0.5, "per_run": [{"run_id": "00000000-0000-4000-8000-000000000002", "value": 0.5, "n": 2, "expected_n": 3, "missing_n": 1, "evaluator_version_id": "00000000-0000-4000-8000-000000000005", "ci95": null, "score_status_counts": {"assessed": 2}, "unavailable_reason": null}], "vs_baseline": []}],
    "verdicts": [], "baseline_run_id": null, "baseline_label": null, "candidate_run_id": null,
    "examples_in_view": 3, "examples_total": 3, "scope": {"population": "full_filtered_plan", "complete": true},
    "default_evals": [], "preference": null, "human": null, "agent": null, "worklist": null, "breakdown": null, "breakdown_options": [], "pattern": null, "root_causes": null, "ops": null, "observed_failures": null,
    "availability": {
      "uncertainty": {"state": "unavailable", "reason": "Not estimated in S1."},
      "candidate": {"state": "unavailable", "reason": "Selection is not a ranked winner."},
      "root_causes": {"state": "unavailable", "reason": "No authorized topology join in S1."},
      "ops": {"state": "unavailable", "reason": "Not projected in S1."},
      "actions": {"state": "unavailable", "reason": "Canonical-to-native mapping is unverified."},
      "preference": {"state": "unavailable", "reason": "No preference evidence."},
      "human": {"state": "unavailable", "reason": "No human evidence."},
      "agent": {"state": "unavailable", "reason": "No agent evidence."},
      "worklist": {"state": "unavailable", "reason": "Not projected in S1."},
      "breakdown": {"state": "unavailable", "reason": "Not projected in S1."}
    }
  }
}"""


def test_shared_representative_response_has_exact_nested_contract():
    payload = json.loads(ANALYSIS_REPRESENTATIVE_JSON)
    serializer = ResultsAnalysisResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert json.loads(json.dumps(serializer.data)) == payload


@pytest.mark.django_db
def test_population_beyond_grid_page_keeps_last_example(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    extra = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=runs[0].dataset_version,
            input={"case": index},
        )
        for index in range(998)
    ]
    ids = selection["example_ids"] + [str(e.example_id) for e in extra]
    plan = sorted(
        [{"example_id": e, "trial_number": 1} for e in ids],
        key=lambda value: value["example_id"],
    )
    for run, value in zip(runs, [0.0, 1.0], strict=False):
        run.metadata["_futureagi_run_write"]["plan"] = {
            "identities": plan,
            "plan_hash": _digest(plan),
        }
        binding = run.evaluator_versions[0]
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=extra[-1].example_id,
            trial_number=1,
            status="completed",
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": value,
                }
            ],
        )
    selection = {"example_ids": ids, "examples_total": 1001, "complete": True}
    result = build_analysis(dataset, runs, selection, query)
    assert result["examples_total"] == 1001
    pair = result["metrics"][0]["vs_baseline"][0]
    assert pair["n"] == 3 and pair["delta"] == 0.5


@pytest.fixture
def isolated_analysis_population(analysis_fixture, monkeypatch):
    # Isolate the P03 selection seam, not authentication or dataset/run scoping.
    # P03 integration remains covered by test_real_api_envelope_and_read_only.
    dataset, runs, selection, _ = analysis_fixture

    def population(authorized_dataset, authorized_runs, query):
        assert authorized_dataset.id == dataset.id
        assert {run.id for run in authorized_runs} <= {run.id for run in runs}
        return dict(selection)

    monkeypatch.setattr("model_hub.views.results_analysis._population", population)
    return analysis_fixture


def _set_boundary_plan(run, example_ids, size):
    identities = [{"example_id": value, "trial_number": 1} for value in example_ids]
    identities += [
        {"example_id": example_ids[0], "trial_number": trial}
        for trial in range(2, size - 1)
    ]
    identities.sort(key=lambda item: (item["example_id"], item["trial_number"]))
    assert len(identities) == size
    run.metadata = {
        "_futureagi_run_write": {
            "plan": {
                "identities": identities,
                "plan_hash": _digest(identities),
            }
        }
    }
    run.save(update_fields=["metadata"])
    return identities


@pytest.mark.django_db
@pytest.mark.parametrize("size,expected_status", [(10000, 200), (10001, 503)])
def test_plan_work_bound_is_unavailable_not_incompatible(
    auth_client,
    isolated_analysis_population,
    size,
    expected_status,
):
    dataset, runs, selection, _ = isolated_analysis_population
    _set_boundary_plan(runs[0], selection["example_ids"], size)
    response = auth_client.get(_url(dataset), _params(runs[:1], baseline="none"))
    assert response.status_code == expected_status, response.content
    if expected_status == 503:
        assert "examples_total" not in json.dumps(response.json())
    else:
        assert response.json()["result"]["runs"][0]["planned_trials"] == size


@pytest.mark.django_db
@pytest.mark.parametrize("size,expected_status", [(10000, 200), (10001, 503)])
def test_recorded_item_work_bound_is_unavailable_not_incompatible(
    auth_client,
    isolated_analysis_population,
    size,
    expected_status,
):
    dataset, runs, selection, _ = isolated_analysis_population
    run = runs[0]
    identities = _set_boundary_plan(run, selection["example_ids"], 10000)
    if size == 10001:
        # The primitive checks its work ceiling BEFORE outside-plan identities.
        identities = identities + [
            {"example_id": selection["example_ids"][0], "trial_number": 10001}
        ]
    recorded = {
        (str(item.example_id), item.trial_number)
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run)
    }
    ExperimentRunItem.no_workspace_objects.bulk_create(
        [
            ExperimentRunItem(
                run=run,
                example_id=item["example_id"],
                trial_number=item["trial_number"],
                status="completed",
            )
            for item in identities
            if (item["example_id"], item["trial_number"]) not in recorded
        ],
        batch_size=1000,
    )
    response = auth_client.get(_url(dataset), _params([run], baseline="none"))
    assert response.status_code == expected_status, response.content
    if expected_status == 200:
        assert response.json()["result"]["runs"][0]["recorded_trials"] == 10000
    else:
        assert "examples_total" not in json.dumps(response.json())


@pytest.mark.django_db
@pytest.mark.parametrize(
    "damage", ["missing_plan", "malformed_plan", "hash", "outside_plan"]
)
def test_invalid_immutable_evidence_still_returns_409(
    auth_client,
    isolated_analysis_population,
    damage,
):
    dataset, runs, _, _ = isolated_analysis_population
    run = runs[0]
    if damage == "outside_plan":
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=uuid.uuid4(),
            trial_number=1,
            status="completed",
        )
    else:
        run.metadata = copy.deepcopy(run.metadata)
        plan = run.metadata["_futureagi_run_write"]["plan"]
        if damage == "missing_plan":
            del run.metadata["_futureagi_run_write"]["plan"]
        elif damage == "malformed_plan":
            plan["identities"] = {}
        else:
            plan["plan_hash"] = "invalid"
        run.save(update_fields=["metadata"])
    response = auth_client.get(_url(dataset), _params([run], baseline="none"))
    assert response.status_code == 409, response.content
    assert "examples_total" not in json.dumps(response.json())


@pytest.mark.django_db
@pytest.mark.parametrize("run_count", [1, 2])
def test_raw_absolute_api_scope_still_rejects_candidate(
    auth_client,
    isolated_analysis_population,
    run_count,
):
    dataset, runs, _, _ = isolated_analysis_population
    selected = runs[:run_count]
    response = auth_client.get(
        _url(dataset),
        _params(selected, baseline="none", cand=str(selected[-1].id)),
    )
    assert response.status_code == 400, response.content


@pytest.mark.django_db
def test_real_api_keeps_external_direction_and_observed_failures(
    auth_client, analysis_fixture
):
    dataset, runs, _, query = analysis_fixture
    response = auth_client.get(_url(dataset), _params(runs, **query))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    metric = result["metrics"][0]
    assert metric["higher_is_better"] is True
    assert metric["pass_threshold"] == 0.5
    assert [value["value"] for value in metric["per_run"]] == [0.5, 0.75]
    assert metric["vs_baseline"][0]["n"] == 2
    assert metric["vs_baseline"][0]["delta"] == 0.25
    assert result["observed_failures"]["groups"][0]["failed_trials"] == 1
    assert result["observed_failures"]["groups"][0]["causal"] is False
    assert all("creation" in run.metadata["_futureagi_run_write"] for run in runs)


@pytest.mark.django_db
def test_metrics_are_named_as_the_data_tab_names_them(analysis_fixture):
    """W33-SUMMARY-NAMES: the Summary names an evaluation, never by its id."""
    dataset, runs, selection, query = analysis_fixture
    result = build_analysis(dataset, runs, selection, query)
    metric = result["metrics"][0]
    assert metric["key"] == str(uuid.UUID(runs[0].evaluator_versions[0]["metric_id"]))
    assert metric["name"] == "quality"
    contract = ResultsAnalysisResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors


@pytest.mark.django_db
def test_metric_names_are_read_only_in_the_dataset_scope(analysis_fixture, user):
    from model_hub.services.results_analysis import _metric_names

    dataset, runs, _, _ = analysis_fixture
    other = Dataset.no_workspace_objects.create(
        name="Other analysis dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    foreign = create_or_reuse_external_metric(
        dataset=other,
        user=user,
        definition=ExternalMetricDefinition(
            name="other dataset metric",
            output_type="numeric",
            source_hash="b" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    ).metric
    own = str(uuid.UUID(runs[0].evaluator_versions[0]["metric_id"]))
    assert _metric_names(dataset, runs, [own, str(foreign.id)]) == {own: "quality"}
    assert _metric_names(dataset, runs, []) == {}


def _score_item(run, example_id, value, split=None):
    item = ExperimentRunItem.no_workspace_objects.get(run=run, example_id=example_id)
    refs = copy.deepcopy(item.score_refs)
    refs[0]["value"] = value
    item.score_refs = refs
    if split is not None:
        item.metadata = {"split_names": split}
    item.save()


@pytest.fixture
def split_fixture(analysis_fixture):
    """Two recorded examples: e0 is train, e1 is test; candidate drops only on test."""
    dataset, runs, selection, query = analysis_fixture
    first, second = selection["example_ids"][:2]
    for run, (train, test) in zip(runs, [(0.5, 1.0), (0.5, 0.25)], strict=True):
        _score_item(run, first, train, ["train"])
        _score_item(run, second, test, ["test"])
    return dataset, runs, selection, query


@pytest.mark.django_db
def test_group_by_split_returns_per_split_deltas(auth_client, split_fixture):
    dataset, runs, _, _ = split_fixture
    response = auth_client.get(
        _url(dataset), _params(runs, baseline=str(runs[0].id), group_by="split")
    )
    assert response.status_code == 200, response.content
    contract = ResultsAnalysisResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    result = response.json()["result"]
    assert result["breakdown_options"] == ["split"]
    breakdown = result["breakdown"]
    assert breakdown["group_by"] == "split"
    assert breakdown["metric"] == result["metrics"][0]["key"]
    groups = {g["label"]: g for g in breakdown["groups"]}
    assert set(groups) == {"train", "test"}
    assert groups["test"]["vs_baseline"][0]["delta"] < 0
    assert groups["train"]["vs_baseline"][0]["delta"] == 0
    assert groups["test"]["per_run"][0]["value"] == 1.0
    assert groups["test"]["per_run"][1]["value"] == 0.25
    assert all("n" in p for g in groups.values() for p in g["per_run"])


@pytest.mark.django_db
def test_group_by_unknown_value_is_rejected(auth_client, split_fixture):
    dataset, runs, _, _ = split_fixture
    response = auth_client.get(_url(dataset), _params(runs, group_by="tag"))
    assert response.status_code == 400


@pytest.mark.django_db
def test_group_by_none_keeps_breakdown_null(auth_client, split_fixture):
    dataset, runs, _, _ = split_fixture
    response = auth_client.get(_url(dataset), _params(runs, group_by="none"))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["breakdown"] is None and result["breakdown_options"] == []


def _run_on(version, user, metric, examples_scores):
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=[metric],
        expected_items=[(example_id, 1) for example_id, _ in examples_scores],
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
    run.refresh_from_db()
    binding = run.evaluator_versions[0]
    for example_id, value in examples_scores:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example_id,
            trial_number=1,
            status="completed",
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": value,
                }
            ],
        )
    return run


@pytest.fixture
def overlap_fixture(analysis_fixture, user):
    """A is on v1 {e1, e2}; B is on v2 {e1, e2, e3}; the evaluator pins match."""
    from model_hub.models.evals_metric import UserEvalMetric

    dataset, template_runs, _, _ = analysis_fixture
    metric = UserEvalMetric._base_manager.get(
        id=template_runs[0].evaluator_versions[0]["metric_id"]
    )
    v1 = template_runs[0].dataset_version
    e1, e2 = (item.example_id for item in v1.items.order_by("example_id")[:2])
    v2 = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    for example_id in (e1, e2):
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=v2,
            example_id=example_id,
            input={"v": 2},
        )
    e3 = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=v2,
        input={"v": 2},
    ).example_id
    base = _run_on(v1, user, metric, [(e1, 0.2), (e2, 0.4)])
    cand = _run_on(v2, user, metric, [(e1, 0.6), (e2, 0.4), (e3, 1.0)])
    ids = [str(e1), str(e2), str(e3)]
    selection = {"example_ids": ids, "examples_total": 3, "complete": True}
    return dataset, [base, cand], selection, {"baseline": str(base.id)}


@pytest.mark.django_db
def test_runs_on_different_versions_stay_incompatible_by_default(overlap_fixture):
    dataset, runs, selection, query = overlap_fixture
    pair = build_analysis(dataset, runs, selection, query)["metrics"][0]["vs_baseline"][
        0
    ]
    assert pair["delta"] is None
    assert pair["availability"]["state"] == "incompatible"
    assert "overlap" not in pair


@pytest.mark.django_db
def test_overlap_shared_compares_on_common_examples(overlap_fixture):
    dataset, runs, selection, query = overlap_fixture
    result = build_analysis(dataset, runs, selection, {**query, "overlap": "shared"})
    pair = result["metrics"][0]["vs_baseline"][0]
    assert pair["availability"]["state"] == "available"
    assert pair["delta"] == pytest.approx(0.2)
    assert pair["n"] == 2
    assert pair["overlap"] == {
        "n_shared": 2,
        "excluded_candidate": 1,
        "excluded_baseline": 0,
    }
    contract = ResultsAnalysisResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors
    assert contract.validated_data["result"]["metrics"][0]["vs_baseline"][0]["overlap"]


@pytest.mark.django_db
def test_overlap_shared_still_requires_matching_evaluator_pins(overlap_fixture):
    dataset, runs, selection, query = overlap_fixture
    candidate = runs[1]
    candidate.evaluator_versions = copy.deepcopy(candidate.evaluator_versions)
    candidate.evaluator_versions[0]["evaluator_version_id"] = str(uuid.uuid4())
    result = build_analysis(dataset, runs, selection, {**query, "overlap": "shared"})
    pair = result["metrics"][0]["vs_baseline"][0]
    assert pair["delta"] is None
    assert pair["availability"]["state"] == "incompatible"


@pytest.mark.django_db
def test_overlap_rejects_unknown_value(auth_client, overlap_fixture):
    dataset, runs, _, _ = overlap_fixture
    response = auth_client.get(_url(dataset), _params(runs, overlap="union"))
    assert response.status_code == 400


def _set_ops(run, example_id, latency_ms=None, tokens=None, price=None):
    item = ExperimentRunItem.no_workspace_objects.get(run=run, example_id=example_id)
    item.latency_ms = latency_ms
    item.token_usage = None if tokens is None else {"total_tokens": tokens}
    item.cost = price
    item.save()


@pytest.fixture
def ops_fixture(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    first, second = selection["example_ids"][:2]
    for run, latency, tokens, price in (
        (runs[0], (100.0, 300.0), (10, 20), (0.5, 0.5)),
        (runs[1], (150.0, 250.0), (30, 40), (1.0, 1.0)),
    ):
        _set_ops(run, first, latency[0], tokens[0], price[0])
        _set_ops(run, second, latency[1], tokens[1], price[1])
    return dataset, runs, selection, query


@pytest.mark.django_db
def test_latency_percentiles_and_paired_delta(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    result = build_analysis(dataset, runs, selection, query)
    contract = ResultsAnalysisResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors
    latency = {m["key"]: m for m in result["ops"]}["ops:latency"]
    base, cand = latency["per_run"]
    # Nearest rank: an observed value, and no p99 under 20 samples.
    assert base["p50"] == pytest.approx(100.0) and base["n"] == 2
    assert base["p99"] is None
    assert cand["p50"] == pytest.approx(150.0) and cand["p99"] is None
    pair = latency["vs_baseline"][0]
    assert pair["delta"] == pytest.approx(0.0) and pair["n_shared"] == 2
    assert pair["availability"]["state"] == "available"
    assert result["availability"]["ops"]["state"] == "available"


@pytest.mark.django_db
def test_tokens_and_price_figure_have_paired_deltas(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    result = build_analysis(dataset, runs, selection, query)
    by_key = {m["key"]: m for m in result["ops"]}
    assert by_key["ops:tokens"]["per_run"][1]["value"] == pytest.approx(35.0)
    assert by_key["ops:tokens"]["vs_baseline"][0]["delta"] == pytest.approx(20.0)
    assert by_key["ops:cost"]["per_run"][0]["value"] == pytest.approx(0.5)
    assert by_key["ops:cost"]["vs_baseline"][0]["delta"] == pytest.approx(0.5)
    assert [r["cost_total"] for r in result["runs"]] == [
        pytest.approx(1.0),
        pytest.approx(2.0),
    ]


@pytest.mark.django_db
def test_runs_without_stored_ops_values_report_null(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    result = build_analysis(dataset, runs, selection, query)
    assert result["ops"] is None
    assert result["availability"]["ops"]["state"] == "unavailable"
    assert [r["cost_total"] for r in result["runs"]] == [None, None]


@pytest.mark.django_db
def test_run_missing_one_figure_is_null_not_zero(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    for example_id in selection["example_ids"][:2]:
        _set_ops(runs[1], example_id, latency_ms=100.0, tokens=None, price=None)
    result = build_analysis(dataset, runs, selection, query)
    by_key = {m["key"]: m for m in result["ops"]}
    cand_tokens = by_key["ops:tokens"]["per_run"][1]
    assert cand_tokens["value"] is None and cand_tokens["n"] == 0
    pair = by_key["ops:tokens"]["vs_baseline"][0]
    assert pair["delta"] is None and pair["availability"]["state"] == "unavailable"
    assert runs[1].id and result["runs"][1]["cost_total"] is None


@pytest.mark.django_db
def test_ops_deltas_follow_the_version_compatibility_rule(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    runs[1].dataset_version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset
    )
    result = build_analysis(dataset, runs, selection, query)
    pair = {m["key"]: m for m in result["ops"]}["ops:latency"]["vs_baseline"][0]
    assert pair["delta"] is None and pair["availability"]["state"] == "incompatible"


@pytest.mark.django_db
def test_price_total_needs_a_price_on_every_recorded_trial(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    first = selection["example_ids"][0]
    _set_ops(runs[1], first, latency_ms=150.0, tokens=30, price=None)
    result = build_analysis(dataset, runs, selection, query)
    _valid(result)
    full, partial = result["runs"]
    assert full["cost_total"] == pytest.approx(1.0)
    assert (full["cost_n"], full["cost_expected_n"]) == (2, 2)
    assert partial["cost_total"] is None
    assert (partial["cost_n"], partial["cost_expected_n"]) == (1, 2)


@pytest.mark.django_db
def test_price_total_counts_are_zero_when_nothing_is_stored(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    result = build_analysis(dataset, runs, selection, query)
    assert [r["cost_n"] for r in result["runs"]] == [0, 0]
    assert [r["cost_total"] for r in result["runs"]] == [None, None]


def test_percentiles_use_nearest_rank_and_hide_p99_on_small_samples():
    from model_hub.services.results_ops import _per_run

    enough = _per_run("r", {i: float(i) for i in range(1, 26)}, 25, True)
    assert enough["p50"] == 13.0 and enough["p99"] == 25.0
    twenty = _per_run("r", {i: float(i) for i in range(1, 21)}, 20, True)
    assert twenty["p99"] == 20.0
    small = _per_run("r", {i: float(i) for i in range(1, 20)}, 19, True)
    assert small["p50"] == 10.0 and small["p99"] is None
    single = _per_run("r", {1: 7.0}, 1, True)
    assert single["p50"] == 7.0 and single["p99"] is None
    empty = _per_run("r", {}, 3, True)
    assert empty["p50"] is None and empty["p99"] is None


@pytest.mark.django_db
def test_the_price_figure_is_named_price(ops_fixture):
    dataset, runs, selection, query = ops_fixture
    result = build_analysis(dataset, runs, selection, query)
    by_key = {m["key"]: m for m in result["ops"]}
    assert by_key["ops:cost"]["name"] == "Price"


def _split_of(run, example_id, split):
    item = ExperimentRunItem.no_workspace_objects.get(run=run, example_id=example_id)
    item.metadata = {"split_names": split}
    item.save()


def _valid(result):
    contract = ResultsAnalysisResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors
    return contract.validated_data["result"]


@pytest.mark.django_db
def test_split_breakdown_uses_shared_examples_like_the_comparison(overlap_fixture):
    dataset, runs, selection, query = overlap_fixture
    for run in runs:
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run):
            _split_of(run, item.example_id, ["train"])
    result = build_analysis(
        dataset, runs, selection, {**query, "group_by": "split", "overlap": "shared"}
    )
    _valid(result)
    pair = result["metrics"][0]["vs_baseline"][0]
    group = {g["label"]: g for g in result["breakdown"]["groups"]}["train"]
    versus = group["vs_baseline"][0]
    assert versus["delta"] == pytest.approx(pair["delta"]) == pytest.approx(0.2)
    assert versus["n"] == pair["n"] == 2


@pytest.mark.django_db
def test_split_breakdown_stays_incompatible_across_versions_without_shared(
    overlap_fixture,
):
    dataset, runs, selection, query = overlap_fixture
    for run in runs:
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run):
            _split_of(run, item.example_id, ["train"])
    result = build_analysis(dataset, runs, selection, {**query, "group_by": "split"})
    versus = result["breakdown"]["groups"][0]["vs_baseline"][0]
    assert versus["delta"] is None and versus["n"] == 0


@pytest.mark.django_db
def test_examples_without_a_split_never_merge_into_a_real_split(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    first, _second = selection["example_ids"][:2]
    for run in runs:
        _split_of(run, first, ["(none)"])
    result = build_analysis(dataset, runs, selection, {**query, "group_by": "split"})
    _valid(result)
    groups = result["breakdown"]["groups"]
    named = [g for g in groups if not g["no_split"]]
    unnamed = [g for g in groups if g["no_split"]]
    assert [g["label"] for g in named] == ["(none)"]
    assert len(unnamed) == 1 and unnamed[0]["label"] is None
    assert [p["n"] for p in named[0]["per_run"]] == [1, 1]
    assert [p["n"] for p in unnamed[0]["per_run"]] == [1, 1]


@pytest.mark.django_db
def test_split_membership_comes_from_the_baseline_run(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    first, second = selection["example_ids"][:2]
    _split_of(runs[0], first, ["train"])
    _split_of(runs[1], first, ["test"])
    _split_of(runs[0], second, ["test"])
    _split_of(runs[1], second, ["test"])
    result = build_analysis(dataset, runs, selection, {**query, "group_by": "split"})
    _valid(result)
    breakdown = result["breakdown"]
    assert breakdown["membership"] == "baseline"
    assert "baseline" in breakdown["description"]
    groups = {g["label"]: g for g in breakdown["groups"]}
    assert set(groups) == {"train", "test"}
    assert groups["train"]["vs_baseline"][0]["n"] == 1
    assert groups["train"]["vs_baseline"][0]["delta"] == pytest.approx(1.0)
    assert groups["test"]["vs_baseline"][0]["n"] == 1
    assert [p["n"] for p in groups["train"]["per_run"]] == [1, 1]


@pytest.mark.django_db
def test_split_groups_are_capped_with_a_truncated_flag(analysis_fixture):
    dataset, runs, selection, query = analysis_fixture
    first = selection["example_ids"][0]
    names = [f"split-{n:03d}" for n in range(60)]
    for run in runs:
        _split_of(run, first, names)
    result = build_analysis(dataset, runs, selection, {**query, "group_by": "split"})
    _valid(result)
    breakdown = result["breakdown"]
    assert len(breakdown["groups"]) == 50
    assert breakdown["truncated"] is True
    assert breakdown["groups_total"] == 61
    assert [g["label"] for g in breakdown["groups"][:2]] == ["split-000", "split-001"]


@pytest.mark.django_db
def test_split_groups_under_the_cap_are_not_truncated(split_fixture):
    dataset, runs, selection, query = split_fixture
    result = build_analysis(dataset, runs, selection, {**query, "group_by": "split"})
    breakdown = result["breakdown"]
    assert breakdown["truncated"] is False
    assert breakdown["groups_total"] == len(breakdown["groups"]) == 2


@pytest.fixture
def meta_fixture(split_fixture):
    """e0 is tier gold, e1 is tier free, e2 has non-scalar tier metadata."""
    dataset, runs, selection, query = split_fixture
    ids = selection["example_ids"]
    for example_id, metadata in zip(
        ids, [{"tier": "gold"}, {"tier": "free"}, {"tier": ["x"]}], strict=True
    ):
        item = DatasetVersionItem.no_workspace_objects.get(example_id=example_id)
        item.metadata = metadata
        item.save()
    return dataset, runs, selection, query


@pytest.mark.django_db
def test_group_by_meta_key_returns_one_group_per_value(auth_client, meta_fixture):
    dataset, runs, _, _ = meta_fixture
    response = auth_client.get(
        _url(dataset), _params(runs, baseline=str(runs[0].id), group_by="meta:tier")
    )
    assert response.status_code == 200, response.content
    assert ResultsAnalysisResponseSerializer(data=response.json()).is_valid()
    breakdown = response.json()["result"]["breakdown"]
    assert breakdown["group_by"] == "meta:tier"
    groups = {g["label"]: g for g in breakdown["groups"]}
    # e2 (non-scalar tier) is left out of every group; it has no recorded score here.
    assert set(groups) == {"gold", "free"}
    assert groups["free"]["vs_baseline"][0]["delta"] < 0
    assert groups["gold"]["vs_baseline"][0]["delta"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize("key", ["unknown_key", "split_names"])
def test_group_by_unknown_or_internal_meta_key_is_not_an_error(
    auth_client, meta_fixture, key
):
    dataset, runs, _, _ = meta_fixture
    response = auth_client.get(_url(dataset), _params(runs, group_by=f"meta:{key}"))
    assert response.status_code == 200, response.content
    groups = response.json()["result"]["breakdown"]["groups"]
    assert [g["label"] for g in groups] == [None]


def _external_metric(dataset, user, name, source_hash):
    return create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name=name,
            output_type="numeric",
            source_hash=source_hash,
            higher_is_better=False,
            pass_threshold=None,
        ),
    ).metric


def _scored_run(version, user, metrics, example_ids, values):
    """One completed run on ``version`` scoring every example on every metric."""
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=metrics,
        expected_items=[(example_id, 1) for example_id in example_ids],
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
    run.refresh_from_db()
    for example_id, value in zip(example_ids, values, strict=True):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example_id,
            trial_number=1,
            status="completed",
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": value,
                }
                for binding in run.evaluator_versions
            ],
        )
    return run


@pytest.fixture
def mixed_evaluator_fixture(analysis_fixture, user):
    """Run A scores quality; run B, on the same version and plan, adds latency_ms."""
    from model_hub.models.evals_metric import UserEvalMetric

    dataset, template_runs, _, _ = analysis_fixture
    quality = UserEvalMetric._base_manager.get(
        id=template_runs[0].evaluator_versions[0]["metric_id"]
    )
    latency = _external_metric(dataset, user, "latency_ms", "b" * 64)
    version = template_runs[0].dataset_version
    ids = [item.example_id for item in version.items.order_by("example_id")]
    narrow = _scored_run(version, user, [quality], ids, [0.2, 0.4, 0.6])
    wide = _scored_run(version, user, [quality, latency], ids, [0.4, 0.6, 0.8])
    return dataset, [narrow, wide], quality, latency


@pytest.mark.django_db
def test_runs_with_different_evaluator_sets_compare_on_the_shared_ones(
    auth_client,
    mixed_evaluator_fixture,
):
    dataset, runs, quality, latency = mixed_evaluator_fixture
    response = auth_client.get(_url(dataset), _params(runs, baseline=str(runs[0].id)))
    assert response.status_code == 200, response.content
    contract = ResultsAnalysisResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    result = response.json()["result"]
    assert [m["key"] for m in result["metrics"]] == [str(quality.id)]
    pair = result["metrics"][0]["vs_baseline"][0]
    assert pair["availability"]["state"] == "available"
    assert pair["delta"] == pytest.approx(0.2)
    assert result["unshared_evaluators"] == [
        {
            "key": str(latency.id),
            "name": "latency_ms",
            "scored_run_ids": [str(runs[1].id)],
            "missing_run_ids": [str(runs[0].id)],
        }
    ]


@pytest.mark.django_db
def test_runs_with_the_same_evaluators_report_nothing_left_out(
    auth_client, analysis_fixture
):
    dataset, runs, _, _ = analysis_fixture
    response = auth_client.get(_url(dataset), _params(runs, baseline=str(runs[0].id)))
    assert response.status_code == 200, response.content
    assert response.json()["result"]["unshared_evaluators"] == []


@pytest.mark.django_db
def test_runs_sharing_no_evaluator_stay_a_conflict_with_the_reason(
    auth_client,
    mixed_evaluator_fixture,
    user,
):
    dataset, runs, _, latency = mixed_evaluator_fixture
    other = _external_metric(dataset, user, "tone", "c" * 64)
    version = runs[0].dataset_version
    ids = [item.example_id for item in version.items.order_by("example_id")]
    lone = _scored_run(version, user, [other], ids, [1.0, 1.0, 1.0])
    response = auth_client.get(_url(dataset), _params([runs[0], lone]))
    assert response.status_code == 409, response.content
    assert "share no evaluator" in json.dumps(response.json()).lower()


@pytest.mark.django_db
def test_a_shared_evaluator_with_different_settings_stays_a_conflict(
    auth_client,
    mixed_evaluator_fixture,
):
    dataset, runs, quality, _ = mixed_evaluator_fixture
    wide = runs[1]
    wide.evaluator_versions = copy.deepcopy(wide.evaluator_versions)
    next(b for b in wide.evaluator_versions if b["metric_id"] == str(quality.id))[
        "config_snapshot"
    ] = {"temperature": 1}
    ExperimentRun.no_workspace_objects.filter(pk=wide.pk).update(
        evaluator_versions=wide.evaluator_versions
    )
    response = auth_client.get(_url(dataset), _params(runs, baseline=str(runs[0].id)))
    assert response.status_code == 409, response.content


@pytest.mark.django_db
def test_runs_with_different_plans_and_evaluator_sets_stay_a_conflict(
    auth_client,
    mixed_evaluator_fixture,
    user,
):
    dataset, runs, quality, latency = mixed_evaluator_fixture
    version = runs[0].dataset_version
    ids = [item.example_id for item in version.items.order_by("example_id")]
    short = _scored_run(version, user, [quality, latency], ids[:2], [0.1, 0.2])
    response = auth_client.get(_url(dataset), _params([runs[0], short]))
    assert response.status_code == 409, response.content


# The Summary's "runs are not comparable" answer is a refusal: same 409, same
# legacy fields, plus error {type: "refusal", ...} with a stable code.
_MIXED = (
    "Runs require the same immutable version, trial plan and evaluator "
    "bindings; mixed comparison is not supported."
)
_NO_SHARED = "The selected runs share no evaluator, so there is nothing to compare."


def _legacy_conflict(message):
    """The body the route answered before the refusal envelope, minus error."""
    return {
        "status": False,
        "type": "conflict",
        "code": "error",
        "detail": message,
        "message": message,
        "result": message,
        "details": {"detail": [message]},
    }


def _assert_not_comparable_refusal(response, message):
    from tfc.utils.refusals import is_refusal_body

    assert response.status_code == 409, response.content
    body = response.json()
    assert is_refusal_body(body)
    error = body["error"]
    assert error["type"] == "refusal"
    assert error["kind"] == "input"
    assert error["code"] == "EXPERIMENT_RUNS_NOT_COMPARABLE"
    assert isinstance(error["cause"], str) and error["cause"].strip()
    assert isinstance(error["next"], str) and error["next"].strip()
    assert set(error) <= {"type", "kind", "code", "cause", "next", "docs", "retryable"}
    assert "docs" not in error
    legacy = {key: value for key, value in body.items() if key != "error"}
    assert legacy == _legacy_conflict(message)


@pytest.mark.django_db
def test_runs_on_different_plans_are_a_not_comparable_refusal(
    auth_client,
    mixed_evaluator_fixture,
    user,
):
    dataset, runs, quality, latency = mixed_evaluator_fixture
    version = runs[0].dataset_version
    ids = [item.example_id for item in version.items.order_by("example_id")]
    short = _scored_run(version, user, [quality, latency], ids[:2], [0.1, 0.2])
    response = auth_client.get(_url(dataset), _params([runs[0], short]))
    _assert_not_comparable_refusal(response, _MIXED)


@pytest.mark.django_db
def test_runs_sharing_no_evaluator_are_a_not_comparable_refusal(
    auth_client,
    mixed_evaluator_fixture,
    user,
):
    dataset, runs, _, _ = mixed_evaluator_fixture
    other = _external_metric(dataset, user, "tone", "c" * 64)
    version = runs[0].dataset_version
    ids = [item.example_id for item in version.items.order_by("example_id")]
    lone = _scored_run(version, user, [other], ids, [1.0, 1.0, 1.0])
    response = auth_client.get(_url(dataset), _params([runs[0], lone]))
    _assert_not_comparable_refusal(response, _NO_SHARED)


@pytest.mark.django_db
def test_incomplete_run_evidence_is_not_a_refusal(
    auth_client, analysis_fixture, monkeypatch
):
    # A broken evidence read stays a plain conflict, never promoted to a refusal.
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.views import results_analysis as view
    from tfc.utils.refusals import is_refusal_body

    def broken(*args, **kwargs):
        raise RunWriteError("refused by the store")

    monkeypatch.setattr(view, "_population", broken)
    dataset, runs, _, _ = analysis_fixture
    response = auth_client.get(_url(dataset), _params(runs))
    assert response.status_code == 409, response.content
    assert not is_refusal_body(response.json())
    assert isinstance(response.json()["error"], str)


@pytest.fixture
def two_experiment_runs(organization, workspace, user, prompt_version):
    dataset = make_dataset(organization, workspace, user)
    template = make_code_eval(organization, workspace)
    worlds = [
        make_experiment(dataset, user, prompt_version, name=name)
        for name in ("first", "second")
    ]
    metrics = [world.attach_eval(template) for world in worlds]
    runs = [
        worlds[0].record_run(["a1", "x"], scores=[1.0, 0.0]),
        worlds[1].record_run(["a1", "a2"], scores=[1.0, 1.0]),
    ]
    return dataset, runs, metrics


@pytest.mark.django_db
def test_runs_of_two_experiments_on_one_dataset_are_analysed(
    auth_client, two_experiment_runs
):
    dataset, runs, metrics = two_experiment_runs
    assert runs[0].dataset_version_id != runs[1].dataset_version_id
    selected = ",".join(str(run.id) for run in runs)

    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/analysis/?runs={selected}"
    )

    assert response.status_code == 200, response.data
    result = response.data["result"]
    (metric,) = result["metrics"]
    # The first experiment's own copy names the evaluator both runs share.
    assert metric["key"] == str(metrics[0].id)
    assert metric["name"] == "Expected match"
    assert [value["value"] for value in metric["per_run"]] == [0.5, 1.0]
    (pair,) = metric["vs_baseline"]
    assert pair["availability"]["state"] == "available", pair
    assert (pair["delta"], pair["n"]) == (0.5, 2)
    assert result["unshared_evaluators"] == []

    # The second experiment's own copy names the same evaluator.
    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/analysis/"
        f"?runs={selected}&bmetric={metrics[1].id}"
    )
    assert response.status_code == 200, response.data


@pytest.mark.django_db
def test_the_grid_of_two_experiments_reads_rows_by_column_name(
    auth_client, two_experiment_runs
):
    dataset, runs, metrics = two_experiment_runs
    selected = ",".join(str(run.id) for run in runs)

    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/?runs={selected}"
    )

    assert response.status_code == 200, response.data
    rows = response.data["result"]["rows"]
    assert [row["inputs"]["input"] for row in rows].count("q1") == 1
    assert {
        row["inputs"]["input"]: [
            row["results"][str(run.id)]["scores"][str(metrics[0].id)]["value"]
            for run in runs
        ]
        for row in rows
    } == {"q1": [1.0, 1.0], "q2": [0.0, 1.0]}


@pytest.mark.django_db
def test_different_columns_are_still_not_compared(
    auth_client, organization, workspace, user, prompt_version
):
    dataset = make_dataset(organization, workspace, user)
    template = make_code_eval(organization, workspace)
    first = make_experiment(dataset, user, prompt_version, name="first")
    second = make_experiment(dataset, user, prompt_version, name="second")
    first.attach_eval(template)
    second.attach_eval(
        template,
        config={
            "mapping": {
                "output": "output",
                "expected": str(second.columns["input"].id),
            },
            "reason_column": True,
        },
    )
    runs = [world.record_run(["a1", "a2"], scores=[1, 1]) for world in (first, second)]
    selected = ",".join(str(run.id) for run in runs)

    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/analysis/?runs={selected}"
    )

    assert response.status_code == 409, response.data
