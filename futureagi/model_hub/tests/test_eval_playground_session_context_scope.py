"""Eval playground session-context lookup scopes to the caller's projects first.

Missing and other-organization session IDs execute the same organization-scoped
query and code path with no extra overlay or project-existence lookup.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.services.trajectdb import trace_session_dict_reader
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader

pytestmark = pytest.mark.django_db
PLAYGROUND_URL = "/model-hub/eval-playground/"
MAPPING_PATHS = {"input": "traces.0.input"}


@pytest.fixture
def playground_harness(auth_client, organization, workspace, monkeypatch):
    """Wire real PostgreSQL projects and template with a project-filtering CH stub."""
    own_project = Project.objects.create(
        name=f"playground-own-{uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    other_org = Organization.objects.create(name=f"Other playground org {uuid4()}")
    other_project = Project.objects.create(
        name=f"playground-other-{uuid4()}",
        organization=other_org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"playground-template-{uuid4()}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
    )

    store: dict[str, dict[str, object]] = {}

    def _ch_resolve(trace_session_ids, *, project_id=None, project_ids=None, **_kwargs):
        # Mirrors TrajectDB resolve_session_fields: an omitted or empty
        # project_ids filter matches any organization's session row, whereas a
        # non-empty project_ids filter restricts the scan to those projects.
        allowed: set[str] | None = None
        if project_id:
            allowed = {str(project_id)}
        elif project_ids:
            allowed = {str(p) for p in project_ids if p}
        result: dict[str, dict[str, object]] = {}
        for sid in trace_session_ids:
            key = str(sid)
            row = store.get(key)
            if row is None:
                continue
            if allowed is not None and str(row.get("project_id")) not in allowed:
                continue
            result[key] = dict(row)
            if _kwargs.get("include_canonical_id"):
                result[key]["canonical_session_id"] = key
        return result

    resolve = Mock(side_effect=_ch_resolve)
    monkeypatch.setattr(trace_session_dict_reader, "resolve_session_fields", resolve)
    reader = create_autospec(TrajectDbSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.resolve_session_ids_to_canonical.side_effect = lambda ids: {
        str(i): str(i) for i in ids
    }
    get_reader = Mock(return_value=reader)
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", get_reader)
    build_session_context = Mock(
        side_effect=lambda session: {
            "id": str(session.id),
            "project_id": str(session.project_id),
        }
    )
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context", build_session_context
    )
    process_mapping = Mock(return_value={"input": "resolved"})
    monkeypatch.setattr("tracer.utils.eval._process_session_mapping", process_mapping)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "stubbed",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    def seed_session(project) -> str:
        sid = str(uuid4())
        store[sid] = {
            "project_id": str(project.id),
            "display_name": f"session-{project.id}",
            "external_session_id": f"ext-{sid[:8]}",
            "bookmarked": False,
            "first_seen": datetime(2026, 11, 3, 12, tzinfo=UTC),
        }
        return sid

    def post(session_id: str, **overrides):
        payload: dict[str, object] = {
            "template_id": str(template.id),
            "session_id": session_id,
            "model": "",
        }
        payload.update(overrides)
        return auth_client.post(PLAYGROUND_URL, payload, format="json")

    return SimpleNamespace(
        own_project=own_project,
        other_project=other_project,
        template=template,
        seed_session=seed_session,
        post=post,
        resolve=resolve,
        get_reader=get_reader,
        build_session_context=build_session_context,
        process_mapping=process_mapping,
        run_eval=run_eval,
    )


def _normalize_not_found(data, session_id: str) -> str:
    return str(data).replace(session_id, "<session_id>")


def test_missing_and_foreign_session_take_same_path_with_mapping_paths(
    playground_harness,
):
    """Missing and other-org sessions execute the exact same single org-scoped
    query, DB query count, and not-found response when mapping_paths is set."""
    foreign_sid = playground_harness.seed_session(playground_harness.other_project)
    missing_sid = str(uuid4())

    with CaptureQueriesContext(connection) as missing_queries:
        missing_resp = playground_harness.post(missing_sid, mapping_paths=MAPPING_PATHS)
    missing_calls = list(playground_harness.resolve.call_args_list)
    playground_harness.resolve.reset_mock()

    with CaptureQueriesContext(connection) as foreign_queries:
        foreign_resp = playground_harness.post(foreign_sid, mapping_paths=MAPPING_PATHS)
    foreign_calls = list(playground_harness.resolve.call_args_list)

    assert missing_resp.status_code == 400
    assert foreign_resp.status_code == 400
    assert f"Session {missing_sid} not found" in str(missing_resp.data)
    assert f"Session {foreign_sid} not found" in str(foreign_resp.data)
    assert _normalize_not_found(missing_resp.data, missing_sid) == _normalize_not_found(
        foreign_resp.data, foreign_sid
    )

    own_pid = str(playground_harness.own_project.id)
    other_pid = str(playground_harness.other_project.id)
    assert len(missing_calls) == 1
    assert len(foreign_calls) == 1
    assert missing_calls[0].args == ([UUID(missing_sid)],)
    assert foreign_calls[0].args == ([UUID(foreign_sid)],)
    assert missing_calls[0].kwargs == foreign_calls[0].kwargs
    assert own_pid in foreign_calls[0].kwargs["project_ids"]
    assert other_pid not in foreign_calls[0].kwargs["project_ids"]

    assert len(foreign_queries) == len(missing_queries)
    assert not any(other_pid in q["sql"] for q in foreign_queries)
    playground_harness.get_reader.assert_not_called()
    playground_harness.build_session_context.assert_not_called()
    playground_harness.process_mapping.assert_not_called()
    playground_harness.run_eval.assert_not_called()


def test_missing_and_foreign_session_take_same_path_on_session_context_only(
    playground_harness,
):
    """On the session_context-only path (without mapping_paths), missing and
    other-org sessions take the exact same org-scoped query and DB query count."""
    foreign_sid = playground_harness.seed_session(playground_harness.other_project)
    missing_sid = str(uuid4())
    cfg = {"data_injection": {"session_context": True}}

    with CaptureQueriesContext(connection) as missing_queries:
        missing_resp = playground_harness.post(missing_sid, config=cfg)
    missing_calls = list(playground_harness.resolve.call_args_list)
    missing_ctx = playground_harness.run_eval.call_args.kwargs["session_context"]
    playground_harness.resolve.reset_mock()
    playground_harness.run_eval.reset_mock()

    with CaptureQueriesContext(connection) as foreign_queries:
        foreign_resp = playground_harness.post(foreign_sid, config=cfg)
    foreign_calls = list(playground_harness.resolve.call_args_list)
    foreign_ctx = playground_harness.run_eval.call_args.kwargs["session_context"]

    assert missing_resp.status_code == 200
    assert foreign_resp.status_code == 200
    assert missing_resp.data == foreign_resp.data
    assert missing_ctx is None
    assert foreign_ctx is None

    own_pid = str(playground_harness.own_project.id)
    other_pid = str(playground_harness.other_project.id)
    assert len(missing_calls) == 1
    assert len(foreign_calls) == 1
    assert missing_calls[0].kwargs == foreign_calls[0].kwargs
    assert own_pid in foreign_calls[0].kwargs["project_ids"]
    assert other_pid not in foreign_calls[0].kwargs["project_ids"]

    assert len(foreign_queries) == len(missing_queries)
    assert not any(other_pid in q["sql"] for q in foreign_queries)
    playground_harness.get_reader.assert_not_called()
    playground_harness.build_session_context.assert_not_called()


def test_org_without_projects_skips_session_lookup_for_missing_and_foreign(
    playground_harness,
):
    """When the caller's organization has no projects, session_context skips
    resolve_session_fields altogether instead of running an unscoped scan."""
    foreign_sid = playground_harness.seed_session(playground_harness.other_project)
    missing_sid = str(uuid4())
    org = playground_harness.own_project.organization
    Project.objects.filter(organization=org).delete()
    assert not Project.objects.filter(organization=org).exists()

    with CaptureQueriesContext(connection) as missing_queries:
        missing_resp = playground_harness.post(missing_sid, mapping_paths=MAPPING_PATHS)
    with CaptureQueriesContext(connection) as foreign_queries:
        foreign_resp = playground_harness.post(foreign_sid, mapping_paths=MAPPING_PATHS)

    assert missing_resp.status_code == 400
    assert foreign_resp.status_code == 400
    assert _normalize_not_found(missing_resp.data, missing_sid) == _normalize_not_found(
        foreign_resp.data, foreign_sid
    )
    assert len(foreign_queries) == len(missing_queries)

    ctx_resp = playground_harness.post(
        foreign_sid, config={"data_injection": {"session_context": True}}
    )
    assert ctx_resp.status_code == 200
    assert playground_harness.run_eval.call_args.kwargs["session_context"] is None
    playground_harness.resolve.assert_not_called()
    playground_harness.get_reader.assert_not_called()
    playground_harness.process_mapping.assert_not_called()


def test_own_org_session_resolves_once_with_org_project_ids(playground_harness):
    """An own-org session with both session_context and mapping_paths resolves
    once with the organization's project IDs and builds context + mapping."""
    own_sid = playground_harness.seed_session(playground_harness.own_project)

    resp = playground_harness.post(own_sid, mapping_paths=MAPPING_PATHS)

    assert resp.status_code == 200, resp.data
    own_pid = str(playground_harness.own_project.id)
    other_pid = str(playground_harness.other_project.id)
    playground_harness.resolve.assert_called_once()
    assert playground_harness.resolve.call_args.args == ([UUID(own_sid)],)
    scoped_ids = playground_harness.resolve.call_args.kwargs["project_ids"]
    assert own_pid in scoped_ids
    assert other_pid not in scoped_ids
    playground_harness.build_session_context.assert_called_once()
    playground_harness.process_mapping.assert_called_once()
    playground_harness.run_eval.assert_called_once()
    assert playground_harness.run_eval.call_args.kwargs["session_context"] == {
        "id": own_sid,
        "project_id": own_pid,
    }


