"""Regression tests for public automation rules source-project matching."""

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, AutomationRule
from model_hub.models.choices import (
    AutomationRuleTriggerFrequency,
    DatasetSourceChoices,
    QueueItemSourceType,
)
from model_hub.models.develop_dataset import Dataset
from tracer.models.project import Project
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db


def _full_client(monkeypatch, org, user, ws):
    full_key, full_secret = _mint_api_key(org, user, scope="full", workspace=ws)
    if not any(f.name == "scope" for f in OrgApiKey._meta.get_fields()):
        monkeypatch.setattr(
            OrgApiKey,
            "scope",
            property(lambda self: "full"),
            raising=False,
        )
    return _api_key_client(full_key, full_secret)


def _list_ids(client, project):
    resp = client.get(f"/tracer/public/v1/projects/{project.id}/automation-rules/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return {row["id"]: row for row in resp.json()["data"]}


def test_project_dataset_and_webhook_rules_listed_and_disabled(monkeypatch):
    org, ws, user, project = _make_tenant("ar-proj-dest")
    dataset = Dataset.no_workspace_objects.create(
        name="target-ds",
        organization=org,
        workspace=ws,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    ds_rule = AutomationRule.no_workspace_objects.create(
        name="to-dataset",
        project=project,
        queue=None,
        destination="dataset",
        dataset=dataset,
        column_span_mapping=[{"column_id": "c1", "span_field": "input"}],
        source_type=QueueItemSourceType.TRACE.value,
        conditions={},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    wh_rule = AutomationRule.no_workspace_objects.create(
        name="to-webhook",
        project=project,
        queue=None,
        destination="webhook",
        webhook_url="https://hooks.example.com/ingest",
        webhook_secret="whsec_placeholder_value",
        action_config={"include_io": True},
        source_type=QueueItemSourceType.TRACE.value,
        conditions={},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    client = _full_client(monkeypatch, org, user, ws)

    rows = _list_ids(client, project)
    assert str(ds_rule.id) in rows
    assert rows[str(ds_rule.id)]["destination"] == "dataset"
    assert rows[str(ds_rule.id)]["dataset_id"] == str(dataset.id)
    assert rows[str(ds_rule.id)]["queue_id"] is None

    assert str(wh_rule.id) in rows
    wh_row = rows[str(wh_rule.id)]
    assert wh_row["destination"] == "webhook"
    assert "webhook_url" not in wh_row
    assert "webhook_secret" not in wh_row
    assert "action_config" not in wh_row

    detail = client.get(
        f"/tracer/public/v1/projects/{project.id}/automation-rules/{ds_rule.id}/"
    )
    assert detail.status_code == status.HTTP_200_OK, detail.content

    disable = client.post(
        f"/tracer/public/v1/projects/{project.id}"
        f"/automation-rules/{ds_rule.id}/disable/"
    )
    assert disable.status_code == status.HTTP_200_OK, disable.content
    ds_rule.refresh_from_db()
    assert ds_rule.enabled is False


def test_projectless_queue_rule_with_scope_and_workspace_guard(monkeypatch):
    org, ws_default, user, project = _make_tenant("ar-open-q")
    other_ws = Workspace.no_workspace_objects.create(
        name="ar-open-q-other-ws",
        organization=org,
        is_default=False,
        created_by=user,
    )
    same_ws_queue = AnnotationQueue.no_workspace_objects.create(
        name="unscoped-same-ws",
        organization=org,
        workspace=ws_default,
        project=None,
        created_by=user,
    )
    other_ws_queue = AnnotationQueue.no_workspace_objects.create(
        name="unscoped-other-ws",
        organization=org,
        workspace=other_ws,
        project=None,
        created_by=user,
    )
    same_ws_rule = AutomationRule.no_workspace_objects.create(
        name="open-same-ws",
        queue=same_ws_queue,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": str(project.id)}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    other_ws_rule = AutomationRule.no_workspace_objects.create(
        name="open-other-ws",
        queue=other_ws_queue,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": str(project.id)}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    client = _full_client(monkeypatch, org, user, ws_default)

    rows = _list_ids(client, project)
    assert str(same_ws_rule.id) in rows
    assert str(other_ws_rule.id) not in rows

    detail_ok = client.get(
        f"/tracer/public/v1/projects/{project.id}/automation-rules/{same_ws_rule.id}/"
    )
    assert detail_ok.status_code == status.HTTP_200_OK, detail_ok.content

    disable_ok = client.post(
        f"/tracer/public/v1/projects/{project.id}"
        f"/automation-rules/{same_ws_rule.id}/disable/"
    )
    assert disable_ok.status_code == status.HTTP_200_OK, disable_ok.content

    detail_other = client.get(
        f"/tracer/public/v1/projects/{project.id}/automation-rules/{other_ws_rule.id}/"
    )
    assert detail_other.status_code == status.HTTP_404_NOT_FOUND


def test_default_and_bound_queue_scoping_and_empty_scope_ids(monkeypatch):
    org, ws, user, project_a = _make_tenant("ar-scope-ab")
    project_b = Project.no_workspace_objects.create(
        name="ar-scope-b",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    default_q_a = AnnotationQueue.no_workspace_objects.create(
        name="default-q-a",
        organization=org,
        workspace=ws,
        project=project_a,
        is_default=True,
        created_by=user,
    )
    bound_q_a = AnnotationQueue.no_workspace_objects.create(
        name="bound-q-a",
        organization=org,
        workspace=ws,
        project=project_a,
        is_default=False,
        created_by=user,
    )

    default_to_b = AutomationRule.no_workspace_objects.create(
        name="default-a-scope-b",
        queue=default_q_a,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": str(project_b.id)}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    bound_own = AutomationRule.no_workspace_objects.create(
        name="bound-a-scope-a",
        queue=bound_q_a,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": str(project_a.id)}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    bound_other_scope = AutomationRule.no_workspace_objects.create(
        name="bound-a-scope-b",
        queue=bound_q_a,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": str(project_b.id)}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    null_scope = AutomationRule.no_workspace_objects.create(
        name="default-a-null-scope",
        queue=default_q_a,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": None}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    empty_scope = AutomationRule.no_workspace_objects.create(
        name="default-a-empty-scope",
        queue=default_q_a,
        destination="queue",
        source_type=QueueItemSourceType.TRACE.value,
        conditions={"scope": {"project_id": ""}},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org,
        created_by=user,
    )
    client = _full_client(monkeypatch, org, user, ws)

    rows_a = _list_ids(client, project_a)
    rows_b = _list_ids(client, project_b)

    # Default queue of A with scope B belongs to B, not A.
    assert str(default_to_b.id) in rows_b
    assert str(default_to_b.id) not in rows_a
    assert (
        client.get(
            f"/tracer/public/v1/projects/{project_a.id}"
            f"/automation-rules/{default_to_b.id}/"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Bound non-default queue of A stays under A regardless of scope.
    assert str(bound_own.id) in rows_a
    assert str(bound_other_scope.id) in rows_a
    assert str(bound_other_scope.id) not in rows_b
    assert (
        client.get(
            f"/tracer/public/v1/projects/{project_b.id}"
            f"/automation-rules/{bound_other_scope.id}/"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Null and empty scope project_id fall back to queue's project A.
    assert str(null_scope.id) in rows_a
    assert str(empty_scope.id) in rows_a
