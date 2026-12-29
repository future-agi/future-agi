import hashlib
import json
import uuid
from pathlib import Path

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.run_comparison import RunComparisonResponseSerializer
from tfc.constants.levels import Level


def _digest(value):
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _binding():
    return {
        "metric_id": str(uuid.uuid4()),
        "evaluator_version_id": str(uuid.uuid4()),
        "template_id": str(uuid.uuid4()),
        "version_number": 1,
        "binding_config": {"threshold": 0.5},
        "binding_model": "test",
        "prompt_messages": [],
        "config_snapshot": {"temperature": 0},
        "criteria": "quality",
        "model": "test",
        "output_type_normalized": "float",
        "pass_threshold": 0.5,
        "choice_scores": {},
    }


def _run(version, examples, binding, *, items=()):
    identities = sorted(
        [{"example_id": str(ex.example_id), "trial_number": 1} for ex in examples],
        key=lambda item: (item["example_id"], item["trial_number"]),
    )
    plan = {"identities": identities, "plan_hash": _digest(identities)}
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        task_kind="external",
        metadata={"_futureagi_run_write": {"plan": plan}},
        evaluator_versions=[binding],
    )
    for example, value, trace in items:
        score = {
            "metric_id": binding["metric_id"],
            "evaluator_version_id": binding["evaluator_version_id"],
            "status": "assessed",
            "value": value,
        }
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status="completed",
            score_refs=[score],
            trace_id=trace,
            root_span_id=f"span-{trace}" if trace else None,
        )
    return run


def _compare(client, payload, **headers):
    return client.post(
        reverse("experiment-run-compare"), payload, format="json", **headers
    )


def _viewer_headers(user, organization, workspace, key_name):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.VIEWER, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_VIEWER, role="workspace_viewer")
    assert user.can_write_to_workspace(workspace) is False
    slug = key_name.lower().replace(" ", "-")
    key = OrgApiKey.no_workspace_objects.create(
        name=key_name,
        organization=organization,
        user=user,
        type="user",
        workspace=workspace,
        api_key=f"{slug}-pub",
        secret_key=f"{slug}-sec",
    )
    return {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}


@pytest.fixture
def comparison_api_fixture(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison-api-dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": n}
        )
        for n in (1, 2)
    ]
    binding = _binding()
    baseline = _run(
        version,
        examples,
        binding,
        items=((examples[0], 0.2, "trace-b0"), (examples[1], 0.8, "trace-b1")),
    )
    candidate = _run(
        version,
        examples,
        binding,
        items=((examples[0], 0.7, "trace-c0"), (examples[1], 0.3, "trace-c1")),
    )
    return {
        "dataset": dataset,
        "version": version,
        "examples": examples,
        "binding": binding,
        "baseline": baseline,
        "candidate": candidate,
        "scope": {
            "baseline_run_id": str(baseline.id),
            "candidate_run_id": str(candidate.id),
            "metric_id": binding["metric_id"],
        },
    }


@pytest.mark.django_db
def test_compare_route_returns_cases_counts_missing_and_traces(
    auth_client, comparison_api_fixture
):
    fixture = comparison_api_fixture
    response = _compare(auth_client, fixture["scope"])
    assert response.status_code == status.HTTP_200_OK
    contract = RunComparisonResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    result = response.json()["result"]
    assert "release_gate" not in result
    assert "trial_stability" not in result
    assert result["baseline_run_id"] == str(fixture["baseline"].id)
    assert result["candidate_run_id"] == str(fixture["candidate"].id)
    assert result["baseline_counts"] == {
        "expected": 2,
        "recorded": 2,
        "missing": 0,
        "completed": 2,
        "failed": 0,
        "assessed": 2,
    }
    assert result["comparison"]["comparable_count"] == 2
    cases = {case["example_id"]: case for case in result["comparison"]["cases"]}
    assert cases[str(fixture["examples"][0].example_id)]["status"] == "improved"
    assert cases[str(fixture["examples"][1].example_id)]["status"] == "regressed"
    assert result["missing_by_side"] == {"baseline": [], "candidate": []}
    traces = {(t["example_id"], t["trial_number"]): t for t in result["trace_refs"]}
    assert {t["baseline"]["trace_id"] for t in traces.values()} == {
        "trace-b0",
        "trace-b1",
    }
    assert {t["candidate"]["trace_id"] for t in traces.values()} == {
        "trace-c0",
        "trace-c1",
    }


