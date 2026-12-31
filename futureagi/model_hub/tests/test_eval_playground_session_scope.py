"""Session mapping in the playground resolves only the caller's org sessions,
and trace content it cannot read in full answers the typed 503."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import UUID, uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader


class TrajectoryHydrationUnavailable(EvalTelemetryReadError):
    """Native TrajectDB eval-read refusal with the public code contract."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    @property
    def retryable(self):
        return self.code in {"items_not_yet_visible", "items_query_failed", "logical_content_not_yet_visible"}


class TrajectoryContentUnavailable(TrajectoryHydrationUnavailable):
    def __init__(self, *, surface: str = ""):
        self.surface = surface
        super().__init__("logical_content_unavailable")


class SpanContentUnavailable(TrajectoryContentUnavailable):
    def __init__(self, span_id: str, sides: list[str]):
        self.span_id, self.sides = span_id, sides
        super().__init__(surface="span")

pytestmark = pytest.mark.unit
SESSION_ID, OWN_PROJECT_ID, OTHER_PROJECT_ID = (str(uuid4()) for _ in range(3))
MAPPING_PATHS = {"input": "traces.0.input"}


@pytest.fixture
def preview(monkeypatch):
    org = SimpleNamespace(id=uuid4())
    other_org = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())
    owned = [(OWN_PROJECT_ID, org), (OTHER_PROJECT_ID, other_org)]
    fields = {
        "project_id": OWN_PROJECT_ID,
        "canonical_session_id": SESSION_ID,
        "display_name": None,
        "external_session_id": "external-session",
        "bookmarked": False,
        "first_seen": datetime(2026, 11, 3, 12, tzinfo=UTC),
    }
    resolve = Mock(return_value={SESSION_ID: fields})
    monkeypatch.setattr(
        "tracer.services.trajectdb.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )

    def _project_filter(**kwargs):
        matches = [
            project_id
            for project_id, owner in owned
            if kwargs.get("organization") is owner
            and kwargs.get("id", project_id) == project_id
        ]
        return SimpleNamespace(
            exists=lambda: bool(matches),
            values_list=lambda *_args, **_kwargs: matches,
        )

    project_filter = Mock(side_effect=_project_filter)
    monkeypatch.setattr(Project.objects, "filter", project_filter)
    reader = create_autospec(TrajectDbSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.resolve_session_ids_to_canonical.return_value = {SESSION_ID: SESSION_ID}
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", Mock(return_value=reader)
    )
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context",
        Mock(return_value={"id": SESSION_ID}),
    )
    process_mapping = Mock(return_value={"input": "resolved"})
    monkeypatch.setattr("tracer.utils.eval._process_session_mapping", process_mapping)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", Mock(return_value=template)
    )
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    template_id = str(uuid4())

    def post(**overrides):
        payload = {
            "template_id": template_id,
            "session_id": SESSION_ID,
            "mapping_paths": MAPPING_PATHS,
            "model": "",
        }
        payload.update(overrides)
        request = APIRequestFactory().post(
            "/model-hub/eval-playground/", payload, format="json"
        )
        request.organization = org
        request.workspace = workspace
        force_authenticate(
            request, user=SimpleNamespace(is_authenticated=True, pk="user-1")
        )
        return playground.EvalPlayGroundAPIView.as_view()(request)

    return SimpleNamespace(
        post=post,
        org=org,
        fields=fields,
        resolve=resolve,
        project_filter=project_filter,
        process_mapping=process_mapping,
        run_eval=run_eval,
        template_id=template_id,
    )


def test_session_of_other_org_is_refused_like_an_unknown_session(preview):
    preview.fields["project_id"] = OTHER_PROJECT_ID
    other_org_response = preview.post()

    preview.resolve.return_value = {}
    unknown_response = preview.post()

    assert other_org_response.status_code == 400
    assert unknown_response.status_code == 400
    assert other_org_response.data == unknown_response.data
    assert f"Session {SESSION_ID} not found" in str(other_org_response.data)
    assert all(
        c.kwargs == {"organization": preview.org}
        for c in preview.project_filter.call_args_list
    )
    assert len(preview.resolve.call_args_list) == 2
    assert all(
        c.args == ([UUID(SESSION_ID)],)
        and c.kwargs
        == {"project_ids": [OWN_PROJECT_ID], "include_canonical_id": True}
        for c in preview.resolve.call_args_list
    )
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()


