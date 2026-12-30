"""Regression tests for trace-detail ClickHouse index pruning and PG admission reads."""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction
from django.db.models import Q
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import (
    physical_span_detail_reads,
    trace_detail_reads,
)
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailReadBuilder,
    read_trace_detail,
)
from tracer.utils.request_authority import (
    project_queryset_for_request,
    write_access_under_lock,
)
from tracer.views.trace import TraceView


class _RecordingAnalytics:
    def __init__(self, responses: list[list[dict]]):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, dict]] = []

    def execute_ch_query(self, query, params=None, *, timeout_ms=None, settings=None):
        self.calls.append((query, dict(params or {}), dict(settings or {})))
        rows = self.responses.pop(0) if self.responses else []
        return SimpleNamespace(data=rows, complete=True)


def _sample_identity_row(project_id: str, trace_id: str = "T1") -> dict:
    return {
        "project_id": project_id,
        "trace_id": trace_id,
        "span_id": "S1",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "latest_is_deleted": 0,
        "latest_version": 1,
        "has_superseded_rows": 0,
    }


def _sample_span_row(project_id: str, trace_id: str = "T1") -> dict:
    return {
        "id": "S1",
        "trace_id": trace_id,
        "parent_span_id": None,
        "name": "root-span",
        "observation_type": "llm",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "end_time": datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        "input": '{"q": "hi"}',
        "output": '{"a": "ok"}',
        "model": "gpt-4o",
        "latency_ms": 120,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.001,
        "status": "OK",
        "status_message": None,
        "tags": "[]",
        "span_events": "[]",
        "provider": "openai",
        "span_attributes": "{}",
        "project_version_id": None,
        "custom_eval_config_id": None,
        "trace_session_id": None,
        "metadata_json": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
    }


