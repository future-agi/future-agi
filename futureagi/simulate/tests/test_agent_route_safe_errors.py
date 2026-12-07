"""
Unexpected failures on the agent definition read routes and the agent version
routes return a fixed 500 body and log only the exception class and code
locations. Expected errors (validation, not found, refusals) keep their own
responses.

Routes:
- GET  /simulate/agent-definitions/
- GET  /simulate/agent-definitions/{id}/
- GET  /simulate/agent-definitions/{id}/versions/
- POST /simulate/agent-definitions/{id}/versions/create/
- GET  /simulate/agent-definitions/{id}/versions/{id}/
- POST /simulate/agent-definitions/{id}/versions/{id}/activate/
- POST /simulate/agent-definitions/{id}/versions/{id}/restore/
"""

from unittest.mock import patch

import pytest
import requests
from django.db import DatabaseError, IntegrityError
from pydantic import BaseModel, ValidationError
from rest_framework import status
from structlog.contextvars import clear_contextvars, get_contextvars, merge_contextvars
from structlog.testing import capture_logs

from simulate.models import AgentDefinition, AgentVersion
from simulate.views import agent_definition as agent_definition_views
from simulate.views import agent_version as agent_version_views
from tracer.services.observability_switch import ObservabilityProjectError

STORED_KEY = "synthetic-stored-key-5f1c"
STORED_URL = "wss://agent.example.test/synthetic-socket-5f1c"
STORED_HEADER = "Bearer synthetic-header-5f1c"
ERROR_SENTINEL = "synthetic-error-detail-5f1c"
BODY_SENTINEL = "synthetic-request-body-5f1c"
SENTINELS = (STORED_KEY, STORED_URL, STORED_HEADER, ERROR_SENTINEL, BODY_SENTINEL)

LOG_EVENT = "agent_route_unexpected_error"
LOG_KEYS = {"event", "log_level", "operation", "error_type", "exception_traceback"}
REQUEST_ID = "00000000-0000-4000-8000-000000005f1c"


@pytest.fixture
def request_logging_client(settings, auth_client, monkeypatch):
    # Match production order; the faster test settings omit both middlewares.
    middleware = list(settings.MIDDLEWARE)
    auth_index = middleware.index(
        "django.contrib.auth.middleware.AuthenticationMiddleware"
    )
    middleware[auth_index + 1 : auth_index + 1] = [
        "tfc.telemetry.middleware.OTelContextMiddleware",
        "tfc.logging.middleware.CallbackRequestMiddleware",
    ]
    settings.MIDDLEWARE = middleware
    # The inner logger otherwise generates a different ID from the outer one.
    # Defaults survive the client's per-request workspace credentials refresh.
    monkeypatch.setitem(auth_client.defaults, "HTTP_X_REQUEST_ID", REQUEST_ID)
    clear_contextvars()
    try:
        yield auth_client
    finally:
        clear_contextvars()


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Route Error Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="Before",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition):
    return agent_definition.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


@pytest.fixture
def stored_secrets_agent(agent_definition):
    AgentDefinition.objects.filter(pk=agent_definition.pk).update(
        api_key=STORED_KEY,
        websocket_url=STORED_URL,
        websocket_headers={"Authorization": STORED_HEADER},
    )
    agent_definition.refresh_from_db()
    return agent_definition


def _versions_url(agent_id, suffix=""):
    return f"/simulate/agent-definitions/{agent_id}/versions/{suffix}"


def _version_url(agent_id, version_id, suffix=""):
    return f"/simulate/agent-definitions/{agent_id}/versions/{version_id}/{suffix}"


def _row(agent):
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    return (
        stored.description,
        stored.api_key,
        stored.websocket_url,
        stored.websocket_headers,
        stored.updated_at,
    )


def _version_count(agent):
    return AgentVersion.no_workspace_objects.filter(agent_definition=agent).count()


def _assert_no_sentinel(text):
    for sentinel in SENTINELS:
        assert sentinel not in text


