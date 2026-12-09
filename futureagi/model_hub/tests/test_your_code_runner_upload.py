"""The "Your code (SDK / CLI)" runner's requests land on registered routes.

``fixtures/your_code_runner_requests.json`` records what the generated
``run_and_upload.py`` sends, in order, against a fake server. These tests
replay those requests through the real API-key authentication against a real
dataset (two rows, column "question"), a real experiment and a real dataset
version whose items point at those rows, swapping the fixture's fake ids for
real ones. Every request must succeed, the run must finish inside the
experiment, and another organization's key must see none of it.

``YOUR_CODE_RUNNER_FIXTURE`` points the replay at another recording (for
example the runner's earlier requests) without moving the shared fixture.
"""

import copy
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest
from django.urls import Resolver404, resolve
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

FIXTURE = Path(__file__).parent / "fixtures" / "your_code_runner_requests.json"
VALUES = ("What is 2+2?", "Capital of France?")
EXTERNAL_METRICS = "/external-metrics/"


def load_fixture():
    path = Path(os.environ.get("YOUR_CODE_RUNNER_FIXTURE") or FIXTURE)
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def api_client(organization, workspace, user):
    key = OrgApiKey.no_workspace_objects.create(
        name="your-code-runner",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def second_tenant():
    """Another organization whose owner holds a working API key of its own."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    organization = Organization.objects.create(name="Other Organization")
    clear_workspace_context()
    set_workspace_context(organization=organization)
    user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    client = api_client(organization, workspace, user)
    clear_workspace_context()
    return client


@pytest.fixture
def runner_dataset(organization, workspace, user):
    """The dataset the runner reads: its rows, experiment and saved version."""
    fixture = load_fixture()
    assert fixture["columns"] == ["question"]
    dataset = Dataset.no_workspace_objects.create(
        name="your-code-runner-dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset, name="question", data_type="text", source="OTHERS"
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    rows = [
        Row.no_workspace_objects.create(dataset=dataset, order=n)
        for n in range(len(VALUES))
    ]
    for row, value in zip(rows, VALUES, strict=True):
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value=value
        )
    version = create_dataset_version(
        dataset=dataset,
        items=[
            DatasetVersionItemInput(input={"question": value}, legacy_row_id=row.id)
            for row, value in zip(rows, VALUES, strict=True)
        ],
        created_by=user,
        description="rows saved before the runner starts",
    )
    examples = {
        item.legacy_row_id: item.example_id
        for item in version.items.filter(deleted=False)
    }
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="your-code-runner-experiment", dataset=dataset, user=user
    )
    ids = fixture["ids"]
    real = {
        ids["dataset_id"]: str(dataset.id),
        ids["experiment_id"]: str(experiment.id),
        ids["version_id"]: str(version.id),
        ids["run_id"]: str(uuid.uuid4()),
    }
    for fake_row, fake_example, row in zip(
        ids["rows"], ids["example_ids"], rows, strict=True
    ):
        real[fake_row] = str(row.id)
        real[fake_example] = str(examples[row.id])
    return {
        "fixture": fixture,
        "real": real,
        "dataset": dataset,
        "experiment": experiment,
        "version": version,
        "rows": rows,
        "client": api_client(organization, workspace, user),
    }


def swap(value, real):
    """The fixture value with every fake id replaced by its real id."""
    if isinstance(value, str):
        for fake, actual in real.items():
            value = value.replace(fake, actual)
        return value
    if isinstance(value, list):
        return [swap(item, real) for item in value]
    if isinstance(value, dict):
        return {swap(k, real): swap(v, real) for k, v in value.items()}
    return value


def send(client, request, real):
    path = swap(request["path"], real)
    params = swap(copy.deepcopy(request.get("params")), real) or {}
    if "as_of" in params:
        # The recording pins as_of; the real version was saved just now.
        params["as_of"] = datetime.now(UTC).isoformat()
    body = swap(copy.deepcopy(request.get("json")), real)
    if request["method"] == "GET":
        return client.get(path, params)
    assert request["method"] == "POST", request["method"]
    if params:
        path = f"{path}?{urlencode(params)}"
    return client.post(path, body, format="json")


def replay(client, fixture, real):
    """Send every recorded request in order; each one must succeed."""
    ids = fixture["ids"]
    for index, request in enumerate(fixture["requests"]):
        response = send(client, request, real)
        where = f"request {index}: {request['method']} {request['path']}"
        assert 200 <= response.status_code < 300, (
            f"{where} -> {response.status_code} {response.content[:500]!r}"
        )
        if request["method"] == "POST" and request["path"].endswith(EXTERNAL_METRICS):
            result = response.json()["result"]
            real[ids["metric_id"]] = str(result["metric_id"])
            real[ids["evaluator_version_id"]] = str(result["evaluator_version_id"])


def uploaded_items(fixture):
    """Every item the recording uploads to experiment-runs/<run>/results/."""
    return [
        item
        for request in fixture["requests"]
        if request["method"] == "POST" and request["path"].endswith("/results/")
        for item in (request.get("json") or {}).get("items", [])
    ]


def expected_run_status(statuses):
    if statuses == {"completed"}:
        return "completed"
    return "partial" if "completed" in statuses else "failed"


def test_runner_requests_finish_a_run_listed_in_the_experiment(runner_dataset):
    fixture, real = runner_dataset["fixture"], runner_dataset["real"]
    client = runner_dataset["client"]
    replay(client, fixture, real)

    items = uploaded_items(fixture)
    assert items, "the recording uploads no items"
    statuses = [item["status"] for item in items]
    run_id = real[fixture["ids"]["run_id"]]

    detail = client.get(f"/model-hub/experiment-runs/{run_id}/")
    assert detail.status_code == 200, detail.content
    run = detail.json()["result"]
    assert run["status"] == expected_run_status(set(statuses))
    assert run["experiment_id"] == str(runner_dataset["experiment"].id)
    assert run["dataset_version_id"] == str(runner_dataset["version"].id)
    assert run["plan_size"] == len(items)
    for status in ("completed", "failed", "skipped"):
        assert run["item_counts"][status] == statuses.count(status), status
    assert run["item_counts"]["not_started"] == 0

    stored = client.get(
        f"/model-hub/experiment-runs/{run_id}/items/",
        {"limit": 500, "offset": 0, "max_value_bytes": 0},
    )
    assert stored.status_code == 200, stored.content
    example_ids = {swap(item["example_id"], real) for item in items}
    assert {item["example_id"] for item in stored.json()["result"]["items"]} == (
        example_ids
    )
    assert example_ids == {real[fake] for fake in fixture["ids"]["example_ids"]}, (
        "the run should hold both dataset rows"
    )

    listed = client.get(
        f"/model-hub/datasets/{runner_dataset['dataset'].id}/runs/",
        {"experiment_id": str(runner_dataset["experiment"].id), "include": "metrics"},
    )
    assert listed.status_code == 200, listed.content
    runs = {entry["run_id"]: entry for entry in listed.json()["result"]["results"]}
    assert run_id in runs, "the run is missing from the experiment's runs"
    entry = runs[run_id]
    assert sum(
        entry["counts"][status] for status in ("completed", "failed", "skipped")
    ) == len(runner_dataset["rows"])

    scored = [
        ref["value"]
        for item in items
        if item["status"] == "completed" and item.get("error") is None
        for ref in item.get("score_refs") or []
        if ref.get("status") == "assessed"
    ]
    if any(item.get("score_refs") for item in items):
        metric_id = real[fixture["ids"]["metric_id"]]
        assert [pin["metric_id"] for pin in entry["eval_versions"]] == [metric_id]
        assert entry["metrics"][metric_id]["n"] == len(scored)
        assert entry["metrics"][metric_id]["value"] == pytest.approx(
            sum(scored) / len(scored)
        )


def test_another_organizations_key_sees_none_of_the_runner_requests(
    runner_dataset,
):
    fixture, real = runner_dataset["fixture"], runner_dataset["real"]
    replay(runner_dataset["client"], fixture, real)
    run_id = real[fixture["ids"]["run_id"]]
    before = runner_dataset["client"].get(f"/model-hub/experiment-runs/{run_id}/")
    assert before.status_code == 200, before.content

    outsider = second_tenant()
    for index, request in enumerate(fixture["requests"]):
        response = send(outsider, request, real)
        assert response.status_code == 404, (
            f"request {index}: {request['method']} {request['path']} -> "
            f"{response.status_code} {response.content[:500]!r}"
        )

    after = runner_dataset["client"].get(f"/model-hub/experiment-runs/{run_id}/")
    assert after.json()["result"] == before.json()["result"]


def test_old_experiment_results_path_is_not_a_registered_route():
    """The earlier runner posted here; nothing serves it, so the runner moved."""
    experiment_id, run_id = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(Resolver404):
        resolve(f"/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/")
