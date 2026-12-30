"""Tests for Slice 2: automation actions/destinations/receipts, project automation API,
and pairwise annotation queue serializers & endpoints."""

from __future__ import annotations

import hashlib
import hmac
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
    AutomationRuleReceipt,
    PairwiseAnnotation,
    QueueItem,
)
from model_hub.models.choices import AnnotatorRole, DataTypeChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.annotation_queues import (
    AddPairsSerializer,
    AutomationRuleEvaluateResultSerializer,
    AutomationRuleSerializer,
    PairwiseResultsQuerySerializer,
    SubmitPairwiseSerializer,
)
from model_hub.services import automation_actions, automation_destinations
from model_hub.utils.annotation_queue_helpers import (
    _automation_receipted_ids,
    _record_automation_receipts,
    resolve_source_preview,
)
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project


def _api_call(method, path, *, user, org, ws, data=None):
    factory = APIRequestFactory()
    builder = getattr(factory, method.lower())
    request = builder(path, data, format="json") if data is not None else builder(path)
    request.organization = org
    request.workspace = ws
    force_authenticate(request, user=user)
    match = resolve(request.path)
    return match.func(request, **match.kwargs)


def _setup_tenant():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    user = User.objects.create(
        email=f"mgr-{uuid.uuid4().hex[:8]}@example.com",
        name="Manager",
        organization=org,
        role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        organization=org, user=user, role=OrganizationRoles.ADMIN
    )
    WorkspaceMembership.objects.create(
        workspace=ws, user=user, role=OrganizationRoles.WORKSPACE_ADMIN
    )
    project = Project.no_workspace_objects.create(
        name=f"Proj-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return org, ws, user, project


class TestPairwiseSerializersAndActionsUnit:
    def test_pairwise_serializers_validate_and_reject_bad_inputs(self):
        ser = AddPairsSerializer(
            data={
                "pairs": [
                    {
                        "source_a": {
                            "source_type": "dataset_row",
                            "source_id": str(uuid.uuid4()),
                        },
                        "source_b": {
                            "source_type": "dataset_row",
                            "source_id": str(uuid.uuid4()),
                        },
                    }
                ]
            }
        )
        assert ser.is_valid(), ser.errors

        empty = AddPairsSerializer(data={"pairs": []})
        assert not empty.is_valid()

        vote_ok = SubmitPairwiseSerializer(data={"choice": "A", "comment": "clearer"})
        assert vote_ok.is_valid(), vote_ok.errors
        assert not SubmitPairwiseSerializer(data={"choice": "C"}).is_valid()

        q_ok = PairwiseResultsQuerySerializer(data={"page": 2, "limit": 25})
        assert q_ok.is_valid(), q_ok.errors
        assert not PairwiseResultsQuerySerializer(data={"limit": 500}).is_valid()

    def test_webhook_secret_encrypt_reveal_and_hmac_signature(self):
        raw_secret = "super-secret-signing-key-123456"
        sealed = automation_actions.encrypt_secret(raw_secret)
        assert sealed != raw_secret
        assert raw_secret not in sealed

        fake_rule = AutomationRule(webhook_secret=sealed)
        assert automation_actions.reveal_secret(fake_rule) == raw_secret

        body = b'{"event":"test"}'
        ts = "1700000000"
        sig = automation_actions.signature(raw_secret, ts, body)
        expected = hmac.new(
            raw_secret.encode("utf-8"), f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        assert sig == expected

    def test_merge_tags_dedupes_preserving_order(self):
        assert automation_actions.merge_tags(["a", "b"], ["b", "c", "a"]) == [
            "a",
            "b",
            "c",
        ]


@pytest.mark.django_db
class TestAutomationDestinationsActionsAndPairwiseE2E:
    def test_sample_rule_ids_and_receipts_and_serializer_reset(self):
        org, ws, user, project = _setup_tenant()
        rule = AutomationRule.no_workspace_objects.create(
            name="Tag rule",
            organization=org,
            project=project,
            destination="add_tags",
            action_config={"tags": ["flagged"]},
            source_type="trace",
            sampling_rate=100,
            conditions={"scope": {"project_id": str(project.pk)}},
            created_by=user,
        )
        ids = [f"trace-{i}" for i in range(10)]
        assert automation_destinations.sample_rule_ids(rule, ids) == ids
        rule.sampling_rate = 0
        assert automation_destinations.sample_rule_ids(rule, ids) == []
        rule.sampling_rate = 50
        with patch(
            "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids",
            return_value=["trace-1", "trace-4"],
        ) as sample_mock:
            sampled = automation_destinations.sample_rule_ids(rule, ids)
            assert sampled == ["trace-1", "trace-4"]
            assert sample_mock.call_count == 1

        _record_automation_receipts(rule, ["trace-1", "trace-2"], project_id=project.pk)
        assert _automation_receipted_ids(
            rule, ["trace-1", "trace-2", "trace-3"], project_id=project.pk
        ) == {"trace-1", "trace-2"}

        # Advisory lock acquires and releases cleanly on PG
        with automation_actions.rule_run_lock(rule.pk) as acquired:
            assert acquired is True

        # Changing destination clears old receipts
        ds = Dataset.no_workspace_objects.create(
            name=f"DS-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
        )
        col = Column.no_workspace_objects.create(
            dataset=ds,
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source="OTHERS",
        )

        class _Req:
            def __init__(self, u, o, w):
                self.user = u
                self.organization = o
                self.workspace = w

        ser = AutomationRuleSerializer(
            instance=rule,
            data={
                "destination": "dataset",
                "dataset": str(ds.pk),
                "column_span_mapping": [
                    {"column_id": str(col.pk), "span_field": "input"}
                ],
            },
            partial=True,
            context={"request": _Req(user, org, ws), "project": project},
        )
        assert ser.is_valid(), ser.errors
        ser.save()
        assert AutomationRuleReceipt.objects.filter(rule=rule).count() == 0

    def test_project_automation_rule_api_webhook_and_add_tags(self):
        org, ws, user, project = _setup_tenant()
        # Create add_tags project rule (no annotation queue required)
        resp = _api_call(
            "post",
            f"/model-hub/projects/{project.pk}/automation-rules/",
            user=user,
            org=org,
            ws=ws,
            data={
                "name": "Auto tag errors",
                "destination": "add_tags",
                "source_type": "trace",
                "action_config": {"tags": ["needs-review"]},
                "sampling_rate": 100,
                "conditions": {"filter": []},
            },
        )
        assert resp.status_code == 201, resp.data
        assert resp.data["destination"] == "add_tags"
        assert resp.data["has_webhook_secret"] is False

        # Create webhook project rule (secret encrypted, write-only, never returned)
        with patch(
            "tracer.serializers.eval_task_webhook.validate_webhook_url",
            side_effect=lambda url, **_: url,
        ):
            wh_resp = _api_call(
                "post",
                f"/model-hub/projects/{project.pk}/automation-rules/",
                user=user,
                org=org,
                ws=ws,
                data={
                    "name": "Notify webhook",
                    "destination": "webhook",
                    "source_type": "trace",
                    "webhook_url": "https://hooks.example.com/events",
                    "webhook_secret": "a-very-strong-signing-secret-1234",
                    "action_config": {"include_io": False, "rate_limit_per_hour": 50},
                    "conditions": {"filter": []},
                },
            )
        assert wh_resp.status_code == 201, wh_resp.data
        assert "webhook_secret" not in wh_resp.data
        assert wh_resp.data["has_webhook_secret"] is True
        stored = AutomationRule.no_workspace_objects.get(pk=wh_resp.data["id"])
        assert stored.webhook_secret != "a-very-strong-signing-secret-1234"
        assert (
            automation_actions.reveal_secret(stored)
            == "a-very-strong-signing-secret-1234"
        )

    def test_pairwise_queue_full_lifecycle(self):
        org, ws, user, _ = _setup_tenant()
        ds = Dataset.no_workspace_objects.create(
            name=f"PairDS-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
        )
        col = Column.no_workspace_objects.create(
            dataset=ds,
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source="OTHERS",
        )
        row_a = Row.no_workspace_objects.create(dataset=ds, order=0)
        row_b = Row.no_workspace_objects.create(dataset=ds, order=1)
        Cell.no_workspace_objects.create(dataset=ds, row=row_a, column=col, value="A")
        Cell.no_workspace_objects.create(dataset=ds, row=row_b, column=col, value="B")

        queue = AnnotationQueue.no_workspace_objects.create(
            name=f"PW-{uuid.uuid4().hex[:8]}",
            mode="pairwise",
            status="active",
            organization=org,
            workspace=ws,
            created_by=user,
            annotations_required=1,
        )
        AnnotationQueueAnnotator.no_workspace_objects.update_or_create(
            queue=queue,
            user=user,
            defaults={
                "role": AnnotatorRole.MANAGER.value,
                "roles": [AnnotatorRole.MANAGER.value, AnnotatorRole.ANNOTATOR.value],
            },
        )

        # Reject identical pair
        bad = _api_call(
            "post",
            f"/model-hub/annotation-queues/{queue.pk}/items/add-pairs/",
            user=user,
            org=org,
            ws=ws,
            data={
                "pairs": [
                    {
                        "source_a": {
                            "source_type": "dataset_row",
                            "source_id": str(row_a.pk),
                        },
                        "source_b": {
                            "source_type": "dataset_row",
                            "source_id": str(row_a.pk),
                        },
                    }
                ]
            },
        )
        assert bad.status_code == 400

        # Add valid pair + duplicate pair in same request
        pair_payload = {
            "source_a": {"source_type": "dataset_row", "source_id": str(row_a.pk)},
            "source_b": {"source_type": "dataset_row", "source_id": str(row_b.pk)},
        }
        add_resp = _api_call(
            "post",
            f"/model-hub/annotation-queues/{queue.pk}/items/add-pairs/",
            user=user,
            org=org,
            ws=ws,
            data={"pairs": [pair_payload, pair_payload]},
        )
        assert add_resp.status_code == 200, add_resp.data
        assert add_resp.data["result"]["added"] == 1
        assert add_resp.data["result"]["duplicates"] == 1
        item_id = add_resp.data["result"]["items"][0]["id"]

        # Preview resolves both sides
        item = QueueItem.no_workspace_objects.get(pk=item_id)
        preview = resolve_source_preview(item)
        assert preview["type"] == "pairwise"
        assert "source_a" in preview and "source_b" in preview

        # Submit pairwise vote
        sub_resp = _api_call(
            "post",
            f"/model-hub/annotation-queues/{queue.pk}/items/{item_id}/pairwise/submit/",
            user=user,
            org=org,
            ws=ws,
            data={"choice": "A", "comment": "Better answer"},
        )
        assert sub_resp.status_code == 200, sub_resp.data
        assert sub_resp.data["result"]["choice"] == "A"
        assert (
            PairwiseAnnotation.no_workspace_objects.filter(queue_item=item).count() == 1
        )

        # Fetch pairwise results
        res_resp = _api_call(
            "get",
            f"/model-hub/annotation-queues/{queue.pk}/items/pairwise-results/",
            user=user,
            org=org,
            ws=ws,
        )
        assert res_resp.status_code == 200, res_resp.data
        overall = res_resp.data["result"]["overall"]
        assert overall["total_votes"] == 1
        assert overall["tallies"]["A"] == 1
        assert overall["win_rates"]["A"] == 1.0

    def test_project_automation_rule_entitlement_denied_blocks_create_enable_and_evaluate(
        self,
    ):
        from types import SimpleNamespace

        from model_hub.utils.annotation_queue_helpers import (
            AUTOMATION_RULE_ENTITLEMENT_ERROR,
            _evaluate_rule_inner,
            automation_rule_entitlement_check,
        )

        org, ws, user, project = _setup_tenant()
        denied = SimpleNamespace(
            allowed=False,
            reason="Plan limit reached for automation rules",
        )

        # 1. Creating a project automation rule is denied when can_create denies.
        with patch(
            "ee.usage.services.entitlements.Entitlements.can_create",
            return_value=denied,
        ) as mock_can_create:
            resp = _api_call(
                "post",
                f"/model-hub/projects/{project.pk}/automation-rules/",
                user=user,
                org=org,
                ws=ws,
                data={
                    "name": "Over-limit rule",
                    "destination": "add_tags",
                    "source_type": "trace",
                    "action_config": {"tags": ["needs-review"]},
                    "sampling_rate": 100,
                    "conditions": {"filter": []},
                },
            )
        assert resp.status_code == 403, resp.data
        assert "Plan limit reached for automation rules" in str(resp.data)
        assert (
            AutomationRule.no_workspace_objects.filter(
                organization=org, deleted=False
            ).count()
            == 0
        )
        mock_can_create.assert_called_once_with(str(org.pk), "automation_rules", 0)

        # 2. Enabling an existing disabled rule and scheduler evaluation are both denied.
        rule = AutomationRule.no_workspace_objects.create(
            organization=org,
            project=project,
            name="Disabled rule",
            destination="add_tags",
            source_type="trace",
            action_config={"tags": ["needs-review"]},
            conditions={"filter": []},
            enabled=False,
            created_by=user,
        )
        with patch(
            "ee.usage.services.entitlements.Entitlements.can_create",
            return_value=denied,
        ) as mock_can_create_enable:
            patch_resp = _api_call(
                "patch",
                f"/model-hub/projects/{project.pk}/automation-rules/{rule.pk}/",
                user=user,
                org=org,
                ws=ws,
                data={"enabled": True},
            )
            eval_result = _evaluate_rule_inner(rule, dry_run=True, user=user, cap=10)

        assert patch_resp.status_code == 403, patch_resp.data
        rule.refresh_from_db()
        assert rule.enabled is False
        assert eval_result["error"] == AUTOMATION_RULE_ENTITLEMENT_ERROR
        assert eval_result["matched"] == 0
        assert eval_result["added"] == 0
        assert mock_can_create_enable.call_count == 2

        # 3. OSS fallback: when EE entitlements cannot be imported, check returns None.
        with patch(
            "tfc.ee_gates.get_entitlement_service",
            side_effect=ImportError("no ee"),
        ):
            assert automation_rule_entitlement_check(rule) is None

    def test_project_rule_already_on_can_be_edited_over_the_plan_limit(self):
        org, ws, user, project = _setup_tenant()
        rule = AutomationRule.no_workspace_objects.create(
            organization=org,
            project=project,
            name="Enabled rule",
            destination="add_tags",
            source_type="trace",
            action_config={"tags": ["needs-review"]},
            conditions={"filter": []},
            enabled=True,
            created_by=user,
        )

        with patch(
            "ee.usage.services.entitlements.Entitlements.can_create",
            return_value=SimpleNamespace(allowed=False, reason="Plan limit reached"),
        ):
            resp = _api_call(
                "patch",
                f"/model-hub/projects/{project.pk}/automation-rules/{rule.pk}/",
                user=user,
                org=org,
                ws=ws,
                data={"name": "Renamed rule", "enabled": True},
            )

        assert resp.status_code == 200, resp.data
        rule.refresh_from_db()
        assert rule.name == "Renamed rule"


@pytest.mark.django_db
class TestEvaluateActionRuleOutcome:
    def _evaluate(self, *, delivered, action_config=None):
        org, ws, user, project = _setup_tenant()
        rule = AutomationRule.no_workspace_objects.create(
            name="Webhook rule",
            organization=org,
            project=project,
            destination="webhook",
            source_type="trace",
            webhook_url="https://hooks.example.com/events",
            webhook_secret=automation_actions.encrypt_secret("a-strong-secret-1234"),
            action_config=action_config or {},
            sampling_rate=100,
            conditions={"scope": {"project_id": str(project.pk)}},
            created_by=user,
        )
        selection = automation_destinations.RuleBatch(
            ids=["t1", "t2", "t3"], matched=3, sampled=3
        )
        target = "model_hub.services.automation_actions"
        with (
            patch(
                "model_hub.services.automation_destinations.select_unreceipted",
                return_value=selection,
            ),
            patch(f"{target}.load_source_summaries", return_value={}),
            patch(f"{target}._used_capacity", return_value=0),
            patch(f"{target}._record_attempt", return_value=None),
            patch(f"{target}._receipt", return_value=None),
            patch(f"{target}.deliver", return_value=delivered),
        ):
            return automation_actions.evaluate_action_rule(rule, user)

    def test_all_deliveries_failed_is_partial(self):
        result = self._evaluate(delivered=False)
        assert result["failed"] == 3
        assert result["added"] == 0
        assert result["outcome"] == "partial"
        assert "error" not in result
        data = AutomationRuleEvaluateResultSerializer(result).data
        assert data["failed"] == 3
        assert data["outcome"] == "partial"

    def test_rate_limited_deferred_is_partial(self):
        result = self._evaluate(
            delivered=True, action_config={"rate_limit_per_hour": 1}
        )
        assert result["added"] == 1
        assert result["deferred"] == 2
        assert result["outcome"] == "partial"

    def test_all_delivered_is_complete(self):
        result = self._evaluate(delivered=True)
        assert result["added"] == 3
        assert result["failed"] == 0
        assert "deferred" not in result
        assert result["outcome"] == "complete"
