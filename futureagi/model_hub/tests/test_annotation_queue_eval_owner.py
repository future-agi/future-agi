"""Tests for resolving annotation queue item eval-result owners from source rows."""

import uuid
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    ModelTypes,
    OwnerChoices,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels as AnnotationLabel
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.annotation_queues import QueueItemSerializer
from model_hub.utils.annotation_queue_helpers import (
    resolve_default_queue_item_for_source,
)
from model_hub.views.scores import _auto_create_queue_items_for_default_queues
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

User = get_user_model()


def _make_org_user_projects(suffix: str):
    org = Organization.objects.create(name=f"AQOwnerOrg-{suffix}")
    ws = Workspace.objects.create(
        name=f"AQOwnerWS-{suffix}",
        organization=org,
        is_default=True,
    )
    user = User.objects.create_user(
        email=f"aqowner-{suffix}@example.com",
        password="testpassword123",
        organization=org,
    )
    OrganizationMembership.objects.create(
        user=user, organization=org, role=OrganizationRoles.ADMIN
    )
    WorkspaceMembership.objects.create(
        user=user, workspace=ws, role=OrganizationRoles.WORKSPACE_ADMIN
    )
    project_a = Project.objects.create(
        name=f"AQOwnerProjA-{suffix}",
        organization=org,
        workspace=ws,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        trace_type="observe",
    )
    project_b = Project.objects.create(
        name=f"AQOwnerProjB-{suffix}",
        organization=org,
        workspace=ws,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        trace_type="observe",
    )
    return org, ws, user, project_a, project_b


def _make_queue(org, ws, user, project=None, is_default=False, name="OwnerQueue"):
    queue = AnnotationQueue.objects.create(
        name=name,
        organization=org,
        workspace=ws,
        project=project,
        is_default=is_default,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=user,
        role=AnnotatorRole.MANAGER.value,
        roles=[
            AnnotatorRole.MANAGER.value,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.REVIEWER.value,
        ],
    )
    return queue


