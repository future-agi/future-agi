"""Regression tests for dataset-scope validation on annotation automation rules."""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import Organization, User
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
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.annotation_queues import AutomationRuleSerializer
from model_hub.tasks.annotation_automation import run_due_automation_rules
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from model_hub.utils.annotation_queue_helpers import (
    AUTOMATION_RULE_DATASET_SCOPE_ERROR,
    evaluate_rule,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"
FULL_QUEUE_ROLES = [
    AnnotatorRole.ANNOTATOR.value,
    AnnotatorRole.REVIEWER.value,
    AnnotatorRole.MANAGER.value,
]


def _rules_url(queue_id):
    return f"{QUEUE_URL}{queue_id}/automation-rules/"


def _rule_detail_url(queue_id, rule_id):
    return f"{QUEUE_URL}{queue_id}/automation-rules/{rule_id}/"


def _unwrap(data):
    if isinstance(data, dict) and "result" in data:
        return data["result"]
    return data


def _allow_automation_rule_entitlements_if_available():
    stack = ExitStack()
    try:
        entitlements_available = (
            importlib.util.find_spec("ee.usage.services.entitlements") is not None
        )
    except (ModuleNotFoundError, ValueError):
        entitlements_available = False

    if entitlements_available:
        stack.enter_context(
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=SimpleNamespace(allowed=True),
            )
        )
    return stack


def _assert_dataset_scope_error(resp):
    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
    assert resp.data.get("attr") == "conditions"
    details = resp.data.get("details") or {}
    assert "conditions" in details
    assert AUTOMATION_RULE_DATASET_SCOPE_ERROR in str(details["conditions"])


def _create_workspace(organization, created_by, name, *, is_default=False):
    return Workspace.objects.create(
        organization=organization,
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        created_by=created_by,
        is_default=is_default,
    )


