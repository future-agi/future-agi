"""TH-4804 I01-I27: opt-in API, scope fences, and real bounded CH reads."""

import inspect
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import Feedback
from model_hub.models.score import Score
from model_hub.serializers.contracts import EvalApiLogRowResponseSerializer
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.trajectdb.trace_detail_reads import (
    TraceDetailRead,
    TraceDetailReadUnavailable,
)
from tracer.tests import conftest as tracer_fixtures

# Register the shared tracer fixtures in this sibling test module.
store_spans = tracer_fixtures.store_spans
child_span = tracer_fixtures.child_span
custom_eval_config = tracer_fixtures.custom_eval_config
eval_template = tracer_fixtures.eval_template
observation_span = tracer_fixtures.observation_span
project = tracer_fixtures.project
project_version = tracer_fixtures.project_version
trace = tracer_fixtures.trace

usage_models = pytest.importorskip("ee.usage.models.usage", reason="requires ee/")
APICallLog = usage_models.APICallLog
pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]
URL = "/model-hub/get-eval-logs"
NAV_MODULE = "model_hub.services.eval_log_source_navigation"


@pytest.fixture
def log_factory(user, workspace, project, custom_eval_config):
    def create(*, extra=None, stamp=True, row_source="tracer", **fields):
        config = {
            "source": "tracer",
            "custom_eval_config_id": str(custom_eval_config.id),
            "trace_id": str(uuid4()),
            "span_id": str(uuid4()),
            "required_keys": ["output"],
            "mappings": {"output": "stored input"},
            "output": {"output": 0.75, "reason": "stored reason"},
            "input_data_types": {"output": "text"},
        }
        if stamp:
            config["project_id"] = str(project.id)
        config.update(extra or {})
        return APICallLog.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            cost=0,
            status="success",
            source=row_source,
            source_id=str(custom_eval_config.eval_template_id),
            config=json.dumps(config),
            **fields,
        )

    return create


def _get(client, log, opt_in="true", **query):
    params = {"log_id": str(log.log_id), "order": "", "source": "logs", **query}
    if opt_in is not None:
        params["include_source_navigation"] = opt_in
    return client.get(URL, params)


def _nav(response, status="ready"):
    assert response.status_code == 200, response.content
    nav = response.json()["result"]["source_navigation"]
    assert nav["status"] == status
    assert set(nav) == {
        "status",
        "kind",
        "project_id",
        "trace_id",
        "span_id",
        "retryable",
    }
    if status != "ready":
        assert all(
            nav[key] is None for key in ("kind", "project_id", "trace_id", "span_id")
        )
    return nav


@pytest.fixture
def fake_reader(monkeypatch):
    def read(**kwargs):
        return TraceDetailRead(
            kwargs["project_ids"][0],
            (
                {
                    "id": read.span_id,
                    "project_id": kwargs["project_ids"][0],
                    "trace_id": kwargs["trace_id"],
                    "parent_span_id": None,
                    "observation_type": "llm",
                },
            ),
            (),
            (),
            (),
            2,
            1.0,
        )

    reader = Mock(side_effect=read)

    def bind(log):
        read.span_id = json.loads(log.config)["span_id"]
        return reader

    monkeypatch.setattr(f"{NAV_MODULE}.read_trace_detail", reader)
    bind.reader = reader
    return bind


def test_i01_omitted_opt_in_matches_original_payload(
    auth_client, log_factory, monkeypatch
):
    log = log_factory()
    config = json.loads(log.config)
    # This exact snapshot is also run against the unmodified view before wiring.
    expected = {
        "status": True,
        "result": {
            "log_id": str(log.log_id),
            "evaluation_id": str(log.log_id),
            "created_at": log.created_at.isoformat().replace("+00:00", "Z"),
            "source": "Tracer",
            "required_keys": config["required_keys"],
            "values": config["mappings"],
            "output": config["output"],
            "input_data_types": config["input_data_types"],
            "span_id": config["span_id"],
            "trace_id": config["trace_id"],
        },
    }
    response = _get(auth_client, log, None)
    assert response.status_code == 200
    assert response.json() == expected


def test_i02_false_opt_in_preserves_payload(auth_client, log_factory, fake_reader):
    log = log_factory()
    reader = fake_reader(log)
    assert (
        _get(auth_client, log, "false").content == _get(auth_client, log, None).content
    )
    reader.assert_not_called()


@pytest.mark.parametrize("value", ["yes", "1"])
def test_i03_invalid_opt_in(auth_client, log_factory, value):
    response = _get(auth_client, log_factory(), value)
    assert response.status_code == 400
    assert "include_source_navigation" in response.json()["result"]


