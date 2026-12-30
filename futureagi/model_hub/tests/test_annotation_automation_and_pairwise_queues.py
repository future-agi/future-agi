"""Tests for Slice 2: automation actions/destinations/receipts, project automation API,
and pairwise annotation queue serializers & endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from clickhouse_driver.errors import ServerException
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
from model_hub.models.choices import AnnotatorRole, DataTypeChoices, SourceChoices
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
    _CH_TRACE_ID_BATCH,
    AUTOMATION_RULE_FILTER_ERROR_MESSAGE,
    _automation_receipted_ids,
    _record_automation_receipts,
    evaluate_rule,
    resolve_source_preview,
)
from tfc.constants.roles import OrganizationRoles
from tfc.utils.ssrf_guard import HostNotResolved
from tfc.utils.webhook_delivery import WebhookRejected
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import trace_tags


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
class TestWebhookRuleAddress:
    """Who may save a webhook rule reads its address in full. Every other
    reader gets the host and the last four characters."""

    URL = "https://hooks.example.com/services/team/room-1234"
    SHORTENED = "https://hooks.example.com/****1234"

    def _webhook_rule(self):
        org, ws, admin, project = _setup_tenant()
        queue = AnnotationQueue.no_workspace_objects.create(
            name=f"Hooks-{uuid.uuid4().hex[:8]}",
            status="active",
            organization=org,
            workspace=ws,
            created_by=admin,
        )
        rule = AutomationRule.no_workspace_objects.create(
            organization=org,
            queue=queue,
            project=project,
            name="Notify webhook",
            destination="webhook",
            source_type="trace",
            webhook_url=self.URL,
            webhook_secret=automation_actions.encrypt_secret("a-strong-signing-secret"),
            action_config={"include_io": False, "rate_limit_per_hour": 50},
            conditions={"scope": {"project_id": str(project.pk)}, "filter": []},
            created_by=admin,
        )
        return org, ws, admin, rule

    def _member(self, org, ws, queue, workspace_role, queue_role):
        user = User.objects.create(
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            name="Member",
            organization=org,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            organization=org, user=user, role=OrganizationRoles.MEMBER
        )
        WorkspaceMembership.objects.create(workspace=ws, user=user, role=workspace_role)
        if queue_role:
            AnnotationQueueAnnotator.no_workspace_objects.create(
                queue=queue, user=user, role=queue_role, roles=[queue_role]
            )
        return user

    def _patch(self, path, url, **caller):
        with patch(
            "tracer.serializers.eval_task_webhook.validate_webhook_url",
            side_effect=lambda value, **_: value,
        ):
            return _api_call("patch", path, data={"webhook_url": url}, **caller)

    @pytest.mark.parametrize(
        ("workspace_role", "queue_role"),
        [
            (OrganizationRoles.WORKSPACE_VIEWER, None),
            (OrganizationRoles.WORKSPACE_VIEWER, AnnotatorRole.MANAGER.value),
            (OrganizationRoles.WORKSPACE_MEMBER, None),
            (OrganizationRoles.WORKSPACE_MEMBER, AnnotatorRole.ANNOTATOR.value),
        ],
    )
    def test_a_reader_who_cannot_save_the_rule_gets_a_shortened_address(
        self, workspace_role, queue_role
    ):
        org, ws, _, rule = self._webhook_rule()
        reader = self._member(org, ws, rule.queue, workspace_role, queue_role)
        caller = {"user": reader, "org": org, "ws": ws}
        rules = f"/model-hub/annotation-queues/{rule.queue_id}/automation-rules/"

        listed = _api_call("get", rules, **caller)
        detail = _api_call("get", f"{rules}{rule.pk}/", **caller)

        assert listed.status_code == 200, listed.data
        assert [r["webhook_url"] for r in listed.data["results"]] == [self.SHORTENED]
        assert detail.status_code == 200, detail.data
        assert detail.data["webhook_url"] == self.SHORTENED
        # The shortened address never replaces the saved one.
        refused = self._patch(f"{rules}{rule.pk}/", self.SHORTENED, **caller)
        assert refused.status_code in (400, 403), refused.data
        rule.refresh_from_db()
        assert rule.webhook_url == self.URL

    def test_a_queue_manager_reads_the_address_and_can_send_it_back(self):
        org, ws, admin, rule = self._webhook_rule()
        manager = self._member(
            org,
            ws,
            rule.queue,
            OrganizationRoles.WORKSPACE_MEMBER,
            AnnotatorRole.MANAGER.value,
        )
        rules = f"/model-hub/annotation-queues/{rule.queue_id}/automation-rules/"
        for user in (manager, admin):
            caller = {"user": user, "org": org, "ws": ws}
            listed = _api_call("get", rules, **caller)
            assert [r["webhook_url"] for r in listed.data["results"]] == [self.URL]
            detail = _api_call("get", f"{rules}{rule.pk}/", **caller)
            assert detail.data["webhook_url"] == self.URL

            saved = self._patch(
                f"{rules}{rule.pk}/", detail.data["webhook_url"], **caller
            )
            assert saved.status_code == 200, saved.data
            assert saved.data["webhook_url"] == self.URL
            rule.refresh_from_db()
            assert rule.webhook_url == self.URL

    def test_a_shortened_address_sent_back_keeps_the_saved_one(self):
        org, ws, admin, rule = self._webhook_rule()
        path = (
            f"/model-hub/annotation-queues/{rule.queue_id}/automation-rules/{rule.pk}/"
        )

        saved = self._patch(path, self.SHORTENED, user=admin, org=org, ws=ws)

        assert saved.status_code == 200, saved.data
        assert saved.data["webhook_url"] == self.URL
        rule.refresh_from_db()
        assert rule.webhook_url == self.URL

    def test_the_project_list_follows_the_same_rule(self):
        org, ws, admin, rule = self._webhook_rule()
        writer = self._member(
            org, ws, rule.queue, OrganizationRoles.WORKSPACE_MEMBER, None
        )
        rules = f"/model-hub/projects/{rule.project_id}/automation-rules/"
        for user, shown in ((writer, self.SHORTENED), (admin, self.URL)):
            listed = _api_call("get", rules, user=user, org=org, ws=ws)
            assert listed.status_code == 200, listed.data
            assert [r["webhook_url"] for r in listed.data["results"]] == [shown]

        # A rule without a queue belongs to everyone who may write to the project.
        AutomationRule.no_workspace_objects.filter(pk=rule.pk).update(queue=None)
        listed = _api_call("get", rules, user=writer, org=org, ws=ws)
        assert [r["webhook_url"] for r in listed.data["results"]] == [self.URL]


class _BatchReader:
    """``get_reader()`` stand-in recording how many ids each statement binds."""

    def __init__(self, error=None):
        self.batches = []
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def roots_by_trace_ids(self, trace_ids, **_scope):
        self.batches.append(len(trace_ids))
        if self.error:
            raise self.error
        return [
            SimpleNamespace(id=f"root-{trace_id}", trace_id=trace_id, name="root")
            for trace_id in trace_ids
        ]

    def list_by_ids(self, span_ids, **_scope):
        self.batches.append(len(span_ids))
        return [
            SimpleNamespace(id=span_id, trace_id=f"trace-of-{span_id}", name="span")
            for span_id in span_ids
        ]


# Two full batches and one id: more than one statement may bind.
_MANY_IDS = [f"id-{index}" for index in range(2 * _CH_TRACE_ID_BATCH + 1)]
_MANY_BATCHES = [_CH_TRACE_ID_BATCH, _CH_TRACE_ID_BATCH, 1]


@pytest.mark.django_db
def test_a_webhook_run_answers_how_many_failed_and_how_many_wait():
    """The rule lists put these counts in words (rule-run-problem.js)."""
    org, ws, user, project = _setup_tenant()
    rule = AutomationRule.no_workspace_objects.create(
        organization=org,
        project=project,
        name="Notify webhook",
        destination="webhook",
        source_type="trace",
        webhook_url="https://hooks.example.com/events",
        webhook_secret=automation_actions.encrypt_secret("a-strong-signing-secret"),
        action_config={"include_io": False, "rate_limit_per_hour": 2},
        conditions={"scope": {"project_id": str(project.pk)}, "filter": []},
        created_by=user,
    )
    matches = [str(uuid.uuid4()) for _ in range(5)]

    def run():
        selection = automation_destinations.RuleBatch(
            ids=matches, matched=5, sampled=5
        )
        with (
            patch.object(
                automation_destinations, "select_unreceipted", return_value=selection
            ),
            patch.object(automation_actions, "load_source_summaries", return_value={}),
            patch.object(automation_actions, "deliver", return_value=False),
        ):
            answer = _api_call(
                "post",
                f"/model-hub/projects/{project.pk}/automation-rules/{rule.pk}/evaluate/",
                user=user,
                org=org,
                ws=ws,
                data={},
            )
        assert answer.status_code == 200, answer.data
        return answer.data

    counts = {
        "matched": 5,
        "sampled": 5,
        "added": 0,
        "duplicates": 0,
        "outcome": "partial",
    }
    assert run() == {**counts, "failed": 2, "deferred": 3}
    # The two failed ones used up the hour's limit.
    assert run() == {**counts, "failed": 0, "deferred": 5}


class _Receiver:
    """``post_webhook`` stand-in: answers each POST with the next outcome."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.asked = 0

    def __call__(self, url, **_kwargs):
        outcome = self.outcomes[min(self.asked, len(self.outcomes) - 1)]
        self.asked += 1
        if outcome is not None:
            raise outcome
        return 200


