"""Trace bookmarks: a project-scoped PG overlay keyed by trace id.

Mirrors the session bookmark overlay (``TraceSessionOverlay``): bookmarks are
UI-written, shared by the whole project, never written to ClickHouse spans.
Covers the toggle endpoint, the per-row ``bookmarked`` list flag, the
``bookmarked`` list filter (with pagination) and cross-project isolation.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.runtime_cohorts import LATENCY_DESC, cohort_filter
from tracer.tests import test_traces_of_session_pagination as pagination_tests
from tracer.tests.test_trace_root_physical_replay import complete_root_row


def _overlay_model():
    from tracer.models.trace import TraceOverlay

    return TraceOverlay


def _other_org_project(user):
    org = Organization.objects.create(name="Other Org")
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    return Project.objects.create(
        name="Other Observe Project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def observe_trace(db, observe_project):
    return Trace.objects.create(project=observe_project, name="observe trace")


def _patch(client, trace_id, project_id, bookmarked):
    return client.patch(
        f"/tracer/trace/{trace_id}/bookmark/?project_id={project_id}",
        {"bookmarked": bookmarked},
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.api
class TestTraceBookmarkToggle:
    def test_toggle_on_and_off(self, auth_client, observe_project, observe_trace):
        response = _patch(auth_client, observe_trace.id, observe_project.id, True)

        assert response.status_code == 200, response.data
        assert response.data["result"] == {
            "id": str(observe_trace.id),
            "project_id": str(observe_project.id),
            "bookmarked": True,
        }
        overlay = _overlay_model().objects.get(
            project_id=observe_project.id, trace_id=observe_trace.id
        )
        assert overlay.bookmarked is True

        response = _patch(auth_client, observe_trace.id, observe_project.id, False)

        assert response.status_code == 200, response.data
        assert response.data["result"]["bookmarked"] is False
        overlay.refresh_from_db()
        assert overlay.bookmarked is False
        # One overlay row per (project, trace): toggling never duplicates.
        assert (
            _overlay_model()
            .objects.filter(project_id=observe_project.id, trace_id=observe_trace.id)
            .count()
            == 1
        )

    def test_bookmark_requires_boolean(
        self, auth_client, observe_project, observe_trace
    ):
        response = auth_client.patch(
            f"/tracer/trace/{observe_trace.id}/bookmark/"
            f"?project_id={observe_project.id}",
            {},
            format="json",
        )

        assert response.status_code == 400
        assert not _overlay_model().objects.exists()

    def test_collector_only_trace_is_resolved_in_clickhouse(
        self, auth_client, observe_project, monkeypatch
    ):
        trace_id = uuid.uuid4()
        seen = {}

        def execute(_self, query, params, **kwargs):
            seen["query"] = query
            seen["params"] = params
            if str(params.get("tag_trace_id")) == str(trace_id) and str(
                observe_project.id
            ) in {str(p) for p in params.get("tag_project_ids", ())}:
                return SimpleNamespace(data=[{"project_id": observe_project.id}])
            return SimpleNamespace(data=[])

        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
            mock.Mock(),
        )
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service."
            "V2AnalyticsQueryService.execute_ch_query",
            execute,
        )

        response = _patch(auth_client, trace_id, observe_project.id, True)

        assert response.status_code == 200, response.data
        assert seen["params"]["tag_project_ids"] == (str(observe_project.id),)
        assert (
            _overlay_model()
            .objects.filter(
                project_id=observe_project.id, trace_id=trace_id, bookmarked=True
            )
            .exists()
        )

    def test_trace_from_another_project_is_404(
        self, auth_client, observe_project, project, monkeypatch
    ):
        # The trace lives in a sibling project of the same org; pinning the
        # request to observe_project must not find it.
        sibling_trace = Trace.objects.create(project=project, name="sibling")
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
            mock.Mock(),
        )
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service."
            "V2AnalyticsQueryService.execute_ch_query",
            lambda *_args, **_kwargs: SimpleNamespace(data=[]),
        )

        response = _patch(auth_client, sibling_trace.id, observe_project.id, True)

        assert response.status_code == 404
        assert not _overlay_model().objects.exists()

    def test_project_of_another_org_is_404(self, auth_client, user):
        foreign_project = _other_org_project(user)
        foreign_trace = Trace.objects.create(
            project=foreign_project, name="foreign trace"
        )

        response = _patch(auth_client, foreign_trace.id, foreign_project.id, True)

        assert response.status_code == 404
        assert not _overlay_model().objects.exists()


def _overlay(project_id, trace_id, bookmarked=True):
    return _overlay_model().objects.create(
        project_id=project_id, trace_id=trace_id, bookmarked=bookmarked
    )


def _bounded_page(trace_rows, *, total, has_more=False):
    return BoundedFilterPage(
        rows=[
            complete_root_row(row, project_id=row.get("project_id"))
            for row in trace_rows
        ],
        has_more=has_more,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=total,
        elapsed_ms=1.0,
        query_count=1,
        rows_returned=len(trace_rows),
        result_payload_bytes=1,
        attempts=(),
    )


@pytest.mark.django_db
class TestTraceListBookmarks:
    helper = pagination_tests.TestTracesOfSessionPagination()

    def _list(self, project_id, trace_rows, *, total, validated_extra=None, **page):
        view = self.helper._make_view()
        request = self.helper._make_request(page_size=page.get("page_size", 5))
        analytics = self.helper._routing_analytics(trace_rows=trace_rows)
        captured = {"analytics": analytics}

        def read_page(**kwargs):
            captured["filters"] = list(kwargs.get("filters") or [])
            captured["builder_filters"] = list(kwargs["builder"].filters)
            return _bounded_page(
                trace_rows, total=total, has_more=page.get("has_more", False)
            )

        validated = {
            "filters": [],
            "page_number": page.get("page_number", 0),
            "page_size": page.get("page_size", 5),
            "allow_sampled": True,
            **(validated_extra or {}),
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
            status_name, payload = view._list_traces_of_session_clickhouse(
                request,
                project_id=str(project_id),
                validated_data=validated,
                analytics=analytics,
                org_project_ids=None,
                org=request.organization,
            )
        return status_name, payload, captured

    @staticmethod
    def _trace_id_filters(filters):
        return [f for f in filters if f.get("column_id") == "trace_id"]

    def test_rows_carry_bookmarked_flag(self, observe_project):
        starred, plain = str(uuid.uuid4()), str(uuid.uuid4())
        _overlay(observe_project.id, starred)
        rows = [
            {"project_id": str(observe_project.id), "trace_id": starred},
            {"project_id": str(observe_project.id), "trace_id": plain},
        ]

        status_name, payload, captured = self._list(observe_project.id, rows, total=2)

        assert status_name == "ok"
        flags = {row["trace_id"]: row["bookmarked"] for row in payload["table"]}
        assert flags == {starred: True, plain: False}
        # No bookmark filter requested → no synthetic trace_id predicate.
        assert self._trace_id_filters(captured["filters"]) == []

    def test_unstarred_or_deleted_overlay_is_not_bookmarked(self, observe_project):
        unstarred, deleted = str(uuid.uuid4()), str(uuid.uuid4())
        _overlay(observe_project.id, unstarred, bookmarked=False)
        gone = _overlay(observe_project.id, deleted)
        gone.deleted = True
        gone.save(update_fields=["deleted"])
        rows = [
            {"project_id": str(observe_project.id), "trace_id": unstarred},
            {"project_id": str(observe_project.id), "trace_id": deleted},
        ]

        _, payload, _ = self._list(observe_project.id, rows, total=2)

        assert [row["bookmarked"] for row in payload["table"]] == [False, False]

    def test_bookmark_of_another_project_does_not_flag_row(
        self, observe_project, project
    ):
        trace_id = str(uuid.uuid4())
        _overlay(project.id, trace_id)  # same trace id, sibling project
        rows = [{"project_id": str(observe_project.id), "trace_id": trace_id}]

        _, payload, _ = self._list(observe_project.id, rows, total=1)

        assert payload["table"][0]["bookmarked"] is False

    def test_bookmarked_filter_selects_project_overlay_ids(
        self, observe_project, project
    ):
        mine = [str(uuid.uuid4()) for _ in range(3)]
        for trace_id in mine:
            _overlay(observe_project.id, trace_id)
        _overlay(observe_project.id, str(uuid.uuid4()), bookmarked=False)
        _overlay(project.id, str(uuid.uuid4()))  # other project: excluded
        rows = [{"project_id": str(observe_project.id), "trace_id": mine[0]}]

        status_name, payload, captured = self._list(
            observe_project.id, rows, total=3, validated_extra={"bookmarked": True}
        )

        assert status_name == "ok"
        trace_filters = self._trace_id_filters(captured["builder_filters"])
        assert len(trace_filters) == 1
        config = trace_filters[0]["filter_config"]
        assert config["filter_op"] == "in"
        assert sorted(config["filter_value"]) == sorted(mine)
        assert payload["table"][0]["bookmarked"] is True

    def test_bookmarked_filter_with_no_bookmarks_matches_nothing(self, observe_project):
        _, _, captured = self._list(
            observe_project.id, [], total=0, validated_extra={"bookmarked": True}
        )

        (trace_filter,) = self._trace_id_filters(captured["builder_filters"])
        assert trace_filter["filter_config"]["filter_op"] == "in"
        # A nil sentinel, never an empty IN that a builder could treat as "all".
        assert trace_filter["filter_config"]["filter_value"] == [
            "00000000-0000-0000-0000-000000000000"
        ]

    def test_not_bookmarked_filter_excludes_overlay_ids(self, observe_project):
        starred = str(uuid.uuid4())
        _overlay(observe_project.id, starred)

        _, _, captured = self._list(
            observe_project.id,
            [{"project_id": str(observe_project.id), "trace_id": str(uuid.uuid4())}],
            total=1,
            validated_extra={"bookmarked": False},
        )

        (trace_filter,) = self._trace_id_filters(captured["builder_filters"])
        assert trace_filter["filter_config"]["filter_op"] == "not_in"
        assert trace_filter["filter_config"]["filter_value"] == [starred]

    def test_bookmarked_filter_paginates(self, observe_project):
        starred = [str(uuid.uuid4()) for _ in range(4)]
        for trace_id in starred:
            _overlay(observe_project.id, trace_id)
        page_two = [
            {"project_id": str(observe_project.id), "trace_id": trace_id}
            for trace_id in starred[2:]
        ]

        status_name, payload, captured = self._list(
            observe_project.id,
            page_two,
            total=4,
            validated_extra={"bookmarked": True},
            page_number=1,
            page_size=2,
        )

        assert status_name == "ok"
        (trace_filter,) = self._trace_id_filters(captured["builder_filters"])
        assert sorted(trace_filter["filter_config"]["filter_value"]) == sorted(starred)
        assert [row["trace_id"] for row in payload["table"]] == starred[2:]
        assert all(row["bookmarked"] for row in payload["table"])
        assert payload["metadata"]["total_rows"] == 4

    @pytest.mark.parametrize("column", ["total_tokens", "cost"])
    @pytest.mark.parametrize("bookmarked", [True, False])
    def test_bookmarked_filter_works_with_a_usage_sort(
        self, observe_project, column, bookmarked
    ):
        starred = str(uuid.uuid4())
        _overlay(observe_project.id, starred)

        status_name, payload, captured = self._list(
            observe_project.id,
            [],
            total=0,
            validated_extra={
                "bookmarked": bookmarked,
                "sort_params": [{"column_id": column, "direction": "desc"}],
            },
        )

        assert status_name == "ok"
        assert payload["metadata"]["total_rows"] == 0
        query, params = captured["analytics"].execute_ch_query.call_args_list[0].args
        operator = "IN" if bookmarked else "NOT IN"
        (name,) = (key for key in params if key.startswith("ids_"))
        assert f"trace_id {operator} %({name})s" in query
        assert params[name] == (starred,)

    @pytest.mark.parametrize(
        "bookmarked,starred,expected",
        [(True, [0, 2], [0, 2]), (False, [0, 2], [1]), (True, [], [])],
    )
    def test_bookmarked_filter_works_with_the_slowest_first_link(
        self, observe_project, monkeypatch, bookmarked, starred, expected
    ):
        dates = [datetime(2026, 11, day, tzinfo=UTC) for day in (1, 2)]
        cohort = [str(uuid.uuid4()) for _ in range(3)]
        for index in starred:
            _overlay(observe_project.id, cohort[index])
        if starred:
            _overlay(observe_project.id, str(uuid.uuid4()))  # not in the link's set
        analytics = self.helper._routing_analytics(trace_rows=[])
        analytics.execute_ch_query.side_effect = lambda *_args, **_kwargs: (
            SimpleNamespace(data=[{"total": len(expected), "page": []}])
        )
        monkeypatch.setattr(
            self.helper, "_routing_analytics", lambda **_kwargs: analytics
        )

        status_name, payload, _ = self._list(
            observe_project.id,
            [],
            total=0,
            validated_extra={
                "bookmarked": bookmarked,
                "sort_params": LATENCY_DESC,
                "filters": [
                    {
                        "column_id": "created_at",
                        "filter_config": {
                            "filter_type": "datetime",
                            "filter_op": "between",
                            "filter_value": [day.isoformat() for day in dates],
                        },
                    },
                    cohort_filter(
                        observe_project.id,
                        cohort,
                        latency_window=[_unix_microseconds(day) for day in dates],
                    ),
                ],
            },
        )

        assert status_name == "ok"
        assert payload["metadata"]["total_rows"] == len(expected)
        query, params = analytics.execute_ch_query.call_args_list[0].args
        # No bookmark of the link's set: nothing is read from the spans.
        assert ("FROM spans" in query) is bool(expected)
        assert set(params.get("cohort_ids", ())) == {cohort[n] for n in expected}

    def test_bookmarked_filter_id_set_is_bounded(self, observe_project, monkeypatch):
        from tracer.views import trace as trace_views

        monkeypatch.setattr(trace_views, "TRACE_BOOKMARK_FILTER_MAX_IDS", 3)
        for _ in range(5):
            _overlay(observe_project.id, str(uuid.uuid4()))

        _, _, captured = self._list(
            observe_project.id, [], total=0, validated_extra={"bookmarked": True}
        )

        (trace_filter,) = self._trace_id_filters(captured["builder_filters"])
        assert len(trace_filter["filter_config"]["filter_value"]) == 3

    @pytest.mark.parametrize("column", ["cost", "total_tokens"])
    def test_bookmarked_filter_with_usage_sort_applies_bookmark_ids(
        self, observe_project, column
    ):
        starred = sorted(str(uuid.uuid4()) for _ in range(2))
        for trace_id in starred:
            _overlay(observe_project.id, trace_id)

        status_name, payload, captured = self._list(
            observe_project.id,
            [],
            total=0,
            validated_extra={
                "bookmarked": True,
                "sort_params": [{"column_id": column, "direction": "desc"}],
            },
        )

        assert status_name == "ok"
        assert payload["table"] == []
        assert payload["metadata"]["total_rows"] == 0
        usage_calls = [
            call
            for call in captured["analytics"].execute_ch_query.call_args_list
            if "usage_start_us" in (call.args[1] if len(call.args) > 1 else {})
        ]
        assert usage_calls
        id_values = [
            tuple(sorted(value))
            for name, value in usage_calls[0].args[1].items()
            if name.startswith("ids_")
        ]
        assert id_values == [tuple(starred)]


def test_list_query_serializer_accepts_bookmarked():
    from tracer.serializers.trace import TraceObserveListQuerySerializer

    project_id = uuid.uuid4()
    serializer = TraceObserveListQuerySerializer(
        data={"project_id": str(project_id), "bookmarked": "true"}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["bookmarked"] is True

    serializer = TraceObserveListQuerySerializer(data={"project_id": str(project_id)})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data.get("bookmarked") is None