def test_session_mapping_uses_same_org_scoped_path_when_context_supplied(
    playground_harness,
):
    """When session_context is supplied by the caller, the mapping_paths branch
    still runs the same org-scoped path for missing and foreign sessions."""
    foreign_sid = playground_harness.seed_session(playground_harness.other_project)
    missing_sid = str(uuid4())
    own_sid = playground_harness.seed_session(playground_harness.own_project)
    supplied = {"id": "caller-supplied"}

    with CaptureQueriesContext(connection) as missing_queries:
        missing_resp = playground_harness.post(
            missing_sid, session_context=supplied, mapping_paths=MAPPING_PATHS
        )
    with CaptureQueriesContext(connection) as foreign_queries:
        foreign_resp = playground_harness.post(
            foreign_sid, session_context=supplied, mapping_paths=MAPPING_PATHS
        )

    assert missing_resp.status_code == 400
    assert foreign_resp.status_code == 400
    assert _normalize_not_found(missing_resp.data, missing_sid) == _normalize_not_found(
        foreign_resp.data, foreign_sid
    )
    assert len(foreign_queries) == len(missing_queries)

    own_resp = playground_harness.post(
        own_sid, session_context=supplied, mapping_paths=MAPPING_PATHS
    )
    assert own_resp.status_code == 200, own_resp.data
    playground_harness.process_mapping.assert_called_once()
