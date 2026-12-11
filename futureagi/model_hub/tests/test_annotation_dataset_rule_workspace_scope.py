"""Tests scoping dataset-row automation rules and reads to the queue's workspace."""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    AutomationRuleTriggerFrequency,
    DatasetSourceChoices,
    DataTypeChoices,
    QueueItemSourceType,
    QueueItemStatus,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks.annotation_automation import run_due_automation_rules
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from model_hub.utils.annotation_queue_helpers import (
    evaluate_rule,
    resolve_source_content,
    resolve_source_preview,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"
FULL_QUEUE_ROLES = [
    AnnotatorRole.ANNOTATOR.value,
    AnnotatorRole.REVIEWER.value,
    AnnotatorRole.MANAGER.value,
]


def _unwrap(data):
    if isinstance(data, dict) and "result" in data:
        return data["result"]
    return data


def _create_workspace(organization, created_by, name):
    return Workspace.objects.create(
        organization=organization,
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        created_by=created_by,
        is_default=False,
    )


def _create_dataset_with_rows(
    organization, workspace, *, name, row_count=3, value_prefix="val"
):
    dataset = Dataset.objects.create(
        name=name,
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
    )
    column = Column.objects.create(
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    rows = []
    for idx in range(row_count):
        row = Row.objects.create(dataset=dataset, order=idx + 1, metadata={})
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=column,
            value=f"{value_prefix}-{idx}",
        )
        rows.append(row)
    return dataset, rows


def _create_queue_for_manager(organization, workspace, manager, *, name, dataset=None):
    label = AnnotationsLabels.objects.create(
        name=f"lbl-{uuid.uuid4().hex[:6]}",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
    )
    queue = AnnotationQueue.objects.create(
        name=name,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        created_by=manager,
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=0)
    AnnotationQueueAnnotator.objects.update_or_create(
        queue=queue,
        user=manager,
        deleted=False,
        defaults={
            "role": AnnotatorRole.MANAGER.value,
            "roles": FULL_QUEUE_ROLES,
        },
    )
    return queue


@pytest.mark.integration
@pytest.mark.api
class TestDatasetRuleWorkspaceIsolation:
    def test_inline_preview_and_evaluate_isolate_sibling_workspace_datasets(
        self, organization, user
    ):
        ws_a = _create_workspace(organization, user, "ws-a")
        ws_b = _create_workspace(organization, user, "ws-b")
        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="ws-a-manager"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)

        _ds_a, rows_a = _create_dataset_with_rows(
            organization, ws_a, name="a-only", row_count=3, value_prefix="secret-a"
        )
        _ds_b, rows_b = _create_dataset_with_rows(
            organization, ws_b, name="b-only", row_count=3, value_prefix="secret-b"
        )
        queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Queue A Unbound"
        )

        # Sibling-workspace dataset_name rule: preview & evaluate both return 0.
        rule_b_resp = client_a.post(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/",
            {
                "name": "Target B dataset",
                "source_type": "dataset_row",
                "conditions": {
                    "rules": [
                        {"field": "dataset_name", "op": "eq", "value": "b-only"}
                    ]
                },
                "enabled": True,
            },
            format="json",
        )
        assert rule_b_resp.status_code == status.HTTP_201_CREATED, rule_b_resp.data
        rule_b_id = rule_b_resp.data["id"]

        preview_b = client_a.get(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/{rule_b_id}/preview/"
        )
        assert preview_b.status_code == status.HTTP_200_OK, preview_b.data
        assert _unwrap(preview_b.data)["matched"] == 0

        eval_b = client_a.post(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/{rule_b_id}/evaluate/",
            format="json",
        )
        assert eval_b.status_code == status.HTTP_200_OK, eval_b.data
        result_b = _unwrap(eval_b.data)
        assert result_b["matched"] == 0
        assert result_b["added"] == 0
        assert (
            QueueItem.no_workspace_objects.filter(
                queue=queue_a, dataset_row_id__in=[r.id for r in rows_b]
            ).count()
            == 0
        )

        # Broad order rule with no dataset_name still matches strictly ws_a rows.
        rule_order_resp = client_a.post(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/",
            {
                "name": "Order lte 50",
                "source_type": "dataset_row",
                "conditions": {
                    "rules": [{"field": "order", "op": "lte", "value": 50}]
                },
                "enabled": True,
            },
            format="json",
        )
        assert rule_order_resp.status_code == status.HTTP_201_CREATED
        rule_order_id = rule_order_resp.data["id"]

        preview_order = client_a.get(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/{rule_order_id}/preview/"
        )
        assert preview_order.status_code == status.HTTP_200_OK
        assert _unwrap(preview_order.data)["matched"] == 3

        # Authorized ws_a dataset_name rule ingests all 3 ws_a rows.
        rule_a_resp = client_a.post(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/",
            {
                "name": "Target A dataset",
                "source_type": "dataset_row",
                "conditions": {
                    "rules": [
                        {"field": "dataset_name", "op": "eq", "value": "a-only"}
                    ]
                },
                "enabled": True,
            },
            format="json",
        )
        assert rule_a_resp.status_code == status.HTTP_201_CREATED, rule_a_resp.data
        rule_a_id = rule_a_resp.data["id"]

        eval_a = client_a.post(
            f"{QUEUE_URL}{queue_a.id}/automation-rules/{rule_a_id}/evaluate/",
            format="json",
        )
        assert eval_a.status_code == status.HTTP_200_OK, eval_a.data
        result_a = _unwrap(eval_a.data)
        assert result_a["matched"] == 3
        assert result_a["added"] == 3
        queued_ids = set(
            QueueItem.no_workspace_objects.filter(
                queue=queue_a, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_ids == {r.id for r in rows_a}

    def test_scheduled_run_due_automation_rules_blocks_sibling_workspace_rows(
        self, organization, user
    ):
        ws_a = _create_workspace(organization, user, "sched-ws-a")
        ws_b = _create_workspace(organization, user, "sched-ws-b")
        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="sched-a-mgr"
        )
        _ds_a, rows_a = _create_dataset_with_rows(
            organization, ws_a, name="sched-a-ds", row_count=3, value_prefix="sa"
        )
        ds_b, rows_b = _create_dataset_with_rows(
            organization, ws_b, name="sched-b-ds", row_count=3, value_prefix="sb"
        )
        queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Scheduled Queue A"
        )

        # Both legacy and filter-mode hourly rules targeting ws_b must add 0 items.
        AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            workspace=ws_a,
            created_by=manager_a,
            name="Hourly legacy B",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={
                "rules": [
                    {"field": "dataset_name", "op": "eq", "value": "sched-b-ds"}
                ]
            },
            trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
            enabled=True,
        )
        AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            workspace=ws_a,
            created_by=manager_a,
            name="Hourly filter-mode B",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
            trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
            enabled=True,
        )
        AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            workspace=ws_a,
            created_by=manager_a,
            name="Hourly legacy A",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={
                "rules": [
                    {"field": "dataset_name", "op": "eq", "value": "sched-a-ds"}
                ]
            },
            trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
            enabled=True,
        )

        clear_workspace_context()
        run_due_automation_rules()

        queued_ids = set(
            QueueItem.no_workspace_objects.filter(
                queue=queue_a, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_ids == {r.id for r in rows_a}
        assert queued_ids.isdisjoint({r.id for r in rows_b})

    def test_default_workspace_legacy_and_bound_dataset_policies_preserved(
        self, organization, workspace, user
    ):
        assert workspace.is_default
        ws_other = _create_workspace(organization, user, "other-non-default")
        ws_non_default = _create_workspace(organization, user, "non-default")

        clear_workspace_context()
        ds_default, rows_default = _create_dataset_with_rows(
            organization, workspace, name="default-ds", row_count=2
        )
        ds_legacy, rows_legacy = _create_dataset_with_rows(
            organization, None, name="legacy-null-ws-ds", row_count=2
        )
        assert ds_legacy.workspace_id is None
        _ds_other, rows_other = _create_dataset_with_rows(
            organization, ws_other, name="other-ws-ds", row_count=2
        )
        ds_deleted, _rows_deleted = _create_dataset_with_rows(
            organization, workspace, name="deleted-ds", row_count=2
        )
        Dataset.no_workspace_objects.filter(pk=ds_deleted.pk).update(deleted=True)

        # Default unbound queue sees own + legacy null-ws rows, never ws_other.
        default_queue = _create_queue_for_manager(
            organization, workspace, user, name="Default Unbound Queue"
        )
        default_rule = AutomationRule.objects.create(
            queue=default_queue,
            organization=organization,
            workspace=workspace,
            created_by=user,
            name="All visible rows",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"rules": [{"field": "order", "op": "lte", "value": 10}]},
            enabled=True,
        )
        clear_workspace_context()
        res_default = evaluate_rule(default_rule, user=user)
        assert res_default["matched"] == 4
        assert res_default["added"] == 4
        default_ids = set(
            QueueItem.no_workspace_objects.filter(queue=default_queue).values_list(
                "dataset_row_id", flat=True
            )
        )
        assert default_ids == {r.id for r in rows_default + rows_legacy}
        assert default_ids.isdisjoint({r.id for r in rows_other})

        # Non-default workspace queue does NOT see legacy null-workspace rows.
        non_default_queue = _create_queue_for_manager(
            organization, ws_non_default, user, name="Non-Default Unbound Queue"
        )
        non_default_rule = AutomationRule.objects.create(
            queue=non_default_queue,
            organization=organization,
            workspace=ws_non_default,
            created_by=user,
            name="Non-default check",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"rules": [{"field": "order", "op": "lte", "value": 10}]},
            enabled=True,
        )
        res_non_default = evaluate_rule(non_default_rule, user=user)
        assert res_non_default["matched"] == 0
        assert res_non_default["added"] == 0

        # Bound-dataset queue in default workspace still restricts to its bound dataset.
        _ds_extra, _rows_extra = _create_dataset_with_rows(
            organization, workspace, name="extra-default-ds", row_count=2
        )
        bound_queue = _create_queue_for_manager(
            organization,
            workspace,
            user,
            name="Bound Queue",
            dataset=ds_default,
        )
        bound_rule = AutomationRule.objects.create(
            queue=bound_queue,
            organization=organization,
            workspace=workspace,
            created_by=user,
            name="Bound check",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"rules": [{"field": "order", "op": "lte", "value": 10}]},
            enabled=True,
        )
        res_bound = evaluate_rule(bound_rule, user=user)
        assert res_bound["matched"] == 2
        assert res_bound["added"] == 2
        bound_ids = set(
            QueueItem.no_workspace_objects.filter(queue=bound_queue).values_list(
                "dataset_row_id", flat=True
            )
        )
        assert bound_ids == {r.id for r in rows_default}

    def test_annotate_detail_and_export_hide_already_linked_out_of_workspace_rows(
        self, organization, user
    ):
        ws_a = _create_workspace(organization, user, "read-ws-a")
        ws_b = _create_workspace(organization, user, "read-ws-b")
        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="read-a-mgr"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)

        _ds_a, rows_a = _create_dataset_with_rows(
            organization,
            ws_a,
            name="allowed-ds-a",
            row_count=1,
            value_prefix="allowed-cell-a",
        )
        _ds_b, rows_b = _create_dataset_with_rows(
            organization,
            ws_b,
            name="forbidden-ds-b",
            row_count=1,
            value_prefix="forbidden-cell-b",
        )
        queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Read Guard Queue A"
        )

        item_a = QueueItem.objects.create(
            queue=queue_a,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=rows_a[0],
            organization=organization,
            workspace=ws_a,
            status=QueueItemStatus.PENDING.value,
            order=1,
        )
        item_b = QueueItem.objects.create(
            queue=queue_a,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=rows_b[0],
            organization=organization,
            workspace=ws_a,
            status=QueueItemStatus.PENDING.value,
            order=2,
        )
        placeholder = {"type": "dataset_row", "deleted": True}

        detail_b = client_a.get(
            f"{QUEUE_URL}{queue_a.id}/items/{item_b.id}/annotate-detail/"
        )
        assert detail_b.status_code == status.HTTP_200_OK, detail_b.data
        item_b_payload = _unwrap(detail_b.data)["item"]
        assert item_b_payload["source_content"] == placeholder
        assert item_b_payload["source_preview"] == placeholder
        assert "forbidden-cell-b-0" not in detail_b.content.decode()
        assert "forbidden-ds-b" not in detail_b.content.decode()

        detail_a = client_a.get(
            f"{QUEUE_URL}{queue_a.id}/items/{item_a.id}/annotate-detail/"
        )
        assert detail_a.status_code == status.HTTP_200_OK, detail_a.data
        item_a_payload = _unwrap(detail_a.data)["item"]
        assert (
            item_a_payload["source_content"]["fields"]["prompt"] == "allowed-cell-a-0"
        )
        assert item_a_payload["source_preview"]["dataset_name"] == "allowed-ds-a"

        export_resp = client_a.get(f"{QUEUE_URL}{queue_a.id}/export/")
        assert export_resp.status_code == status.HTTP_200_OK, export_resp.data
        exported_by_id = {
            row["item_id"]: row["source"] for row in _unwrap(export_resp.data)
        }
        assert exported_by_id[str(item_b.id)] == placeholder
        assert exported_by_id[str(item_a.id)]["fields"]["prompt"] == "allowed-cell-a-0"
        assert "forbidden-cell-b-0" not in export_resp.content.decode()
        assert "forbidden-ds-b" not in export_resp.content.decode()

        # Cross-org dataset row is also hidden by preview and content resolvers.
        other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:6]}")
        _ds_other_org, rows_other_org = _create_dataset_with_rows(
            other_org, None, name="other-org-ds", row_count=1, value_prefix="other-org"
        )
        cross_org_item = QueueItem.objects.create(
            queue=queue_a,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=rows_other_org[0],
            organization=organization,
            workspace=ws_a,
            status=QueueItemStatus.PENDING.value,
            order=3,
        )
        loaded_cross = QueueItem.no_workspace_objects.select_related(
            "dataset_row__dataset"
        ).get(pk=cross_org_item.pk)
        assert resolve_source_preview(loaded_cross) == placeholder
        assert resolve_source_content(loaded_cross) == placeholder