@pytest.mark.django_db
class TestAnnotationQueueEvalOwnerResolution:
    def test_null_project_item_resolves_owner_from_source_across_export_entry_points(
        self, auth_client, organization, workspace, user
    ):
        org, ws = organization, workspace
        project_a = Project.objects.create(
            name="AQOwnerProjA-null-proj",
            organization=org,
            workspace=ws,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            trace_type="observe",
        )
        queue = _make_queue(org, ws, user, project=None)

        trace = Trace.objects.create(project=project_a, name="source-trace")
        span = ObservationSpan.objects.create(
            id=str(uuid.uuid4()),
            project=project_a,
            trace=trace,
            name="source-span",
        )
        tpl = EvalTemplate.objects.create(
            name="aq-owner-accuracy",
            organization=org,
            workspace=ws,
            owner=OwnerChoices.USER.value,
            config={},
        )
        cfg = CustomEvalConfig.objects.create(
            name="accuracy_eval",
            project=project_a,
            eval_template_id=tpl.id,
        )
        EvalLogger.objects.create(
            observation_span_id=span.id,
            trace_id=trace.id,
            custom_eval_config=cfg,
            eval_type_id="accuracy",
            output_float=0.95,
            eval_explanation="accurate response",
        )
        EvalLogger.objects.create(
            observation_span_id=span.id,
            trace_id=trace.id,
            eval_type_id="trace_coherence",
            output_float=0.88,
            eval_explanation="coherent trace",
        )

        # Items intentionally record project=None
        QueueItem.objects.create(
            queue=queue,
            organization=org,
            workspace=ws,
            project=None,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span.id,
            status=QueueItemStatus.PENDING.value,
        )
        QueueItem.objects.create(
            queue=queue,
            organization=org,
            workspace=ws,
            project=None,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace.id,
            status=QueueItemStatus.PENDING.value,
        )

        client = auth_client
        headers = {"HTTP_X_WORKSPACE_ID": str(ws.id)}

        # 1. Download export
        export_resp = client.get(
            f"/model-hub/annotation-queues/{queue.id}/export/", **headers
        )
        assert export_resp.status_code == status.HTTP_200_OK
        rows = export_resp.json()["result"]
        eval_maps = [row.get("evals") or {} for row in rows]
        assert any("accuracy_eval" in m for m in eval_maps)
        assert any("trace_coherence" in m for m in eval_maps)

        # 2. Export fields
        fields_resp = client.get(
            f"/model-hub/annotation-queues/{queue.id}/export-fields/", **headers
        )
        assert fields_resp.status_code == status.HTTP_200_OK
        field_keys = {
            f.get("id") for f in fields_resp.json()["result"].get("fields", [])
        }
        assert any("accuracy_eval" in (k or "") for k in field_keys)

        # 3. Export to dataset
        ds_resp = client.post(
            f"/model-hub/annotation-queues/{queue.id}/export-to-dataset/",
            {
                "dataset_name": "NullProjectOwnerDataset",
                "status_filter": "all",
                "column_mapping": [
                    {
                        "field": "eval_metrics",
                        "column": "Eval Metrics",
                    }
                ],
            },
            format="json",
            **headers,
        )
        assert ds_resp.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), (
            ds_resp.json()
        )
        from model_hub.models.develop_dataset import Cell

        created_dataset_id = ds_resp.json()["result"]["dataset_id"]
        cell_texts = list(
            Cell.objects.filter(dataset_id=created_dataset_id).values_list(
                "value", flat=True
            )
        )
        assert any("accuracy_eval" in (v or "") for v in cell_texts)
        assert any("trace_coherence" in (v or "") for v in cell_texts)

    def test_configless_sibling_or_foreign_trace_result_is_excluded(self):
        org_a, ws_a, user_a, project_a, project_b = _make_org_user_projects("sibling")
        org_f, ws_f, user_f, project_f, _ = _make_org_user_projects("foreign")
        # Queue is attached to project_a, but item source belongs to project_b
        queue = _make_queue(org_a, ws_a, user_a, project=project_a)

        trace_b = Trace.objects.create(project=project_b, name="trace-b")
        span_b = ObservationSpan.objects.create(
            id=str(uuid.uuid4()),
            project=project_b,
            trace=trace_b,
            name="span-b",
        )
        trace_sibling = Trace.objects.create(project=project_a, name="trace-sib")
        trace_foreign = Trace.objects.create(project=project_f, name="trace-for")

        # Own result on trace_b
        EvalLogger.objects.create(
            observation_span_id=span_b.id,
            trace_id=trace_b.id,
            eval_type_id="own_metric",
            output_float=0.9,
        )
        # Config-less result pointing at sibling project trace
        EvalLogger.objects.create(
            observation_span_id=span_b.id,
            trace_id=trace_sibling.id,
            eval_type_id="sibling_leak",
            output_float=0.1,
        )
        # Config-less result pointing at foreign org trace
        EvalLogger.objects.create(
            observation_span_id=span_b.id,
            trace_id=trace_foreign.id,
            eval_type_id="foreign_leak",
            output_float=0.2,
        )

        QueueItem.objects.create(
            queue=queue,
            organization=org_a,
            workspace=ws_a,
            project=None,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_b.id,
            status=QueueItemStatus.PENDING.value,
        )

        client = APIClient()
        client.force_authenticate(user=user_a)
        resp = client.get(
            f"/model-hub/annotation-queues/{queue.id}/export/",
            HTTP_X_WORKSPACE_ID=str(ws_a.id),
        )
        assert resp.status_code == status.HTTP_200_OK
        metrics = resp.json()["result"][0]["evals"]
        assert "own_metric" in metrics
        assert "sibling_leak" not in metrics
        assert "foreign_leak" not in metrics

    def test_single_export_with_two_owners_isolates_each_items_results(self):
        org, ws, user, project_a, project_b = _make_org_user_projects("two-own")
        queue = _make_queue(org, ws, user, project=None)

        trace_a = Trace.objects.create(project=project_a, name="trace-a")
        span_a = ObservationSpan.objects.create(
            id=str(uuid.uuid4()), project=project_a, trace=trace_a, name="span-a"
        )
        trace_b = Trace.objects.create(project=project_b, name="trace-b")
        span_b = ObservationSpan.objects.create(
            id=str(uuid.uuid4()), project=project_b, trace=trace_b, name="span-b"
        )
        tpl = EvalTemplate.objects.create(
            name="aq-owner-two-own",
            organization=org,
            workspace=ws,
            owner=OwnerChoices.USER.value,
            config={},
        )
        cfg_a = CustomEvalConfig.objects.create(
            name="eval_proj_a", project=project_a, eval_template_id=tpl.id
        )
        cfg_b = CustomEvalConfig.objects.create(
            name="eval_proj_b", project=project_b, eval_template_id=tpl.id
        )
        EvalLogger.objects.create(
            observation_span_id=span_a.id,
            trace_id=trace_a.id,
            custom_eval_config=cfg_a,
            eval_type_id="a",
            output_float=0.7,
        )
        EvalLogger.objects.create(
            observation_span_id=span_b.id,
            trace_id=trace_b.id,
            custom_eval_config=cfg_b,
            eval_type_id="b",
            output_float=0.3,
        )

        item_a = QueueItem.objects.create(
            queue=queue,
            organization=org,
            workspace=ws,
            project=None,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace_a.id,
            status=QueueItemStatus.PENDING.value,
        )
        item_b = QueueItem.objects.create(
            queue=queue,
            organization=org,
            workspace=ws,
            project=None,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace_b.id,
            status=QueueItemStatus.PENDING.value,
        )

        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(
            f"/model-hub/annotation-queues/{queue.id}/export/",
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )
        assert resp.status_code == status.HTTP_200_OK
        by_id = {str(r["item_id"]): r["evals"] for r in resp.json()["result"]}
        assert "eval_proj_a" in by_id[str(item_a.id)]
        assert "eval_proj_b" not in by_id[str(item_a.id)]
        assert "eval_proj_b" in by_id[str(item_b.id)]
        assert "eval_proj_a" not in by_id[str(item_b.id)]

    def test_scores_auto_create_stamps_project_from_source(self):
        org, ws, user, project_a, _ = _make_org_user_projects("scores-writer")
        queue = _make_queue(org, ws, user, project=project_a, is_default=True)
        label = AnnotationLabel.objects.create(
            name="ScoreLabel",
            type=AnnotationTypeChoices.TEXT.value,
            organization=org,
            workspace=ws,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=label)
        trace = Trace.objects.create(project=project_a, name="score-trace")

        _auto_create_queue_items_for_default_queues(
            QueueItemSourceType.TRACE.value,
            trace,
            [label.id],
            organization=org,
        )
        item = QueueItem.objects.get(queue=queue, trace_id=trace.id, deleted=False)
        assert item.project_id == project_a.id

    def test_resolve_default_queue_item_stamps_project_from_source(self):
        org, ws, user, project_a, _ = _make_org_user_projects("helper-writer")
        trace = Trace.objects.create(project=project_a, name="helper-trace")

        item = resolve_default_queue_item_for_source(
            QueueItemSourceType.TRACE.value,
            trace,
            org,
            user,
        )
        assert item is not None
        assert item.project_id == project_a.id

    def test_queue_item_serializer_create_stamps_project_from_source(self):
        org, ws, user, project_a, _ = _make_org_user_projects("ser-writer")
        queue = _make_queue(org, ws, user, project=None)
        trace = Trace.objects.create(project=project_a, name="ser-trace")

        class _Req:
            pass

        req = _Req()
        req.organization = org
        req.workspace = ws
        req.user = user

        serializer = QueueItemSerializer(
            data={
                "queue": queue.id,
                "source_type": QueueItemSourceType.TRACE.value,
                "source_id": str(trace.id),
            },
            context={"request": req},
        )
        assert serializer.is_valid(), serializer.errors
        with patch(
            "model_hub.serializers.annotation_queues.resolve_source_object",
            return_value=trace,
        ):
            item = serializer.save(queue=queue, organization=org, workspace=ws)
        assert item.project_id == project_a.id
