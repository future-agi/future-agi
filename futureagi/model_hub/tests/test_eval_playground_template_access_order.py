"""Template access checks run before any context read in EvalPlayGroundAPIView."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import separate_evals as playground
from tfc.tests.sign_in import password_sign_in
from tfc.utils.error_codes import get_error_message
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import trace_session_dict_reader
from tracer.services.clickhouse.v2.span_reader import CHSpanReader

pytestmark = pytest.mark.django_db

PLAYGROUND_URL = "/model-hub/eval-playground/"
MAPPING_PATHS = {"input": "traces.0.input"}


@pytest.fixture
def jwt_client(user, workspace):
    return password_sign_in(user, workspace)


@pytest.fixture
def templates(organization, workspace):
    other_org = Organization.objects.create(name=f"Other playground org {uuid4()}")
    own_template = EvalTemplate.no_workspace_objects.create(
        name=f"own-playground-template-{uuid4()}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
    )
    foreign_template = EvalTemplate.no_workspace_objects.create(
        name=f"foreign-playground-template-{uuid4()}",
        organization=other_org,
        owner=OwnerChoices.USER.value,
        config={},
    )
    deleted_template = EvalTemplate.no_workspace_objects.create(
        name=f"deleted-playground-template-{uuid4()}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        deleted=True,
    )
    system_template = EvalTemplate.no_workspace_objects.create(
        name=f"system-playground-template-{uuid4()}",
        organization=None,
        owner=OwnerChoices.SYSTEM.value,
        config={},
    )
    return SimpleNamespace(
        own=own_template,
        foreign=foreign_template,
        deleted=deleted_template,
        system=system_template,
        unknown_id=str(uuid4()),
    )


@pytest.fixture
def context_spies(monkeypatch):
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.list_by_trace.return_value = []
    get_reader = Mock(return_value=reader)
    build_span_context = Mock(return_value={"id": "span"})
    read_trace_spans = Mock(return_value=[])
    span_for_run = Mock(return_value={"id": "span"})
    trace_and_spans = Mock(return_value=(None, []))
    trace_context_for_run = Mock(return_value={"id": "trace"})
    resolve_session_fields = Mock(return_value={})
    build_session_context = Mock(return_value={"id": "session"})
    process_session_mapping = Mock(return_value={"input": "mapped"})
    load_playground_call = Mock(return_value=None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "stubbed eval",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)
    monkeypatch.setattr(playground, "_build_span_context", build_span_context)
    monkeypatch.setattr(playground, "read_trace_spans", read_trace_spans)
    monkeypatch.setattr(playground, "span_for_run", span_for_run)
    monkeypatch.setattr(playground, "_playground_trace_and_spans", trace_and_spans)
    monkeypatch.setattr(playground, "trace_context_for_run", trace_context_for_run)
    monkeypatch.setattr(
        trace_session_dict_reader, "resolve_session_fields", resolve_session_fields
    )
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context", build_session_context
    )
    monkeypatch.setattr(
        "tracer.utils.eval._process_session_mapping", process_session_mapping
    )
    monkeypatch.setattr(playground, "load_playground_call", load_playground_call)
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    return SimpleNamespace(
        reader=reader,
        get_reader=get_reader,
        build_span_context=build_span_context,
        read_trace_spans=read_trace_spans,
        span_for_run=span_for_run,
        trace_and_spans=trace_and_spans,
        trace_context_for_run=trace_context_for_run,
        resolve_session_fields=resolve_session_fields,
        build_session_context=build_session_context,
        process_session_mapping=process_session_mapping,
        load_playground_call=load_playground_call,
        run_eval=run_eval,
    )


def _inaccessible_template_id(templates, kind: str) -> str:
    if kind == "foreign_org":
        return str(templates.foreign.id)
    if kind == "deleted_own_org":
        return str(templates.deleted.id)
    return templates.unknown_id


def _assert_no_context_read(spies) -> None:
    spies.get_reader.assert_not_called()
    spies.build_span_context.assert_not_called()
    spies.read_trace_spans.assert_not_called()
    spies.span_for_run.assert_not_called()
    spies.trace_and_spans.assert_not_called()
    spies.trace_context_for_run.assert_not_called()
    spies.resolve_session_fields.assert_not_called()
    spies.build_session_context.assert_not_called()
    spies.process_session_mapping.assert_not_called()
    spies.load_playground_call.assert_not_called()
    spies.run_eval.assert_not_called()


def _assert_missing_template_response(response) -> None:
    assert response.status_code == 400
    assert response.json()["message"] == get_error_message("MISSING_EVAL_TEMPLATE")


@pytest.mark.parametrize("kind", ["foreign_org", "deleted_own_org", "unknown_id"])
def test_span_id_path_checks_template_access_before_span_read(
    jwt_client, templates, context_spies, kind
):
    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": _inaccessible_template_id(templates, kind),
            "span_id": str(uuid4()),
            "model": "",
        },
        format="json",
    )

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


@pytest.mark.parametrize("kind", ["foreign_org", "deleted_own_org", "unknown_id"])
def test_trace_id_path_checks_template_access_before_trace_read(
    jwt_client, templates, context_spies, kind
):
    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": _inaccessible_template_id(templates, kind),
            "trace_id": str(uuid4()),
            "model": "",
        },
        format="json",
    )

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


@pytest.mark.parametrize("kind", ["foreign_org", "deleted_own_org", "unknown_id"])
def test_session_id_path_checks_template_access_before_session_read(
    jwt_client, templates, context_spies, kind
):
    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": _inaccessible_template_id(templates, kind),
            "session_id": str(uuid4()),
            "model": "",
        },
        format="json",
    )

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


@pytest.mark.parametrize("kind", ["foreign_org", "deleted_own_org", "unknown_id"])
def test_session_mapping_path_checks_template_access_before_any_session_read(
    jwt_client, templates, context_spies, kind
):
    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": _inaccessible_template_id(templates, kind),
            "session_id": str(uuid4()),
            "mapping_paths": MAPPING_PATHS,
            "model": "",
        },
        format="json",
    )

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


@pytest.mark.parametrize("kind", ["foreign_org", "deleted_own_org", "unknown_id"])
@pytest.mark.parametrize("call_mode", ["call_id", "call_context_id"])
def test_call_paths_check_template_access_before_call_read(
    jwt_client, templates, context_spies, kind, call_mode
):
    payload = {
        "template_id": _inaccessible_template_id(templates, kind),
        "model": "",
    }
    if call_mode == "call_id":
        payload["call_id"] = str(uuid4())
        payload["run_test_id"] = str(uuid4())
    else:
        payload["call_context"] = {"id": str(uuid4()), "transcript": []}

    response = jwt_client.post(PLAYGROUND_URL, payload, format="json")

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


def test_combined_context_ids_reject_foreign_template_before_any_read(
    jwt_client, templates, context_spies
):
    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": str(templates.foreign.id),
            "span_id": str(uuid4()),
            "trace_id": str(uuid4()),
            "session_id": str(uuid4()),
            "mapping_paths": MAPPING_PATHS,
            "call_id": str(uuid4()),
            "run_test_id": str(uuid4()),
            "model": "",
        },
        format="json",
    )

    _assert_missing_template_response(response)
    _assert_no_context_read(context_spies)


def test_own_org_template_proceeds_to_trace_context_and_evaluation(
    jwt_client, organization, workspace, templates, monkeypatch
):
    project = Project.no_workspace_objects.create(
        name=f"playground-order-{uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    trace = Trace.objects.create(
        project=project,
        session_id=uuid4(),
        name="Own org trace",
        metadata={"source": "postgres"},
        tags=["playground"],
        input={"query": "hello"},
        output=["reply"],
        created_at=datetime.now(UTC).replace(microsecond=0),
    )
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.list_by_trace.return_value = []
    get_reader = Mock(return_value=reader)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "own org positive control",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": str(templates.own.id),
            "trace_id": str(trace.id),
            "model": "",
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    get_reader.assert_called_once()
    run_eval.assert_called_once()
    assert run_eval.call_args.args[2].id == templates.own.id
    assert run_eval.call_args.kwargs["trace_context"]["id"] == str(trace.id)


def test_system_template_remains_accessible_on_eval_playground(
    jwt_client, templates, monkeypatch
):
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "system positive control",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    response = jwt_client.post(
        PLAYGROUND_URL,
        {
            "template_id": str(templates.system.id),
            "mapping": {"input": "hello"},
            "model": "",
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    run_eval.assert_called_once()
    assert run_eval.call_args.args[2].id == templates.system.id