_NO_CONNECTION = ConnectionError("refused")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("outcomes", "asked", "answer"),
    [
        # The first item is tried three times, the next two once each.
        ([_NO_CONNECTION], 5, {"added": 0, "failed": 3, "deferred": 7}),
        ([WebhookRejected(503)], 5, {"added": 0, "failed": 3, "deferred": 7}),
        # A host that is not found is asked once for each item.
        ([HostNotResolved("no host")], 3, {"added": 0, "failed": 3, "deferred": 7}),
        # A receiver that refuses the items has answered: every item is tried.
        ([WebhookRejected(400)], 30, {"added": 0, "failed": 10}),
        # One item without an answer does not stop the run.
        ([*[_NO_CONNECTION] * 3, None], 12, {"added": 9, "failed": 1}),
    ],
)
def test_a_webhook_run_stops_when_the_receiver_does_not_answer(
    monkeypatch, outcomes, asked, answer
):
    org, ws, user, project = _setup_tenant()
    rule = AutomationRule.no_workspace_objects.create(
        organization=org,
        project=project,
        name="Notify webhook",
        destination="webhook",
        source_type="trace",
        webhook_url="https://hooks.example.com/events",
        webhook_secret=automation_actions.encrypt_secret("a-strong-signing-secret"),
        action_config={"include_io": False},
        conditions={"scope": {"project_id": str(project.pk)}, "filter": []},
        created_by=user,
    )
    selection = automation_destinations.RuleBatch(
        ids=[str(uuid.uuid4()) for _ in range(10)], matched=10, sampled=10
    )
    receiver = _Receiver(*outcomes)
    monkeypatch.setattr(automation_actions, "post_webhook", receiver)
    monkeypatch.setattr(automation_actions, "_sleep", lambda _seconds: None)
    monkeypatch.setattr(automation_actions, "load_source_summaries", lambda *_: {})
    monkeypatch.setattr(
        automation_destinations, "select_unreceipted", lambda *_, **__: selection
    )

    response = _api_call(
        "post",
        f"/model-hub/projects/{project.pk}/automation-rules/{rule.pk}/evaluate/",
        user=user,
        org=org,
        ws=ws,
        data={},
    )

    assert response.status_code == 200, response.data
    # Every case leaves items that failed or wait.
    counts = {"matched": 10, "sampled": 10, "duplicates": 0, "outcome": "partial"}
    assert response.data == {**counts, **answer}
    assert receiver.asked == asked