def test_i04_dataset_enrichment_preserves_payload(auth_client, log_factory):
    log = log_factory(extra={"source": "dataset"}, row_source="dataset")
    before = _get(auth_client, log, None).json()
    response = _get(auth_client, log)
    _nav(response, "unsupported_source")
    after = response.json()
    del after["result"]["source_navigation"]
    assert before == after


@pytest.mark.parametrize("opt_in", [None, "true"])
def test_i05c_collector_span_id_matches_declared_response(
    auth_client, log_factory, fake_reader, opt_in
):
    # Observe logs store the collector's 16-hex OTel span id. The declared
    # response (and the frontend contract generated from it) must accept it.
    log = log_factory(extra={"span_id": uuid4().hex[:16]})
    fake_reader(log)
    response = _get(auth_client, log, opt_in)
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["result"]["span_id"] == json.loads(log.config)["span_id"]
    declared = EvalApiLogRowResponseSerializer(data=body)
    assert declared.is_valid(), declared.errors


def _sibling_project(project, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=project.organization,
        workspace=project.workspace,
        model_type=project.model_type,
        trace_type=project.trace_type,
    )


@pytest.fixture
def wrapped_reader(monkeypatch):
    from model_hub.services import eval_log_source_navigation as navigation

    reader = Mock(wraps=navigation.read_trace_detail)
    monkeypatch.setattr(navigation, "read_trace_detail", reader)
    return reader


def test_i09_stamped_project_wins_over_reassigned_config(
    auth_client, log_factory, custom_eval_config, project, fake_reader
):
    log = log_factory()
    other = _sibling_project(project, "Reassigned")
    CustomEvalConfig.all_objects.filter(id=custom_eval_config.id).update(project=other)
    fake_reader(log)
    nav = _nav(_get(auth_client, log))
    assert nav["project_id"] == str(project.id)
    assert fake_reader.reader.call_args.kwargs["project_ids"] == [str(project.id)]


NOT_RECORDED = "source_not_recorded"


@pytest.fixture
def clickhouse_queries(monkeypatch):
    """Every ClickHouse query source navigation sends, in order."""
    from model_hub.services import eval_log_source_navigation as navigation

    analytics = navigation.V2AnalyticsQueryService()
    query = Mock(wraps=analytics.execute_ch_query)
    monkeypatch.setattr(analytics, "execute_ch_query", query)
    monkeypatch.setattr(navigation, "V2AnalyticsQueryService", lambda: analytics)
    return query


def test_i13_deleted_project(auth_client, log_factory, project, fake_reader):
    log = log_factory()
    Project.no_workspace_objects.filter(id=project.id).update(deleted=True)
    fake_reader(log)
    _nav(_get(auth_client, log), "unavailable")
    fake_reader.reader.assert_not_called()


def test_i14_other_organization_project(auth_client, log_factory, project, fake_reader):
    log = log_factory()
    other = Organization.objects.create(name="Secret other organization")
    Project.no_workspace_objects.filter(id=project.id).update(organization=other)
    fake_reader(log)
    response = _get(auth_client, log)
    _nav(response, "unavailable")
    assert project.name not in response.content.decode()
    fake_reader.reader.assert_not_called()


def _workspace(user, *, default=False):
    return Workspace.no_workspace_objects.create(
        name=str(uuid4()),
        organization=user.organization,
        created_by=user,
        is_default=default,
        is_active=True,
    )


def _another_default_workspace(user, workspace, monkeypatch, auth_client):
    # The DB forbids two simultaneous defaults. Model an in-flight request that
    # holds the old default snapshot while another workspace becomes default.
    # Both project authorization and the log manager still run their real Qs.
    client_module = inspect.getmodule(type(auth_client))

    Workspace.no_workspace_objects.filter(id=workspace.id).update(is_default=False)
    other = _workspace(user, default=True)
    original_initial = client_module._initial_with_workspace

    def initial(view, request, *args, **kwargs):
        result = original_initial(view, request, *args, **kwargs)
        request.workspace.is_default = True
        return result

    monkeypatch.setattr(client_module, "_initial_with_workspace", initial)
    return other


def test_i15_nondefault_workspace_cannot_read_other_workspace(
    auth_client, log_factory, user, project, fake_reader
):
    log = log_factory()
    active, other = _workspace(user), _workspace(user)
    APICallLog.no_workspace_objects.filter(pk=log.pk).update(workspace=active)
    Project.no_workspace_objects.filter(id=project.id).update(workspace=other)
    auth_client.set_workspace(active)
    fake_reader(log)
    _nav(_get(auth_client, log), "unavailable")
    fake_reader.reader.assert_not_called()