def _assert_fixed_error(response, status_code, message, code, error_type):
    assert response.status_code == status_code
    assert response.json() == {
        "status": False,
        "code": code,
        "type": error_type,
        "detail": message,
        "message": message,
        "error": message,
        "result": message,
    }
    _assert_no_sentinel(response.content.decode())


def _assert_fixed_server_error(response, message):
    _assert_fixed_error(response, 500, message, "server_error", "server_error")


def _assert_class_only_log(logs, operation, error_type, context, response):
    entries = [entry for entry in logs if entry.get("event") == LOG_EVENT]
    assert len(entries) == 1
    entry = entries[0]
    assert set(entry) == LOG_KEYS | set(context)
    assert context["request_id"] == REQUEST_ID
    assert entry["request_id"] == context["request_id"] == response["X-Request-ID"]
    for key, value in context.items():
        assert entry[key] == value
    assert entry["log_level"] == "error"
    assert entry["operation"] == operation
    assert entry["error_type"] == error_type
    trace = entry["exception_traceback"]
    assert trace and trace[0]["error_type"] == error_type
    for link in trace:
        assert set(link) == {"error_type", "frames", "chained_by"}
        for frame in link["frames"]:
            assert set(frame) == {"file", "function", "line"}
    _assert_no_sentinel(repr(logs))


def _database_error():
    return DatabaseError(f"could not serialize access: {ERROR_SENTINEL} {STORED_KEY}")


def _integrity_error():
    return IntegrityError(
        f"constraint failed: {STORED_KEY} {STORED_URL} {STORED_HEADER} "
        f"{ERROR_SENTINEL}"
    )


def _provider_error():
    return requests.exceptions.ConnectionError(
        f"{STORED_URL}?key={STORED_KEY} failed: {ERROR_SENTINEL}"
    )


def _value_error():
    return ValueError(f"decryption configuration: {ERROR_SENTINEL} {STORED_KEY}")


class DecryptionValueError(ValueError):
    pass


def _value_error_subclass():
    return DecryptionValueError(f"decrypt failed: {ERROR_SENTINEL} {STORED_KEY}")


def _pydantic_error():
    class Payload(BaseModel):
        count: int

    try:
        Payload.model_validate({"count": ERROR_SENTINEL})
    except ValidationError as error:
        assert isinstance(error, ValueError)
        return error
    raise AssertionError("Expected a pydantic validation failure")


ERRORS = [
    pytest.param(_database_error, "DatabaseError", id="database"),
    pytest.param(_integrity_error, "IntegrityError", id="integrity"),
    pytest.param(_provider_error, "ConnectionError", id="provider"),
    pytest.param(_value_error, "ValueError", id="value-error"),
    pytest.param(_value_error_subclass, "DecryptionValueError", id="value-subclass"),
    pytest.param(_pydantic_error, "ValidationError", id="pydantic"),
]


def _list_agents(client, agent, version):
    return client.get("/simulate/agent-definitions/")


def _get_agent(client, agent, version):
    return client.get(f"/simulate/agent-definitions/{agent.id}/")


def _list_versions(client, agent, version):
    return client.get(_versions_url(agent.id))


def _create_version(client, agent, version):
    return client.post(
        _versions_url(agent.id, "create/"),
        {"description": "After", "commit_message": BODY_SENTINEL},
        format="json",
    )


def _get_version(client, agent, version):
    return client.get(_version_url(agent.id, version.id))


def _activate_version(client, agent, version):
    return client.post(
        _version_url(agent.id, version.id, "activate/"), {}, format="json"
    )


def _restore_version(client, agent, version):
    return client.post(
        _version_url(agent.id, version.id, "restore/"), {}, format="json"
    )


