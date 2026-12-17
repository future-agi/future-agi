"""Playground session mapping checks session ownership against real projects."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import UUID, uuid4

import pytest

from accounts.models.organization import Organization
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import separate_evals as playground
from tfc.utils.error_codes import get_error_message
from tracer.models.project import Project
from tracer.services.clickhouse.v2.span_reader import CHSpanReader

pytestmark = pytest.mark.django_db
MAPPING_PATHS = {"input": "traces.0.input"}
_accessible_template = playground._get_accessible_eval_template


@pytest.fixture
def projects(organization, workspace):
    def create(org, ws):
        return Project.objects.create(
            name=f"playground-session-{uuid4()}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
            trace_type="observe",
        )

    # Both projects share the caller's workspace, so only the organization
    # filter can refuse the other one.
    return create(organization, workspace), create(
        Organization.objects.create(name="Other playground organization"), workspace
    )


@pytest.fixture
def preview(auth_client, monkeypatch):
    session_id = str(uuid4())
    # Only the ClickHouse lookup is faked; project ownership is read from PG.
    resolve = Mock(return_value={})
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader._resolve_session_ids_to_canonical.return_value = {session_id: session_id}
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", Mock(return_value=reader)
    )
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context",
        Mock(return_value={"id": session_id}),
    )
    process_mapping = Mock(return_value={"input": "resolved"})
    monkeypatch.setattr("tracer.utils.eval._process_session_mapping", process_mapping)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *a, **k: template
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

    def session_in(project):
        resolve.return_value = {
            session_id: {
                "project_id": str(project.id),
                "display_name": None,
                "external_session_id": "external-session",
                "bookmarked": False,
                "first_seen": datetime(2026, 11, 3, 12, tzinfo=UTC),
            }
        }

    def post(template=template_id):
        return auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": template,
                "session_id": session_id,
                "mapping_paths": MAPPING_PATHS,
                "model": "",
            },
            format="json",
        )

    return SimpleNamespace(
        post=post,
        session_in=session_in,
        session_id=session_id,
        resolve=resolve,
        process_mapping=process_mapping,
        run_eval=run_eval,
        template_id=template_id,
    )


def test_other_org_session_is_refused_like_an_unknown_session(preview, projects):
    own, other = projects
    # The other org's project is a real row, so the refusal below comes from
    # the ownership check and not from a missing project.
    assert Project.no_workspace_objects.filter(
        id=other.id, organization=other.organization
    ).exists()

    preview.session_in(other)
    other_org_response = preview.post()

    preview.resolve.return_value = {}
    unknown_response = preview.post()

    assert other_org_response.status_code == 400
    assert unknown_response.status_code == 400
    assert other_org_response.data == unknown_response.data
    assert f"Session {preview.session_id} not found" in str(other_org_response.data)
    assert len(preview.resolve.call_args_list) == 2
    for call in preview.resolve.call_args_list:
        assert call.args == ([UUID(preview.session_id)],)
        assert str(own.id) in call.kwargs["project_ids"]
        assert str(other.id) not in call.kwargs["project_ids"]
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()


def test_own_org_session_reaches_mapping_with_its_project(preview, projects):
    own, other = projects
    preview.session_in(own)

    response = preview.post()

    assert response.status_code == 200, response.data
    (scoped_ids,) = [
        c.kwargs["project_ids"]
        for c in preview.resolve.call_args_list
        if "project_ids" in c.kwargs
    ]
    assert str(own.id) in scoped_ids
    assert str(other.id) not in scoped_ids
    preview.process_mapping.assert_called_once()
    paths, session, template_id = preview.process_mapping.call_args.args
    assert paths == MAPPING_PATHS
    assert str(session.id) == preview.session_id
    assert str(session.project_id) == str(own.id)
    assert template_id == UUID(preview.template_id)
    preview.run_eval.assert_called_once()
    assert preview.run_eval.call_args.args[1] == {"input": "resolved"}


def test_other_org_template_is_refused_before_session_mapping(
    preview, projects, monkeypatch
):
    own, other = projects
    foreign_template = EvalTemplate.no_workspace_objects.create(
        name=f"other-org-template-{uuid4()}",
        organization=other.organization,
        owner=OwnerChoices.USER.value,
        config={},
    )
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", _accessible_template
    )
    preview.session_in(own)

    response = preview.post(template=str(foreign_template.id))

    assert response.status_code == 400
    assert get_error_message("MISSING_EVAL_TEMPLATE") in str(response.data)
    preview.process_mapping.assert_not_called()
    preview.run_eval.assert_not_called()