@pytest.mark.unit
class TestClickHouseKeyPruningAndSettings:
    def test_identity_query_keeps_project_id_unshadowed_in_inner_scan(self):
        builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="T1")
        sql, params = builder.build_identity_query()

        assert params == {"detail_project_ids": ("P1",), "detail_trace_id": "T1"}
        inner = sql.split("FROM (", 1)[1]
        assert "toString(project_id) AS project_id" not in inner
        assert "project_id AS grouped_project_id" in inner
        assert "toString(grouped_project_id) AS project_id" in sql.split("FROM (", 1)[0]

    def test_span_anchor_query_keeps_project_id_unshadowed_in_inner_scan(self):
        builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="")
        sql, params = builder.build_span_anchor_query("S1")

        assert params == {"detail_project_ids": ("P1",), "detail_span_id": "S1"}
        inner = sql.split("FROM (", 1)[1]
        assert "toString(project_id) AS project_id" not in inner
        assert "project_id AS grouped_project_id" in inner
        assert "toString(grouped_project_id) AS project_id" in sql.split("FROM (", 1)[0]

    def test_physical_span_detail_query_uses_non_shadowing_project_id_alias(self):
        hour = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)
        winner = datetime(2026, 8, 8, 12, 20, tzinfo=UTC)
        project_id = str(uuid.uuid4())
        reference = {
            "project_id": project_id,
            "trace_id": "trace-1",
            "start_hour": hour,
            "observation_type": "llm",
            "service_name": "svc-a",
            "expected_start_time": winner,
            "expected_version": "2",
        }
        sql, _params = physical_span_detail_reads.build_physical_span_detail_query(
            span_id="span-1", reference=reference
        )
        assert "toString(project_id) AS project_id_str" in sql
        assert "toString(project_id) AS project_id," not in sql

        analytics = MagicMock()
        analytics.execute_ch_query.return_value = SimpleNamespace(
            complete=True,
            data=[
                {
                    "project_id_str": project_id,
                    "trace_id": "trace-1",
                    "id": "span-1",
                    "start_hour": hour,
                    "start_time": winner,
                    "observation_type": "llm",
                    "service_name": "svc-a",
                    "_version": "2",
                    "is_deleted": 0,
                    "span_attributes": "{}",
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                }
            ],
        )
        row = physical_span_detail_reads.read_physical_span_detail(
            analytics=analytics,
            span_id="span-1",
            reference=reference,
            authorized_project_id=project_id,
        )
        assert row["project_id"] == project_id
        assert "project_id_str" not in row

    def test_trace_detail_read_settings_default_to_one_thread_with_projections(
        self, settings, monkeypatch
    ):
        monkeypatch.delenv("TRACE_DETAIL_READ_MAX_THREADS", raising=False)
        if hasattr(settings, "TRACE_DETAIL_READ_MAX_THREADS"):
            del settings.TRACE_DETAIL_READ_MAX_THREADS
        assert trace_detail_reads._READ_SETTINGS["max_threads"] == 1
        assert trace_detail_reads._READ_SETTINGS["optimize_use_projections"] == 1
        assert trace_detail_reads._read_settings(7) == {
            **trace_detail_reads._READ_SETTINGS,
            "max_threads": 1,
            "max_result_rows": 7,
        }

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [(4, 4), ("2", 2), (0, 1), (-3, 1), (64, 16), ("many", 1)],
    )
    def test_trace_detail_read_threads_follow_the_setting_within_bounds(
        self, settings, monkeypatch, configured, expected
    ):
        monkeypatch.delenv("TRACE_DETAIL_READ_MAX_THREADS", raising=False)
        settings.TRACE_DETAIL_READ_MAX_THREADS = configured
        assert trace_detail_reads._read_settings(1)["max_threads"] == expected

    def test_trace_detail_read_threads_fall_back_to_the_environment(
        self, settings, monkeypatch
    ):
        if hasattr(settings, "TRACE_DETAIL_READ_MAX_THREADS"):
            del settings.TRACE_DETAIL_READ_MAX_THREADS
        monkeypatch.setenv("TRACE_DETAIL_READ_MAX_THREADS", "3")
        assert trace_detail_reads._read_settings(1)["max_threads"] == 3

    @pytest.mark.parametrize("threads", [1, 4])
    def test_only_single_thread_identity_reads_use_pread(self, settings, threads):
        settings.TRACE_DETAIL_READ_MAX_THREADS = threads
        analytics = _RecordingAnalytics(
            [[_sample_identity_row("P1")], [_sample_span_row("P1")], []]
        )
        read_trace_detail(analytics=analytics, project_ids=["P1"], trace_id="T1")

        identity, content, annotations = (call[2] for call in analytics.calls)
        expected = trace_detail_reads._read_settings(1001)
        if threads == 1:
            expected["local_filesystem_read_method"] = "pread"
        assert identity == expected
        assert content == trace_detail_reads._read_settings(2)
        assert annotations == trace_detail_reads._read_settings(5001)

    def test_annotation_query_skips_when_org_has_zero_labels_and_scopes_when_present(
        self,
    ):
        builder = TraceDetailReadBuilder(project_ids=["P1"], trace_id="T1")

        empty_sql, empty_params = builder.build_annotation_query(
            project_id="P1", span_ids=["S1"], label_ids=()
        )
        assert empty_sql == ""
        assert empty_params == {}

        scoped_sql, scoped_params = builder.build_annotation_query(
            project_id="P1", span_ids=["S1"], label_ids=["L1", "L2", "L1"]
        )
        assert "PREWHERE label_id IN %(detail_annotation_label_ids)s" in scoped_sql
        assert scoped_params["detail_annotation_label_ids"] == ("L1", "L2")

        overflow_labels = [f"L{i}" for i in range(4097)]
        fallback_sql, fallback_params = builder.build_annotation_query(
            project_id="P1", span_ids=["S1"], label_ids=overflow_labels
        )
        assert "detail_annotation_label_ids" not in fallback_params
        assert "label_id IN" not in fallback_sql

    def test_read_trace_detail_skips_clickhouse_annotation_query_on_empty_label_list(
        self,
    ):
        analytics = _RecordingAnalytics(
            [[_sample_identity_row("P1")], [_sample_span_row("P1")]]
        )
        detail = read_trace_detail(
            analytics=analytics,
            project_ids=["P1"],
            trace_id="T1",
            annotation_label_ids_resolver=lambda _pid: (),
        )
        assert detail.query_count == 2
        assert detail.annotations == ()
        assert len(analytics.calls) == 2
        assert all("model_hub_score" not in call[0] for call in analytics.calls)

    def test_retrieve_trace_detail_ch_resolves_org_labels_and_logs_metrics(self):
        org_id = uuid.uuid4()
        project_id = str(uuid.uuid4())
        label_id = uuid.uuid4()
        request = SimpleNamespace(organization=SimpleNamespace(id=org_id))

        analytics = _RecordingAnalytics(
            [
                [_sample_identity_row(project_id)],
                [_sample_span_row(project_id)],
                [],
            ]
        )

        with ExitStack() as stack:
            proj_mgr = MagicMock()
            proj_mgr.filter.return_value.values_list.return_value.__getitem__.return_value = [
                project_id
            ]
            stack.enter_context(patch.object(Project, "no_workspace_objects", proj_mgr))

            trace_mgr = MagicMock()
            trace_mgr.filter.return_value.first.return_value = None
            stack.enter_context(patch.object(Trace, "objects", trace_mgr))

            cfg_mgr = MagicMock()
            cfg_mgr.filter.return_value.select_related.return_value.__getitem__.return_value = []
            stack.enter_context(patch.object(CustomEvalConfig, "objects", cfg_mgr))

            labels_mgr = MagicMock()
            labels_mgr.filter.return_value.values_list.return_value.__getitem__.return_value = [
                label_id
            ]
            stack.enter_context(
                patch.object(AnnotationsLabels._meta, "base_manager", labels_mgr)
            )
            stack.enter_context(
                patch(
                    "tracer.views.trace._project_workspace_scope_q",
                    lambda _req, project_prefix="": Q(),
                )
            )
            log_mock = stack.enter_context(
                patch(
                    "tracer.services.clickhouse.v2.query_builders.trace_detail.logger"
                )
            )
            retrieve_trace_detail_ch(MagicMock(), request, "T1", analytics)

        labels_mgr.filter.assert_called_once_with(organization_id=org_id)
        ann_sql, ann_params, _ = analytics.calls[2]
        assert "label_id IN %(detail_annotation_label_ids)s" in ann_sql
        assert ann_params["detail_annotation_label_ids"] == (str(label_id),)
        log_mock.info.assert_any_call(
            "trace_detail_read_completed",
            query_count=3,
            elapsed_ms=pytest.approx(0.0, abs=5000.0),
            span_count=1,
            authorized_project_count=1,
            project_pinned=False,
            has_unserved_span_rows=False,
        )


