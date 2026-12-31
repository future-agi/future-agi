"""Unit tests for pinning project_id on eval playground trace/session reads."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.serializers.eval_runner import EvalPlayGroundSerializer
from model_hub.views import separate_evals as playground

pytestmark = pytest.mark.unit


class _FakeProjectQS:
    def __init__(self, project_ids: list[str], *, exists_result: bool | None = None):
        self._ids = project_ids
        self._exists = exists_result

    def values_list(self, *_args, **_kwargs):
        return list(self._ids)

    def exists(self):
        if self._exists is not None:
            return self._exists
        return bool(self._ids)


class _FakeReader:
    def __init__(
        self,
        *,
        newest_by_scope: dict[tuple[str, ...], str | None] | None = None,
        sessions_by_project: dict[str, dict[str, str]] | None = None,
        rows_by_project: dict[str, dict] | None = None,
    ):
        self._newest_by_scope = newest_by_scope or {}
        self._sessions_by_project = sessions_by_project or {}
        self._rows_by_project = rows_by_project or {}
        self.newest_calls: list[tuple[str, list[str]]] = []
        self.trace_row_calls: list[tuple[str, str]] = []
        self.session_calls: list[tuple[list[str], list[str]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def newest_trace_project(self, trace_id, project_ids):
        self.newest_calls.append((trace_id, list(project_ids)))
        key = tuple(project_ids)
        if key in self._newest_by_scope:
            return self._newest_by_scope[key]
        return project_ids[-1] if project_ids else None

    def get_trace_row(self, trace_id, *, project_id):
        self.trace_row_calls.append((trace_id, project_id))
        return self._rows_by_project.get(project_id)

    def list_by_trace(self, _trace_id, *, project_id):
        return []

    def trace_session_ids_by_trace_ids(self, trace_ids, *, project_ids):
        self.session_calls.append((list(trace_ids), list(project_ids)))
        if len(project_ids) == 1:
            return self._sessions_by_project.get(project_ids[0], {})
        return {}


def test_serializer_accepts_optional_project_id():
    template_id = str(uuid4())
    project_id = str(uuid4())
    trace_id = str(uuid4())

    ser = EvalPlayGroundSerializer(
        data={
            "template_id": template_id,
            "trace_id": trace_id,
            "project_id": project_id,
        }
    )
    assert ser.is_valid(), ser.errors
    assert str(ser.validated_data["project_id"]) == project_id

    ser_none = EvalPlayGroundSerializer(
        data={"template_id": template_id, "trace_id": trace_id, "project_id": None}
    )
    assert ser_none.is_valid(), ser_none.errors
    assert ser_none.validated_data["project_id"] is None


def test_playground_trace_resolution_uses_pinned_project_over_newest_other_project():
    org = SimpleNamespace(id=uuid4())
    project_a = str(uuid4())
    project_b = str(uuid4())
    trace_id = str(uuid4())

    reader = _FakeReader(
        newest_by_scope={
            (project_a, project_b): project_b,
            (project_a,): project_a,
        },
        rows_by_project={
            owner: {"id": trace_id, "project_id": owner, "name": f"trace of {owner}"}
            for owner in (project_a, project_b)
        },
    )

    with (
        patch(
            "tracer.models.project.Project.objects.filter",
            return_value=_FakeProjectQS([project_a, project_b]),
        ),
        # No Postgres row of it.
        patch(
            "tracer.models.trace.Trace.objects.filter",
            return_value=SimpleNamespace(first=lambda: None),
        ),
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
    ):
        trace, _spans, _note = playground._playground_trace_and_spans_bounded(
            trace_id, org, project_id=project_a, bounded=False
        )
        unpinned, _spans, _note = playground._playground_trace_and_spans_bounded(
            trace_id, org, bounded=False
        )
        foreign = playground._playground_trace_and_spans_bounded(
            trace_id, org, project_id=str(uuid4()), bounded=False
        )

    assert trace is not None
    assert str(trace.project_id) == project_a
    assert trace.name == f"trace of {project_a}"
    # Without a pin the newest copy wins; a pin outside the caller's projects
    # finds nothing and reads nothing.
    assert str(unpinned.project_id) == project_b
    assert foreign == (None, [], None)
    assert reader.newest_calls == [(trace_id, [project_a, project_b])]
    assert reader.trace_row_calls == [(trace_id, project_a), (trace_id, project_b)]


def test_playground_row_trace_and_session_pins_project_and_rejects_cross_org():
    org = SimpleNamespace(id=uuid4())
    project_a = str(uuid4())
    project_b = str(uuid4())
    other_org_project = str(uuid4())
    trace_id = str(uuid4())
    session_a = str(uuid4())

    reader = _FakeReader(
        newest_by_scope={(project_a, project_b): project_b},
        sessions_by_project={
            project_a: {trace_id: session_a},
            project_b: {trace_id: str(uuid4())},
        },
    )

    with (
        patch(
            "tracer.models.project.Project.objects.filter",
            return_value=_FakeProjectQS([project_a, project_b]),
        ),
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
    ):
        got_trace, got_session, got_project = (
            playground._playground_row_trace_and_session(
                None, None, trace_id, org, project_id=project_a, need_session=True
            )
        )
        rejected = playground._playground_row_trace_and_session(
            None,
            None,
            trace_id,
            org,
            project_id=other_org_project,
            need_session=True,
        )

    assert (got_trace, got_session, got_project) == (trace_id, session_a, project_a)
    assert reader.newest_calls == []
    assert reader.session_calls == [([trace_id], [project_a])]
    assert rejected == (None, None, None)


def test_eval_playground_rejects_cross_org_project_id():
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), is_authenticated=True, organization=org)
    factory = APIRequestFactory()
    request = factory.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(uuid4()),
            "trace_id": str(uuid4()),
            "project_id": str(uuid4()),
        },
        format="json",
    )
    force_authenticate(request, user=user)

    with (
        patch.object(playground, "_request_organization", return_value=org),
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch(
            "tracer.models.project.Project.objects.filter",
            return_value=_FakeProjectQS([], exists_result=False),
        ),
        patch.object(playground, "_playground_trace_context") as mock_trace_ctx,
    ):
        response = playground.EvalPlayGroundAPIView.as_view()(request)

    assert response.status_code == 400
    assert mock_trace_ctx.call_count == 0
