"""No backend ingest path writes spans into a hidden simulation project.

Batch ingestion and the single-span path refuse a reserved simulation project
name, whether or not the hidden project of that name exists, and store nothing
for it. The keys that send simulation spans (``ingest`` and ``platform_emit``)
cannot call the ingest API. Simulation spans reach storage only through the
collector. All data here is synthetic.
"""

import inspect
import json
import re
import uuid
from unittest.mock import Mock

import pytest
from rest_framework import status

from accounts.models.user import OrgApiKey
from simulate.models.agent_definition import AgentDefinition
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.simulation_project import (
    RESERVED_PROJECT_NAME_MESSAGE,
    ReservedProjectNameError,
    ensure_simulation_project,
    simulation_project_name,
)
from tracer.utils import trace_ingestion
from tracer.utils.create_otel_span import create_single_otel_span

pytestmark = pytest.mark.django_db

RESERVED = re.escape(RESERVED_PROJECT_NAME_MESSAGE)
WITH_HIDDEN = [False, True]
WITH_HIDDEN_IDS = ["no_hidden_project", "hidden_project_exists"]
# One routed span ingest endpoint that accepts an API key pair, used to exercise
# APIKeyAuthentication. /tracer/v1/traces is no longer routed.
API_KEY_INGEST_PATHS = ["/tracer/observation-span/create_otel_span/"]
REFUSED_KEYS = [
    ("ingest", "ingest keys cannot call the API"),
    ("platform_emit", "platform emit keys cannot call the API"),
]
# A key with no user is refused with a 401 even without the type refusal, so the
# key is also tried with an active user attached: without the type refusal that
# key would pass authentication and reach the view.
WITH_USER = [False, True]
WITH_USER_IDS = ["no_user", "user_attached"]


def _attr(key, value):
    return {"key": key, "value": {"string_value": value}}


def _hidden_project(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name=f"guard-{uuid.uuid4().hex}",
        description="Agent with a hidden simulation project",
        agent_type="text",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    hidden = ensure_simulation_project(agent)
    assert hidden.simulation_agent_id == agent.id
    assert hidden.name == simulation_project_name(agent.id)
    return hidden


def _reserved_name(organization, workspace, with_hidden):
    """A reserved name, and the hidden project that holds it if one is made."""
    if with_hidden:
        hidden = _hidden_project(organization, workspace)
        return hidden.name, hidden
    return simulation_project_name(uuid.uuid4()), None


def _assert_nothing_stored(name, hidden, trace_id, span_id):
    names = set(Project.with_simulation.filter(name=name).values_list("id", flat=True))
    assert names == ({hidden.id} if hidden else set())
    spans = ObservationSpan.all_objects.using("default")
    traces = Trace.all_objects.using("default")
    assert not spans.filter(id=span_id).exists()
    assert not traces.filter(id=trace_id).exists()
    if hidden:
        assert not spans.filter(project_id=hidden.id).exists()
        assert not traces.filter(project_id=hidden.id).exists()


def _run_batch(monkeypatch, name, organization, user, workspace, trace_id, span_id):
    """Run the real batch activity on one OTLP batch for project ``name``."""
    resource = {
        "attributes": [
            _attr("project_name", name),
            _attr("project_type", "observe"),
        ]
    }
    span = {
        "trace_id": trace_id.hex,
        "span_id": span_id,
        "name": "synthetic-span",
        "start_time_unix_nano": 1_750_000_000_000_000_000,
        "end_time_unix_nano": 1_750_000_000_001_000_000,
        "attributes": [
            _attr("fi.span.kind", "CHAIN"),
            _attr("input.value", "synthetic input"),
        ],
    }
    payload = json.dumps(
        {"resource_spans": [{"resource": resource, "scope_spans": [{"spans": [span]}]}]}
    ).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    emit = Mock()
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", emit)
    # The refusal is asserted, so a batch that never reached project
    # resolution cannot pass as "nothing stored".
    with pytest.raises(ValueError, match=RESERVED):
        inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)(
            "guard-test",
            str(organization.id),
            str(user.pk),
            str(workspace.id),
        )
    return emit


def _single_span(name):
    return {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "root",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "CHAIN", "input.value": "synthetic input"},
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": name,
        "project_type": "observe",
    }


@pytest.mark.parametrize("with_hidden", WITH_HIDDEN, ids=WITH_HIDDEN_IDS)
def test_batch_with_a_reserved_project_name_stores_nothing(
    monkeypatch, organization, user, workspace, with_hidden
):
    name, hidden = _reserved_name(organization, workspace, with_hidden)
    trace_id, span_id = uuid.uuid4(), uuid.uuid4().hex[:16]

    emit = _run_batch(
        monkeypatch, name, organization, user, workspace, trace_id, span_id
    )

    emit.assert_not_called()
    _assert_nothing_stored(name, hidden, trace_id, span_id)


@pytest.mark.parametrize("with_hidden", WITH_HIDDEN, ids=WITH_HIDDEN_IDS)
def test_single_span_with_a_reserved_project_name_is_refused(
    organization, user, workspace, with_hidden
):
    name, hidden = _reserved_name(organization, workspace, with_hidden)
    data = _single_span(name)
    trace_id, span_id = data["trace_id"], data["span_id"]

    with pytest.raises(ValueError, match=RESERVED) as raised:
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )

    assert isinstance(raised.value.__cause__, ReservedProjectNameError)
    _assert_nothing_stored(name, hidden, trace_id, span_id)


@pytest.mark.parametrize("path", API_KEY_INGEST_PATHS)
@pytest.mark.parametrize("with_user", WITH_USER, ids=WITH_USER_IDS)
@pytest.mark.parametrize(
    ("key_type", "refusal"), REFUSED_KEYS, ids=[key for key, _ in REFUSED_KEYS]
)
def test_simulation_span_keys_are_refused_by_the_ingest_api(
    api_client, organization, user, workspace, path, with_user, key_type, refusal
):
    choices = {choice for choice, _label in OrgApiKey._meta.get_field("type").choices}
    assert key_type in choices
    assert user.is_active
    extra = {"simulation_agent_id": uuid.uuid4()} if key_type == "ingest" else {}
    key = OrgApiKey.no_workspace_objects.create(
        name=f"{key_type}_key",
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user if with_user else None,
        **extra,
    )
    name = simulation_project_name(uuid.uuid4())
    data = _single_span(name)

    response = api_client.post(
        path,
        [data],
        format="json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert refusal in response.content.decode()
    _assert_nothing_stored(name, None, data["trace_id"], data["span_id"])
