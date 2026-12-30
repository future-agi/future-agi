"""Session custom columns read requested keys from every member span."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from uuid import UUID

import pytest

from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.serializers.bulk_export import validate_export_query
from tracer.serializers.trace import MAX_ATTRIBUTE_KEYS
from tracer.serializers.trace_session import TraceSessionListQuerySerializer
from tracer.services.trajectdb.query_builders.session_trace_evidence import (
    session_evidence_key,
)
from tracer.tests import test_session_positive_witness_page as session_fixture
from tracer.tests.test_session_positive_witness_page import (
    PROJECT,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.unit
engine = session_fixture.engine

S1, S2 = (str(UUID(int=i)) for i in (100, 200))


def _member_values(engine, subject, identities, keys):
    rows = engine.execute(
        *subject.build_session_span_attributes_query(identities, keys)
    )
    return {
        (row["project_id"], row["session_id"], row["attribute_key"]): json.loads(
            row["attribute_value_json"]
        )
        for row in rows
    }


# --- Builder SQL on the native engine -----------------------------------------


# --- List view merge ------------------------------------------------------------


def _run_page(
    *, attribute_keys, member_rows, root_rows=(), withhold=False, builder_error=None
):
    from tracer.services.trajectdb.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    project_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    start_time = datetime(2026, 7, 31, 12, 0)

    view = TraceSessionView.__new__(TraceSessionView)
    view._gm = SimpleNamespace(
        success_response=lambda payload: SimpleNamespace(
            status_code=200, data={"result": payload}
        ),
        custom_error_response=lambda status, message, code: SimpleNamespace(
            status_code=status, data={"message": message, "code": code}
        ),
    )
    organization = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )

    page_builder = mock.MagicMock()
    page_builder.supports_candidate_first_page.return_value = False
    page_builder.supports_candidate_cursor_page.return_value = False
    page_builder.prefers_bounded_filter_page.return_value = False
    page_builder.supports_bounded_filter_scan.return_value = True
    page_builder.recommended_filter_classify_batch_size.return_value = 50
    page_builder.build_page_hydration_query.return_value = ("page hydration", {})
    page_builder.build_session_span_attributes_query.return_value = (
        "session attributes",
        {},
    )
    page_builder.build_session_span_attributes_query.side_effect = builder_error
    page_builder.expand_page_attribute_rows.return_value = [
        {"session_id": session_id, **row} for row in root_rows
    ]
    page_builder.format_sessions.side_effect = lambda rows, columns: [
        dict(zip(columns, row, strict=True)) for row in rows
    ]
    factory = mock.MagicMock(wraps=SessionListQueryBuilderV2)

    def _construct(**params):
        page_builder.page_number = params.get("page_number", 0)
        page_builder.page_size = params.get("page_size", 30)
        return page_builder

    factory.side_effect = _construct
    hydration_row = {
        "session_id": session_id,
        "session_start": start_time,
        "session_end": start_time,
        "duration": 0,
        "total_cost": 0,
        "total_tokens": 0,
        "traces_count": 1,
        "first_message": "hi",
        "last_message": "bye",
    }

    def _execute(query, *_args, **_kwargs):
        if query == "session attributes":
            return SimpleNamespace(
                data=[
                    {"project_id": project_id, "session_id": session_id, **row}
                    for row in member_rows
                ]
            )
        return SimpleNamespace(data=[hydration_row])

    analytics = mock.MagicMock()
    analytics.execute.side_effect = _execute
    view._fetch_session_names = mock.MagicMock(return_value={})
    view._fetch_end_user_info = mock.MagicMock(return_value={})
    bounded = BoundedFilterPage(
        rows=[{"session_id": session_id, "start_time": start_time}],
        has_more=False,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=1,
        elapsed_ms=5.0,
        query_count=1,
        rows_returned=1,
        result_payload_bytes=64,
        attempts=(),
    )
    withheld = mock.MagicMock(
        return_value={session_evidence_key(session_id)} if withhold else set()
    )
    with (
        mock.patch("tracer.views.trace_session.SessionListQueryBuilderV2", factory),
        mock.patch(
            "tracer.views.trace_session.read_bounded_filter_page",
            return_value=bounded,
        ),
        mock.patch("tracer.views.trace_session._withheld_page_sessions", withheld),
        mock.patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
    ):
        response = TraceSessionView._list_sessions_page(
            view,
            request,
            project_id=project_id,
            project=None,
            analytics=analytics,
            validated_data={
                "filters": [
                    {
                        "column_id": "final_status",
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "text",
                            "filter_op": "in",
                            "filter_value": ["OK"],
                        },
                    }
                ],
                "sort_params": [],
                "page_number": 0,
                "page_size": 10,
                "attribute_keys": list(attribute_keys),
            },
        )
    return SimpleNamespace(
        response=response,
        builder=page_builder,
        withheld=withheld,
        project_id=project_id,
        session_id=session_id,
    )


def _value(key, value, **extra):
    return {"attribute_key": key, "attribute_value_json": json.dumps(value), **extra}


def _served_as_root_and_as_member(values, *, withhold=False):
    """The row served when ``values`` sit on the root, and when only a member
    span carries them."""
    keys = list(values)
    as_root = _run_page(
        attribute_keys=keys,
        root_rows=[{"attrs_string": dict(values)}],
        member_rows=[],
        withhold=withhold,
    )
    as_member = _run_page(
        attribute_keys=keys,
        member_rows=[_value(key, value) for key, value in values.items()],
        withhold=withhold,
    )
    assert as_root.response.status_code == as_member.response.status_code == 200
    root_row = as_root.response.data["result"]["table"][0]
    member_row = as_member.response.data["result"]["table"][0]
    return {key: root_row.get(key) for key in keys}, {
        key: member_row.get(key) for key in keys
    }


# --- Bounded CSV export -------------------------------------------------------


@pytest.mark.parametrize(
    ("bounded_export", "expected_keys"),
    [(True, []), (False, ["child_tag"])],
    ids=["export-ignores-keys", "list-keeps-keys"],
)
def test_session_export_ignores_attribute_keys(bounded_export, expected_keys):
    request = mock.MagicMock()
    request.query_params = {}
    request.user.organization = SimpleNamespace(id="org-1")
    request.validated_query_data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "filters": [],
        "page_number": 0,
        "page_size": 20,
        "attribute_keys": ["child_tag"],
    }
    view = TraceSessionView()
    view.request = request
    sentinel = object()

    with (
        mock.patch(
            "tracer.views.trace_session._project_queryset_for_request"
        ) as projects,
        mock.patch("tracer.views.trace_session.TrajectDbQueryService"),
        mock.patch.object(
            TraceSessionView, "_build_bookmark_filter", return_value=None
        ),
        mock.patch.object(
            TraceSessionView, "_list_sessions_page", return_value=sentinel
        ) as internal_list,
    ):
        projects.return_value.get.return_value = SimpleNamespace(source="observe")
        kwargs = {"bounded_export": True} if bounded_export else {}
        response = TraceSessionView.list_sessions.__wrapped__(view, request, **kwargs)

    assert response is sentinel
    assert internal_list.call_args.args[4]["attribute_keys"] == expected_keys


def test_session_bulk_export_query_ignores_attribute_keys():
    # Background jobs and schedules both validate through this helper.
    options = validate_export_query(
        "sessions", {"attribute_keys": json.dumps(["child_tag"])}, PROJECT
    )
    assert options["attribute_keys"] == []


# --- Request validation ---------------------------------------------------------


def test_session_list_attribute_keys_are_deduplicated():
    query = TraceSessionListQuerySerializer(data={"attribute_keys": '["a","a","b"]'})
    assert query.is_valid(), query.errors
    assert query.validated_data["attribute_keys"] == ["a", "b"]


def test_session_list_refuses_reserved_and_over_budget_attribute_keys():
    reserved = TraceSessionListQuerySerializer(
        data={"attribute_keys": json.dumps(["fi.skill.files_read"])}
    )
    assert not reserved.is_valid()
    assert reserved.errors["attribute_keys"] == [RESERVED_KEY_MESSAGE]
    over_budget = TraceSessionListQuerySerializer(
        data={
            "attribute_keys": json.dumps(
                [f"k{i}" for i in range(MAX_ATTRIBUTE_KEYS + 1)]
            )
        }
    )
    assert not over_budget.is_valid()
    assert "attribute_keys" in over_budget.errors
