import hashlib
import json
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.run_comparison import RunComparisonResponseSerializer
from model_hub.views.run_comparison import RunComparisonView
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
def gate_api_fixture(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison-gate-dataset",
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
@pytest.mark.parametrize("allowance,verdict", [(0, "fail"), (1, "pass")])
def test_case_release_gate_returns_200_for_a_verdict_without_writes(
    auth_client, gate_api_fixture, allowance, verdict
):
    with CaptureQueriesContext(connection) as queries:
        response = _compare(
            auth_client,
            {
                **gate_api_fixture["scope"],
                "release_gate": {"max_regressions": allowance},
            },
        )
    assert not any(
        q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for q in queries
    )
    assert response.status_code == 200
    assert response.json()["status"] is True
    contract = RunComparisonResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    report = response.json()["result"]["release_gate"]
    assert report["verdict"] == verdict
    assert report["expected_count"] == report["comparable_count"] == 2
    assert report["regression_count"] == 1
    assert report["policy"] == {"max_regressions": allowance, "critical_cases": []}
    assert report["passing_score"] is None
    assert report["higher_is_better"] is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode",
    [
        "candidate_missing",
        "both_missing",
        "invalid_ref",
        "unknown",
        "unsupported",
        "not_assessed",
        "error",
        "failed_task",
    ],
)
def test_case_release_gate_never_passes_incomplete_or_invalid_evidence(
    auth_client, gate_api_fixture, mode
):
    fixture = gate_api_fixture
    identity = fixture["examples"][0].example_id
    items = ExperimentRunItem.no_workspace_objects.filter(example_id=identity)
    if mode in {"candidate_missing", "both_missing"}:
        (
            items if mode == "both_missing" else items.filter(run=fixture["candidate"])
        ).delete()
    elif mode == "failed_task":
        items.filter(run=fixture["candidate"]).update(status="failed")
    else:
        item = items.get(run=fixture["candidate"])
        refs = item.score_refs
        if mode == "invalid_ref":
            refs.append(dict(refs[0]))
        else:
            refs[0]["status"] = mode
        items.filter(id=item.id).update(score_refs=refs)
    response = _compare(
        auth_client,
        {**fixture["scope"], "release_gate": {"max_regressions": 100}},
    )
    assert response.status_code == 200
    report = response.json()["result"]["release_gate"]
    assert report["verdict"] == "fail"
    assert report["expected_count"] == 2
    assert report["comparable_count"] == 1
    assert report["blockers"][0]["example_id"] == str(identity)
    assert report["blockers"][0]["reason"] == {
        "candidate_missing": "missing",
        "both_missing": "missing",
        "invalid_ref": "invalid",
        "failed_task": "error",
    }.get(mode, mode)


_BAD_ID = "00000000-0000-4000-8000-000000000001"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "policy",
    [
        None,
        [],
        {"unknown": True},
        {"max_regressions": -1},
        {"max_regressions": True},
        {"max_regressions": "1"},
        {"max_regressions": 0.5},
        {"max_regressions": "Infinity"},
        {"critical_cases": [{"example_id": "bad", "trial_number": 1}]},
        {"critical_cases": [{"example_id": _BAD_ID, "trial_number": True}]},
        {"critical_cases": [{"example_id": _BAD_ID, "trial_number": 0}]},
        {"critical_cases": [{"example_id": _BAD_ID, "trial_number": 1, "tenant": "x"}]},
    ],
)
def test_case_release_gate_rejects_malformed_policy(
    auth_client, gate_api_fixture, policy
):
    response = _compare(
        auth_client, {**gate_api_fixture["scope"], "release_gate": policy}
    )
    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["duplicate", "outside_plan", "wrong_trial"])
def test_case_release_gate_rejects_ambiguous_or_unknown_critical_case(
    auth_client, gate_api_fixture, mode
):
    identity = {
        "example_id": str(gate_api_fixture["examples"][0].example_id),
        "trial_number": 1,
    }
    critical = [identity]
    if mode == "duplicate":
        critical.append(dict(identity))
    elif mode == "outside_plan":
        identity["example_id"] = str(uuid.uuid4())
    else:
        identity["trial_number"] = 2
    response = _compare(
        auth_client,
        {
            **gate_api_fixture["scope"],
            "release_gate": {"critical_cases": critical},
        },
    )
    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize(
    "higher_is_better,threshold,reason",
    [(True, 0.8, "critical_threshold"), (False, 0.8, "critical_regression")],
)
def test_case_release_gate_honors_critical_case_and_score_direction(
    auth_client, gate_api_fixture, higher_is_better, threshold, reason
):
    critical = {
        "example_id": str(gate_api_fixture["examples"][0].example_id),
        "trial_number": 1,
    }
    response = _compare(
        auth_client,
        {
            **gate_api_fixture["scope"],
            "passing_score": threshold,
            "higher_is_better": higher_is_better,
            "release_gate": {"max_regressions": 1, "critical_cases": [critical]},
        },
    )
    assert response.status_code == 200
    report = response.json()["result"]["release_gate"]
    assert report["verdict"] == "fail"
    assert report["blockers"] == [{**critical, "reason": reason}]


