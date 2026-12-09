"""Trace bookmarks r3: declared truncation flag, org-scope "not bookmarked", totals.

Follow-ups to ``test_trace_bookmarks_r2.py`` from the row 55 lens:

- P3-4: ``bookmark_filter_truncated`` must be part of the declared list
  metadata contract, or generated clients drop it.
- P3-1: in org scope the NOT IN id set merges every project's bookmarks, so a
  trace id bookmarked in project A but not in B was wrongly missing from B's
  "not bookmarked" list. Ids that a ClickHouse probe finds in another scoped
  project stay out of NOT IN and are re-filtered by (project, trace) on the
  page; every other bookmarked id is still excluded in SQL.
- P3-2: rows dropped by that (project, trace) re-filter must not still be
  counted in ``total_rows``.
"""

import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.tests.test_trace_bookmarks import (
    TestTraceListBookmarks as _ListHarness,
)
from tracer.tests.test_trace_bookmarks import _bounded_page, _overlay


def test_list_metadata_serializer_declares_bookmark_filter_truncated():
    from rest_framework import serializers

    from tracer.serializers.trace import TraceObserveListMetadataSerializer

    field = TraceObserveListMetadataSerializer().fields.get("bookmark_filter_truncated")
    assert isinstance(field, serializers.BooleanField)
    assert field.required is False

    serializer = TraceObserveListMetadataSerializer(
        data={"total_rows": 1, "bookmark_filter_truncated": True}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["bookmark_filter_truncated"] is True


@pytest.mark.django_db
class TestBookmarkOrgScopeRefilter:
    helper = _ListHarness.helper

    def _org_list(
        self, org_projects, rows, *, total=None, present=None, probe_error=None, **extra
    ):
        view = self.helper._make_view()
        request = self.helper._make_request(page_size=5)
        analytics = self.helper._routing_analytics(trace_rows=rows)
        captured = {"probes": []}
        # ClickHouse (project, trace) presence for the reused-id probe;
        # defaults to the page rows.
        present = rows if present is None else present
        routed = analytics.execute_ch_query.side_effect

        def execute(query, params=None, **kwargs):
            if params and "bookmark_probe_trace_ids" in params:
                captured["probes"].append(params)
                if probe_error is not None:
                    raise probe_error
                ids = set(params["bookmark_probe_trace_ids"])
                scope = set(params["bookmark_probe_project_ids"])
                return SimpleNamespace(
                    data=[
                        {"project_id": r["project_id"], "trace_id": r["trace_id"]}
                        for r in present
                        if r["trace_id"] in ids and r["project_id"] in scope
                    ]
                )
            return routed(query, params, **kwargs)

        analytics.execute_ch_query.side_effect = execute

        def read_page(**kwargs):
            captured["filters"] = list(kwargs.get("filters") or [])
            return _bounded_page(rows, total=len(rows) if total is None else total)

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
            status_name, payload = view._list_traces_of_session_clickhouse(
                request,
                project_id=None,
                validated_data=validated,
                analytics=analytics,
                org_project_ids=[str(p.id) for p in org_projects],
                org=request.organization,
            )
        return status_name, payload, captured

    @staticmethod
    def _excluded_ids(filters):
        excluded = set()
        for item in filters:
            config = item.get("filter_config") or {}
            if item.get("column_id") == "trace_id" and config.get("filter_op") in (
                "not_in",
                "not_equals",
            ):
                excluded.update(str(v) for v in config.get("filter_value") or [])
        return excluded

    # P3-1 -----------------------------------------------------------------

    def test_not_bookmarked_keeps_id_bookmarked_only_in_other_project(
        self, observe_project, project
    ):
        shared, plain = str(uuid.uuid4()), str(uuid.uuid4())
        _overlay(observe_project.id, shared)  # starred in A only
        rows = [
            {"project_id": str(observe_project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": plain},
        ]

        status_name, payload, captured = self._org_list(
            [observe_project, project], rows, bookmarked=False
        )

        assert status_name == "ok"
        # The SQL predicate must not drop B's copy of the shared id ...
        assert shared not in self._excluded_ids(captured["filters"])
        # ... and the page keeps exactly the not-bookmarked pairs.
        assert [(r["project_id"], r["trace_id"]) for r in payload["table"]] == [
            (str(project.id), shared),
            (str(project.id), plain),
        ]
        assert not any(r["bookmarked"] for r in payload["table"])

    def test_not_bookmarked_still_excludes_id_bookmarked_in_every_project(
        self, observe_project, project
    ):
        both = str(uuid.uuid4())
        _overlay(observe_project.id, both)
        _overlay(project.id, both)

        _, _, captured = self._org_list(
            [observe_project, project], [], bookmarked=False
        )

        assert both in self._excluded_ids(captured["filters"])

    def test_not_bookmarked_excludes_id_not_reused_in_other_projects(
        self, observe_project, project
    ):
        only_a = str(uuid.uuid4())
        _overlay(observe_project.id, only_a)
        present = [{"project_id": str(observe_project.id), "trace_id": only_a}]

        _, _, captured = self._org_list(
            [observe_project, project], [], present=present, bookmarked=False
        )

        # Not reused anywhere else: still excluded in SQL, so pages stay full.
        assert captured["probes"], "the reused-id probe must run in org scope"
        assert only_a in self._excluded_ids(captured["filters"])

    def test_not_bookmarked_probe_failure_keeps_sql_exclusion(
        self, observe_project, project
    ):
        shared = str(uuid.uuid4())
        _overlay(observe_project.id, shared)

        status_name, _, captured = self._org_list(
            [observe_project, project],
            [],
            probe_error=RuntimeError("clickhouse down"),
            bookmarked=False,
        )

        assert status_name == "ok"
        assert shared in self._excluded_ids(captured["filters"])

    # P3-2 -----------------------------------------------------------------

    def test_bookmarked_total_excludes_rows_dropped_by_pair_refilter(
        self, observe_project, project
    ):
        shared = str(uuid.uuid4())
        _overlay(observe_project.id, shared)  # starred in A only
        rows = [
            {"project_id": str(observe_project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": shared},
        ]

        _, payload, _ = self._org_list(
            [observe_project, project], rows, bookmarked=True
        )

        assert len(payload["table"]) == 1
        assert payload["metadata"]["total_rows"] == 1

    def test_not_bookmarked_total_excludes_rows_dropped_by_pair_refilter(
        self, observe_project, project
    ):
        shared, plain = str(uuid.uuid4()), str(uuid.uuid4())
        _overlay(observe_project.id, shared)
        rows = [
            {"project_id": str(observe_project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": shared},
            {"project_id": str(project.id), "trace_id": plain},
        ]

        _, payload, _ = self._org_list(
            [observe_project, project], rows, bookmarked=False
        )

        assert len(payload["table"]) == 2
        assert payload["metadata"]["total_rows"] == 2