def test_unknown_session_returns_not_found(preview):
    preview.resolve.return_value = {}

    response = preview.post()

    assert response.status_code == 400
    assert f"Session {SESSION_ID} not found" in str(response.data)
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()


def test_session_without_project_is_refused(preview):
    preview.fields["project_id"] = None

    response = preview.post()

    assert response.status_code == 400
    assert f"Session {SESSION_ID} not found" in str(response.data)
    preview.process_mapping.assert_not_called()


def test_org_without_projects_is_refused_like_an_unknown_session(preview):
    preview.project_filter.side_effect = lambda **_kwargs: SimpleNamespace(
        exists=lambda: False, values_list=lambda *_args, **_kwargs: []
    )

    response = preview.post()

    assert response.status_code == 400
    assert f"Session {SESSION_ID} not found" in str(response.data)
    preview.resolve.assert_not_called()
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()


def test_own_org_session_reaches_mapping_with_its_project(preview):
    response = preview.post()

    assert response.status_code == 200, response.data
    preview.resolve.assert_called_once_with(
        [UUID(SESSION_ID)], project_ids=[OWN_PROJECT_ID], include_canonical_id=True
    )
    preview.project_filter.assert_called_once_with(organization=preview.org)
    preview.process_mapping.assert_called_once()
    paths, session, template_id = preview.process_mapping.call_args.args
    assert paths == MAPPING_PATHS
    assert str(session.id) == SESSION_ID
    assert str(session.project_id) == OWN_PROJECT_ID
    assert template_id == UUID(preview.template_id)
    preview.run_eval.assert_called_once()
    assert preview.run_eval.call_args.args[1] == {"input": "resolved"}


_RETRYABLE = TrajectoryHydrationUnavailable("items_not_yet_visible")
_DETERMINISTIC = TrajectoryHydrationUnavailable("items_query_row_cap")


@pytest.mark.parametrize(
    ("error", "code", "retry_after"),
    [
        (_RETRYABLE, "service_unavailable", "5"),
        (_DETERMINISTIC, "trace_content_unsupported", None),
        (
            SpanContentUnavailable("span-1", ["input"]),
            "trace_content_unsupported",
            None,
        ),
    ],
    ids=["retryable", "deterministic", "content_gone"],
)
def test_session_mapping_content_failure_is_the_typed_503(
    preview, error, code, retry_after
):
    # The session's span content could not be read in full: the answer is
    # the typed 503 the other trace read surfaces give, never a 400.
    preview.process_mapping.side_effect = error

    response = preview.post()

    assert response.status_code == 503, response.data
    assert response.data["code"] == code
    assert response.headers.get("Retry-After") == retry_after
    preview.run_eval.assert_not_called()


@pytest.mark.parametrize(
    ("error", "code", "retry_after"),
    [
        (_RETRYABLE, "service_unavailable", "5"),
        (_DETERMINISTIC, "trace_content_unsupported", None),
    ],
    ids=["retryable", "deterministic"],
)
def test_evaluator_content_failure_is_the_typed_503(preview, error, code, retry_after):
    preview.run_eval.side_effect = error

    response = preview.post()

    assert response.status_code == 503, response.data
    assert response.data["code"] == code
    assert response.headers.get("Retry-After") == retry_after


@pytest.mark.parametrize(
    ("error", "code", "retry_after"),
    [
        (_RETRYABLE, "service_unavailable", "5"),
        (_DETERMINISTIC, "trace_content_unsupported", None),
        (
            TrajectoryContentUnavailable(surface="session_context"),
            "trace_content_unsupported",
            None,
        ),
    ],
    ids=["retryable", "deterministic", "content_gone"],
)
def test_session_context_content_failure_is_the_typed_503(
    monkeypatch, preview, error, code, retry_after
):
    # The session context the evaluator asked for could not be read: the
    # evaluator never runs without it, and the answer is the typed 503.
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context", Mock(side_effect=error)
    )

    response = preview.post()

    assert response.status_code == 503, response.data
    assert response.data["code"] == code
    assert response.headers.get("Retry-After") == retry_after
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()