def _numeric_label(name, organization, workspace, *, deleted=False):
    from model_hub.models.choices import AnnotationTypeChoices

    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )


@pytest.mark.django_db
@pytest.mark.integration
class TestTraceDetailAnnotationLabelResolution:
    def test_non_default_workspace_request_resolves_every_org_label(
        self, user, organization, workspace
    ):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            set_workspace_context,
        )

        # Create the rows with no workspace bound, so BaseModel.save keeps
        # workspace NULL on the legacy org-level label.
        clear_workspace_context()
        request_ws = Workspace.no_workspace_objects.create(
            name="Trace detail request workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_ws = Workspace.no_workspace_objects.create(
            name="Trace detail sibling workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_org = Organization.objects.create(name="Trace detail other org")
        legacy = _numeric_label("legacy-org-level", organization, None)
        in_request_ws = _numeric_label("request-ws", organization, request_ws)
        in_sibling_ws = _numeric_label("sibling-ws", organization, sibling_ws)
        in_default_ws = _numeric_label("default-ws", organization, workspace)
        soft_deleted = _numeric_label(
            "soft-deleted", organization, request_ws, deleted=True
        )
        foreign = _numeric_label("other-org", other_org, None)
        assert legacy.workspace_id is None

        project_id = str(uuid.uuid4())
        analytics = _RecordingAnalytics(
            [
                [_sample_identity_row(project_id)],
                [_sample_span_row(project_id)],
                [],
            ]
        )
        request = SimpleNamespace(organization=organization)

        set_workspace_context(
            workspace=request_ws, organization=organization, user=user
        )
        # The bound non-default workspace hides the legacy label from the
        # workspace-filtered managers; the resolver must not depend on them.
        assert not AnnotationsLabels.all_objects.filter(id=legacy.id).exists()

        with ExitStack() as stack:
            proj_mgr = MagicMock()
            proj_mgr.filter.return_value.values_list.return_value.__getitem__.return_value = [
                project_id
            ]
            stack.enter_context(patch.object(Project, "no_workspace_objects", proj_mgr))
            trace_mgr = MagicMock()
            trace_mgr.filter.return_value.first.return_value = None
            stack.enter_context(patch.object(Trace, "objects", trace_mgr))
            cfg_mgr = MagicMock()
            cfg_mgr.filter.return_value.select_related.return_value.__getitem__.return_value = []
            stack.enter_context(patch.object(CustomEvalConfig, "objects", cfg_mgr))
            stack.enter_context(
                patch(
                    "tracer.views.trace._project_workspace_scope_q",
                    lambda _req, project_prefix="": Q(),
                )
            )
            retrieve_trace_detail_ch(MagicMock(), request, "T1", analytics)

        ann_sql, ann_params, _ = analytics.calls[2]
        assert "label_id IN %(detail_annotation_label_ids)s" in ann_sql
        resolved = set(ann_params["detail_annotation_label_ids"])
        assert str(legacy.id) in resolved
        assert {
            str(in_request_ws.id),
            str(in_sibling_ws.id),
            str(in_default_ws.id),
            str(soft_deleted.id),
        } <= resolved
        assert str(foreign.id) not in resolved


@pytest.mark.django_db
@pytest.mark.integration
class TestRequestAuthorityQueryDeduplication:
    def test_owner_workspace_admission_queries_org_membership_once(
        self, user, organization, workspace
    ):
        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"

        with CaptureQueriesContext(connection) as queries:
            view.check_permissions(req)

        org_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
        ]
        assert len(org_mem_queries) == 1

    def test_member_workspace_admission_queries_org_and_workspace_membership_once(
        self, user, organization, workspace
    ):
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).update(level=Level.WORKSPACE_VIEWER, role=OrganizationRoles.WORKSPACE_VIEWER)

        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"

        with CaptureQueriesContext(connection) as queries:
            view.check_permissions(req)

        org_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
        ]
        ws_mem_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_workspacemembership"' in q["sql"]
        ]
        assert len(org_mem_queries) == 1
        assert len(ws_mem_queries) == 1

    def test_no_workspace_owner_read_reuses_admitted_decision_in_scope_query(
        self, user, organization, project
    ):
        req = SimpleNamespace(
            user=user, organization=organization, workspace=None, method="GET"
        )
        view = TraceView()
        view.action = "retrieve"
        view.check_permissions(req)

        with CaptureQueriesContext(connection) as queries:
            ids = list(project_queryset_for_request(req).values_list("id", flat=True))

        assert project.id in ids
        membership_queries = [
            q["sql"]
            for q in queries.captured_queries
            if '"accounts_organization_membership"' in q["sql"]
            or '"accounts_user"' in q["sql"]
        ]
        assert membership_queries == []

    def test_revoked_membership_still_denied_across_checks_and_under_write_lock(
        self, user, organization, workspace
    ):
        from accounts.models.user import scoped_membership_read_memo

        req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace, method="POST"
        )
        view = TraceView()
        view.action = "create"
        view.check_permissions(req)

        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        with pytest.raises(PermissionDenied):
            view.check_permissions(req)

        with scoped_membership_read_memo():
            # Prime memo with another org, then verify write_access_under_lock
            # ignores any surrounding memo and reads live rows under FOR SHARE.
            assert user.get_membership(organization) is None
            with transaction.atomic():
                assert write_access_under_lock(req) is False
