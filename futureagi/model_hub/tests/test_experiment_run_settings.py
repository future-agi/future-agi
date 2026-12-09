"""Release admission and persisted readback for experiment run settings.

Unsupported settings must be refused before writes or dispatch. Supported
settings round-trip through the real Django/Postgres API. Readback and mocked
dispatch are not provider execution or limit-enforcement proof.
"""

from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.tests.test_experiment_run_scope import request_body
from model_hub.tests.test_experiment_v2_results_tenancy import tenants  # noqa: F401
from model_hub.tests.test_experiment_version_params import version_world  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)
CREATE_URL = "/model-hub/experiments/v2/"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"


@pytest.fixture(autouse=True)
def enabled_run_settings(settings):
    settings.EXPERIMENT_SCOPE_ENABLED = True


@pytest.mark.parametrize(
    "run_settings",
    [
        {"trial_reducer": {"kind": "median"}},
    ],
    ids=["median"],
)
def test_unavailable_settings_are_refused_before_writes_or_dispatch(
    auth_client,
    version_world,  # noqa: F811
    run_settings,
):
    before = (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    )
    payload = request_body(version_world, **run_settings)
    with patch(START) as start:
        response = auth_client.post(CREATE_URL, payload, format="json")
    assert response.status_code == 400, response.content
    result = response.json()
    assert result["status"] is False
    assert result["type"] == "validation_error"
    assert result["code"] == "invalid"
    assert result["message"] == "; ".join(
        f"{field}: Unknown field." for field in sorted(run_settings)
    )
    assert result["details"] == {field: ["Unknown field."] for field in run_settings}
    start.assert_not_called()
    assert (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    ) == before


@pytest.mark.parametrize(
    "run_settings",
    [
        {"limits": {"timeout_s": 30}},
        {"limits": {"tokens": 64}},
        {"limits": {"messages": 8}},
        {"limits": {"cost_usd": 0.01}},
        {"error_policy": "zero"},
        {"error_policy": "exclude"},
        {"metadata": {"purpose": "saved settings", "batch": "17"}},
        {"trials": 3},
        {"max_concurrency": 2},
    ],
    ids=[
        "time-limit",
        "tokens",
        "messages",
        "price",
        "zero-policy",
        "exclude-policy",
        "metadata",
        "repeated-rows",
        "parallel-rows",
    ],
)
def test_supported_settings_survive_create_and_detail(
    auth_client,
    version_world,  # noqa: F811
    run_settings,
):
    payload = request_body(version_world, **run_settings)
    with patch(START, return_value="settings-test") as start:
        created = auth_client.post(CREATE_URL, payload, format="json")
    assert created.status_code == 200, created.content
    experiment = ExperimentsTable.no_workspace_objects.get(name=payload["name"])
    experiment.refresh_from_db()
    assert experiment.dataset_id == version_world[0].id
    assert experiment.run_policy == {
        field: run_settings[field]
        for field in ("error_policy", "limits", "trials", "max_concurrency")
        if field in run_settings
    }
    # A separate GET must reconstruct the settings from persisted state, not
    # echo the create payload. Never substitute the serializer's validated_data.
    detail = auth_client.get(f"{CREATE_URL}{experiment.id}/")
    assert detail.status_code == 200, detail.content
    result = detail.json()["result"]
    assert {field: result[field] for field in run_settings} == run_settings
    start.assert_called_once()
    assert start.call_args.kwargs["max_concurrent_rows"] == run_settings.get(
        "max_concurrency", 10
    )


@pytest.mark.parametrize("foreign_scope", ["organization", "workspace"])
def test_run_settings_remain_private_to_the_owner(tenants, foreign_scope):  # noqa: F811
    owner, other = tenants["a"], tenants["b"]
    experiment = owner["exp"]["experiment"]
    url = f"{CREATE_URL}{experiment.id}/"
    owner_read = owner["client"].get(url)
    assert owner_read.status_code == 200, owner_read.content
    original_policy = experiment.run_policy.copy()
    original_metadata = experiment.run_metadata.copy()
    before = (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    )
    client = other["client"]
    if foreign_scope == "workspace":
        # A sibling workspace in the same organization is also outside the
        # experiment's scope, even for the organization's owner.
        sibling = Workspace.objects.create(
            name="Sibling settings workspace",
            organization=owner["org"],
            created_by=owner["user"],
        )
        client = owner["client"]
        client.set_workspace(sibling)
    try:
        with patch(START) as start:
            refused_read = client.get(url)
            refused_write = client.put(
                url, {"metadata": {"purpose": "foreign-write"}}, format="json"
            )
        assert refused_read.status_code == 404, refused_read.content
        assert refused_write.status_code == 404, refused_write.content
        start.assert_not_called()
        for response in (refused_read, refused_write):
            assert experiment.name.encode() not in response.content
        experiment.refresh_from_db()
        assert experiment.run_policy == original_policy
        assert experiment.run_metadata == original_metadata
        assert (
            ExperimentsTable.no_workspace_objects.count(),
            Dataset.no_workspace_objects.count(),
        ) == before
    finally:
        if foreign_scope == "workspace":
            client.set_workspace(owner["workspace"])
    # The same owner can still make a supported settings edit. A denial due
    # to an unusable experiment is not a successful isolation test.
    accepted = owner["client"].put(
        url, {"metadata": {"purpose": "owner-write"}}, format="json"
    )
    assert accepted.status_code == 200, accepted.content
    experiment.refresh_from_db()
    assert experiment.run_metadata["purpose"] == "owner-write"
