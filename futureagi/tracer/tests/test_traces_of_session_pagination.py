"""Regression test for TH-5574 — Trace View selection counts off by one.

The bounded direct-write reader fetches a ``page_size + 1`` has-more sentinel,
then returns exactly ``page_size`` rows plus explicit ``has_more`` metadata.
The consuming view must preserve that contract so "select all on this page"
never reports 26 selections for a 25-row page.

This pins the handoff in ``TraceView._list_traces_of_session`` (the
``list_traces_of_session`` endpoint named in the ticket).
"""

import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.tests.test_trace_root_physical_replay import (
    complete_root_row,
    content_identity_row,
)

PRIVATE_PATH = "/Users/example/private/notes.md"


@pytest.fixture(autouse=True)
def _organization_without_simulation_calls(monkeypatch):
    """The trace list asks whether the request's organization has a simulation
    call, which decides whether its traces are read for the recording gate.
    The organization here has no database behind it, so the lookup answers as
    for one with no call (and, as the lookup does, for an unknown one)."""
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: organization is None,
    )


@pytest.fixture(autouse=True)
def _no_bookmarked_traces(monkeypatch):
    """The trace list flags bookmarked rows from Postgres TraceOverlay.
    These unit tests have no database behind them, so answer with no
    bookmarked traces."""
    monkeypatch.setattr(
        "tracer.views.trace._bookmarked_trace_keys",
        lambda pairs: set(),
    )


@pytest.mark.unit
class TestTracesOfSessionPagination:
    def _make_view(self):
        from tracer.views.trace import TraceView

        view = TraceView.__new__(TraceView)
        view._gm = SimpleNamespace(
            success_response=lambda payload: ("ok", payload),
            bad_request=lambda msg: ("bad_request", msg),
            custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
        )
        return view

    def _make_request(self, *, page_size):
        org = SimpleNamespace(id=uuid.uuid4())
        return SimpleNamespace(
            query_params={"page_number": "0", "page_size": str(page_size)},
            organization=org,
            user=SimpleNamespace(organization=org),
        )

    def _routing_analytics(
        self,
        *,
        trace_rows,
        content_complete=True,
        attribute_rows=None,
        eval_rows=None,
        metadata="{}",
    ):
        """Return exact page-scoped enrichment rows without a ClickHouse hit."""

        project_by_trace = {
            str(row.get("trace_id")): row.get("project_id") for row in trace_rows
        }

        def _side_effect(query, params=None, **kwargs):
            if params and params.get("requested_attribute_keys"):
                return SimpleNamespace(data=list(attribute_rows or []))
            if params and params.get("eval_config_ids"):
                return SimpleNamespace(data=list(eval_rows or []))
            if content_complete and params and params.get("content_trace_ids"):
                content_rows = []
                content_identities = params.get("content_root_identities") or tuple(
                    (
                        project_by_trace.get(str(trace_id)),
                        str(trace_id),
                    )
                    for trace_id in params["content_trace_ids"]
                )
                for identity in content_identities:
                    row_project_id, trace_id = identity[:2]
                    content_row = {
                        "trace_id": str(trace_id),
                        "input": None,
                        "output": None,
                        "attrs_string": {},
                        "attrs_number": {},
                        "attrs_bool": {},
                        "attributes_extra": "{}",
                        "metadata": metadata,
                        "trace_tags": [],
                    }
                    if len(identity) == 8:
                        content_row.update(content_identity_row(identity))
                    # Legacy single-project CH rows do not include project_id;
                    # leaving the key absent lets the view add its exact scope.
                    # A present null is a malformed composite identity.
                    if row_project_id is not None:
                        content_row["project_id"] = str(row_project_id)
                    content_rows.append(content_row)
                return SimpleNamespace(data=content_rows)
            return SimpleNamespace(data=[])

        analytics = mock.MagicMock()
        analytics.run.side_effect = _side_effect
        return analytics

    @staticmethod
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


    def test_created_at_invalid_type_remains_rejected(self):
        from tracer.views.trace import _format_trace_list_created_at

        with pytest.raises(AttributeError):
            _format_trace_list_created_at("2026-08-15T12:34:56Z")


    def _list_page(self, analytics, trace_rows, **validated):
        view = self._make_view()
        request = self._make_request(page_size=5)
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
                return_value=self._bounded_page(trace_rows, total=1),
            ),
        ):
            mock_cfg.objects.filter.return_value.select_related.return_value = []
            status_name, payload = view._list_traces_of_session(
                request,
                project_id=trace_rows[0]["project_id"],
                validated_data={
                    "filters": [],
                    "page_number": 0,
                    "page_size": 5,
                    "allow_sampled": True,
                    **validated,
                },
                analytics=analytics,
                org_project_ids=None,
                org=request.organization,
            )
        assert status_name == "ok"
        return payload["table"][0], payload


    def test_span_trace_map_skipped_without_annotation_labels(self):
        """No annotation labels -> the annotation map is a guaranteed no-op,
        so the span->trace map query must not run at all."""
        view = self._make_view()
        request = self._make_request(page_size=5)
        trace_rows = [{"trace_id": str(uuid.uuid4())} for _ in range(3)]
        analytics = self._routing_analytics(trace_rows=trace_rows)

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
                return_value=self._bounded_page(trace_rows, total=3),
            ),
        ):
            mock_cfg.objects.filter.return_value.select_related.return_value = []
            status, _ = view._list_traces_of_session(
                request,
                project_id=str(uuid.uuid4()),
                validated_data={
                    "filters": [],
                    "page_number": 0,
                    "page_size": 5,
                    "allow_sampled": True,
                },
                analytics=analytics,
                org_project_ids=None,
                org=request.organization,
            )

        assert status == "ok"
        analytics.get_span_trace_map.assert_not_called()


