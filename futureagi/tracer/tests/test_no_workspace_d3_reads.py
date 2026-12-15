"""Regression tests for explicit-organization no-workspace tracer read scoping."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import Client
from rest_framework import status

from accounts.models.user import OrgApiKey
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.no_workspace_layout import dispatch_get, request_for
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.monitor import (
    AlertTypeChoices,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.selectors.eval_tasks.scope import (
    eval_tasks_in_scope,
    project_workspace_scope_q,
)
from tracer.views import insights as insights_views
from tracer.views import instant_eval as instant_eval_views
from tracer.views import trace as trace_views
from tracer.views.eval_task import EvalTaskView
from tracer.views.feed._permissions import (
    get_accessible_project_ids,
    is_authorized_empty_feed_scope,
    resolve_requested_project_ids,
)
from tracer.views.monitor import UserAlertMonitorLogView, UserAlertMonitorView
from tracer.views.project_version import ProjectVersionView

pytest_plugins = ["tfc.tests.no_workspace_layout"]


def _make_eval_task(project, name: str) -> EvalTask:
    return EvalTask.no_workspace_objects.create(
        project=project,
        name=name,
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.PENDING,
    )


def _make_custom_eval_config(project, name: str) -> CustomEvalConfig:
    template = EvalTemplate.no_workspace_objects.create(
        name=f"{name}-tpl",
        organization=project.organization,
        workspace=project.workspace,
        eval_type="llm",
        config={"output": "score"},
    )
    return CustomEvalConfig.no_workspace_objects.create(
        project=project,
        eval_template=template,
        name=name,
        config={},
    )


@pytest.mark.integration
class TestEvalTaskSelectorsAndView:
    def test_request_free_selectors_deny_by_default_without_workspace(
        self, no_workspace_layout
    ):
        layout = no_workspace_layout
        t0 = _make_eval_task(layout.p0, "task-p0")
        t1 = _make_eval_task(layout.p1, "task-p1")
        t2 = _make_eval_task(layout.p2, "task-p2")
        _make_eval_task(layout.p_deleted, "task-deleted")
        _make_eval_task(layout.pb, "task-pb")

        qs = EvalTask.no_workspace_objects.all()
        assert (
            list(eval_tasks_in_scope(qs, organization=layout.org_a, workspace=None))
            == []
        )
        assert list(eval_tasks_in_scope(qs, organization=None, workspace=None)) == []

        allowed_ids = set(
            eval_tasks_in_scope(
                qs,
                organization=layout.org_a,
                workspace=None,
                reads_every_workspace=True,
            ).values_list("id", flat=True)
        )
        assert allowed_ids == {t0.id, t1.id, t2.id}

        w1_ids = set(
            eval_tasks_in_scope(
                qs, organization=layout.org_a, workspace=layout.w1
            ).values_list("id", flat=True)
        )
        assert w1_ids == {t0.id, t1.id}

        w2_ids = set(
            eval_tasks_in_scope(
                qs, organization=layout.org_a, workspace=layout.w2
            ).values_list("id", flat=True)
        )
        assert w2_ids == {t2.id}

        assert (
            EvalTask.no_workspace_objects.filter(
                project_workspace_scope_q(layout.org_a.id, None)
            ).count()
            == 0
        )

    def test_eval_task_view_selectors_follow_explicit_org_matrix_and_cache_once(
        self, no_workspace_layout
    ):
        layout = no_workspace_layout
        t0 = _make_eval_task(layout.p0, "task-p0")
        t1 = _make_eval_task(layout.p1, "task-p1")
        t2 = _make_eval_task(layout.p2, "task-p2")
        _make_eval_task(layout.p_deleted, "task-del")
        _make_eval_task(layout.pb, "task-b")

        c0 = _make_custom_eval_config(layout.p0, "cfg-p0")
        c1 = _make_custom_eval_config(layout.p1, "cfg-p1")
        c2 = _make_custom_eval_config(layout.p2, "cfg-p2")
        _make_custom_eval_config(layout.p_deleted, "cfg-del")
        _make_custom_eval_config(layout.pb, "cfg-b")

        def _view_for(user, org, ws):
            v = EvalTaskView()
            v.request = request_for(user, org, ws)
            return v

        for denied_user, denied_org in (
            (layout.member_a, layout.org_a),
            (layout.viewer_a, layout.org_a),
            (layout.admin_b_member_a, layout.org_a),
            (layout.admin_a, None),
        ):
            view = _view_for(denied_user, denied_org, None)
            assert (
                view._scope_eval_task_queryset(
                    EvalTask.no_workspace_objects.all()
                ).count()
                == 0
            )
            assert (
                view._scope_project_queryset(
                    layout.p1.__class__.no_workspace_objects.all()
                ).count()
                == 0
            )
            assert (
                view._scope_custom_eval_config_queryset(
                    CustomEvalConfig.no_workspace_objects.all()
                ).count()
                == 0
            )

        for privileged in (layout.admin_a, layout.owner_a):
            view = _view_for(privileged, layout.org_a, None)
            with patch(
                "tracer.views.eval_task.reads_every_workspace_of",
                wraps=__import__(
                    "tfc.utils.base_viewset", fromlist=["reads_every_workspace_of"]
                ).reads_every_workspace_of,
            ) as role_spy:
                task_ids = set(
                    view._scope_eval_task_queryset(
                        EvalTask.no_workspace_objects.all()
                    ).values_list("id", flat=True)
                )
                proj_ids = set(
                    view._scope_project_queryset(
                        layout.p1.__class__.no_workspace_objects.all()
                    ).values_list("id", flat=True)
                )
                cfg_ids = set(
                    view._scope_custom_eval_config_queryset(
                        CustomEvalConfig.no_workspace_objects.all()
                    ).values_list("id", flat=True)
                )
                assert role_spy.call_count == 1
            assert task_ids == {t0.id, t1.id, t2.id}
            assert proj_ids == {layout.p0.id, layout.p1.id, layout.p2.id}
            assert cfg_ids == {c0.id, c1.id, c2.id}

        w2_view = _view_for(layout.w2_member, layout.org_a, layout.w2)
        assert set(
            w2_view._scope_eval_task_queryset(
                EvalTask.no_workspace_objects.all()
            ).values_list("id", flat=True)
        ) == {t2.id}
        assert set(
            w2_view._scope_project_queryset(
                layout.p1.__class__.no_workspace_objects.all()
            ).values_list("id", flat=True)
        ) == {layout.p2.id}
        assert set(
            w2_view._scope_custom_eval_config_queryset(
                CustomEvalConfig.no_workspace_objects.all()
            ).values_list("id", flat=True)
        ) == {c2.id}

    def test_real_user_api_key_eval_task_get_without_workspace_memberships(
        self, no_workspace_layout
    ):
        layout = no_workspace_layout
        t1 = _make_eval_task(layout.p1, "auth-task-p1")
        t2 = _make_eval_task(layout.p2, "auth-task-p2")
        _make_eval_task(layout.pb, "auth-task-pb")

        for actor in (layout.member_a, layout.admin_a):
            WorkspaceMembership.no_workspace_objects.filter(
                user=actor, workspace__organization=layout.org_a
            ).delete()

        member_key = OrgApiKey.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=None,
            user=layout.member_a,
            type="user",
            enabled=True,
        )
        admin_key = OrgApiKey.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=None,
            user=layout.admin_a,
            type="user",
            enabled=True,
        )

        observed = []
        orig_list = EvalTaskView.list

        def _spy_list(view_self, request, *args, **kwargs):
            observed.append(
                (request.user.id, request.organization.id, request.workspace)
            )
            return orig_list(view_self, request, *args, **kwargs)

        client = Client()
        with (
            patch.object(EvalTaskView, "list", _spy_list),
            patch(
                "accounts.models.workspace.Workspace.objects.get_or_create",
                side_effect=AssertionError("default workspace must not be created"),
            ),
        ):
            member_resp = client.get(
                "/tracer/eval-task/",
                HTTP_X_API_KEY=member_key.api_key,
                HTTP_X_SECRET_KEY=member_key.secret_key,
            )
            admin_resp = client.get(
                "/tracer/eval-task/",
                HTTP_X_API_KEY=admin_key.api_key,
                HTTP_X_SECRET_KEY=admin_key.secret_key,
            )

        assert member_resp.status_code == status.HTTP_403_FORBIDDEN, member_resp.content
        assert member_resp.json()["code"] == "no_workspace_access"
        assert admin_resp.status_code == status.HTTP_200_OK, admin_resp.content
        assert observed == [
            (layout.admin_a.id, layout.org_a.id, layout.w1),
        ]

        admin_items = admin_resp.json()["results"]
        admin_ids = {row["id"] for row in admin_items}
        assert str(t1.id) in admin_ids
        assert str(t2.id) not in admin_ids
        assert str(layout.pb.id) not in {row.get("project") for row in admin_items}


@pytest.mark.integration
class TestVoiceListFeedInsightsInstantEvalMonitorAndVersions:
    def test_voice_list_strict_project_lookup_before_analytics(
        self, no_workspace_layout
    ):
        layout = no_workspace_layout
        view = trace_views.TraceView.as_view({"get": "list_voice_calls"})

        for denied_user, denied_org in (
            (layout.member_a, layout.org_a),
            (layout.admin_b_member_a, layout.org_a),
            (layout.admin_a, None),
        ):
            with patch("tracer.views.trace.V2AnalyticsQueryService") as analytics_cls:
                resp = dispatch_get(
                    view,
                    "/tracer/trace/list_voice_calls/",
                    user=denied_user,
                    organization=denied_org,
                    workspace=None,
                    query={"project_id": str(layout.p1.id)},
                )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
            analytics_cls.assert_not_called()

        with (
            patch("tracer.views.trace.V2AnalyticsQueryService") as analytics_cls,
            patch.object(
                trace_views.TraceView,
                "_list_voice_calls_clickhouse",
                return_value=trace_views.TraceView()._gm.success_response(
                    {"calls": []}
                ),
            ) as clickhouse_list,
        ):
            ok_resp = dispatch_get(
                view,
                "/tracer/trace/list_voice_calls/",
                user=layout.admin_a,
                organization=layout.org_a,
                workspace=None,
                query={"project_id": str(layout.p2.id)},
            )
            assert ok_resp.status_code == status.HTTP_200_OK
            analytics_cls.assert_called_once()
            clickhouse_list.assert_called_once()

        with patch("tracer.views.trace.V2AnalyticsQueryService") as analytics_cls:
            foreign_resp = dispatch_get(
                view,
                "/tracer/trace/list_voice_calls/",
                user=layout.admin_a,
                organization=layout.org_a,
                workspace=None,
                query={"project_id": str(layout.pb.id)},
            )
            assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
            assert foreign_resp.data["result"] == "Project not found"
            analytics_cls.assert_not_called()

    def test_error_feed_permissions_explicit_org_matrix(self, no_workspace_layout):
        layout = no_workspace_layout

        member_req = request_for(layout.member_a, layout.org_a, None)
        assert get_accessible_project_ids(member_req) == []
        assert resolve_requested_project_ids(member_req, str(layout.p1.id)) is None
        assert is_authorized_empty_feed_scope(member_req) is True

        cross_req = request_for(layout.admin_b_member_a, layout.org_a, None)
        assert get_accessible_project_ids(cross_req) == []

        no_org_req = request_for(layout.admin_a, None, None)
        assert get_accessible_project_ids(no_org_req) == []
        assert is_authorized_empty_feed_scope(no_org_req) is False

        admin_req = request_for(layout.admin_a, layout.org_a, None)
        admin_ids = set(get_accessible_project_ids(admin_req))
        assert {str(layout.p0.id), str(layout.p1.id), str(layout.p2.id)} <= admin_ids
        assert str(layout.pb.id) not in admin_ids

        w2_req = request_for(layout.w2_member, layout.org_a, layout.w2)
        assert get_accessible_project_ids(w2_req) == [str(layout.p2.id)]
        assert resolve_requested_project_ids(w2_req, str(layout.p2.id)) == [
            str(layout.p2.id)
        ]
        assert resolve_requested_project_ids(w2_req, str(layout.p1.id)) is None

    def test_insights_project_config_and_run_helpers(self, no_workspace_layout):
        layout = no_workspace_layout
        cfg1 = InsightConfig.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w1,
            project=layout.p1,
            name="Cfg W1",
            question="Q1",
        )
        cfg2 = InsightConfig.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w2,
            project=layout.p2,
            name="Cfg W2",
            question="Q2",
        )
        cfg_b = InsightConfig.no_workspace_objects.create(
            organization=layout.org_b,
            workspace=layout.w3,
            project=layout.pb,
            name="Cfg B",
            question="QB",
        )
        run1 = InsightRun.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w1,
            project=layout.p1,
            config=cfg1,
            status="completed",
        )
        run2 = InsightRun.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w2,
            project=layout.p2,
            config=cfg2,
            status="completed",
        )
        run_b = InsightRun.no_workspace_objects.create(
            organization=layout.org_b,
            workspace=layout.w3,
            project=layout.pb,
            config=cfg_b,
            status="completed",
        )

        for denied_user, denied_org in (
            (layout.member_a, layout.org_a),
            (layout.admin_b_member_a, layout.org_a),
            (layout.admin_a, None),
        ):
            req = request_for(denied_user, denied_org, None)
            assert insights_views._project(req, layout.p1.id) is None
            assert insights_views._configs(req).count() == 0
            assert insights_views._runs(req).count() == 0

        admin_req = request_for(layout.admin_a, layout.org_a, None)
        assert insights_views._project(admin_req, layout.p2.id).id == layout.p2.id
        assert insights_views._project(admin_req, layout.pb.id) is None
        assert set(insights_views._configs(admin_req).values_list("id", flat=True)) == {
            cfg1.id,
            cfg2.id,
        }
        assert set(insights_views._runs(admin_req).values_list("id", flat=True)) == {
            run1.id,
            run2.id,
        }
        assert run_b.id not in set(
            insights_views._runs(admin_req).values_list("id", flat=True)
        )

        w2_req = request_for(layout.w2_member, layout.org_a, layout.w2)
        set_workspace_context(
            workspace=layout.w2, organization=layout.org_a, user=layout.w2_member
        )
        try:
            assert insights_views._project(w2_req, layout.p2.id).id == layout.p2.id
            assert insights_views._project(w2_req, layout.p1.id) is None
            assert list(
                insights_views._configs(w2_req).values_list("id", flat=True)
            ) == [cfg2.id]
            assert list(insights_views._runs(w2_req).values_list("id", flat=True)) == [
                run2.id
            ]
        finally:
            clear_workspace_context()

    def test_instant_eval_project_helper_explicit_org_matrix(self, no_workspace_layout):
        layout = no_workspace_layout

        for denied_user, denied_org in (
            (layout.member_a, layout.org_a),
            (layout.admin_b_member_a, layout.org_a),
            (layout.admin_a, None),
        ):
            req = request_for(denied_user, denied_org, None)
            assert instant_eval_views._project(req, layout.p1.id) is None

        admin_req = request_for(layout.admin_a, layout.org_a, None)
        assert instant_eval_views._project(admin_req, layout.p1.id).id == layout.p1.id
        assert instant_eval_views._project(admin_req, layout.p2.id).id == layout.p2.id
        assert instant_eval_views._project(admin_req, layout.pb.id) is None

        w2_req = request_for(layout.w2_member, layout.org_a, layout.w2)
        assert instant_eval_views._project(w2_req, layout.p2.id).id == layout.p2.id
        assert instant_eval_views._project(w2_req, layout.p1.id) is None

    def test_monitor_and_monitor_log_no_workspace_scope(self, no_workspace_layout):
        layout = no_workspace_layout
        m1 = UserAlertMonitor.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w1,
            project=layout.p1,
            name="Monitor W1",
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            critical_threshold_value=1.0,
        )
        m2 = UserAlertMonitor.no_workspace_objects.create(
            organization=layout.org_a,
            workspace=layout.w2,
            project=layout.p2,
            name="Monitor W2",
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            critical_threshold_value=1.0,
        )
        mb = UserAlertMonitor.no_workspace_objects.create(
            organization=layout.org_b,
            workspace=layout.w3,
            project=layout.pb,
            name="Monitor B",
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            critical_threshold_value=1.0,
        )
        l1 = UserAlertMonitorLog.objects.create(
            alert=m1, type=AlertTypeChoices.CRITICAL, message="Threshold exceeded"
        )
        l2 = UserAlertMonitorLog.objects.create(
            alert=m2, type=AlertTypeChoices.CRITICAL, message="Threshold exceeded"
        )
        UserAlertMonitorLog.objects.create(
            alert=mb, type=AlertTypeChoices.CRITICAL, message="Threshold exceeded"
        )

        for denied_user, denied_org in (
            (layout.member_a, layout.org_a),
            (layout.admin_b_member_a, layout.org_a),
            (layout.admin_a, None),
        ):
            req = request_for(denied_user, denied_org, None)
            mview = UserAlertMonitorView()
            mview.request = req
            assert mview._visible_observe_projects().count() == 0

            lview = UserAlertMonitorLogView()
            lview.request = req
            assert lview._visible_alert_queryset().count() == 0
            assert lview.get_queryset().count() == 0

        admin_req = request_for(layout.admin_a, layout.org_a, None)
        mview = UserAlertMonitorView()
        mview.request = admin_req
        assert set(mview._visible_observe_projects().values_list("id", flat=True)) == {
            layout.p0.id,
            layout.p1.id,
            layout.p2.id,
        }
        lview = UserAlertMonitorLogView()
        lview.request = admin_req
        assert set(lview._visible_alert_queryset().values_list("id", flat=True)) == {
            m1.id,
            m2.id,
        }
        assert set(lview.get_queryset().values_list("id", flat=True)) == {l1.id, l2.id}

    def test_project_version_get_queryset_missing_org_and_compatibility(
        self, no_workspace_layout
    ):
        layout = no_workspace_layout

        def _version_ids(user, org, ws):
            req = request_for(user, org, ws)
            req.query_params = {}
            view = ProjectVersionView()
            view.request = req
            view.kwargs = {}
            set_workspace_context(workspace=ws, organization=org, user=user)
            try:
                return set(view.get_queryset().values_list("id", flat=True))
            finally:
                clear_workspace_context()

        # Strict missing-org short-circuit (even for admin whose user.organization == org_a).
        assert _version_ids(layout.admin_a, None, None) == set()
        assert _version_ids(layout.member_a, layout.org_a, None) == set()
        assert _version_ids(layout.admin_b_member_a, layout.org_a, None) == set()
        assert _version_ids(layout.admin_a, layout.org_a, None) == {
            layout.v0.id,
            layout.v1.id,
            layout.v2.id,
        }
        assert _version_ids(layout.w2_member, layout.org_a, layout.w2) == {layout.v2.id}
