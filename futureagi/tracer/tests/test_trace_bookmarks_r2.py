"""Trace bookmarks r2: truncation flag, (project, trace) pairs, workspace scope.

Follow-ups to ``test_trace_bookmarks.py`` from the lane review: the bookmark
filter id set is capped, so the response must say when it was cut; in org scope
a trace id reused across projects must not leak into another project's
"Bookmarked" view; a project in the same org but another workspace is a 404;
and the synthetic ``trace_id IN`` filter must compile to real SQL.
"""

import uuid

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests.test_trace_bookmarks import (
    TestTraceListBookmarks as _ListHarness,
)
from tracer.tests.test_trace_bookmarks import (
    _overlay,
    _overlay_model,
    _patch,
)


@pytest.mark.django_db
class TestBookmarkFilterTruncationFlag:
    harness = _ListHarness()

    def _list(self, *a, **k):
        return self.harness._list(*a, **k)

    def test_flag_set_when_id_set_is_cut(self, observe_project, monkeypatch):
        from tracer.views import trace as trace_views

        monkeypatch.setattr(trace_views, "TRACE_BOOKMARK_FILTER_MAX_IDS", 3)
        for _ in range(5):
            _overlay(observe_project.id, str(uuid.uuid4()))

        _, payload, _ = self._list(
            observe_project.id, [], total=0, validated_extra={"bookmarked": True}
        )

        assert payload["metadata"]["bookmark_filter_truncated"] is True

    def test_flag_set_for_not_bookmarked_when_cut(self, observe_project, monkeypatch):
        from tracer.views import trace as trace_views

        monkeypatch.setattr(trace_views, "TRACE_BOOKMARK_FILTER_MAX_IDS", 2)
        for _ in range(4):
            _overlay(observe_project.id, str(uuid.uuid4()))

        _, payload, _ = self._list(
            observe_project.id, [], total=0, validated_extra={"bookmarked": False}
        )

        assert payload["metadata"]["bookmark_filter_truncated"] is True

    def test_flag_false_when_within_cap(self, observe_project):
        _overlay(observe_project.id, str(uuid.uuid4()))

        _, payload, _ = self._list(
            observe_project.id, [], total=0, validated_extra={"bookmarked": True}
        )

        assert payload["metadata"]["bookmark_filter_truncated"] is False

    def test_flag_absent_without_bookmark_filter(self, observe_project):
        _, payload, _ = self._list(observe_project.id, [], total=0)

        assert "bookmark_filter_truncated" not in payload["metadata"]


