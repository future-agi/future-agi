"""A "Your code" (SDK / CLI) run's own results give the run a pass rate and a
median time, on the run header and on the results run list."""

import pytest
from django.urls import reverse
from rest_framework import status

from model_hub.tests.test_dataset_runs import _create, _dataset

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _upload(client, run, examples, outcomes):
    """outcomes: one (status, latency_ms) per example."""
    items = []
    for example, (item_status, latency_ms) in zip(examples, outcomes, strict=True):
        item = {
            "example_id": str(example.example_id),
            "trial_number": 1,
            "receipt_key": f"{run['id']}-{example.example_id}",
            "status": item_status,
            "output": {"answer": 1} if item_status == "completed" else None,
            "latency_ms": latency_ms,
        }
        if item_status == "failed":
            item["error"] = {"kind": "task", "message": "boom"}
        items.append(item)
    response = client.post(
        reverse("external-experiment-run-results", kwargs={"run_id": run["id"]}),
        {"items": items},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()


def _header(client, run):
    response = client.get(
        reverse("experiment-run-detail", kwargs={"run_id": run["id"]})
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    return response.json()["result"]


def _listed(client, dataset, run):
    response = client.get(
        reverse("dataset-results-runs", kwargs={"dataset_id": dataset.id})
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    runs = response.json()["result"]["results"]
    return next(r for r in runs if r["run_id"] == run["id"])


def test_run_header_carries_the_pass_rate_and_median_time_of_its_results(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user, cases=3)
    run = _create(auth_client, version, examples, {"name": "sdk run"})
    _upload(
        auth_client,
        run,
        examples,
        [("completed", 100.0), ("completed", 300.0), ("failed", 200.0)],
    )

    summary = _header(auth_client, run)["summary"]

    assert summary["passed"] == 2 and summary["total"] == 3
    assert summary["pass_rate"] == pytest.approx(2 / 3)
    assert summary["median_latency_ms"] == 200.0


def test_run_header_summary_has_no_numbers_before_any_result(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user, cases=2)
    run = _create(auth_client, version, examples, {"name": "sdk run"})

    summary = _header(auth_client, run)["summary"]

    assert summary == {
        "passed": 0,
        "total": 0,
        "pass_rate": None,
        "median_latency_ms": None,
    }


def test_results_run_list_gives_a_your_code_run_its_name_pass_rate_and_time(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user, cases=2)
    run = _create(auth_client, version, examples, {"name": "sdk run"})
    _upload(auth_client, run, examples, [("completed", 1500.0), ("completed", 2500.0)])

    row = _listed(auth_client, dataset, run)

    assert row["name"] == "sdk run"
    assert row["success_rate"] == {"passed": 2, "total": 2}
    assert row["latency_p50_ms"] == 2000.0


def test_results_run_list_names_an_uploader_run_by_the_label_it_sent(
    auth_client, organization, workspace, user
):
    # The runner script sends {"runner": ..., "label": ...} and no "name".
    dataset, version, examples = _dataset(organization, workspace, user, cases=1)
    run = _create(
        auth_client,
        version,
        examples,
        {"runner": "run_and_upload.py", "label": "nightly check"},
    )

    assert _listed(auth_client, dataset, run)["name"] == "nightly check"


def test_a_run_name_wins_over_the_label_the_uploader_sent(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user, cases=1)
    run = _create(
        auth_client, version, examples, {"name": "named", "label": "labelled"}
    )

    assert _listed(auth_client, dataset, run)["name"] == "named"