# Each route with the call inside its handler that the failure is injected into.
ROUTES = [
    pytest.param(
        "list_agents",
        "Failed to retrieve agent definitions",
        _list_agents,
        lambda error: patch.object(
            agent_definition_views, "environment_refs", side_effect=error
        ),
        id="list-agents",
    ),
    pytest.param(
        "get_agent",
        "Failed to retrieve agent definition",
        _get_agent,
        lambda error: patch.object(
            agent_definition_views, "agent_must_pass_summary", side_effect=error
        ),
        id="get-agent",
    ),
    pytest.param(
        "list_agent_versions",
        "Failed to retrieve agent versions",
        _list_versions,
        lambda error: patch.object(
            AgentDefinition, "get_version_history", side_effect=error
        ),
        id="list-versions",
    ),
    pytest.param(
        "create_agent_version",
        "Failed to create agent version",
        _create_version,
        lambda error: patch.object(AgentDefinition, "save", side_effect=error),
        id="create-version",
    ),
    pytest.param(
        "get_agent_version",
        "Failed to retrieve agent version",
        _get_version,
        lambda error: patch.object(
            agent_version_views, "version_list_context", side_effect=error
        ),
        id="get-version",
    ),
    pytest.param(
        "activate_agent_version",
        "Failed to activate agent version",
        _activate_version,
        lambda error: patch.object(AgentVersion, "activate", side_effect=error),
        id="activate-version",
    ),
    pytest.param(
        "restore_agent_version",
        "Failed to restore agent version",
        _restore_version,
        lambda error: patch.object(
            AgentVersion, "restore_from_snapshot", side_effect=error
        ),
        id="restore-version",
    ),
]


@pytest.mark.integration
@pytest.mark.api
class TestUnexpectedFailures:
    @pytest.mark.parametrize("make_error,error_type", ERRORS)
    @pytest.mark.parametrize("operation,message,call,inject", ROUTES)
    def test_returns_fixed_body_and_logs_class_only(
        self,
        request_logging_client,
        agent_definition,
        agent_version,
        operation,
        message,
        call,
        inject,
        make_error,
        error_type,
    ):
        versions = _version_count(agent_definition)
        context = {}

        def capture_context(logger, method_name, event_dict):
            if event_dict.get("event") == LOG_EVENT:
                context.update(get_contextvars())
            return merge_contextvars(logger, method_name, event_dict)

        # Capture context at emission, before response middleware changes it.
        # The create request carries BODY_SENTINEL in a valid free-text field.
        # These checks cover responses/structlog, not global tracing or Sentry.
        with (
            inject(make_error()) as injected,
            capture_logs(processors=[capture_context]) as logs,
        ):
            response = call(request_logging_client, agent_definition, agent_version)

        assert injected.called
        _assert_fixed_server_error(response, message)
        _assert_class_only_log(logs, operation, error_type, context, response)
        assert _version_count(agent_definition) == versions
        stored = AgentDefinition.no_workspace_objects.get(pk=agent_definition.pk)
        assert stored.description == "Before"