@pytest.mark.django_db
class TestBookmarkedOrgScopePairs:
    harness = _ListHarness()
    helper = harness.helper

    def _org_list(self, org_projects, rows, **extra):
        from unittest import mock

        view = self.helper._make_view()
        request = self.helper._make_request(page_size=5)
        analytics = self.helper._routing_analytics(trace_rows=rows)

        def read_page(**kwargs):
            from tracer.tests.test_trace_bookmarks import _bounded_page

            return _bounded_page(rows, total=len(rows))

        validated = {
            "filters": [],
            "page_number": 0,
            "page_size": 5,
            "allow_sampled": True,
            **extra,
        }
        with (
            mock.patch("tracer.views.trace.CustomEvalConfig") as mock_cfg,
            mock.patch(
                "tracer.views.trace.get_annotation_labels_for_project",
                return_value=[],
            ),
            mock.patch(
                "tracer.views.trace._build_annotation_map_from_scores",
                return_value={},
            ),
            mock.patch(
                "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
                side_effect=read_page,
            ),
        ):
            mock_cfg.objects.filter.return_value.select_related.return_value = []
            return view._list_traces_of_session_clickhouse(
                request,
                project_id=None,
                validated_data=validated,
                analytics=analytics,
                org_project_ids=[str(p.id) for p in org_projects],
                org=request.organization,
            )

    def test_reused_trace_id_is_not_listed_under_other_project(
        self, observe_project, project
    ):
        shared = str(uuid.uuid4())
        _overlay(observe_project.id, shared)  # starred in A only
        rows = [
            {"project_id": str(observe_project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": shared},
        ]

        status_name, payload = self._org_list(
            [observe_project, project], rows, bookmarked=True
        )

        assert status_name == "ok"
        assert [(r["project_id"], r["trace_id"]) for r in payload["table"]] == [
            (str(observe_project.id), shared)
        ]
        assert all(r["bookmarked"] for r in payload["table"])

    def test_unfiltered_org_list_keeps_both_rows(self, observe_project, project):
        shared = str(uuid.uuid4())
        _overlay(observe_project.id, shared)
        rows = [
            {"project_id": str(observe_project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": shared},
        ]

        _, payload = self._org_list([observe_project, project], rows)

        flags = {r["project_id"]: r["bookmarked"] for r in payload["table"]}
        assert flags == {str(observe_project.id): True, str(project.id): False}


@pytest.mark.django_db
class TestBookmarkWorkspaceScope:
    def test_project_in_other_workspace_of_same_org_is_404(
        self, auth_client, observe_project, user
    ):
        other_ws = Workspace.objects.create(
            name="Second Workspace",
            organization=observe_project.organization,
            is_default=False,
            created_by=user,
        )
        other_project = Project.objects.create(
            name="Other Workspace Project",
            organization=observe_project.organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        trace = Trace.objects.create(project=other_project, name="other ws trace")

        response = _patch(auth_client, trace.id, other_project.id, True)

        assert response.status_code == 404
        assert not _overlay_model().objects.exists()


def test_bookmark_filter_compiles_to_real_trace_id_in_sql():
    from tracer.services.clickhouse.v2.query_builders.observe_usage import (
        ObserveTraceListQueryBuilderV2,
    )
    from tracer.views.trace import _trace_bookmark_filter

    project_id = str(uuid.uuid4())
    for flag, expect in ((True, " IN "), (False, " NOT IN ")):
        trace_filter = {
            "column_id": "trace_id",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "text",
                "filter_op": "in" if flag else "not_in",
                "filter_value": [str(uuid.uuid4()), str(uuid.uuid4())],
            },
        }
        builder = ObserveTraceListQueryBuilderV2(
            project_id=project_id,
            filters=[trace_filter],
            page_number=0,
            page_size=5,
            eval_count_mode=True,
        )
        sql, params = builder.build_count_query()
        assert f"trace_id{expect}%(col_" in sql, sql
        values = [v for v in params.values() if isinstance(v, (list, tuple))]
        assert any(
            sorted(map(str, v)) == sorted(trace_filter["filter_config"]["filter_value"])
            for v in values
        ), params
    assert callable(_trace_bookmark_filter)


@pytest.mark.django_db
def test_not_bookmarked_with_no_bookmarks_adds_no_filter(observe_project):
    # An empty NOT IN is refused by the bounded trace-list compiler ("not_in
    # requires values"), which turned bookmarked=false into a 400 in any
    # project without bookmarks. With nothing bookmarked, every trace is
    # "not bookmarked", so no filter is needed.
    from tracer.views.trace import _trace_bookmark_filter_scope

    assert _trace_bookmark_filter_scope(False, [observe_project.id]) == (None, False)


@pytest.mark.django_db
def test_bookmark_filters_pass_the_bounded_trace_list_check(observe_project):
    from tracer.services.clickhouse.query_builders.trace_list import (
        TraceListQueryBuilder,
    )
    from tracer.views.trace import _trace_bookmark_filter

    _overlay(observe_project.id, str(uuid.uuid4()))
    for flag in (True, False):
        trace_filter = _trace_bookmark_filter(flag, [observe_project.id])
        builder = TraceListQueryBuilder(
            project_id=str(observe_project.id), filters=[trace_filter]
        )
        assert builder.bounded_filter_degraded_error_code() is None, flag
