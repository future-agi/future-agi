"""Coverage for the ClickHouse-native source paths of the annotation-queue API.

The queue endpoints resolve ``trace`` / ``observation_span`` / ``trace_session``
items from ClickHouse (the fi-collector writes those sources ONLY to CH — there
is no Postgres row). The PG-backed suites therefore never execute the CH
content-building branches in ``views/annotation_queues.py``.

Rather than stand up a real ClickHouse instance, we do what
``test_ch25_annotation_collector_source_resolution.py`` does: build a synthetic
``CHSpan`` in memory and patch ``tracer.services.clickhouse.v2.get_reader`` so the
resolver reads our fake span. That drives the real product mapping code
(field renames, JSON parsing, attrs merge) on the actual endpoints.

Covered here (endpoint × source):
  - export × observation_span (content + deleted sentinel)
  - export × trace (root-span → trace content)
  - export-to-dataset × observation_span (CH content → dataset cells)

Remaining cells to extend (same pattern, documented for the next pass):
  - trace_session: patch ``resolve_session_fields`` at
    ``tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields``
    (used by ``_batch_ch_session_fields``) to return session field dicts.
  - eval-metrics block: seed a PG ``EvalLogger`` row keyed to the span/trace id;
    ``_eval_metrics_for_queue_items`` reads it from Postgres, not CH.
  - for-source default-queue CH matching: patch ``session_exists`` /
    ``resolve_ch_span_source`` for the project-scope match branch.
"""

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Row
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import CHSpan

QUEUE_URL = "/model-hub/annotation-queues/"
CH_READER_PATH = "tracer.services.clickhouse.v2.get_reader"
SESSION_FIELDS_PATH = (
    "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields"
)


def _result(resp):
    return resp.data.get("result", resp.data) if hasattr(resp, "data") else resp.data


def _for_source_url():
    return f"{QUEUE_URL}for-source/"


def _make_chspan(*, project_id, span_id=None, trace_id=None, parent_span_id=""):
    """A fully-populated CHSpan standing in for a collector span row (the shape
    ``CHSpanReader`` returns). No PG ObservationSpan row exists for it."""
    return CHSpan(
        id=span_id or f"ch-span-{uuid.uuid4().hex[:12]}",
        project_id=str(project_id),
        trace_id=trace_id or str(uuid.uuid4()),
        parent_span_id=parent_span_id,
        name="collector root span",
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
        input='{"messages": [{"role": "user", "content": "hi"}]}',
        output='{"role": "assistant", "content": "hello"}',
        tags='["collector"]',
        span_events='[{"name": "event-a"}]',
        metadata='{"k": "v"}',
        resource_attrs='{"service.name": "collector-svc"}',
        attributes_extra='{"extra.key": "extra-val"}',
        attrs_string={"gen_ai.request.model": "gpt-4o"},
        attrs_number={"gen_ai.usage.total_tokens": 18.0},
        attrs_bool={"gen_ai.stream": 1},
    )