@pytest.mark.django_db
@pytest.mark.parametrize("destination", ["webhook", "add_tags"])
def test_run_now_answers_soon_and_a_scheduled_run_takes_its_time(
    monkeypatch, destination
):
    org, ws, user, project = _setup_tenant()
    rule = AutomationRule.no_workspace_objects.create(
        organization=org,
        project=project,
        name="Slow rule",
        destination=destination,
        source_type="trace",
        webhook_url="https://hooks.example.com/events",
        webhook_secret=automation_actions.encrypt_secret("a-strong-signing-secret"),
        action_config={"include_io": False, "tags": ["slow"]},
        conditions={"scope": {"project_id": str(project.pk)}, "filter": []},
        created_by=user,
    )
    clock = SimpleNamespace(now=0.0)

    orders = []

    def shuffle(selected):
        selected.reverse()
        orders.append(list(selected))

    def takes_ten_seconds(*_args, **_kwargs):
        clock.now += 10
        return True

    # Each run takes its items in a new order, so none waits for ever.
    monkeypatch.setattr(automation_actions.random, "shuffle", shuffle)
    monkeypatch.setattr(
        automation_actions,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, time=time.time),
    )
    monkeypatch.setattr(automation_actions, "deliver", takes_ten_seconds)
    monkeypatch.setattr(automation_actions, "add_trace_tags", takes_ten_seconds)
    monkeypatch.setattr(automation_actions, "load_source_summaries", lambda *_: {})

    def run(**kwargs):
        selection = automation_destinations.RuleBatch(
            ids=[str(uuid.uuid4()) for _ in range(5)], matched=5, sampled=5
        )
        monkeypatch.setattr(
            automation_destinations, "select_unreceipted", lambda *_, **__: selection
        )
        return evaluate_rule(rule, user=user, **kwargs)

    counts = {"matched": 5, "sampled": 5, "duplicates": 0, "failed": 0}
    partial = {**counts, "outcome": "partial"}
    assert run(run_now=True) == {**partial, "added": 2, "deferred": 3}
    sent = AutomationRuleReceipt.objects.filter(rule=rule)
    assert set(sent.values_list("source_id", flat=True)) == set(orders[0][:2])
    assert run() == {**counts, "added": 5, "outcome": "complete"}

    # Reading the items' details may use up the time: one item is sent anyway.
    def slow_details(*_args):
        clock.now += 60
        return {}

    if destination == "webhook":
        monkeypatch.setattr(automation_actions, "load_source_summaries", slow_details)
        assert run(run_now=True) == {**partial, "added": 1, "deferred": 4}


