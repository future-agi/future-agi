"""Connected machine reads and cooperative local-run controls."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    claim_run_item,
    pin_run_plan,
    transition_run,
)
from model_hub.tests.test_dataset_share import member as member

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
AT = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def connected(organization, workspace, user):
    from model_hub.models.runners_connect import ConnectedMachine, LocalRun

    dataset = Dataset.objects.create(
        name="Connected examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.objects.create(dataset=dataset)
    example = DatasetVersionItem.objects.create(dataset_version=version, input={"x": 1})
    run = ExperimentRun.objects.create(dataset_version=version, task_kind="external")
    scope = {"organization_id": organization.id, "workspace_id": workspace.id}
    pin_run_plan(run_id=run.id, expected_items=[(example.example_id, 1)], **scope)
    transition_run(run_id=run.id, status="queued", **scope)
    transition_run(run_id=run.id, status="running", **scope)
    machine = ConnectedMachine.objects.create(
        organization=organization,
        workspace=workspace,
        owner=user,
        name="alice@laptop",
        last_seen_at=AT,
    )
    binding = LocalRun.objects.create(run=run, machine=machine, slots=2, sha="abc1234")
    return SimpleNamespace(
        run=run, example=example, machine=machine, binding=binding, scope=scope
    )


def activity_url(connected):
    return reverse("runners-activity", kwargs={"run_id": connected.run.id})


def control_url(connected):
    return reverse("runners-control", kwargs={"run_id": connected.run.id})


def test_machine_list_is_persisted_and_paginated(
    auth_client, connected, user, monkeypatch
):
    monkeypatch.setattr("django.utils.timezone.now", lambda: AT)
    response = auth_client.get(reverse("runners-machines"), {"limit": 1})
    assert response.status_code == 200
    assert response.json() == {
        "status": True,
        "result": {
            "results": [
                {
                    "id": str(connected.machine.id),
                    "name": "alice@laptop",
                    "status": "online",
                    "last_seen_at": "2026-01-02T00:00:00Z",
                    "owner": {"id": str(user.id), "name": user.name},
                    "you": True,
                    "may_use": True,
                    "agents": [],
                }
            ],
            "count": 1,
            "limit": 1,
            "offset": 0,
            "has_more": False,
        },
    }
    assert (
        auth_client.get(reverse("runners-machines"), {"offset": 1}).json()["result"][
            "results"
        ]
        == []
    )


def test_activity_and_control_are_durable_and_gate_new_claims(auth_client, connected):
    response = auth_client.get(activity_url(connected))
    assert response.status_code == 200
    activity = response.json()["result"]
    assert {
        key: activity[key]
        for key in ("state", "total", "done", "left", "running", "slots", "sha")
    } == {
        "state": "running",
        "total": 1,
        "done": 0,
        "left": 1,
        "running": 0,
        "slots": 2,
        "sha": "abc1234",
    }
    for _ in range(2):
        response = auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        )
        assert response.status_code == 200
        assert response.json()["result"]["state"] == "stopped"
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is True
    with pytest.raises(RunWriteError, match="stopped"):
        claim_run_item(
            run_id=connected.run.id,
            example_id=connected.example.example_id,
            receipt_key="try-one",
            **connected.scope,
        )
    assert (
        auth_client.get(activity_url(connected)).json()["result"]["state"] == "stopped"
    )
    response = auth_client.post(
        control_url(connected), {"action": "resume"}, format="json"
    )
    assert response.status_code == 200
    assert response.json()["result"]["state"] == "running"
    item = claim_run_item(
        run_id=connected.run.id,
        example_id=connected.example.example_id,
        receipt_key="try-one",
        **connected.scope,
    )
    assert item.status == "running"


@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_other_tenants_cannot_read_or_control(
    auth_client, connected, organization, user, scope
):
    other_org = (
        Organization.objects.create(name="Other organization")
        if scope == "organization"
        else organization
    )
    other_workspace = Workspace.objects.create(
        name="Other workspace", organization=other_org, created_by=user
    )
    # Keep the authenticated actor in its original workspace; move all persisted
    # identities out of its scope, including a deliberately mismatched binding.
    dataset = connected.run.dataset_version.dataset
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        organization=other_org, workspace=other_workspace
    )
    type(connected.machine).objects.filter(pk=connected.machine.pk).update(
        organization=other_org, workspace=other_workspace
    )
    assert (
        auth_client.get(reverse("runners-machines")).json()["result"]["results"] == []
    )
    assert auth_client.get(activity_url(connected)).status_code == 404
    assert (
        auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        ).status_code
        == 404
    )
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is False


def test_second_actor_cannot_see_or_mutate_first_actors_run(
    auth_client, connected, user
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name="Independent organization")
    other = type(user).objects.create_user(
        email="other-runner@example.test",
        password="local-test-only",
        name="Other owner",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    space = Workspace.objects.create(
        name="Independent workspace",
        organization=other_org,
        created_by=other,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=other,
        workspace=space,
        role="workspace_admin",
        level=Level.OWNER,
        is_active=True,
        organization_membership=membership,
    )
    auth_client.force_authenticate(user=other)
    auth_client.set_workspace(space)
    assert (
        auth_client.get(reverse("runners-machines")).json()["result"]["results"] == []
    )
    assert auth_client.get(activity_url(connected)).status_code == 404
    for action in ("stop", "resume"):
        assert (
            auth_client.post(
                control_url(connected), {"action": action}, format="json"
            ).status_code
            == 404
        )
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is False


@pytest.mark.parametrize(
    "query", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"workspace_id": "other"}]
)
def test_machine_queries_are_strict(auth_client, query):
    assert auth_client.get(reverse("runners-machines"), query).status_code == 400


@pytest.mark.parametrize(
    "body", [{}, {"action": "cancel"}, {"action": "stop", "extra": True}]
)
def test_controls_are_strict(auth_client, connected, body):
    assert (
        auth_client.post(control_url(connected), body, format="json").status_code == 400
    )
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is False


def test_activity_pagination_and_unknown_fields(auth_client, connected):
    for query in ({"limit": 101}, {"offset": -1}, {"extra": "x"}):
        assert auth_client.get(activity_url(connected), query).status_code == 400
    response = auth_client.get(activity_url(connected), {"limit": 1, "offset": 0})
    assert response.json()["result"]["lines"] == []
    assert response.json()["result"]["has_more"] is False


def test_viewers_cannot_control_and_finished_runs_cannot_resume(
    auth_client, connected, monkeypatch, user
):
    monkeypatch.setattr(type(user), "can_write_to_workspace", lambda *args: False)
    assert (
        auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        ).status_code
        == 403
    )
    monkeypatch.setattr(type(user), "can_write_to_workspace", lambda *args: True)
    ExperimentRun.no_workspace_objects.filter(pk=connected.run.pk).update(
        status="completed", completed_at=AT
    )
    assert (
        auth_client.post(
            control_url(connected), {"action": "resume"}, format="json"
        ).status_code
        == 409
    )


def test_activity_lines_are_bounded_public_execution_records(
    auth_client, connected, monkeypatch
):
    from model_hub.models.experiments import ExperimentRunItem

    monkeypatch.setattr("django.utils.timezone.now", lambda: AT)
    ExperimentRunItem.objects.create(
        run=connected.run,
        example_id=connected.example.example_id,
        status="completed",
        latency_ms=12.5,
        output={"private": "not in activity"},
        metadata={"private": "not in activity"},
    )
    response = auth_client.get(activity_url(connected), {"limit": 1})
    assert response.status_code == 200
    result = response.json()["result"]
    assert (result["done"], result["total"], result["count"], result["has_more"]) == (
        1,
        1,
        1,
        False,
    )
    assert result["lines"] == [
        {
            "row_id": str(connected.example.example_id),
            "row_label": str(connected.example.example_id),
            "trial": 1,
            "at": "2026-01-02T00:00:00Z",
            "code_sha": "abc1234",
            "status": "completed",
            "passed": None,
            "stopped": False,
            "duration_ms": 12.5,
        }
    ]
    assert (
        auth_client.get(activity_url(connected), {"offset": 1}).json()["result"][
            "lines"
        ]
        == []
    )


@pytest.mark.parametrize("status", ["draft", "queued"])
def test_unstarted_run_activity_waits_without_advertising_control(
    auth_client, connected, status
):
    ExperimentRun.no_workspace_objects.filter(pk=connected.run.pk).update(status=status)
    response = auth_client.get(activity_url(connected))
    assert response.status_code == 200
    assert response.json()["result"]["state"] == "waiting"
    assert (
        auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        ).status_code
        == 409
    )


def test_edit_only_member_needs_run_permission_to_control(
    auth_client, connected, member, user
):
    dataset = connected.run.dataset_version.dataset
    access_url = f"/model-hub/datasets/{dataset.pk}/access/"
    assert (
        auth_client.put(
            access_url, {"workspace_level": "edit"}, format="json"
        ).status_code
        == 200
    )
    connected.machine.allow_teammates = True
    connected.machine.save(update_fields=["allow_teammates"])
    auth_client.force_authenticate(user=member)
    for action in ("stop", "resume"):
        response = auth_client.post(
            control_url(connected), {"action": action}, format="json"
        )
        assert response.status_code == 403
        assert response.json()["missing_permission"] == "run"
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is False
    auth_client.force_authenticate(user=user)
    assert (
        auth_client.put(
            access_url, {"workspace_level": "edit_run"}, format="json"
        ).status_code
        == 200
    )
    auth_client.force_authenticate(user=member)
    assert (
        auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        ).status_code
        == 200
    )
    connected.binding.refresh_from_db()
    assert connected.binding.stopped is True


def test_unbound_runs_are_not_controllable(auth_client, connected):
    connected.binding.delete()
    assert auth_client.get(activity_url(connected)).status_code == 404
    assert (
        auth_client.post(
            control_url(connected), {"action": "stop"}, format="json"
        ).status_code
        == 404
    )
