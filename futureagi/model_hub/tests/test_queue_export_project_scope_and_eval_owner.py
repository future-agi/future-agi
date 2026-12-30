"""Queue export keeps historical eval results with their own project, rechecks
project pins after access changes, and fails closed when an unattributed item
exceeds the tenant project cap.

Only the ClickHouse readers (``get_reader`` and ``resolve_session_fields``) and
recording-evidence store are stubbed; Django views, serializers, helpers, and
PostgreSQL queries run for real.
"""

import json
import uuid
from datetime import UTC, datetime
from unittest import mock

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    OwnerChoices,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils import annotation_queue_helpers as helpers
from model_hub.utils.annotation_queue_helpers import (
    CollectorSourceCache,
    SourceProjectScopeTooLarge,
)
from model_hub.views.annotation_queues import _span_notes_target_for_queue_item
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.trajectdb.span_reader import TrajectDbSpan as CHSpan

QUEUE_URL = "/model-hub/annotation-queues/"
CONFIG_URL = "/tracer/custom-eval-config/"
CH_READER_PATH = "tracer.services.trajectdb.span_reader.get_reader"
SESSION_FIELDS_PATH = (
    "tracer.services.trajectdb.trace_session_dict_reader.resolve_session_fields"
)


def _unwrap(resp):
    return resp.data.get("result", resp.data) if hasattr(resp, "data") else resp.data