class _ReaderCM:
    """Context-manager stub mimicking ``get_reader()`` → ``CHSpanReader``.

    Implements the methods the annotation-queue render/export paths call:
    ``list_by_ids`` (batch cache build) plus the point/trace helpers so the
    same stub can back trace/session variants later.
    """

    def __init__(self, span):
        self._span = span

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
        ids = {str(s) for s in span_ids}
        if self._span is None:
            return []
        return [self._span] if str(self._span.id) in ids else []

    def get(self, span_id, *, project_id=None, project_ids=None):
        if self._span is None:
            return None
        if project_ids is not None and str(self._span.project_id) not in project_ids:
            return None
        return self._span if str(span_id) == str(self._span.id) else None

    def roots_by_trace_ids(
        self,
        trace_ids,
        *,
        include_heavy=False,
        project_id=None,
        org_id=None,
        dedup_via_limit_by=False,
    ):
        if self._span is None or self._span.parent_span_id:
            return []
        return (
            [self._span]
            if str(self._span.trace_id) in {str(t) for t in trace_ids}
            else []
        )

    def root_ids_by_trace_ids(self, trace_ids, project_ids=None):
        """``{trace_id: (root_span_id, project_id)}`` — used by for-source matching."""
        if self._span is None or self._span.parent_span_id:
            return {}
        ids = {str(t) for t in trace_ids}
        if str(self._span.trace_id) not in ids:
            return {}
        return {
            str(self._span.trace_id): (str(self._span.id), str(self._span.project_id))
        }

    def scope_by_ids(self, span_ids, *, project_ids=None):
        """``{span_id: scope}`` where ``scope.project_id`` — for-source span match."""
        ids = {str(s) for s in span_ids}
        if self._span is None or str(self._span.id) not in ids:
            return {}
        return {
            str(self._span.id): SimpleNamespace(project_id=str(self._span.project_id))
        }

    def newest_span_projects(self, span_ids, project_ids):
        if self._span is None:
            return {}
        allowed = {str(p) for p in project_ids}
        if str(self._span.project_id) not in allowed:
            return {}
        ids = {str(s) for s in span_ids}
        if str(self._span.id) not in ids:
            return {}
        return {str(self._span.id): str(self._span.project_id)}

    def newest_trace_projects(self, trace_ids, project_ids):
        if self._span is None:
            return {}
        allowed = {str(p) for p in project_ids}
        if str(self._span.project_id) not in allowed:
            return {}
        ids = {str(t) for t in trace_ids}
        if str(self._span.trace_id) not in ids:
            return {}
        return {str(self._span.trace_id): str(self._span.project_id)}


class _MultiSpanReaderCM(_ReaderCM):
    def __init__(self, spans):
        self._spans = spans
        super().__init__(spans[0] if spans else None)

    def list_by_ids(
        self,
        span_ids,
        *,
        project_id=None,
        include_heavy=True,
        org_id=None,
        dedup_via_limit_by=False,
    ):
        ids = {str(span_id) for span_id in span_ids}
        return [
            span
            for span in self._spans
            if str(span.id) in ids
            and (project_id is None or str(span.project_id) == str(project_id))
        ]


def test_enumerated_queue_resolution_rejects_reused_bare_span_id():
    from model_hub.utils.annotation_queue_helpers import _batch_ch_spans

    project_id = str(uuid.uuid4())
    first = _make_chspan(
        project_id=project_id,
        span_id="reused-span",
        trace_id="trace-a",
    )
    second = replace(
        first,
        trace_id="trace-b",
        start_time=datetime(2025, 5, 1, 10, 1, 0, tzinfo=UTC),
    )

    with mock.patch(CH_READER_PATH, return_value=_MultiSpanReaderCM([first, second])):
        resolved = _batch_ch_spans(
            ["reused-span"],
            project_id=project_id,
            include_heavy=False,
            caller="add_items",
            reject_ambiguous_ids=True,
        )

    assert resolved == {}


class _FailingReaderCM:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, _name):
        def _read(*_args, **_kwargs):
            raise RuntimeError("CH unavailable")

        return _read


# The page-batched CH reads behind CollectorSourceCache, by logged source_type.
_CH_BATCH_READS = {
    "span": lambda helpers, **kw: helpers._batch_ch_spans(["span-1"], **kw),
    "trace": lambda helpers, **kw: helpers._batch_ch_trace_roots(["trace-1"], **kw),
    "session": lambda helpers, **kw: helpers._batch_ch_session_fields(
        ["session-1"], **kw
    ),
    "project": lambda helpers, **kw: helpers._newest_ch_source_projects(
        ["span-1"], ["trace-1"], item=None, **kw
    ),
}


@pytest.fixture
def ch_unavailable():
    from model_hub.utils import annotation_queue_helpers as helpers

    with (
        mock.patch(CH_READER_PATH, return_value=_FailingReaderCM()),
        mock.patch(SESSION_FIELDS_PATH, side_effect=RuntimeError("CH unavailable")),
        mock.patch.object(
            helpers, "_queue_item_source_project_ids", return_value=["project-1"]
        ),
    ):
        yield helpers