@pytest.mark.integration
@pytest.mark.api
class TestCreateVersionDescription:
    def test_null_description_is_refused_before_any_write(
        self, auth_client, stored_secrets_agent, agent_version
    ):
        before = _row(stored_secrets_agent)
        versions = _version_count(stored_secrets_agent)

        with (
            patch.object(AgentDefinition, "save", autospec=True) as save,
            capture_logs() as logs,
        ):
            response = auth_client.post(
                _versions_url(stored_secrets_agent.id, "create/"),
                {"description": None, "commit_message": BODY_SENTINEL},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "description" in response.json().get("details", {})
        _assert_no_sentinel(response.content.decode())
        _assert_no_sentinel(repr(logs))
        save.assert_not_called()
        assert _row(stored_secrets_agent) == before
        assert _version_count(stored_secrets_agent) == versions

    def test_blank_description_is_saved(
        self, auth_client, agent_definition, agent_version
    ):
        response = auth_client.post(
            _versions_url(agent_definition.id, "create/"),
            {"description": "", "commit_message": "change"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        stored = AgentDefinition.no_workspace_objects.get(pk=agent_definition.pk)
        assert stored.description == ""

    def test_omitted_description_keeps_the_stored_one(
        self, auth_client, agent_definition, agent_version
    ):
        response = auth_client.post(
            _versions_url(agent_definition.id, "create/"),
            {"commit_message": "change"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        stored = AgentDefinition.no_workspace_objects.get(pk=agent_definition.pk)
        assert stored.description == "Before"


@pytest.mark.integration
@pytest.mark.api
class TestEditDescription:
    def test_null_description_is_refused_before_any_write(
        self, auth_client, stored_secrets_agent, agent_version
    ):
        before = _row(stored_secrets_agent)
        versions = _version_count(stored_secrets_agent)

        with (
            patch.object(AgentDefinition, "save", autospec=True) as save,
            capture_logs() as logs,
        ):
            response = auth_client.put(
                f"/simulate/agent-definitions/{stored_secrets_agent.pk}/edit/",
                {"description": None, "api_key": BODY_SENTINEL},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "description" in response.json().get("details", {})
        _assert_no_sentinel(response.content.decode())
        _assert_no_sentinel(repr(logs))
        save.assert_not_called()
        assert _row(stored_secrets_agent) == before
        assert _version_count(stored_secrets_agent) == versions


@pytest.mark.integration
@pytest.mark.api
class TestExpectedErrorsKeepTheirResponses:
    def test_project_failure_keeps_its_message(
        self, auth_client, agent_definition, agent_version
    ):
        with (
            patch.object(
                agent_version_views,
                "set_agent_observability",
                side_effect=ObservabilityProjectError(ERROR_SENTINEL),
            ),
            capture_logs() as logs,
        ):
            response = _create_version(auth_client, agent_definition, agent_version)

        _assert_fixed_server_error(
            response,
            "Failed to create agent version: "
            "observability project could not be created",
        )
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    def test_unknown_agent_is_404_on_each_version_route(
        self, auth_client, agent_definition, agent_version
    ):
        missing = AgentDefinition(id="00000000-0000-4000-8000-000000000000")
        for call in (
            _list_versions,
            _create_version,
            _get_version,
            _activate_version,
            _restore_version,
        ):
            with capture_logs() as logs:
                response = call(auth_client, missing, agent_version)
            _assert_fixed_error(
                response, 404, "Agent definition not found", "not_found", "not_found"
            )
            _assert_no_sentinel(repr(logs))
            assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    def test_unknown_agent_is_404_on_detail(self, auth_client, agent_definition):
        missing = AgentDefinition(id="00000000-0000-4000-8000-000000000000")
        with capture_logs() as logs:
            response = _get_agent(auth_client, missing, None)
        _assert_fixed_error(
            response, 404, "Agent definition not found", "not_found", "not_found"
        )
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    def test_restore_without_snapshot_stays_a_400(
        self, auth_client, agent_definition, agent_version
    ):
        AgentVersion.no_workspace_objects.filter(pk=agent_version.pk).update(
            configuration_snapshot={}
        )
        with capture_logs() as logs:
            response = _restore_version(auth_client, agent_definition, agent_version)
        _assert_fixed_error(
            response,
            400,
            "No configuration snapshot available",
            "invalid",
            "validation_error",
        )
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    @pytest.mark.parametrize(
        "call", [_get_version, _activate_version, _restore_version]
    )
    def test_unknown_version_keeps_fixed_404(self, auth_client, agent_definition, call):
        missing = AgentVersion(id="00000000-0000-4000-8000-000000000000")
        with capture_logs() as logs:
            response = call(auth_client, agent_definition, missing)
        _assert_fixed_error(
            response, 404, "Agent version not found", "not_found", "not_found"
        )
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    @pytest.mark.parametrize(
        "message",
        [
            "No configuration snapshot available",
            "Only a checked version can be restored while a production version is active.",
        ],
    )
    def test_expected_restore_exception_keeps_fixed_400(
        self, auth_client, agent_definition, agent_version, message
    ):
        # Import at test time so the regression module still collects on base.
        from simulate.models.agent_version import AgentVersionRestoreError

        with (
            patch.object(
                AgentVersion,
                "restore_from_snapshot",
                side_effect=AgentVersionRestoreError(message),
            ) as restore,
            capture_logs() as logs,
        ):
            response = _restore_version(auth_client, agent_definition, agent_version)
        restore.assert_called_once()
        _assert_fixed_error(response, 400, message, "invalid", "validation_error")
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]

    def test_unchecked_restore_with_active_version_keeps_fixed_400(
        self, auth_client, stored_secrets_agent, agent_version
    ):
        from simulate.models.harness_versioning import HarnessAgentVersionRuntime

        agent = stored_secrets_agent
        unchecked = AgentVersion.no_workspace_objects.create(
            agent_definition=agent,
            organization_id=agent.organization_id,
            workspace_id=agent.workspace_id,
            version_number=agent_version.version_number + 1,
            status=AgentVersion.StatusChoices.DRAFT,
            description="Unchecked version",
            configuration_snapshot={
                **agent_version.configuration_snapshot,
                "description": BODY_SENTINEL,
            },
        )
        # A local archive runtime reaches the real guard without provider calls.
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=unchecked,
            agent_definition=agent,
            organization_id=agent.organization_id,
            workspace_id=agent.workspace_id,
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            source={"object_key": "archives/synthetic.tar.gz", "sha256": "b" * 64},
            hash="b" * 64,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
            trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        )
        definitions = AgentDefinition.no_workspace_objects.filter(pk=agent.pk)
        versions = AgentVersion.no_workspace_objects.filter(
            agent_definition=agent
        ).order_by("pk")
        runtimes = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition=agent
        ).order_by("pk")
        before_agent = definitions.values().get()
        before_versions = list(versions.values())
        before_runtimes = list(runtimes.values())
        assert agent_version.status == AgentVersion.StatusChoices.ACTIVE

        with capture_logs() as logs:
            response = _restore_version(auth_client, agent, unchecked)

        _assert_fixed_error(
            response,
            400,
            "Only a checked version can be restored while a production version is active.",
            "invalid",
            "validation_error",
        )
        _assert_no_sentinel(repr(logs))
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]
        assert definitions.values().get() == before_agent
        assert list(versions.values()) == before_versions
        assert list(runtimes.values()) == before_runtimes

    def test_missing_snapshot_raises_expected_restore_type(self, agent_version):
        from simulate.models.agent_version import AgentVersionRestoreError

        AgentVersion.no_workspace_objects.filter(pk=agent_version.pk).update(
            configuration_snapshot={}
        )
        with pytest.raises(AgentVersionRestoreError) as raised:
            agent_version.restore_from_snapshot()
        assert str(raised.value) == "No configuration snapshot available"

    @pytest.mark.parametrize(
        "call,expected",
        [
            pytest.param(_list_agents, status.HTTP_200_OK, id="list-agents"),
            pytest.param(_get_agent, status.HTTP_200_OK, id="get-agent"),
            pytest.param(_list_versions, status.HTTP_200_OK, id="list-versions"),
            pytest.param(_create_version, status.HTTP_201_CREATED, id="create"),
            pytest.param(_get_version, status.HTTP_200_OK, id="get-version"),
            pytest.param(_activate_version, status.HTTP_200_OK, id="activate"),
            pytest.param(_restore_version, status.HTTP_200_OK, id="restore"),
        ],
    )
    def test_successful_routes_are_unchanged(
        self, auth_client, agent_definition, agent_version, call, expected
    ):
        with capture_logs() as logs:
            response = call(auth_client, agent_definition, agent_version)
        assert response.status_code == expected
        assert not [entry for entry in logs if entry.get("event") == LOG_EVENT]
