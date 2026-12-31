"""The trace page's reads: which projects' spans they return, and which not.

The spans are stored on the test's TrajectDB through the production writer and
deleted through the production delete, so a deleted or foreign span that stays
hidden here is hidden by the statements themselves.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadUnavailable,
    read_span_detail,
    read_trace_detail,
)
from tracer.services.trajectdb.writers import deletes
from tracer.tests._tdb_doubles import RecordingClient
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.integration

STARTED = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _id():
    return str(uuid.uuid4())


def _span(project_id, trace_id, span_id="S1", **overrides):
    return {
        "id": span_id,
        "project_id": project_id,
        "trace_id": trace_id,
        "name": "root-span",
        "observation_type": "chain",
        "start_time": STARTED,
        "end_time": STARTED + timedelta(seconds=1),
        "input": f"input of {project_id}",
        "output": f"output of {project_id}",
        "status": "OK",
        **overrides,
    }


def _read(client=None, *, project_ids, trace_id, **options):
    return read_trace_detail(
        analytics=TrajectDbQueryService(client) if client else None,
        project_ids=project_ids,
        trace_id=trace_id,
        **options,
    )


def _projects_read(client):
    """The projects each statement was bound to, in order."""
    return [
        sorted(
            str(value)
            for name, given in params.items()
            if "project" in name
            for value in ([given] if isinstance(given, str) else given)
        )
        for _, params in client.calls
    ]


def test_trace_detail_reads_selected_resources_beside_their_spans():
    project, trace = _id(), _id()
    marks = {"fi": {"simulation": {"origin": "simulation", "label": "child"}}}
    seed_spans(
        [
            _span(project, trace, "root"),
            _span(
                project, trace, "child", parent_span_id="root", resource_attributes=marks
            ),
            _span(
                project,
                trace,
                "sibling",
                parent_span_id="root",
                resource_attributes={"fi.simulation.label": "sibling"},
            ),
        ]
    )

    detail = _read(project_ids=[project], trace_id=trace)

    assert {row["id"] for row in detail.spans} == {"root", "child", "sibling"}
    # Only the marks the recording gate asks for, and only of the marked span.
    assert {
        span_id: json.loads(found)
        for span_id, found in detail.resource_json_by_span.items()
    } == {"child": {"fi": {"simulation": {"origin": "simulation"}}}}
    for row in detail.spans:
        assert not any("resource" in key for key in row)


class TestV2TenantGate:
    """A trace the caller's projects do not hold is not found."""

    def test_a_trace_of_another_project_is_not_found(self):
        mine, theirs, trace = _id(), _id(), _id()
        seed_spans([_span(theirs, trace)])

        with pytest.raises(TraceDetailNotFound):
            _read(project_ids=[mine], trace_id=trace)
        with pytest.raises(TraceDetailNotFound):
            read_span_detail(project_ids=[mine], span_id="S1")
        assert _read(project_ids=[theirs], trace_id=trace).project_id == theirs

    def test_a_caller_without_a_project_reads_nothing(self):
        client = RecordingClient()

        with pytest.raises(TraceDetailNotFound):
            _read(client, project_ids=[], trace_id=_id())

        assert client.calls == []

    def test_span_sentinel_fails_closed_before_content_hydration(self):
        project, trace = _id(), _id()
        seed_spans([_span(project, trace, f"S{index}") for index in range(1001)])
        client = RecordingClient()

        with pytest.raises(TraceDetailReadUnavailable, match="span_limit_exceeded"):
            _read(client, project_ids=[project], trace_id=trace)

        ((query, _),) = client.calls
        assert "input" not in query and "output" not in query

    @pytest.mark.parametrize("newest", ["P1", "P2"])
    def test_cross_project_trace_collision_serves_newest_copy(self, newest):
        """Only the served project's spans, configs and labels are read."""
        trace = _id()
        projects = {"P1": _id(), "P2": _id()}
        older = next(name for name in projects if name != newest)
        for name, updated in ((older, STARTED), (newest, STARTED + timedelta(hours=1))):
            seed_spans([_span(projects[name], trace, updated_at=updated)])
        served, hidden = projects[newest], projects[older]
        client = RecordingClient()
        resolved = {"configs": [], "labels": []}

        def resolver(kind):
            def resolve(project_id):
                resolved[kind].append(project_id)
                return [_id()]

            return resolve

        detail = _read(
            client,
            project_ids=list(projects.values()),
            trace_id=trace,
            eval_config_ids_resolver=resolver("configs"),
            annotation_label_ids_resolver=resolver("labels"),
        )

        assert detail.project_id == served
        assert [row["input"] for row in detail.spans] == [f"input of {served}"]
        assert resolved == {"configs": [served], "labels": [served]}
        first, *later = _projects_read(client)
        assert first == sorted(projects.values())
        assert later and all(hidden not in bound for bound in later)

    def test_a_deleted_trace_is_not_resurrected(self):
        project, trace = _id(), _id()
        seed_spans([_span(project, trace)])
        assert _read(project_ids=[project], trace_id=trace).spans

        deletes.delete_traces(project, [trace])

        with pytest.raises(TraceDetailNotFound):
            _read(project_ids=[project], trace_id=trace)

    def test_a_deleted_copy_leaves_another_projects_copy(self):
        mine, theirs, trace = _id(), _id(), _id()
        seed_spans([_span(theirs, trace)])
        seed_spans([_span(mine, trace)])

        deletes.delete_traces(mine, [trace])

        with pytest.raises(TraceDetailNotFound):
            _read(project_ids=[mine], trace_id=trace)
        assert _read(project_ids=[mine, theirs], trace_id=trace).project_id == theirs

    def test_a_deleted_sibling_stays_hidden(self):
        project, trace = _id(), _id()
        spans = [
            _span(project, trace, "kept"),
            _span(project, trace, "deleted", input="erased words"),
        ]
        seed_spans(spans)

        deletes.delete_spans([(project, trace, "deleted")])

        detail = _read(project_ids=[project], trace_id=trace)
        assert [row["id"] for row in detail.spans] == ["kept"]
        assert "erased words" not in json.dumps(detail.spans, default=str)

    def test_a_span_sent_again_is_served_once_in_its_newest_state(self):
        project, trace = _id(), _id()
        for hour, text in ((1, "newest"), (0, "late retry of an older state")):
            seed_spans(
                [
                    _span(
                        project,
                        trace,
                        input=text,
                        updated_at=STARTED + timedelta(hours=hour),
                    )
                ]
            )

        detail = _read(project_ids=[project], trace_id=trace)

        assert [row["input"] for row in detail.spans] == ["newest"]