@pytest.mark.parametrize(
    ("project_workspace", "expected"),
    [("null", "ready"), ("another_default", "unavailable")],
    ids=["i16", "i17"],
)
def test_default_workspace_compatibility(
    auth_client,
    log_factory,
    user,
    workspace,
    project,
    fake_reader,
    project_workspace,
    expected,
    monkeypatch,
):
    """A project with no workspace belongs to the default workspace the
    caller is in. A project in the workspace that is the default now is read
    only by a request in that workspace, as the trace view that navigation
    opens reads the request's own workspace."""
    log = log_factory()
    # A null log workspace avoids contradicting the explicit consistency fence.
    APICallLog.no_workspace_objects.filter(pk=log.pk).update(workspace=None)
    target = (
        None
        if project_workspace == "null"
        else _another_default_workspace(user, workspace, monkeypatch, auth_client)
    )
    Project.no_workspace_objects.filter(id=project.id).update(workspace=target)
    fake_reader(log)
    _nav(_get(auth_client, log), expected)
    if expected != "ready":
        fake_reader.reader.assert_not_called()


def test_i18_log_project_workspace_consistency(
    auth_client, log_factory, user, workspace, project, fake_reader, monkeypatch
):
    log = log_factory()
    # The log is in the workspace that is the default now, which the request
    # still reads as a default; its recorded project is in the request's
    # workspace.
    APICallLog.no_workspace_objects.filter(pk=log.pk).update(
        workspace=_another_default_workspace(user, workspace, monkeypatch, auth_client)
    )
    fake_reader(log)
    _nav(_get(auth_client, log), "invalid_reference")
    fake_reader.reader.assert_not_called()


def test_i20_forged_other_org_log(auth_client, log_factory, fake_reader):
    log = log_factory()
    other = Organization.objects.create(name="Other log owner")
    APICallLog.no_workspace_objects.filter(pk=log.pk).update(
        organization=other, workspace=None
    )
    fake_reader(log)
    assert _get(auth_client, log).status_code == 400
    fake_reader.reader.assert_not_called()


def test_i21_ce_early_return(auth_client, monkeypatch):
    monkeypatch.setattr("model_hub.views.separate_evals.APICallLog", None)
    resolver = Mock(side_effect=AssertionError("CE must not resolve"))
    monkeypatch.setattr(
        "model_hub.views.separate_evals.resolve_eval_log_source_navigation", resolver
    )
    response = _get(auth_client, SimpleNamespace(log_id=uuid4()))
    assert response.status_code == 200
    assert response.json()["result"] == []
    resolver.assert_not_called()


def test_i22_outage_preserves_eval(auth_client, log_factory, fake_reader):
    log = log_factory()
    reader = fake_reader(log)
    reader.side_effect = TraceDetailReadUnavailable("clickhouse_query_failed")
    response = _get(auth_client, log)
    assert _nav(response, "temporarily_unavailable")["retryable"] is True
    assert response.json()["result"]["output"] == json.loads(log.config)["output"]


@pytest.mark.parametrize(
    "output",
    [
        {"output": 0.75, "reason": "numeric"},
        {"output": False, "reason": "boolean"},
        {"output": "A", "reason": "categorical"},
        {"error": "stored failure"},
        {"output": [{"name": "score", "value": 1}, {"name": "safe", "value": True}]},
    ],
)
def test_i23_outputs_are_unchanged(auth_client, log_factory, fake_reader, output):
    log = log_factory(extra={"output": output})
    fake_reader(log)
    before = _get(auth_client, log, None).json()["result"]
    after = _get(auth_client, log).json()["result"]
    for key in ("output", "values", "required_keys", "evaluation_id"):
        assert json.dumps(before[key]) == json.dumps(after[key])


def test_i24_resolution_and_retry_create_no_rows(auth_client, log_factory, fake_reader):
    log = log_factory()
    fake_reader(log)
    models = (APICallLog, Feedback, Score)
    before = [model.no_workspace_objects.count() for model in models]
    _nav(_get(auth_client, log))
    _nav(_get(auth_client, log))
    assert [model.no_workspace_objects.count() for model in models] == before


def test_i27_session_target_does_not_read(auth_client, log_factory, fake_reader):
    log = log_factory(
        extra={
            "target_type": "session",
            "session_id": str(uuid4()),
            "trace_id": None,
            "span_id": None,
        }
    )
    fake_reader(log)
    _nav(_get(auth_client, log), "unsupported_target")
    fake_reader.reader.assert_not_called()


def test_view_guard_preserves_evaluation(auth_client, log_factory, monkeypatch):
    log = log_factory()
    monkeypatch.setattr(
        "model_hub.views.separate_evals.resolve_eval_log_source_navigation",
        Mock(side_effect=RuntimeError("unexpected resolver regression")),
    )
    response = _get(auth_client, log)
    _nav(response, "temporarily_unavailable")
    assert response.json()["result"]["output"] == json.loads(log.config)["output"]