def _make_project(organization, workspace, name=None):
    return Project.no_workspace_objects.create(
        name=name or f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_queue(organization, workspace, user, project=None, name=None):
    return AnnotationQueue.objects.create(
        name=name or f"queue-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        project=project,
        created_by=user,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )


def _make_eval_template(organization, workspace, name=None):
    return EvalTemplate.no_workspace_objects.create(
        name=name or f"tpl-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"type": "pass_fail", "criteria": "c"},
    )


def _make_eval_config(project, name, *, eval_template=None):
    template = eval_template or _make_eval_template(
        project.organization, project.workspace
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={"input": "input"},
        filters={},
    )


def _make_chspan(*, project_id, span_id=None, trace_id=None, label="span"):
    return CHSpan(
        id=span_id or f"ch-span-{uuid.uuid4().hex[:12]}",
        project_id=str(project_id),
        trace_id=trace_id or str(uuid.uuid4()),
        parent_span_id="",
        name=f"{label} root span",
        observation_type="agent",
        operation_name="invoke_agent",
        start_time=datetime(2025, 5, 1, 10, 0, 0, tzinfo=UTC),
        end_time=datetime(2025, 5, 1, 10, 0, 2, tzinfo=UTC),
        latency_ms=2000,
        model="gpt-4o",
        provider="openai",
        prompt_tokens=11,
        completion_tokens=7,
        total_tokens=18,
        cost=0.0021,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input=json.dumps({"prompt": f"{label}-input"}),
        output=json.dumps({"answer": f"{label}-output"}),
        tags='["collector"]',
        span_events="[]",
        metadata=json.dumps({"label": label}),
        resource_attrs="{}",
        attributes_extra="{}",
    )


class _ScopedReaderCM:
    """In-memory CH reader stub that records requested project_ids and honours
    project scoping on batch and point reads."""

    def __init__(self, spans):
        self._spans = list(spans)
        self.list_by_ids_projects: list[object] = []
        self.roots_by_trace_projects: list[object] = []
        self.newest_span_calls: list[tuple[list[str], list[str]]] = []
        self.newest_trace_calls: list[tuple[list[str], list[str]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def list_by_ids(
        self,
        span_ids,
        *,
        project_id=None,
        include_heavy=True,
        org_id=None,
        dedup_via_limit_by=False,
    ):
        self.list_by_ids_projects.append(project_id)
        ids = {str(s) for s in span_ids}
        return [
            span
            for span in self._spans
            if str(span.id) in ids
            and (project_id is None or str(span.project_id) == str(project_id))
        ]

    def roots_by_trace_ids(
        self,
        trace_ids,
        *,
        include_heavy=False,
        project_id=None,
        org_id=None,
        dedup_via_limit_by=False,
    ):
        self.roots_by_trace_projects.append(project_id)
        ids = {str(t) for t in trace_ids}
        return [
            span
            for span in self._spans
            if not span.parent_span_id
            and str(span.trace_id) in ids
            and (project_id is None or str(span.project_id) == str(project_id))
        ]

    def newest_span_projects(self, span_ids, project_ids):
        ids = [str(s) for s in span_ids]
        pids = [str(p) for p in project_ids]
        self.newest_span_calls.append((ids, pids))
        pid_set = set(pids)
        return {
            str(span.id): str(span.project_id)
            for span in self._spans
            if str(span.id) in ids and str(span.project_id) in pid_set
        }

    def newest_trace_projects(self, trace_ids, project_ids):
        ids = [str(t) for t in trace_ids]
        pids = [str(p) for p in project_ids]
        self.newest_trace_calls.append((ids, pids))
        pid_set = set(pids)
        return {
            str(span.trace_id): str(span.project_id)
            for span in self._spans
            if str(span.trace_id) in ids and str(span.project_id) in pid_set
        }

    def get(self, span_id, *, project_id=None, project_ids=None):
        pids = None if project_ids is None else {str(p) for p in project_ids}
        for span in self._spans:
            if str(span.id) != str(span_id):
                continue
            if project_id is not None and str(span.project_id) != str(project_id):
                continue
            if pids is not None and str(span.project_id) not in pids:
                continue
            return span
        return None


@pytest.mark.django_db
class TestCustomEvalConfigProjectImmutability:
    def test_patch_rejects_moving_eval_config_to_another_project(
        self, auth_client, organization, workspace
    ):
        project_a = _make_project(organization, workspace, "Eval Origin")
        project_b = _make_project(organization, workspace, "Eval Target")
        cfg = _make_eval_config(project_a, "immutable-project-cfg")

        response = auth_client.patch(
            f"{CONFIG_URL}{cfg.id}/",
            {"project": str(project_b.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "project" in json.dumps(response.json()).lower()
        cfg.refresh_from_db()
        assert cfg.project_id == project_a.id

    def test_put_rejects_moving_eval_config_but_accepts_same_project(
        self, auth_client, organization, workspace
    ):
        project_a = _make_project(organization, workspace, "Put Origin")
        project_b = _make_project(organization, workspace, "Put Target")
        template = _make_eval_template(organization, workspace)
        cfg = _make_eval_config(project_a, "put-project-cfg", eval_template=template)

        rejected = auth_client.put(
            f"{CONFIG_URL}{cfg.id}/",
            {
                "project": str(project_b.id),
                "eval_template": str(template.id),
                "name": "put-project-cfg-moved",
            },
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST, rejected.content
        cfg.refresh_from_db()
        assert cfg.project_id == project_a.id
        assert cfg.name == "put-project-cfg"

        accepted = auth_client.put(
            f"{CONFIG_URL}{cfg.id}/",
            {
                "project": str(project_a.id),
                "eval_template": str(template.id),
                "name": "put-project-cfg-renamed",
            },
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        cfg.refresh_from_db()
        assert cfg.project_id == project_a.id
        assert cfg.name == "put-project-cfg-renamed"


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
class TestHistoricalEvalOwnershipOnExport:
    @pytest.mark.parametrize("source", ["trace", "observation_span"])
    def test_failed_collector_batch_stops_export_before_writing(
        self, auth_client, organization, workspace, user, source
    ):
        project = _make_project(organization, workspace)
        queue = _make_queue(organization, workspace, user, project)
        span = _make_chspan(project_id=project.id)
        EvalLogger.objects.create(
            custom_eval_config=_make_eval_config(project, "collector metric"),
            trace_id=span.trace_id,
            observation_span_id=span.id,
            eval_type_id="quality",
            output_float=0.88,
        )
        QueueItem.objects.create(
            queue=queue,
            source_type=source,
            trace_id=span.trace_id if source == "trace" else None,
            observation_span_id=span.id if source == "observation_span" else None,
            project=project,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        reader = _ScopedReaderCM([span])
        method = "roots_by_trace_ids" if source == "trace" else "list_by_ids"
        name = f"Interrupted queue export {source}"
        with (
            mock.patch(CH_READER_PATH, return_value=reader),
            mock.patch.object(reader, method, side_effect=RuntimeError("unavailable")),
        ):
            download = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )
            save = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": name,
                    "column_mapping": [{"field": "input", "column": "input"}],
                },
                format="json",
            )
        for response in (download, save):
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert response.data["code"] == "service_unavailable"
            assert "retry" in response.data["message"].lower()
        assert not Dataset.objects.filter(name=name).exists()

    def test_moved_eval_config_historical_pg_trace_excluded_from_export_and_dataset(
        self, auth_client, organization, workspace, user
    ):
        project_a = _make_project(organization, workspace, "History Owner A")
        project_b = _make_project(organization, workspace, "Exporter Project B")
        shared_span_id = f"shared-span-{uuid.uuid4().hex[:10]}"
        trace_a = str(uuid.uuid4())
        trace_b = str(uuid.uuid4())

        Trace.no_workspace_objects.create(id=uuid.UUID(trace_a), project=project_a)
        Trace.no_workspace_objects.create(id=uuid.UUID(trace_b), project=project_b)

        moved_cfg = _make_eval_config(project_a, "moved-from-a")
        own_cfg = _make_eval_config(project_b, "owned-by-b")

        EvalLogger.objects.create(
            custom_eval_config=moved_cfg,
            trace_id=trace_a,
            observation_span_id=shared_span_id,
            eval_type_id="moved_metric",
            output_float=0.11,
            eval_explanation="secret-from-project-a",
        )
        EvalLogger.objects.create(
            custom_eval_config=own_cfg,
            trace_id=trace_b,
            observation_span_id=shared_span_id,
            eval_type_id="own_metric",
            output_float=0.95,
            eval_explanation="valid-for-project-b",
        )
        # Simulate a pre-existing moved evaluator row in PostgreSQL.
        CustomEvalConfig.objects.filter(pk=moved_cfg.pk).update(project=project_b)

        queue = _make_queue(organization, workspace, user, project_b)
        span_b = _make_chspan(
            project_id=project_b.id,
            span_id=shared_span_id,
            trace_id=trace_b,
            label="proj-b",
        )
        span_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=shared_span_id,
            project=project_b,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        trace_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace_a,
            project=project_b,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        reader = _ScopedReaderCM([span_b])
        with mock.patch(CH_READER_PATH, return_value=reader):
            export_resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )
            dataset_resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "Historical Eval Fence DS",
                    "column_mapping": [{"field": "eval_metrics", "column": "evals"}],
                },
                format="json",
            )

        assert export_resp.status_code == status.HTTP_200_OK, export_resp.data
        by_id = {row["item_id"]: row for row in _unwrap(export_resp)}
        assert set(by_id[str(span_item.id)]["evals"]) == {"owned-by-b"}
        assert by_id[str(trace_item.id)]["evals"] == {}

        assert dataset_resp.status_code == status.HTTP_200_OK, dataset_resp.data
        dataset_id = _unwrap(dataset_resp)["dataset_id"]
        rows_by_item = {
            row.metadata["queue_item_id"]: row
            for row in Row.objects.filter(dataset_id=dataset_id, deleted=False)
        }
        span_cell = Cell.objects.get(
            row=rows_by_item[str(span_item.id)], column__name="evals", deleted=False
        )
        trace_cell = Cell.objects.get(
            row=rows_by_item[str(trace_item.id)], column__name="evals", deleted=False
        )
        assert "owned-by-b" in str(span_cell.value)
        assert "moved-from-a" not in str(span_cell.value)
        assert "secret-from-project-a" not in str(span_cell.value)
        assert "moved-from-a" not in str(trace_cell.value)
        assert "secret-from-project-a" not in str(trace_cell.value)

    def test_moved_eval_config_collector_only_trace_mismatch_excluded_from_export(
        self, auth_client, organization, workspace, user
    ):
        project_a = _make_project(organization, workspace, "Collector Owner A")
        project_b = _make_project(organization, workspace, "Collector Exporter B")
        shared_span_id = f"collector-span-{uuid.uuid4().hex[:10]}"
        trace_a = str(uuid.uuid4())
        trace_b = str(uuid.uuid4())

        moved_cfg = _make_eval_config(project_a, "collector-moved-cfg")
        own_cfg = _make_eval_config(project_b, "collector-own-cfg")
        EvalLogger.objects.create(
            custom_eval_config=moved_cfg,
            trace_id=trace_a,
            observation_span_id=shared_span_id,
            eval_type_id="moved_collector_metric",
            output_float=0.22,
        )
        EvalLogger.objects.create(
            custom_eval_config=own_cfg,
            trace_id=trace_b,
            observation_span_id=shared_span_id,
            eval_type_id="own_collector_metric",
            output_float=0.88,
        )
        CustomEvalConfig.objects.filter(pk=moved_cfg.pk).update(project=project_b)

        queue = _make_queue(organization, workspace, user, project_b)
        span_b = _make_chspan(
            project_id=project_b.id,
            span_id=shared_span_id,
            trace_id=trace_b,
            label="collector-b",
        )
        span_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=shared_span_id,
            project=project_b,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        absent_trace_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace_a,
            project=project_b,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        reader = _ScopedReaderCM([span_b])
        with mock.patch(CH_READER_PATH, return_value=reader):
            export_resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert export_resp.status_code == status.HTTP_200_OK, export_resp.data
        by_id = {row["item_id"]: row for row in _unwrap(export_resp)}
        assert set(by_id[str(span_item.id)]["evals"]) == {"collector-own-cfg"}
        assert by_id[str(absent_trace_item.id)]["evals"] == {}


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
class TestPinnedProjectRecheckAfterAccessChange:
    def test_export_and_dataset_omit_pinned_item_after_project_moves_workspace(
        self, auth_client, organization, workspace, user
    ):
        project_live = _make_project(organization, workspace, "Live Project")
        project_moved = _make_project(organization, workspace, "Moved Project")
        sibling_ws = Workspace.no_workspace_objects.create(
            name=f"Sibling WS {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

        span_live = _make_chspan(project_id=project_live.id, label="live-secret")
        span_moved = _make_chspan(project_id=project_moved.id, label="moved-secret")
        Trace.no_workspace_objects.create(
            id=uuid.UUID(span_live.trace_id), project=project_live
        )
        Trace.no_workspace_objects.create(
            id=uuid.UUID(span_moved.trace_id), project=project_moved
        )
        EvalLogger.objects.create(
            custom_eval_config=_make_eval_config(project_live, "live-eval"),
            trace_id=span_live.trace_id,
            observation_span_id=span_live.id,
            eval_type_id="live_eval",
            output_float=0.9,
        )
        EvalLogger.objects.create(
            custom_eval_config=_make_eval_config(project_moved, "moved-eval"),
            trace_id=span_moved.trace_id,
            observation_span_id=span_moved.id,
            eval_type_id="moved_eval",
            output_float=0.3,
        )

        queue = _make_queue(organization, workspace, user, project_live)
        live_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_live.id,
            project=project_live,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        moved_span_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_moved.id,
            project=project_moved,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        moved_trace_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=span_moved.trace_id,
            project=project_moved,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        # Move project_moved out of the queue's workspace after items were pinned.
        Project.no_workspace_objects.filter(pk=project_moved.pk).update(
            workspace=sibling_ws
        )

        resolved_projects = helpers._queue_item_source_project_ids(
            moved_span_item, organization=organization, workspace=workspace
        )
        assert resolved_projects == []

        reader = _ScopedReaderCM([span_live, span_moved])
        with mock.patch(CH_READER_PATH, return_value=reader):
            export_resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )
            dataset_resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "Rechecked Pin Export DS",
                    "column_mapping": [
                        {"field": "input", "column": "input"},
                        {"field": "eval_metrics", "column": "evals"},
                    ],
                },
                format="json",
            )

        assert export_resp.status_code == status.HTTP_200_OK, export_resp.data
        by_id = {row["item_id"]: row for row in _unwrap(export_resp)}
        assert "deleted" not in by_id[str(live_item.id)]["source"]
        assert set(by_id[str(live_item.id)]["evals"]) == {"live-eval"}
        assert by_id[str(moved_span_item.id)]["source"] == {
            "type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "deleted": True,
        }
        assert by_id[str(moved_span_item.id)]["evals"] == {}
        assert by_id[str(moved_trace_item.id)]["source"] == {
            "type": QueueItemSourceType.TRACE.value,
            "deleted": True,
        }
        assert by_id[str(moved_trace_item.id)]["evals"] == {}
        assert str(project_moved.id) not in reader.list_by_ids_projects
        assert str(project_moved.id) not in reader.roots_by_trace_projects

        assert dataset_resp.status_code == status.HTTP_200_OK, dataset_resp.data
        dataset_id = _unwrap(dataset_resp)["dataset_id"]
        rows_by_item = {
            row.metadata["queue_item_id"]: row
            for row in Row.objects.filter(dataset_id=dataset_id, deleted=False)
        }
        moved_cells = {
            cell.column.name: str(cell.value)
            for cell in Cell.objects.filter(
                row=rows_by_item[str(moved_span_item.id)], deleted=False
            ).select_related("column")
        }
        assert "moved-secret" not in moved_cells.get("input", "")
        assert "moved-eval" not in moved_cells.get("evals", "")
        live_cells = {
            cell.column.name: str(cell.value)
            for cell in Cell.objects.filter(
                row=rows_by_item[str(live_item.id)], deleted=False
            ).select_related("column")
        }
        assert "live-secret" in live_cells["input"]
        assert "live-eval" in live_cells["evals"]

    def test_export_omits_pinned_item_after_project_soft_deleted(
        self, auth_client, organization, workspace, user
    ):
        project_deleted = _make_project(organization, workspace, "Soft Deleted Project")
        span = _make_chspan(project_id=project_deleted.id, label="deleted-proj")
        EvalLogger.objects.create(
            custom_eval_config=_make_eval_config(project_deleted, "deleted-proj-eval"),
            trace_id=span.trace_id,
            observation_span_id=span.id,
            eval_type_id="deleted_eval",
            output_float=0.7,
        )
        queue = _make_queue(organization, workspace, user)
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span.id,
            project=project_deleted,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )
        Project.no_workspace_objects.filter(pk=project_deleted.pk).update(deleted=True)

        reader = _ScopedReaderCM([span])
        with mock.patch(CH_READER_PATH, return_value=reader):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        (entry,) = _unwrap(resp)
        assert entry["item_id"] == str(item.id)
        assert entry["source"] == {
            "type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "deleted": True,
        }
        assert entry["evals"] == {}
        assert reader.list_by_ids_projects == []

    def test_export_omits_unattributed_session_owned_by_sibling_workspace(
        self, auth_client, organization, workspace, user
    ):
        project_live = _make_project(organization, workspace, "Session Live Project")
        sibling_ws = Workspace.no_workspace_objects.create(
            name=f"Session Sibling WS {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_project = _make_project(
            organization, sibling_ws, "Session Sibling Project"
        )
        live_sid = str(uuid.uuid4())
        sibling_sid = str(uuid.uuid4())
        queue = _make_queue(organization, workspace, user)
        live_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE_SESSION.value,
            trace_session_id=live_sid,
            project=None,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
        )
        sibling_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE_SESSION.value,
            trace_session_id=sibling_sid,
            project=None,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
        )
        session_fields = {
            live_sid: {
                "display_name": "Live Session",
                "external_session_id": "ext-live",
                "project_id": str(project_live.id),
            },
            sibling_sid: {
                "display_name": "Sibling Secret Session",
                "external_session_id": "ext-sibling",
                "project_id": str(sibling_project.id),
            },
        }

        with mock.patch(SESSION_FIELDS_PATH, return_value=session_fields):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        by_id = {row["item_id"]: row for row in _unwrap(resp)}
        assert by_id[str(live_item.id)]["source"]["name"] == "Live Session"
        assert by_id[str(sibling_item.id)]["source"] == {
            "type": QueueItemSourceType.TRACE_SESSION.value,
            "deleted": True,
        }


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
class TestOversizedProjectScopeExportFailure:
    def test_strict_exports_return_503_when_unattributed_item_exceeds_project_cap(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(helpers, "_MAX_SOURCE_SCOPE_PROJECTS", 2)
        projects = [
            _make_project(organization, workspace, f"Cap Project {i}") for i in range(3)
        ]
        span = _make_chspan(project_id=projects[0].id, label="cap-span")
        queue = _make_queue(organization, workspace, user)
        unattributed_item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span.id,
            project=None,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        reader = _ScopedReaderCM([span])
        with mock.patch(CH_READER_PATH, return_value=reader):
            export_resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )
            dataset_resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "Oversized Scope Should Not Exist",
                    "column_mapping": [{"field": "input", "column": "input"}],
                },
                format="json",
            )
            with pytest.raises(SourceProjectScopeTooLarge):
                _span_notes_target_for_queue_item(unattributed_item)
            non_strict_cache = CollectorSourceCache.for_items(
                [unattributed_item], raise_on_error=False
            )

        assert export_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert dataset_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        for response in (export_resp, dataset_resp):
            assert response.data["code"] == "service_unavailable"
            assert "cannot be scoped" in response.data["message"]
            assert "retry" not in response.data["message"].lower()
        assert not Dataset.objects.filter(
            name="Oversized Scope Should Not Exist"
        ).exists()
        assert non_strict_cache.span(span.id) is None

    def test_missing_source_within_cap_exports_deleted_and_pinned_item_survives_cap(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(helpers, "_MAX_SOURCE_SCOPE_PROJECTS", 2)
        project_1 = _make_project(organization, workspace, "Cap Control 1")
        queue = _make_queue(organization, workspace, user)
        missing_span_id = f"missing-span-{uuid.uuid4().hex[:10]}"
        unattributed_missing = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=missing_span_id,
            project=None,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        # Within cap (1 <= 2): a genuinely missing span still exports as deleted.
        with mock.patch(CH_READER_PATH, return_value=_ScopedReaderCM([])):
            missing_resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert missing_resp.status_code == status.HTTP_200_OK, missing_resp.data
        (missing_entry,) = _unwrap(missing_resp)
        assert missing_entry["item_id"] == str(unattributed_missing.id)
        assert missing_entry["source"] == {
            "type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "deleted": True,
        }

        # Above cap (3 > 2): a pinned item does not enumerate all projects and
        # still exports its own source cleanly.
        _make_project(organization, workspace, "Cap Control 2")
        _make_project(organization, workspace, "Cap Control 3")
        pinned_queue = _make_queue(organization, workspace, user, project_1)
        live_span = _make_chspan(project_id=project_1.id, label="pinned-survives")
        pinned_item = QueueItem.objects.create(
            queue=pinned_queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=live_span.id,
            project=project_1,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.COMPLETED.value,
        )

        with mock.patch(CH_READER_PATH, return_value=_ScopedReaderCM([live_span])):
            pinned_resp = auth_client.get(
                f"{QUEUE_URL}{pinned_queue.id}/export/", {"export_format": "json"}
            )

        assert pinned_resp.status_code == status.HTTP_200_OK, pinned_resp.data
        (pinned_entry,) = _unwrap(pinned_resp)
        assert pinned_entry["item_id"] == str(pinned_item.id)
        assert "deleted" not in pinned_entry["source"]
        assert pinned_entry["source"]["span_id"] == str(live_span.id)