@pytest.mark.django_db
def test_compare_route_does_not_expose_other_organization(
    auth_client, comparison_api_fixture, user
):
    fixture = comparison_api_fixture
    other_org = type(fixture["dataset"].organization).objects.create(name="other-org")
    hidden_dataset = Dataset.no_workspace_objects.create(
        name="other-comparison-dataset",
        organization=other_org,
        workspace=None,
        user=user,
        column_order=[],
        column_config={},
    )
    hidden_version = DatasetVersion.no_workspace_objects.create(dataset=hidden_dataset)
    hidden_example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=hidden_version, input={"hidden": True}
    )
    hidden_run = _run(
        hidden_version,
        [hidden_example],
        fixture["binding"],
        items=((hidden_example, 1.0, "hidden"),),
    )
    response = _compare(
        auth_client,
        {
            "include_trial_stability": True,
            "baseline_run_id": str(fixture["baseline"].id),
            "candidate_run_id": str(hidden_run.id),
            "metric_id": fixture["binding"]["metric_id"],
        },
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["status"] is False


@pytest.mark.django_db
def test_compare_route_rejects_unknown_and_non_finite_input(
    auth_client, comparison_api_fixture
):
    fixture = comparison_api_fixture
    unknown = _compare(auth_client, {**fixture["scope"], "unexpected": True})
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST
    assert "unexpected" in unknown.json()["details"]
    non_finite = _compare(auth_client, {**fixture["scope"], "passing_score": "NaN"})
    assert non_finite.status_code == status.HTTP_400_BAD_REQUEST
    assert "passing_score" in non_finite.json()["details"]


@pytest.mark.django_db
def test_compare_route_rejects_incompatible_runs(auth_client, comparison_api_fixture):
    fixture = comparison_api_fixture
    changed = {**fixture["binding"], "config_snapshot": {"temperature": 1}}
    candidate = _run(
        fixture["version"],
        fixture["examples"],
        changed,
        items=((fixture["examples"][0], 0.7, "changed"),),
    )
    response = _compare(
        auth_client,
        {
            "baseline_run_id": str(fixture["baseline"].id),
            "candidate_run_id": str(candidate.id),
            "metric_id": fixture["binding"]["metric_id"],
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "binding snapshots" in str(response.json())


@pytest.mark.django_db
def test_compare_route_uses_real_api_key_authentication(
    comparison_api_fixture, user, organization, workspace
):
    fixture = comparison_api_fixture
    headers = _viewer_headers(user, organization, workspace, "comparison-api-test-key")
    response = _compare(APIClient(), fixture["scope"], **headers)
    assert response.status_code == status.HTTP_200_OK
    contract = RunComparisonResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    result = response.json()["result"]
    assert result["metric_id"] == fixture["binding"]["metric_id"]
    assert result["baseline_counts"]["assessed"] == 2


@pytest.mark.django_db
def test_compare_route_requires_authentication(api_client, comparison_api_fixture):
    response = _compare(api_client, comparison_api_fixture["scope"])
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field", ["organization_id", "workspace_id", "organization", "workspace"]
)
def test_compare_route_rejects_tenant_fields_in_body(
    auth_client, comparison_api_fixture, field
):
    response = _compare(
        auth_client, {**comparison_api_fixture["scope"], field: str(uuid.uuid4())}
    )
    assert response.status_code == 400
    assert field in response.json()["details"]


@pytest.mark.django_db
@pytest.mark.parametrize("threshold", ["NaN", "Infinity", "-Infinity", True, "invalid"])
def test_compare_route_rejects_non_finite_or_boolean_threshold(
    auth_client, comparison_api_fixture, threshold
):
    response = _compare(
        auth_client, {**comparison_api_fixture["scope"], "passing_score": threshold}
    )
    assert response.status_code == 400
    assert "passing_score" in response.json()["details"]


@pytest.mark.django_db
@pytest.mark.parametrize("legacy_null", [False, True])
def test_compare_route_preserves_default_workspace_scope(
    auth_client, comparison_api_fixture, user, organization, legacy_null
):
    fixture = comparison_api_fixture
    if legacy_null:
        Dataset.no_workspace_objects.filter(id=fixture["dataset"].id).update(
            workspace_id=None
        )
    else:
        other = Workspace.no_workspace_objects.create(
            name="hidden-workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        Dataset.no_workspace_objects.filter(id=fixture["dataset"].id).update(
            workspace=other
        )
    response = _compare(auth_client, fixture["scope"])
    assert response.status_code == (200 if legacy_null else 404)
    if legacy_null:
        assert response.json()["result"]["comparison"]["comparable_count"] == 2
    else:
        assert response.json()["status"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["mixed_workspace", "other_explicit_workspace"])
def test_compare_route_denies_cross_workspace_and_mixed_workspace_runs(
    api_client, comparison_api_fixture, user, organization, workspace, mode
):
    fixture = comparison_api_fixture
    hidden = Workspace.no_workspace_objects.create(
        name=f"hidden-{mode}",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    other_dataset = Dataset.no_workspace_objects.create(
        name="hidden-ws-dataset",
        organization=organization,
        workspace=hidden,
        user=user,
        column_order=[],
        column_config={},
    )
    other_version = DatasetVersion.no_workspace_objects.create(dataset=other_dataset)
    other_ex = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=other_version, input={"case": 1}
    )
    other_run = _run(
        other_version,
        [other_ex],
        fixture["binding"],
        items=((other_ex, 0.9, "trace-other"),),
    )
    explicit_ws = Workspace.no_workspace_objects.create(
        name=f"explicit-{mode}",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=explicit_ws,
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
    )
    key = OrgApiKey.no_workspace_objects.create(
        name=f"ws-key-{mode}",
        organization=organization,
        user=user,
        type="user",
        workspace=explicit_ws,
        api_key=f"ws-pub-{mode}",
        secret_key=f"ws-sec-{mode}",
    )
    headers = {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
        "HTTP_X_WORKSPACE_ID": str(explicit_ws.id),
    }
    payload = {
        "baseline_run_id": str(
            fixture["baseline"].id if mode == "mixed_workspace" else other_run.id
        ),
        "candidate_run_id": str(other_run.id),
        "metric_id": fixture["binding"]["metric_id"],
    }
    response = _compare(api_client, payload, **headers)
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["status"] is False


def test_compare_route_has_typed_checked_in_contract():
    contract = json.loads(
        (
            Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
        ).read_text()
    )
    op = contract["paths"]["/model-hub/experiment-runs/compare/"]["post"]
    assert op["operationId"] == "experiment_runs_compare"
    assert op["x-runtime-request-validation"] is True
    assert op["x-runtime-response-validation"] is True
    req_schema = next(p["schema"] for p in op["parameters"] if p["in"] == "body")
    assert req_schema == {"$ref": "#/definitions/RunComparisonRequest"}
    assert set(contract["definitions"]["RunComparisonRequest"]["properties"]) == {
        "baseline_run_id",
        "candidate_run_id",
        "metric_id",
        "passing_score",
        "higher_is_better",
        "include_trial_stability",
        "release_gate",
        "diff_case",
        "metadata_equals",
        "split_name",
    }
    assert op["responses"]["200"]["schema"] == {
        "$ref": "#/definitions/RunComparisonResponse"
    }
    assert set(contract["definitions"]["RunComparisonResult"]["properties"]) == {
        "baseline_run_id",
        "candidate_run_id",
        "dataset_version_id",
        "metric_id",
        "evaluator_version_id",
        "comparison",
        "baseline_counts",
        "candidate_counts",
        "missing_by_side",
        "trace_refs",
        "release_gate",
        "trial_stability",
        "case_diff",
        "selection",
    }
    assert (
        "comparable_count"
        in contract["definitions"]["RunComparisonSummary"]["properties"]
    )