@pytest.mark.parametrize("source_type", ["trace", "observation_span"])
def test_webhook_summaries_are_read_in_batches(monkeypatch, source_type):
    reader = _BatchReader()
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    summaries = automation_actions.load_source_summaries(
        SimpleNamespace(source_type=source_type),
        SimpleNamespace(pk=uuid.uuid4(), organization_id=uuid.uuid4()),
        _MANY_IDS,
        include_io=False,
    )

    assert reader.batches == _MANY_BATCHES
    assert list(summaries) == _MANY_IDS


@pytest.mark.django_db
class TestDatasetRuleTraceRoots:
    def _run(self, reader, left_out=0):
        """Run a trace rule that selected ``_MANY_IDS``; returns the result and
        the spies of the row write and the receipts."""
        org, ws, user, project = _setup_tenant()
        dataset = Dataset.no_workspace_objects.create(
            name=f"DS-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
        )
        rule = SimpleNamespace(
            pk=uuid.uuid4(),
            enabled=True,
            sampling_rate=100,
            source_type="trace",
            organization_id=org.pk,
            column_span_mapping=[],
        )
        selection = automation_destinations.RuleBatch(
            ids=list(_MANY_IDS), matched=len(_MANY_IDS), sampled=len(_MANY_IDS)
        )
        with (
            patch.object(
                automation_destinations,
                "resolve_destination_scope",
                return_value=(project, dataset, ws),
            ),
            patch.object(
                automation_destinations, "select_unreceipted", return_value=selection
            ),
            patch.object(
                automation_destinations,
                "write_dataset_spans",
                return_value={"left_out": left_out},
            ) as write,
            patch.object(automation_destinations, "record_receipts") as receipts,
            patch("model_hub.utils.annotation_queue_helpers._update_rule_stats"),
            patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        ):
            result = automation_destinations.evaluate_dataset_rule(rule, user)
        return result, write, receipts

    def test_rows_the_dataset_schema_refuses_are_not_counted_as_added(self):
        result, _, receipts = self._run(_BatchReader(), left_out=2)

        assert result["added"] == len(_MANY_IDS) - 2
        # They are settled: the next run does not offer them again.
        assert receipts.call_args.args[1] == _MANY_IDS

    def test_roots_are_read_in_batches_and_all_written(self):
        reader = _BatchReader()

        result, write, receipts = self._run(reader)

        assert reader.batches == _MANY_BATCHES
        assert result["added"] == len(_MANY_IDS)
        assert write.call_args.args[0] == [f"root-{item}" for item in _MANY_IDS]
        assert receipts.call_args.args[1] == _MANY_IDS

    def test_an_unavailable_store_is_a_rule_error_and_writes_nothing(self):
        reader = _BatchReader(error=ServerException("memory limit", code=241))

        result, write, receipts = self._run(reader)

        assert result["error"] == AUTOMATION_RULE_FILTER_ERROR_MESSAGE
        assert result["added"] == 0
        write.assert_not_called()
        receipts.assert_not_called()

    def test_a_programming_error_is_raised(self):
        with pytest.raises(KeyError):
            self._run(_BatchReader(error=KeyError("bug")))