class TestDirectSpanDetailAnchor:
    def test_a_deleted_span_is_not_resurrected(self):
        project, trace, span = _id(), _id(), _id()
        seed_spans([_span(project, trace, span), _span(project, trace, "other")])

        deletes.delete_spans([(project, trace, span)])

        with pytest.raises(TraceDetailNotFound):
            read_span_detail(project_ids=[project], span_id=span)

    def test_cross_project_live_collision_resolves_to_newest_copy(self):
        older, newer, span = _id(), _id(), _id()
        traces = {older: _id(), newer: _id()}
        seed_spans([_span(older, traces[older], span, updated_at=STARTED)])
        seed_spans(
            [
                _span(
                    newer,
                    traces[newer],
                    span,
                    updated_at=STARTED + timedelta(hours=1),
                )
            ]
        )

        detail = read_span_detail(project_ids=[older, newer], span_id=span)

        assert detail.project_id == newer
        assert [row["trace_id"] for row in detail.spans] == [traces[newer]]

    def test_one_live_anchor_replays_only_its_project_and_trace(self):
        live, gone, span = _id(), _id(), _id()
        live_trace, gone_trace = _id(), _id()
        seed_spans([_span(live, live_trace, span)])
        seed_spans([_span(gone, gone_trace, span)])
        deletes.delete_traces(gone, [gone_trace])
        client = RecordingClient()

        detail = read_span_detail(
            analytics=TrajectDbQueryService(client),
            project_ids=[live, gone],
            span_id=span,
        )

        assert detail.project_id == live
        assert [row["id"] for row in detail.spans] == [span]
        first, *later = _projects_read(client)
        assert first == sorted([live, gone])
        assert later and all(bound == [live] for bound in later)
        assert gone_trace not in json.dumps([call[1] for call in client.calls])

    def test_annotation_read_can_be_omitted_for_span_only_response(self):
        project, trace, span = _id(), _id(), _id()
        seed_spans([_span(project, trace, span)])

        def statements(**options):
            client = RecordingClient()
            detail = read_span_detail(
                analytics=TrajectDbQueryService(client),
                project_ids=[project],
                span_id=span,
                **options,
            )
            assert detail.annotations == ()
            assert detail.query_count == len(client.calls)
            return [query for query, _ in client.calls]

        assert any("model_hub_score" in query for query in statements())
        without = statements(include_annotations=False)
        assert without and not any("model_hub_score" in query for query in without)


def test_eval_detail_keeps_organization_gate_without_workspace_context():
    from tracer.views.observation_span import ObservationSpanView

    organization = SimpleNamespace(id="ORG1")
    request = SimpleNamespace(
        query_params={
            "observation_span_id": "S1",
            "custom_eval_config_id": "C1",
        },
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )
    config_manager = MagicMock()
    # The view reads the config on the primary: .using("default").filter(...)
    config_manager.using.return_value = config_manager
    config_manager.filter.return_value.values.return_value.first.return_value = None
    view = ObservationSpanView()
    view.request = request

    with patch(
        "tracer.views.observation_span.CustomEvalConfig.no_workspace_objects",
        config_manager,
    ):
        response = unwrap(ObservationSpanView.get_evaluation_details)(view, request)

    assert response.status_code == 400
    config_manager.using.assert_called_once_with("default")
    _, filter_kwargs = config_manager.filter.call_args
    assert filter_kwargs["project__organization"] is organization