def _create_dataset_with_rows(
    organization, workspace, *, name, row_count=2, value_prefix="val"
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


def _create_queue_for_manager(
    organization,
    workspace,
    manager,
    *,
    name,
    dataset=None,
    is_default=False,
):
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
        is_default=is_default,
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


def _dataset_rule_payload(
    dataset_id,
    *,
    name="Dataset intake rule",
    trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
    enabled=True,
):
    return {
        "name": name,
        "source_type": QueueItemSourceType.DATASET_ROW.value,
        "trigger_frequency": trigger_frequency,
        "conditions": {
            "filter": [],
            "scope": {"dataset_id": str(dataset_id)},
        },
        "enabled": enabled,
    }


@pytest.mark.integration
@pytest.mark.api
class TestAutomationRuleDatasetScope:
    """Save-time and evaluation-time dataset workspace checks for automation rules."""

    @pytest.fixture(autouse=True)
    def _allow_entitlements(self):
        with _allow_automation_rule_entitlements_if_available():
            yield

    def test_create_rejects_out_of_scope_datasets_uniformly_and_runs_same_workspace(
        self, organization, user
    ):
        clear_workspace_context()
        ws_a = _create_workspace(organization, user, "rule-scope-ws-a")
        ws_b = _create_workspace(organization, user, "rule-scope-ws-b")
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:6]}"
        )
        other_user = User.objects.create_user(
            email=f"other-org-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Org Owner",
            organization=other_org,
        )
        ws_other_org = _create_workspace(other_org, other_user, "rule-scope-ws-other")

        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="rule-scope-mgr-a"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)

        clear_workspace_context()
        ds_a, rows_a = _create_dataset_with_rows(
            organization,
            ws_a,
            name="Workspace A Dataset",
            row_count=2,
            value_prefix="a",
        )
        ds_a_deleted, _ = _create_dataset_with_rows(
            organization,
            ws_a,
            name="Workspace A Deleted",
            row_count=1,
            value_prefix="d",
        )
        Dataset.no_workspace_objects.filter(pk=ds_a_deleted.pk).update(deleted=True)
        ds_legacy, _ = _create_dataset_with_rows(
            organization, None, name="Legacy Null WS Dataset", row_count=1
        )
        assert ds_legacy.workspace_id is None
        ds_b, rows_b = _create_dataset_with_rows(
            organization,
            ws_b,
            name="Workspace B Secret Dataset",
            row_count=2,
            value_prefix="b",
        )
        ds_other_org, _ = _create_dataset_with_rows(
            other_org,
            ws_other_org,
            name="Other Org Secret Dataset",
            row_count=2,
            value_prefix="o",
        )

        unbound_queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Unbound Queue A"
        )
        default_queue_a = _create_queue_for_manager(
            organization,
            ws_a,
            manager_a,
            name="Default Queue A",
            dataset=ds_a,
            is_default=True,
        )

        unknown_id = uuid.uuid4()
        unknown_resp = client_a.post(
            _rules_url(unbound_queue_a.id),
            _dataset_rule_payload(unknown_id, name="Unknown dataset"),
            format="json",
        )
        _assert_dataset_scope_error(unknown_resp)

        for target_queue in (unbound_queue_a, default_queue_a):
            for forbidden_id, forbidden_name in (
                (ds_b.id, "Workspace B Secret Dataset"),
                (ds_other_org.id, "Other Org Secret Dataset"),
                (ds_a_deleted.id, "Workspace A Deleted"),
                (ds_legacy.id, "Legacy Null WS Dataset"),
            ):
                resp = client_a.post(
                    _rules_url(target_queue.id),
                    _dataset_rule_payload(forbidden_id, name="Forbidden rule"),
                    format="json",
                )
                _assert_dataset_scope_error(resp)
                assert resp.data == unknown_resp.data
                assert forbidden_name not in str(resp.data)

        assert not AutomationRule.objects.filter(
            queue__in=[unbound_queue_a, default_queue_a], deleted=False
        ).exists()

        # Authorized same-workspace hourly rule succeeds and ingests ds_a rows.
        ok_resp = client_a.post(
            _rules_url(unbound_queue_a.id),
            _dataset_rule_payload(ds_a.id, name="Authorized A hourly"),
            format="json",
        )
        assert ok_resp.status_code == status.HTTP_201_CREATED, ok_resp.data

        clear_workspace_context()
        summary = run_due_automation_rules()
        assert summary["checked"] == 1
        assert summary["evaluated"] == 1
        assert summary["errors"] == 0
        assert summary["added"] == 2

        queued_ids = set(
            QueueItem.no_workspace_objects.filter(
                queue=unbound_queue_a, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_ids == {row.id for row in rows_a}
        assert queued_ids.isdisjoint({row.id for row in rows_b})

    def test_default_queue_and_default_workspace_policies_preserved(
        self, organization, workspace, user
    ):
        assert workspace.is_default
        clear_workspace_context()
        ws_a = _create_workspace(organization, user, "def-policy-ws-a")
        ws_b = _create_workspace(organization, user, "def-policy-ws-b")

        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="def-policy-mgr-a"
        )
        manager_default = create_workspace_member(
            organization, workspace, email_prefix="def-policy-mgr-default"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)
        client_default = jwt_workspace_client(manager_default, organization, workspace)

        clear_workspace_context()
        ds_a1, _ = _create_dataset_with_rows(
            organization, ws_a, name="WS A Bound", row_count=1
        )
        ds_a2, rows_a2 = _create_dataset_with_rows(
            organization, ws_a, name="WS A Selected", row_count=2
        )
        ds_default, rows_default = _create_dataset_with_rows(
            organization, workspace, name="Default WS Dataset", row_count=2
        )
        ds_legacy, rows_legacy = _create_dataset_with_rows(
            organization, None, name="Legacy Org Dataset", row_count=2
        )
        assert ds_legacy.workspace_id is None
        ds_b, _ = _create_dataset_with_rows(
            organization, ws_b, name="WS B Dataset", row_count=2
        )

        # Default queue in non-default workspace A allows another dataset in A, not B.
        default_queue_a = _create_queue_for_manager(
            organization,
            ws_a,
            manager_a,
            name="Default Queue WS A",
            dataset=ds_a1,
            is_default=True,
        )
        ok_a = client_a.post(
            _rules_url(default_queue_a.id),
            _dataset_rule_payload(ds_a2.id, name="Default queue selected A2"),
            format="json",
        )
        assert ok_a.status_code == status.HTTP_201_CREATED, ok_a.data

        bad_a = client_a.post(
            _rules_url(default_queue_a.id),
            _dataset_rule_payload(ds_b.id, name="Default queue cross-ws B"),
            format="json",
        )
        _assert_dataset_scope_error(bad_a)

        # Default-workspace queue accepts own + legacy null-workspace datasets, not B.
        default_ws_queue = _create_queue_for_manager(
            organization, workspace, manager_default, name="Default WS Unbound Queue"
        )
        ok_def = client_default.post(
            _rules_url(default_ws_queue.id),
            _dataset_rule_payload(ds_default.id, name="Default WS own dataset"),
            format="json",
        )
        assert ok_def.status_code == status.HTTP_201_CREATED, ok_def.data

        ok_legacy = client_default.post(
            _rules_url(default_ws_queue.id),
            _dataset_rule_payload(ds_legacy.id, name="Default WS legacy dataset"),
            format="json",
        )
        assert ok_legacy.status_code == status.HTTP_201_CREATED, ok_legacy.data

        bad_def = client_default.post(
            _rules_url(default_ws_queue.id),
            _dataset_rule_payload(ds_b.id, name="Default WS cross-ws B"),
            format="json",
        )
        _assert_dataset_scope_error(bad_def)

        clear_workspace_context()
        summary = run_due_automation_rules()
        assert summary["checked"] == 3
        assert summary["evaluated"] == 3
        assert summary["errors"] == 0
        assert summary["added"] == 6

        queued_a = set(
            QueueItem.no_workspace_objects.filter(
                queue=default_queue_a, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_a == {row.id for row in rows_a2}

        queued_default = set(
            QueueItem.no_workspace_objects.filter(
                queue=default_ws_queue, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_default == {row.id for row in rows_default + rows_legacy}

    def test_update_and_partial_update_reject_cross_workspace_and_allow_disable(
        self, organization, user
    ):
        clear_workspace_context()
        ws_a = _create_workspace(organization, user, "upd-scope-ws-a")
        ws_b = _create_workspace(organization, user, "upd-scope-ws-b")
        other_org = Organization.objects.create(
            name=f"Update Other Org {uuid.uuid4().hex[:6]}"
        )
        other_user = User.objects.create_user(
            email=f"upd-other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        ws_other_org = _create_workspace(other_org, other_user, "upd-scope-ws-other")

        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="upd-scope-mgr-a"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)

        clear_workspace_context()
        ds_a1, _ = _create_dataset_with_rows(organization, ws_a, name="Upd A1")
        ds_a2, _ = _create_dataset_with_rows(organization, ws_a, name="Upd A2")
        ds_b, _ = _create_dataset_with_rows(organization, ws_b, name="Upd B")
        ds_other_org, _ = _create_dataset_with_rows(
            other_org, ws_other_org, name="Upd Other Org"
        )
        queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Update Scope Queue A"
        )

        create_resp = client_a.post(
            _rules_url(queue_a.id),
            _dataset_rule_payload(ds_a1.id, name="Valid rule A1"),
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        rule_id = create_resp.data["id"]

        # PATCH and PUT to another workspace or another org are rejected.
        for bad_dataset in (ds_b, ds_other_org):
            bad_conditions = {
                "filter": [],
                "scope": {"dataset_id": str(bad_dataset.id)},
            }
            patch_resp = client_a.patch(
                _rule_detail_url(queue_a.id, rule_id),
                {"conditions": bad_conditions},
                format="json",
            )
            _assert_dataset_scope_error(patch_resp)

            put_resp = client_a.put(
                _rule_detail_url(queue_a.id, rule_id),
                _dataset_rule_payload(bad_dataset.id, name="PUT cross-scope"),
                format="json",
            )
            _assert_dataset_scope_error(put_resp)

        rule = AutomationRule.objects.get(pk=rule_id)
        assert rule.conditions["scope"]["dataset_id"] == str(ds_a1.id)

        # Updating to another dataset in workspace A succeeds.
        ok_patch = client_a.patch(
            _rule_detail_url(queue_a.id, rule_id),
            {"conditions": {"filter": [], "scope": {"dataset_id": str(ds_a2.id)}}},
            format="json",
        )
        assert ok_patch.status_code == status.HTTP_200_OK, ok_patch.data
        rule.refresh_from_db()
        assert rule.conditions["scope"]["dataset_id"] == str(ds_a2.id)

        # Pre-existing invalid rule can be disabled, cannot be re-enabled until fixed.
        legacy_invalid = AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            created_by=manager_a,
            name="Pre-existing invalid rule",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
            trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
            enabled=True,
        )

        disable_resp = client_a.patch(
            _rule_detail_url(queue_a.id, legacy_invalid.id),
            {"enabled": False},
            format="json",
        )
        assert disable_resp.status_code == status.HTTP_200_OK, disable_resp.data
        legacy_invalid.refresh_from_db()
        assert legacy_invalid.enabled is False

        reenable_resp = client_a.patch(
            _rule_detail_url(queue_a.id, legacy_invalid.id),
            {"enabled": True},
            format="json",
        )
        _assert_dataset_scope_error(reenable_resp)
        legacy_invalid.refresh_from_db()
        assert legacy_invalid.enabled is False

        repair_resp = client_a.patch(
            _rule_detail_url(queue_a.id, legacy_invalid.id),
            {
                "conditions": {"filter": [], "scope": {"dataset_id": str(ds_a1.id)}},
                "enabled": True,
            },
            format="json",
        )
        assert repair_resp.status_code == status.HTTP_200_OK, repair_resp.data
        legacy_invalid.refresh_from_db()
        assert legacy_invalid.enabled is True
        assert legacy_invalid.conditions["scope"]["dataset_id"] == str(ds_a1.id)

        # Clearing conditions on a pre-existing invalid rule is also allowed.
        clear_target = AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            created_by=manager_a,
            name="Pre-existing invalid clear target",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
            enabled=True,
        )
        clear_resp = client_a.patch(
            _rule_detail_url(queue_a.id, clear_target.id),
            {"conditions": {}},
            format="json",
        )
        assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.data
        clear_target.refresh_from_db()
        assert clear_target.conditions == {}

    def test_scheduled_worker_rejects_stored_invalid_dataset_rules_without_context(
        self, organization, user
    ):
        clear_workspace_context()
        ws_a = _create_workspace(organization, user, "worker-scope-ws-a")
        ws_b = _create_workspace(organization, user, "worker-scope-ws-b")
        other_org = Organization.objects.create(
            name=f"Worker Other Org {uuid.uuid4().hex[:6]}"
        )
        other_user = User.objects.create_user(
            email=f"worker-other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Worker Other User",
            organization=other_org,
        )
        ws_other_org = _create_workspace(other_org, other_user, "worker-ws-other")

        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="worker-mgr-a"
        )
        clear_workspace_context()
        ds_a, rows_a = _create_dataset_with_rows(
            organization, ws_a, name="Worker A", row_count=2, value_prefix="wa"
        )
        ds_b, rows_b = _create_dataset_with_rows(
            organization, ws_b, name="Worker B", row_count=2, value_prefix="wb"
        )
        ds_legacy, rows_legacy = _create_dataset_with_rows(
            organization, None, name="Worker Legacy Null WS", row_count=2
        )
        assert ds_legacy.workspace_id is None
        ds_other_org, rows_other_org = _create_dataset_with_rows(
            other_org, ws_other_org, name="Worker Other Org DS", row_count=2
        )

        unbound_queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Worker Unbound Queue A"
        )
        default_queue_a = _create_queue_for_manager(
            organization,
            ws_a,
            manager_a,
            name="Worker Default Queue A",
            dataset=ds_a,
            is_default=True,
        )

        invalid_rules = [
            AutomationRule.objects.create(
                queue=unbound_queue_a,
                organization=organization,
                created_by=manager_a,
                name="Stored sibling WS rule",
                source_type=QueueItemSourceType.DATASET_ROW.value,
                conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
                trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
                enabled=True,
            ),
            AutomationRule.objects.create(
                queue=default_queue_a,
                organization=organization,
                created_by=manager_a,
                name="Stored default-queue sibling WS rule",
                source_type=QueueItemSourceType.DATASET_ROW.value,
                conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
                trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
                enabled=True,
            ),
            AutomationRule.objects.create(
                queue=unbound_queue_a,
                organization=organization,
                created_by=manager_a,
                name="Stored null-WS dataset on non-default queue",
                source_type=QueueItemSourceType.DATASET_ROW.value,
                conditions={"filter": [], "scope": {"dataset_id": str(ds_legacy.id)}},
                trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
                enabled=True,
            ),
            AutomationRule.objects.create(
                queue=unbound_queue_a,
                organization=organization,
                created_by=manager_a,
                name="Stored cross-org dataset rule",
                source_type=QueueItemSourceType.DATASET_ROW.value,
                conditions={
                    "filter": [],
                    "scope": {"dataset_id": str(ds_other_org.id)},
                },
                trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
                enabled=True,
            ),
        ]
        valid_rule = AutomationRule.objects.create(
            queue=unbound_queue_a,
            organization=organization,
            created_by=manager_a,
            name="Stored valid WS A rule",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_a.id)}},
            trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
            enabled=True,
        )

        clear_workspace_context()
        with capture_logs() as logs:
            summary = run_due_automation_rules()

        assert summary["checked"] == 5
        assert summary["evaluated"] == 1
        assert summary["errors"] == 4
        assert summary["added"] == 2

        queued_unbound = set(
            QueueItem.no_workspace_objects.filter(
                queue=unbound_queue_a, deleted=False
            ).values_list("dataset_row_id", flat=True)
        )
        assert queued_unbound == {row.id for row in rows_a}
        forbidden_row_ids = {row.id for row in rows_b + rows_legacy + rows_other_org}
        assert queued_unbound.isdisjoint(forbidden_row_ids)
        assert not QueueItem.no_workspace_objects.filter(
            queue=default_queue_a, deleted=False
        ).exists()

        for bad_rule in invalid_rules:
            bad_rule.refresh_from_db()
            assert bad_rule.trigger_count == 0
            assert bad_rule.last_triggered_at is None

        valid_rule.refresh_from_db()
        assert valid_rule.trigger_count == 1
        assert valid_rule.last_triggered_at is not None

        scope_warnings = [
            entry
            for entry in logs
            if entry.get("event") == "automation_rule_dataset_out_of_scope"
        ]
        scheduled_errors = [
            entry
            for entry in logs
            if entry.get("event") == "automation_rule_scheduled_evaluation_error"
            and entry.get("error") == AUTOMATION_RULE_DATASET_SCOPE_ERROR
        ]
        assert len(scope_warnings) == 4
        assert len(scheduled_errors) == 4

    def test_manual_endpoints_direct_serializer_and_null_workspace_queue_scope(
        self, organization, workspace, user
    ):
        assert workspace.is_default
        clear_workspace_context()
        ws_a = _create_workspace(organization, user, "direct-scope-ws-a")
        ws_b = _create_workspace(organization, user, "direct-scope-ws-b")
        manager_a = create_workspace_member(
            organization, ws_a, email_prefix="direct-mgr-a"
        )
        client_a = jwt_workspace_client(manager_a, organization, ws_a)

        clear_workspace_context()
        ds_a, _ = _create_dataset_with_rows(organization, ws_a, name="Direct A")
        ds_b, _ = _create_dataset_with_rows(organization, ws_b, name="Direct B")
        ds_default, _ = _create_dataset_with_rows(
            organization, workspace, name="Direct Default"
        )
        ds_legacy, _ = _create_dataset_with_rows(
            organization, None, name="Direct Legacy"
        )
        assert ds_legacy.workspace_id is None

        queue_a = _create_queue_for_manager(
            organization, ws_a, manager_a, name="Direct Queue A"
        )
        queue_legacy = _create_queue_for_manager(
            organization, None, user, name="Direct Legacy Null-WS Queue"
        )
        assert queue_legacy.workspace_id is None

        # Pre-existing invalid rule fails cleanly on preview and manual evaluate.
        stored_bad = AutomationRule.objects.create(
            queue=queue_a,
            organization=organization,
            created_by=manager_a,
            name="Stored invalid manual",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
            enabled=True,
        )

        preview_resp = client_a.get(
            f"{_rule_detail_url(queue_a.id, stored_bad.id)}preview/"
        )
        assert preview_resp.status_code == status.HTTP_200_OK, preview_resp.data
        preview_result = _unwrap(preview_resp.data)
        assert preview_result["matched"] == 0
        assert preview_result["added"] == 0
        assert preview_result["error"] == AUTOMATION_RULE_DATASET_SCOPE_ERROR

        eval_resp = client_a.post(
            f"{_rule_detail_url(queue_a.id, stored_bad.id)}evaluate/", format="json"
        )
        assert eval_resp.status_code == status.HTTP_200_OK, eval_resp.data
        eval_result = _unwrap(eval_resp.data)
        assert eval_result["matched"] == 0
        assert eval_result["added"] == 0
        assert eval_result["error"] == AUTOMATION_RULE_DATASET_SCOPE_ERROR
        assert not QueueItem.no_workspace_objects.filter(
            queue=queue_a, deleted=False
        ).exists()

        # Direct serializer fails closed with no context and uses destination queue ws.
        clear_workspace_context()
        no_ctx = AutomationRuleSerializer(data=_dataset_rule_payload(ds_a.id))
        assert not no_ctx.is_valid()
        assert "conditions" in no_ctx.errors

        # Queue A's workspace governs even when request.workspace is None.
        org_only_request = SimpleNamespace(
            organization=organization, workspace=None, user=user
        )
        view_ctx = {
            "view": SimpleNamespace(kwargs={"queue_id": str(queue_a.id)}),
            "request": org_only_request,
        }
        view_ctx_bad = AutomationRuleSerializer(
            data=_dataset_rule_payload(ds_b.id),
            context=view_ctx,
        )
        assert not view_ctx_bad.is_valid()
        assert AUTOMATION_RULE_DATASET_SCOPE_ERROR in str(
            view_ctx_bad.errors["conditions"]
        )

        view_ctx_ok = AutomationRuleSerializer(
            data=_dataset_rule_payload(ds_a.id),
            context=view_ctx,
        )
        assert view_ctx_ok.is_valid(), view_ctx_ok.errors

        queue_ctx_bad = AutomationRuleSerializer(
            data=_dataset_rule_payload(ds_b.id),
            context={"queue": queue_a, "request": org_only_request},
        )
        assert not queue_ctx_bad.is_valid()
        assert AUTOMATION_RULE_DATASET_SCOPE_ERROR in str(
            queue_ctx_bad.errors["conditions"]
        )

        queue_ctx_ok = AutomationRuleSerializer(
            data=_dataset_rule_payload(ds_a.id),
            context={"queue": queue_a, "request": org_only_request},
        )
        assert queue_ctx_ok.is_valid(), queue_ctx_ok.errors

        # Null-workspace legacy queue allows default/null-ws datasets, not sibling ws_b.
        for allowed_ds in (ds_default, ds_legacy):
            ok_ser = AutomationRuleSerializer(
                data=_dataset_rule_payload(allowed_ds.id),
                context={"queue": queue_legacy, "request": org_only_request},
            )
            assert ok_ser.is_valid(), ok_ser.errors

        bad_legacy_ser = AutomationRuleSerializer(
            data=_dataset_rule_payload(ds_b.id),
            context={"queue": queue_legacy, "request": org_only_request},
        )
        assert not bad_legacy_ser.is_valid()
        assert AUTOMATION_RULE_DATASET_SCOPE_ERROR in str(
            bad_legacy_ser.errors["conditions"]
        )

        stored_legacy_bad = AutomationRule.objects.create(
            queue=queue_legacy,
            organization=organization,
            created_by=user,
            name="Stored legacy queue targeting non-default ws_b",
            source_type=QueueItemSourceType.DATASET_ROW.value,
            conditions={"filter": [], "scope": {"dataset_id": str(ds_b.id)}},
            enabled=True,
        )
        clear_workspace_context()
        legacy_eval = evaluate_rule(stored_legacy_bad, user=user)
        assert legacy_eval["matched"] == 0
        assert legacy_eval["added"] == 0
        assert legacy_eval["error"] == AUTOMATION_RULE_DATASET_SCOPE_ERROR
        assert not QueueItem.no_workspace_objects.filter(
            queue=queue_legacy, deleted=False
        ).exists()