class _InputReader(_BatchReader):
    """``get_reader()`` stand-in for spans whose input is ``value``."""

    def __init__(self, value):
        super().__init__()
        self.value = value

    def list_by_ids(self, span_ids, **_scope):
        return [{"id": sid, "trace_id": f"trace-of-{sid}"} for sid in span_ids]

    def export_fields_by_ids(self, span_ids, _fields, **_scope):
        return {sid: {"id": sid, "input": self.value} for sid in span_ids}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("enforce", "value", "declared", "cell"),
    [
        # Text in a JSON column has to parse in a dataset that rejects.
        ("reject", "Hello", {"type": "string"}, '"Hello"'),
        ("reject", '{"text": "Hello"}', {"type": "object"}, '{"text": "Hello"}'),
        ("reject", "Hello", {"type": "object"}, None),
        ("off", "Hello", {"type": "string"}, "Hello"),
    ],
)
def test_a_rule_writes_the_cells_an_import_by_hand_writes(
    enforce, value, declared, cell
):
    org, ws, _, project = _setup_tenant()
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        dataset_config={
            "schema": {
                "declared": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {"input": declared},
                    "required": [],
                },
                "enforce": enforce,
            }
        },
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type=DataTypeChoices.JSON.value,
        source=SourceChoices.OTHERS.value,
    )

    with patch(
        "tracer.services.clickhouse.v2.get_reader", return_value=_InputReader(value)
    ):
        result = automation_destinations.write_dataset_spans(
            ["span-1"],
            dataset,
            [{"column_id": str(column.pk), "span_field": "input"}],
            project,
        )

    cells = Cell.no_workspace_objects.filter(dataset=dataset)
    stored = list(cells.values_list("value", flat=True))
    assert stored == ([] if cell is None else [cell])
    assert result["left_out"] == (1 if cell is None else 0)


@pytest.fixture
def shown_tags(monkeypatch):
    """The two places Observe reads a trace's tags from in ClickHouse:
    ``ingested`` is its ``traces`` row (None: no row), ``saved`` its saved-tags
    row (None: no row)."""
    store = SimpleNamespace(
        ingested=[], saved=None, saved_reads=0, saved_error=None, mirrored=[]
    )

    class Analytics:
        def execute_ch_query(self, query, params, **_kwargs):
            assert "FROM saved_tags" in query
            store.saved_reads += 1
            if store.saved_error:
                raise store.saved_error
            [entity_id] = params["saved_entity_ids"]
            rows = (
                [{"entity_id": entity_id, "latest_tags": json.dumps(store.saved)}]
                if store.saved is not None
                else []
            )
            return SimpleNamespace(data=rows)

    def write_ingested(*, tags, **_kwargs):
        store.ingested = tags

    def write_saved(*, tags, **_kwargs):
        store.saved = tags

    # This module imports ``trace_tags`` at the top: imported for the first time
    # under this patch, it would keep the fake service for later tests.
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        Analytics,
    )
    monkeypatch.setattr(
        trace_tags,
        "read_collector_trace_tags",
        lambda *_args, **_kwargs: store.ingested,
    )
    monkeypatch.setattr(trace_tags, "update_collector_trace_tags", write_ingested)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.saved_tags_writer.write_saved_tags",
        write_saved,
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_writer.mirror_traces_to_clickhouse",
        store.mirrored.extend,
    )
    return store