@pytest.mark.django_db
def test_case_release_gate_does_not_require_unrelated_bindings_to_match(
    auth_client, gate_api_fixture
):
    candidate = gate_api_fixture["candidate"]
    candidate.evaluator_versions = [*candidate.evaluator_versions, _binding()]
    candidate.save(update_fields=["evaluator_versions"])
    response = _compare(
        auth_client,
        {**gate_api_fixture["scope"], "release_gate": {"max_regressions": 1}},
    )
    assert response.status_code == 200
    assert response.json()["result"]["release_gate"]["verdict"] == "pass"


@pytest.mark.django_db
@pytest.mark.parametrize("access", ["anonymous", "hidden_workspace", "viewer"])
def test_case_release_gate_preserves_authenticated_read_scope(
    api_client, gate_api_fixture, user, organization, workspace, access
):
    fixture = gate_api_fixture
    headers = (
        _viewer_headers(user, organization, workspace, f"gate-{access}")
        if access != "anonymous"
        else {}
    )
    if access == "hidden_workspace":
        hidden = Workspace.no_workspace_objects.create(
            name="hidden-gate",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        Dataset.no_workspace_objects.filter(id=fixture["dataset"].id).update(
            workspace=hidden
        )
    response = _compare(api_client, {**fixture["scope"], "release_gate": {}}, **headers)
    assert (
        response.status_code
        == {"anonymous": 401, "hidden_workspace": 404, "viewer": 200}[access]
    )
    if access == "viewer":
        assert response.json()["result"]["release_gate"]["verdict"] == "fail"


@pytest.mark.django_db
def test_compare_route_preserves_both_missing_cases(auth_client, gate_api_fixture):
    fixture = gate_api_fixture
    ExperimentRunItem.no_workspace_objects.filter(
        run_id__in=[fixture["baseline"].id, fixture["candidate"].id],
        example_id=fixture["examples"][0].example_id,
    ).delete()
    response = _compare(auth_client, fixture["scope"])
    assert response.status_code == 200
    result = response.json()["result"]
    missing = [
        {"example_id": str(fixture["examples"][0].example_id), "trial_number": 1}
    ]
    assert result["missing_by_side"] == {"baseline": missing, "candidate": missing}
    assert result["baseline_counts"]["missing"] == 1
    assert result["baseline_counts"]["recorded"] == 1
    assert len(result["comparison"]["cases"]) == 1


@pytest.mark.django_db
def test_compare_route_reports_size_refusal_without_partial_results(
    auth_client, gate_api_fixture, monkeypatch
):
    from model_hub.services import persisted_run_comparison

    monkeypatch.setattr(persisted_run_comparison, "_MAX_ITEMS", 1)
    response = _compare(auth_client, gate_api_fixture["scope"])
    assert response.status_code == 400
    assert response.json()["status"] is False
    assert "at most 1 identities" in str(response.json())
    assert "comparison" not in response.json()


@pytest.mark.django_db
def test_compare_route_returns_selected_case_output_diff(auth_client, gate_api_fixture):
    fixture = gate_api_fixture
    example = fixture["examples"][0]
    for run, out in (
        (fixture["baseline"], {"answer": "old", "score": 1.0}),
        (fixture["candidate"], {"score": 1, "answer": "new"}),
    ):
        item = ExperimentRunItem.no_workspace_objects.get(
            run=run, example_id=example.example_id, trial_number=1
        )
        item.output = out
        item.save(update_fields=["output"])
    response = _compare(
        auth_client,
        {
            **fixture["scope"],
            "diff_case": {"example_id": str(example.example_id), "trial_number": 1},
        },
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["case_diff"]["example_id"] == str(example.example_id)
    assert result["case_diff"]["baseline"]["output_state"] == "available"
    assert result["case_diff"]["candidate"]["output_state"] == "available"
    assert result["case_diff"]["output_comparison"] == {
        "status": "changed",
        "missing_side": None,
        "changed_paths": ["/answer"],
        "changed_path_count": 1,
        "truncated": False,
    }
    assert "trace" not in result["case_diff"]


@pytest.mark.django_db
def test_compare_route_keeps_missing_and_failed_output_explicit(
    auth_client, gate_api_fixture
):
    fixture = gate_api_fixture
    example = fixture["examples"][0]
    ExperimentRunItem.no_workspace_objects.filter(
        run=fixture["candidate"], example_id=example.example_id, trial_number=1
    ).update(deleted=True)
    response = _compare(
        auth_client,
        {
            **fixture["scope"],
            "diff_case": {"example_id": str(example.example_id), "trial_number": 1},
        },
    )
    assert response.status_code == status.HTTP_200_OK
    diff = response.json()["result"]["case_diff"]
    assert diff["candidate"]["output_state"] == "missing"
    assert diff["output_comparison"]["missing_side"] == "candidate"
    assert diff["output_comparison"]["status"] == "not_comparable"


@pytest.mark.django_db
def test_compare_route_rejects_out_of_plan_diff_case(auth_client, gate_api_fixture):
    response = _compare(
        auth_client,
        {
            **gate_api_fixture["scope"],
            "diff_case": {"example_id": str(uuid.uuid4()), "trial_number": 1},
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "diff_case identity is not in the pinned run plan" in str(response.json())


@pytest.mark.django_db
def test_compare_route_metadata_slice_reports_selection(auth_client, gate_api_fixture):
    fixture = gate_api_fixture
    ExperimentRunItem.no_workspace_objects.filter(
        run=fixture["baseline"], example_id=fixture["examples"][0].example_id
    ).update(metadata={"cohort": "A", "split_name": "holdout"})
    response = _compare(
        auth_client,
        {
            **fixture["scope"],
            "metadata_equals": {"cohort": "A"},
            "split_name": "holdout",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["selection"] == {
        "total_plan_count": 2,
        "selected_count": 1,
        "metadata_equals": {"cohort": "A"},
        "split_name": "holdout",
    }
    assert result["baseline_counts"]["expected"] == 1
    assert len(result["comparison"]["cases"]) == 1


@pytest.mark.django_db
def test_compare_route_rejects_metadata_slice_over_bound(auth_client, gate_api_fixture):
    response = _compare(
        auth_client,
        {
            **gate_api_fixture["scope"],
            "metadata_equals": {str(i): i for i in range(21)},
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_trial_stability_uses_repeated_trials_and_keeps_missing_both(
    auth_client, gate_api_fixture
):
    fixture = gate_api_fixture
    example, absent = fixture["examples"]
    plan = sorted(
        [
            {"example_id": str(item.example_id), "trial_number": trial}
            for item in (example, absent)
            for trial in (1, 2)
        ],
        key=lambda item: (item["example_id"], item["trial_number"]),
    )
    for run, values in (
        (fixture["baseline"], (0, 1)),
        (fixture["candidate"], (0.5, 0.5)),
    ):
        run.metadata["_futureagi_run_write"]["plan"] = {
            "identities": plan,
            "plan_hash": _digest(plan),
        }
        run.save(update_fields=["metadata"])
        ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
        for trial, value in enumerate(values, 1):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=trial,
                status="completed",
                score_refs=[
                    {
                        "metric_id": fixture["binding"]["metric_id"],
                        "evaluator_version_id": fixture["binding"][
                            "evaluator_version_id"
                        ],
                        "status": "assessed",
                        "value": value,
                    }
                ],
            )
    response = _compare(
        auth_client,
        {**fixture["scope"], "include_trial_stability": True, "release_gate": {}},
    )
    assert response.status_code == status.HTTP_200_OK
    contract = RunComparisonResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    result = response.json()["result"]
    rows = result["trial_stability"]
    assert [row["example_id"] for row in rows] == sorted(
        str(item.example_id) for item in (example, absent)
    )
    by_id = {row["example_id"]: row for row in rows}
    repeated = by_id[str(example.example_id)]
    assert repeated["expected_trial_count"] == 2
    assert repeated["baseline"] == {
        "recorded_trial_count": 2,
        "missing_trial_count": 0,
        "assessed_trial_count": 2,
        "score_average": 0.5,
        "score_min": 0,
        "score_max": 1,
        "score_stddev": 0.5,
    }
    assert repeated["candidate"]["score_average"] == 0.5
    assert repeated["candidate"]["score_stddev"] == 0
    assert repeated["paired"] == {
        "paired_trial_count": 2,
        "delta_average": 0,
        "delta_stddev": 0.5,
    }
    missing = by_id[str(absent.example_id)]
    empty_side = {
        "recorded_trial_count": 0,
        "missing_trial_count": 2,
        "assessed_trial_count": 0,
        "score_average": None,
        "score_min": None,
        "score_max": None,
        "score_stddev": None,
    }
    assert missing["expected_trial_count"] == 2
    assert missing["baseline"] == missing["candidate"] == empty_side
    assert missing["paired"] == {
        "paired_trial_count": 0,
        "delta_average": None,
        "delta_stddev": None,
    }
    assert result["release_gate"]["verdict"] == "fail"
    ordinary = _compare(
        auth_client, {**fixture["scope"], "include_trial_stability": False}
    )
    assert ordinary.status_code == status.HTTP_200_OK
    assert "trial_stability" not in ordinary.json()["result"]
    assert ordinary.json()["result"]["comparison"] == result["comparison"]


@pytest.mark.parametrize("value", [None, [], {}, "invalid"])
@pytest.mark.django_db
def test_trial_stability_rejects_invalid_flag(auth_client, gate_api_fixture, value):
    response = _compare(
        auth_client,
        {**gate_api_fixture["scope"], "include_trial_stability": value},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_compare_route_does_not_fallback_from_denied_auth_organization():
    request = APIRequestFactory().post(
        "/",
        {
            "baseline_run_id": str(uuid.uuid4()),
            "candidate_run_id": str(uuid.uuid4()),
            "metric_id": str(uuid.uuid4()),
        },
        format="json",
    )
    request.organization = None
    user = User(
        email="removed@example.invalid", organization=Organization(id=uuid.uuid4())
    )
    force_authenticate(request, user=user)
    response = RunComparisonView.as_view()(request)
    assert response.status_code == 404
    assert response.data["status"] is False
