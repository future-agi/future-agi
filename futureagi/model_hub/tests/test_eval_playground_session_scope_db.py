"""Playground session mapping checks session ownership against real projects."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader as CHSpanReader

pytestmark = pytest.mark.django_db
MAPPING_PATHS = {"input": "traces.0.input"}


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
        "tracer.services.trajectdb.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.resolve_ids.return_value = {session_id: session_id}, {session_id}
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", Mock(return_value=reader)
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