@pytest.mark.parametrize("source_type", _CH_BATCH_READS)
def test_ch_batch_read_error_on_a_write_path_is_raised_not_logged(
    ch_unavailable, source_type
):
    # The write fails the request; the request boundary logs it, once.
    with capture_logs() as logs:
        with pytest.raises(RuntimeError, match="CH unavailable"):
            _CH_BATCH_READS[source_type](
                ch_unavailable, caller="notes_target", raise_on_error=True
            )

    assert logs == []


@pytest.mark.parametrize("source_type", _CH_BATCH_READS)
def test_ch_batch_read_error_on_a_render_path_is_logged_with_its_traceback(
    ch_unavailable, source_type
):
    with capture_logs() as logs:
        resolved = _CH_BATCH_READS[source_type](ch_unavailable, caller="render")

    assert resolved in ({}, ({}, {}))
    [warning] = logs
    assert warning["event"] == "ch_bulk_resolve_failed"
    assert warning["log_level"] == "warning"
    assert warning["source_type"] == source_type
    assert warning["count"] == (2 if source_type == "project" else 1)
    assert warning["caller"] == "render"
    assert warning["error_type"] == "RuntimeError"
    assert warning["exc_info"] is True
    assert "error" not in warning


def _project(organization, workspace):
    return Project.objects.create(
        name=f"ch-proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _queue(organization, workspace, user, project):
    return AnnotationQueue.objects.create(
        name=f"ch-q-{uuid.uuid4().hex[:8]}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        project=project,
        created_by=user,
    )


def _span_item(organization, workspace, queue, span, project, status=None):
    return QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span.id,
        project=project,
        organization=organization,
        workspace=workspace,
        status=status or QueueItemStatus.PENDING.value,
    )


def _trace_item(organization, workspace, queue, span, project):
    return QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace_id=span.trace_id,
        project=project,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )


@pytest.mark.django_db
class TestExportCollectorSpanContent:
    def test_export_renders_observation_span_content_from_ch(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        item = _span_item(organization, workspace, queue, span, project)

        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        rows = _result(resp)
        entry = next(r for r in rows if r["item_id"] == str(item.id))
        source = entry["source"]

        # The CH content-building branch ran (not the "deleted" sentinel).
        assert source["type"] == QueueItemSourceType.OBSERVATION_SPAN.value
        assert "deleted" not in source
        assert source["span_id"] == str(span.id)
        assert source["status"] == "OK"
        # attrs_* + attributes_extra merged into span_attributes.
        assert source["span_attributes"]["gen_ai.request.model"] == "gpt-4o"
        assert source["span_attributes"]["extra.key"] == "extra-val"
        # JSON-string CH columns parsed into Python containers.
        assert source["metadata"] == {"k": "v"}

    def test_export_span_missing_from_ch_renders_deleted_sentinel(
        self, auth_client, organization, workspace, user
    ):
        """When the span is gone from CH too, the export still succeeds and
        renders the deleted sentinel — the fail-open branch."""
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        item = _span_item(organization, workspace, queue, span, project)

        # Reader returns nothing → cache miss → deleted sentinel.
        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(None)):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        rows = _result(resp)
        entry = next(r for r in rows if r["item_id"] == str(item.id))
        assert entry["source"].get("deleted") is True


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
class TestExportCollectorTraceContent:
    """The export also reads the recording verdict of each trace (the gate); the
    evidence store holds rows that name no call."""

    def test_export_renders_trace_content_from_ch(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        # A root span (parentless) is what a trace resolves its content from.
        span = _make_chspan(project_id=project.id, parent_span_id="")
        queue = _queue(organization, workspace, user, project)
        item = _trace_item(organization, workspace, queue, span, project)

        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        rows = _result(resp)
        source = next(r for r in rows if r["item_id"] == str(item.id))["source"]

        # Trace content is rendered from the CH root span, reshaped to a trace dict.
        assert source["type"] == QueueItemSourceType.TRACE.value
        assert "deleted" not in source
        assert source["trace_id"] == str(span.trace_id)
        assert "span_id" not in source  # dropped for trace items
        assert source["metadata"] == {"k": "v"}


@pytest.mark.django_db
class TestExportToDatasetCollectorSpan:
    def test_span_content_written_to_dataset(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        # export-to-dataset defaults to status_filter="completed".
        item = _span_item(
            organization,
            workspace,
            queue,
            span,
            project,
            status=QueueItemStatus.COMPLETED.value,
        )

        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.post(
                f"{QUEUE_URL}{queue.id}/export-to-dataset/",
                {
                    "dataset_name": "CH Span Export DS",
                    "column_mapping": [
                        {"field": "input", "column": "input"},
                        {"field": "model", "column": "model"},
                        {"field": "span_id", "column": "span_id"},
                    ],
                },
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        result = _result(resp)
        assert result["rows_created"] == 1
        assert result["columns"] == ["input", "model", "span_id"]

        row = Row.objects.get(dataset_id=result["dataset_id"], deleted=False)
        assert row.metadata["queue_item_id"] == str(item.id)
        cells = {
            cell.column.name: cell.value
            for cell in Cell.objects.filter(row=row, deleted=False).select_related(
                "column"
            )
        }
        assert cells["model"] == "gpt-4o"
        assert cells["span_id"] == str(span.id)
        assert "hi" in cells["input"]


@pytest.mark.django_db
class TestExportCollectorSessionContent:
    def test_export_renders_trace_session_content_from_ch(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        session_id = str(uuid.uuid4())
        queue = _queue(organization, workspace, user, project)
        item = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.TRACE_SESSION.value,
            trace_session_id=session_id,
            project=project,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
        )
        # Sessions resolve via resolve_session_fields (not the span reader).
        session_fields = {
            session_id: {
                "display_name": "My Session",
                "external_session_id": "ext-1",
                "project_id": str(project.id),
            }
        }

        with mock.patch(SESSION_FIELDS_PATH, return_value=session_fields):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        source = next(r for r in _result(resp) if r["item_id"] == str(item.id))[
            "source"
        ]
        assert source["type"] == QueueItemSourceType.TRACE_SESSION.value
        assert "deleted" not in source
        assert source["session_id"] == session_id
        assert source["name"] == "My Session"


@pytest.mark.django_db
class TestExportEvalMetrics:
    def test_span_eval_logs_surface_in_export(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        item = _span_item(organization, workspace, queue, span, project)

        # A PG EvalLogger row keyed to the span (span target → span + trace set).
        # It has no eval config, so the project's live Trace row owns it.
        Trace.no_workspace_objects.create(id=uuid.UUID(span.trace_id), project=project)
        EvalLogger.objects.create(
            observation_span_id=span.id,
            trace_id=span.trace_id,
            eval_type_id="toxicity",
            output_float=0.9,
        )

        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        entry = next(r for r in _result(resp) if r["item_id"] == str(item.id))
        evals = entry["evals"]
        assert "toxicity" in evals
        # Export unwraps a single-entry list to the entry itself.
        tox = evals["toxicity"]
        tox = tox[0] if isinstance(tox, list) else tox
        assert tox["score"] == 0.9


def _eval_config(project, name):
    template = EvalTemplate.objects.create(
        name=f"tpl-{uuid.uuid4().hex[:8]}",
        organization=project.organization,
        workspace=project.workspace,
        config={"type": "pass_fail", "criteria": "c"},
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )


def _eval_result(config, trace_id, span_id, score, eval_type_id="check"):
    return EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=span_id,
        custom_eval_config=config,
        eval_type_id=eval_type_id,
        output_float=score,
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("trace_evidence_names_nothing")
class TestExportEvalMetricsOwnerFence:
    """The export also reads the recording verdict of each trace (the gate); the
    evidence store holds rows that name no call, so the fence is the only thing
    deciding which eval results are exported."""

    def _export_evals(self, auth_client, queue, span):
        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.get(
                f"{QUEUE_URL}{queue.id}/export/", {"export_format": "json"}
            )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        return {r["item_id"]: set(r["evals"] or {}) for r in _result(resp)}

    def _foreign_projects(self, organization, workspace, user):
        other_org = Organization.objects.create(name="Foreign eval owner org")
        other_ws = Workspace.objects.create(
            name=f"Foreign ws {uuid.uuid4().hex[:8]}",
            organization=other_org,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        return (
            _project(other_org, other_ws),
            _project(organization, workspace),
        )

    def test_only_results_owned_by_the_items_project_and_organization(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        foreign_org_project, sibling_project = self._foreign_projects(
            organization, workspace, user
        )
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        span_item = _span_item(organization, workspace, queue, span, project)
        trace_item = _trace_item(organization, workspace, queue, span, project)
        Trace.no_workspace_objects.create(id=uuid.UUID(span.trace_id), project=project)
        # Another trace id with no Trace row at all.
        orphan_trace_id = str(uuid.uuid4())

        _eval_result(_eval_config(project, "own-cfg"), span.trace_id, span.id, 1.0)
        _eval_result(None, span.trace_id, span.id, 0.5, eval_type_id="linked-legacy")
        _eval_result(
            _eval_config(foreign_org_project, "foreign-org-cfg"),
            span.trace_id,
            span.id,
            0.0,
        )
        _eval_result(
            _eval_config(sibling_project, "other-project-cfg"),
            span.trace_id,
            span.id,
            0.0,
        )
        _eval_result(
            None, orphan_trace_id, span.id, 0.2, eval_type_id="unlinked-legacy"
        )

        evals = self._export_evals(auth_client, queue, span)

        assert evals[str(span_item.id)] == {"own-cfg", "linked-legacy"}
        assert evals[str(trace_item.id)] == {"own-cfg", "linked-legacy"}

    def test_config_less_result_without_a_trace_row_is_left_out(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        span_item = _span_item(organization, workspace, queue, span, project)
        trace_item = _trace_item(organization, workspace, queue, span, project)

        # No Trace row exists for the trace: the config-backed result is kept
        # and the config-less one has no owner evidence.
        _eval_result(_eval_config(project, "own-cfg"), span.trace_id, span.id, 1.0)
        _eval_result(None, span.trace_id, span.id, 0.5, eval_type_id="unlinked-legacy")

        evals = self._export_evals(auth_client, queue, span)

        assert evals[str(span_item.id)] == {"own-cfg"}
        assert evals[str(trace_item.id)] == {"own-cfg"}

    def test_items_that_record_no_project_get_no_eval_results(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        queue = _queue(organization, workspace, user, project)
        span_item = _span_item(organization, workspace, queue, span, None)
        trace_item = _trace_item(organization, workspace, queue, span, None)
        Trace.no_workspace_objects.create(id=uuid.UUID(span.trace_id), project=project)
        # The items record no project, so there is no owner to check these
        # results against, and none of them is exported.
        _eval_result(_eval_config(project, "own-cfg"), span.trace_id, span.id, 1.0)
        _eval_result(None, span.trace_id, span.id, 0.5, eval_type_id="linked-legacy")

        evals = self._export_evals(auth_client, queue, span)

        assert evals[str(span_item.id)] == set()
        assert evals[str(trace_item.id)] == set()


@pytest.mark.django_db
class TestForSourceDefaultQueueCHMatch:
    def test_span_matches_project_scoped_default_queue_via_ch(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        span = _make_chspan(project_id=project.id)
        # A project-scoped DEFAULT queue with NO QueueItem for this span, so the
        # for-source CH scope-match branch decides membership.
        label = AnnotationsLabels.objects.create(
            name="ch-label",
            type="categorical",
            organization=organization,
            workspace=workspace,
            settings={
                "options": [{"label": "A"}, {"label": "B"}],
                "multi_choice": False,
                "rule_prompt": "",
                "auto_annotate": False,
                "strategy": None,
            },
        )
        default_q = AnnotationQueue.objects.create(
            name=f"default-{uuid.uuid4().hex[:8]}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            is_default=True,
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(
            queue=default_q, label=label, order=0, required=False
        )

        with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
            resp = auth_client.get(
                _for_source_url(),
                {"source_type": "observation_span", "source_id": str(span.id)},
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        queue_ids = {entry["queue"]["id"] for entry in _result(resp)}
        assert str(default_q.id) in queue_ids


SESSION_EXISTS_PATH = (
    "tracer.services.clickhouse.v2.trace_session_dict_reader.session_exists"
)


@pytest.mark.django_db
class TestForSourceSessionLabels:
    """What the session window reads when it opens: the project's labels."""

    def _default_queue(self, organization, workspace, user, project, label_name):
        label = AnnotationsLabels.objects.create(
            name=label_name,
            type="text",
            organization=organization,
            workspace=workspace,
            settings={"placeholder": "", "min_length": 0, "max_length": 500},
        )
        queue = AnnotationQueue.objects.create(
            name=f"Default - {project.name}",
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            is_default=True,
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue, label=label, order=0, required=False
        )
        return queue, label

    @pytest.mark.parametrize("make_client", [_viewer_client, _member_client])
    def test_opening_a_session_reads_its_labels_and_stores_nothing(
        self, organization, workspace, user, make_client
    ):
        client = make_client(organization, workspace)
        project = _project(organization, workspace)
        session_id = str(uuid.uuid4())
        params = {
            "source_type": "trace_session",
            "source_id": session_id,
            "project_id": str(project.id),
        }

        with mock.patch(SESSION_EXISTS_PATH, return_value=True):
            before = client.get(_for_source_url(), params)
        assert before.status_code == status.HTTP_200_OK, before.data
        assert _result(before) == []
        assert not AnnotationQueue.all_objects.filter(project=project).exists()

        queue, label = self._default_queue(
            organization, workspace, user, project, "Session feedback"
        )
        self._default_queue(
            organization,
            workspace,
            user,
            _project(organization, workspace),
            "Another project's label",
        )
        with mock.patch(SESSION_EXISTS_PATH, return_value=True) as exists:
            resp = client.get(_for_source_url(), params)

        assert resp.status_code == status.HTTP_200_OK, resp.data
        [entry] = _result(resp)
        assert entry["queue"]["id"] == str(queue.id)
        assert entry["queue"]["is_default"] is True
        assert entry["item"] is None
        assert entry["labels"] == [
            {
                "id": str(label.id),
                "name": "Session feedback",
                "type": "text",
                "settings": label.settings,
                "description": "",
                "allow_notes": label.allow_notes,
                "required": False,
                "order": 0,
            }
        ]
        # One ClickHouse read, for the session's own project.
        exists.assert_called_once_with(project.id, session_id)
        assert not queue.items.exists()

    @pytest.mark.parametrize("state", ["paused", "completed"])
    def test_a_default_queue_that_is_not_active_keeps_its_labels(
        self, organization, workspace, user, state
    ):
        client = _member_client(organization, workspace)
        project = _project(organization, workspace)
        queue, label = self._default_queue(
            organization, workspace, user, project, "Session feedback"
        )
        other_queue, _label = self._default_queue(
            organization, workspace, user, _project(organization, workspace), "Other"
        )
        AnnotationQueue.objects.filter(pk__in=[queue.pk, other_queue.pk]).update(
            status=state
        )
        # As the session window sends it.
        params = {
            "sources": json.dumps(
                [{"source_type": "trace_session", "source_id": str(uuid.uuid4())}]
            )
        }

        with mock.patch(SESSION_EXISTS_PATH, return_value=True):
            resp = client.get(
                _for_source_url(), {**params, "project_id": str(project.id)}
            )
            without_project = client.get(_for_source_url(), params)

        assert resp.status_code == status.HTTP_200_OK, resp.data
        [entry] = _result(resp)
        assert entry["queue"]["id"] == str(queue.id)
        assert [item["id"] for item in entry["labels"]] == [str(label.id)]
        # Every other reader keeps getting the active default queues only.
        assert without_project.status_code == status.HTTP_200_OK, without_project.data
        assert _result(without_project) == []

    def test_without_a_project_every_default_queue_is_still_checked(
        self, auth_client, organization, workspace, user
    ):
        project = _project(organization, workspace)
        queue, _label = self._default_queue(
            organization, workspace, user, project, "Session feedback"
        )
        self._default_queue(
            organization, workspace, user, _project(organization, workspace), "Other"
        )

        with mock.patch(
            SESSION_EXISTS_PATH, side_effect=lambda pid, _sid: pid == project.id
        ) as exists:
            resp = auth_client.get(
                _for_source_url(),
                {"source_type": "trace_session", "source_id": str(uuid.uuid4())},
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert [e["queue"]["id"] for e in _result(resp)] == [str(queue.id)]
        assert exists.call_count == 2