@pytest.mark.django_db
class TestAddTraceTags:
    """A rule adds its tags to the list Observe shows for the trace."""

    def _collector_trace(self):
        _org, _ws, _user, project = _setup_tenant()
        return project, str(uuid.uuid4())

    @pytest.mark.parametrize("saved", [[], [{"name": "vip", "color": "#3B82F6"}]])
    def test_saved_tags_are_extended_when_a_user_saved_some(
        self, settings, shown_tags, saved
    ):
        settings.FI_SAVED_TAGS_ENABLED = True
        shown_tags.saved, shown_tags.ingested = saved, ["from-sdk"]
        project, trace_id = self._collector_trace()

        automation_actions.add_trace_tags(project, trace_id, ["needs-review"])

        assert shown_tags.saved == [*saved, "needs-review"]
        assert shown_tags.ingested == ["from-sdk"]

    def test_ingested_tags_are_extended_when_nothing_was_saved(
        self, settings, shown_tags
    ):
        settings.FI_SAVED_TAGS_ENABLED = True
        shown_tags.ingested = ["from-sdk"]
        project, trace_id = self._collector_trace()

        automation_actions.add_trace_tags(project, trace_id, ["needs-review"])

        assert shown_tags.ingested == ["from-sdk", "needs-review"]
        assert shown_tags.saved is None

    def test_failed_saved_tags_read_writes_nothing(self, settings, shown_tags):
        settings.FI_SAVED_TAGS_ENABLED = True
        shown_tags.saved = ["vip"]
        shown_tags.saved_error = ServerException("memory limit", code=241)
        project, trace_id = self._collector_trace()

        with pytest.raises(ServerException):
            automation_actions.add_trace_tags(project, trace_id, ["needs-review"])

        assert (shown_tags.saved, shown_tags.ingested) == (["vip"], [])

    def test_saved_tags_are_not_read_or_written_with_the_flag_off(
        self, settings, shown_tags
    ):
        settings.FI_SAVED_TAGS_ENABLED = False
        shown_tags.saved = ["vip"]
        project, trace_id = self._collector_trace()

        automation_actions.add_trace_tags(project, trace_id, ["needs-review"])

        assert shown_tags.saved_reads == 0
        assert shown_tags.saved == ["vip"]
        assert shown_tags.ingested == ["needs-review"]

    def test_postgres_trace_is_tagged_in_both_stores(self, settings, shown_tags):
        settings.FI_SAVED_TAGS_ENABLED = False
        shown_tags.ingested = ["from-sdk"]
        project, _trace_id = self._collector_trace()
        trace = Trace.objects.create(project=project, name="rest", tags=["from-sdk"])

        automation_actions.add_trace_tags(project, str(trace.id), ["needs-review"])

        trace.refresh_from_db()
        assert trace.tags == ["from-sdk", "needs-review"]
        assert shown_tags.ingested == ["from-sdk", "needs-review"]
        assert shown_tags.mirrored == []

    def test_postgres_trace_without_a_clickhouse_row_is_mirrored(
        self, settings, shown_tags
    ):
        settings.FI_SAVED_TAGS_ENABLED = False
        shown_tags.ingested = None
        project, _trace_id = self._collector_trace()
        trace = Trace.objects.create(project=project, name="rest", tags=[])

        automation_actions.add_trace_tags(project, str(trace.id), ["needs-review"])

        trace.refresh_from_db()
        assert trace.tags == ["needs-review"]
        assert shown_tags.mirrored == [trace.pk]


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
