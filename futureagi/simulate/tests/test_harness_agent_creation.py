"""Agent-first environment creation: the environment's own agent and first version."""

import copy
import json
import logging
import re
import threading
import uuid
from contextlib import ExitStack
from datetime import timedelta
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import urllib3
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentCredentials,
    HostedHarnessConversation,
    HostedHarnessJob,
    HostedHarnessSecret,
    Scenarios,
    TestExecution,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.agent_setup import AgentVersionSetup
from simulate.models.run_test import RunTest
from simulate.serializers.harness_job import (
    CREDENTIAL_VALUE_MAX_CHARS,
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
)
from simulate.services import harness_agent_versions as service
from simulate.services.harness_agent_versions import (
    CreationCheck,
    CredentialSet,
    SubmittedCredentials,
    agent_version_secret_ref,
    align_repo_agent_type,
    create_agent_version,
    ensure_environment_agent,
    submitted_credentials,
)
from simulate.services.harness_credential_probes import LIVEKIT_URL_REFUSED_MESSAGE
from simulate.services.harness_credentials import AGENT_VERSION_FILE_KEY
from simulate.services.harness_held_builds import HOLD_STAGE
from simulate.services.harness_provider import (
    _environment_agent_maker,
    _unowned_named_version_refusal,
    _unstored_agent_refusal,
    serialize_job,
)
from simulate.services.harness_versioning import run_warnings
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import PlatformSecretResolver
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_connected_versions import _connect
from simulate.tests.test_harness_provider import _v1_payload
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.telemetry.middleware import _mask_sensitive

pytestmark = pytest.mark.django_db

URL = "/simulate/api/harness-jobs/"
PREFLIGHT_URL = "/simulate/api/harness-jobs/preflight/"
VALUES = {"OPENAI_API_KEY": "val-openai-1", "DB_URL": "val-db-1"}
SECRETS = (
    "val-openai-1",
    "val-openai-2",
    "val-db-1",
    "val-vapi-1",
    "val-vapi-2",
    "val-lk-key",
    "val-lk-secret",
    "val-adc",
    "val-vault",
)
_DEFAULT = object()
# Marks where a statement locked an agent's row among the lock names taken.
AGENT_ROW = "agent-row"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"


@pytest.fixture
def gates():
    """Everything create checks besides credentials is stubbed: egress, telephony,
    usage, the source scan, the live probe and the workflow start."""
    with ExitStack() as stack:

        def on(target, **kwargs):
            return stack.enter_context(patch(target, **kwargs))

        on("simulate.services.harness_provider._validate_known_hosted_egress")
        on(
            "simulate.services.harness_agent_changes.validate_github_source",
            return_value=None,
        )
        on("simulate.services.harness_provider._validate_phone_connectivity")
        on(
            "simulate.services.hosted_harness_gateway.platform_dialer_status",
            return_value={"available": True, "missing": []},
        )
        on("simulate.services.harness_usage.require_harness_run_usage")
        on("simulate.services.harness_usage.require_harness_source_call_usage")
        yield SimpleNamespace(
            start=on("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
            scan=on(
                "simulate.services.harness_provider._preflight_source_connectors",
                return_value=([], [], 3),
            ),
            probe=on(
                "simulate.services.harness_provider._preflight_credential_probe",
                return_value=[],
            ),
        )


@pytest.fixture
def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


def _body(
    connector="auto",
    *,
    config=None,
    values=None,
    refs=None,
    mode=None,
    source=_DEFAULT,
    metadata=None,
):
    payload = _v1_payload(scenario_count=2)
    payload["agent"] = {
        "connector": connector,
        "config": dict(config or {}),
        "secret_refs": copy.deepcopy(refs or {}),
    }
    if mode:
        payload["agent"]["mode"] = mode
    if source is None:
        payload.pop("source")
    elif source is not _DEFAULT:
        payload["source"] = source
    if values is not None:
        payload["credential_values"] = dict(values)
    if metadata is not None:
        payload["metadata"] = metadata
    return payload


def _vapi(assistant="asst-1", key="val-vapi-1", **config):
    return _body(
        "vapi",
        mode="connect_only",
        config={"assistant_id": assistant, **config},
        values={"VAPI_API_KEY": key},
        source=None,
    )


def _phone(number="+14155550100", prompt="You are the clinic line."):
    return _body(
        "phone",
        mode="connect_only",
        config={"phone_number": number, "target_system_prompt": prompt},
        source=None,
    )


def _livekit():
    return _body(
        "livekit",
        mode="connect_only",
        config={
            "agent_name": "lk-agent",
            "target_system_prompt": "You are LiveKit support.",
            "livekit_url": "wss://lk.example.test",
        },
        values={"LIVEKIT_API_KEY": "val-lk-key", "LIVEKIT_API_SECRET": "val-lk-secret"},
        source=None,
    )


def _post(client, workspace, body, key=None):
    return client.post(
        URL,
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=key or uuid.uuid4().hex,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _job(response):
    assert response.status_code == 202, response.content
    return HostedHarnessJob.no_workspace_objects.get(
        id=response.json()["job"]["job_id"]
    )


def _side(version_id):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=version_id
    )


def _definitions(organization):
    return AgentDefinition.no_workspace_objects.filter(organization=organization)


def _no_values(text):
    for secret_value in SECRETS:
        assert secret_value not in text


def _stored_secret(organization, name, secret_value):
    HostedHarnessSecret.objects.create(
        organization=organization, name=name, version="1", encrypted_value=secret_value
    )
    return {
        "manager": "platform-vault",
        "key": name,
        "version": "1",
        "purpose": "target_provider",
    }


class TestCreate:
    def test_a_github_agent_gets_its_own_first_version_pinned(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _body(values=VALUES)))

        version = job.agent_version
        assert version is not None
        text = json.dumps(job.payload) + job.request_digest
        _no_values(text)
        names_only = {name: agent_version_secret_ref(name) for name in sorted(VALUES)}
        assert job.payload["agent"]["secret_refs"] == names_only
        request = _body(refs=names_only)
        assert job.request_digest == canonical_digest(
            HarnessJobCreateSerializer(data=request).run_validation(request)
        )
        runtime = _side(version.id)
        assert runtime.preflight_status == "passed"
        assert runtime.trigger == "creation"
        assert runtime.agent_payload["definition_owner"] == "environment"
        assert runtime.agent_payload["requested_by_environments"] == [str(job.id)]
        assert json.loads(runtime.get_credentials())["env"] == VALUES
        assert not set(VALUES) & set(runtime.required_variable_names)
        definition = version.agent_definition
        assert definition.agent_type == "text"
        assert definition.inbound is True
        assert version.status == "active"
        metadata = job.payload["metadata"]
        assert metadata["agent_definition_owner"] == "environment"
        assert metadata["agent_definition_id"] == str(definition.id)
        assert metadata["build_agent_version_id"] == str(version.id)
        assert PlatformSecretResolver().resolve(job) == VALUES

    def test_source_environment_values_reach_secret_refs_resolver_launch_and_egress(
        self, client, user, workspace, gates, settings
    ):
        from simulate.services.hosted_harness_gateway import (
            _resolved_egress_domains,
            prepare_dispatch_payload,
        )

        settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
        settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
        body = _body(values={"GEMINI_API_KEY": "val-gemini-1"})
        body["source"]["environment_values"] = {
            "MODEL_NAME": "gemini-2.5-flash",
            "GOOGLE_GEMINI_BASE_URL": "https://proxy.example.com/v1beta",
            "GOOGLE_GENAI_USE_VERTEXAI": "false",
        }
        gates.scan.return_value = (
            [],
            ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
            5,
            [],
            [],
            [],
        )

        job = _job(_post(client, workspace, body))

        assert job.payload["agent"]["secret_refs"][
            "MODEL_NAME"
        ] == agent_version_secret_ref("MODEL_NAME")
        assert job.payload["agent"]["secret_refs"][
            "GOOGLE_GEMINI_BASE_URL"
        ] == agent_version_secret_ref("GOOGLE_GEMINI_BASE_URL")
        resolved = PlatformSecretResolver().resolve(job)
        assert resolved["MODEL_NAME"] == "gemini-2.5-flash"
        assert resolved["GOOGLE_GEMINI_BASE_URL"] == "https://proxy.example.com/v1beta"
        assert resolved["GOOGLE_GENAI_USE_VERTEXAI"] == "false"
        assert resolved["GEMINI_API_KEY"] == "val-gemini-1"

        dispatched = prepare_dispatch_payload(job.payload, resolved, job=job)
        env_names = dispatched["metadata"]["environment_value_names"]
        assert "MODEL_NAME" in env_names
        assert "GOOGLE_GEMINI_BASE_URL" in env_names
        assert "GOOGLE_GENAI_USE_VERTEXAI" in env_names

        egress = _resolved_egress_domains(
            job.payload, resolved, {}, "callback.example.test", browser_sites=[]
        )
        assert "proxy.example.com" in egress

    def test_a_replay_returns_the_job_without_reading_credentials_again(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _body(values=VALUES), key="replay"))
        blob = _side(first.agent_version_id).credential_blob
        counts = (_definitions(user.organization).count(), AgentVersion.objects.count())
        gates.probe.reset_mock()
        gates.probe.return_value = [
            {"provider": "openai", "aliases": ["OPENAI_API_KEY"], "ok": False}
        ]

        with patch.object(service, "_resolve_refs") as resolved:
            again = _post(
                client,
                workspace,
                _body(values={**VALUES, "OPENAI_API_KEY": "val-openai-2"}),
                key="replay",
            )

        assert _job(again).id == first.id
        gates.probe.assert_not_called()
        resolved.assert_not_called()
        assert counts == (
            _definitions(user.organization).count(),
            AgentVersion.objects.count(),
        )
        assert _side(first.agent_version_id).credential_blob == blob
        other = _post(client, workspace, _body(values={"OTHER": "x"}), key="replay")
        assert other.status_code == 409
        assert other.json()["error"] == "idempotency_conflict"

    def test_a_vapi_key_goes_to_the_versions_own_provider_row(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _vapi()))

        version = job.agent_version
        row = ProviderCredentials.objects.get(agent_version=version)
        assert row.get_api_key() == "val-vapi-1"
        assert row.assistant_id == "asst-1"
        assert "val-vapi-1" not in _side(version.id).get_credentials()
        assert job.payload["agent"]["secret_refs"] == {
            "VAPI_API_KEY": agent_version_secret_ref("VAPI_API_KEY")
        }
        assert PlatformSecretResolver().resolve(job) == {"VAPI_API_KEY": "val-vapi-1"}
        definition = version.agent_definition
        assert (definition.provider, definition.assistant_id) == ("vapi", "asst-1")
        assert definition.agent_type == "voice"
        assert version.configuration_snapshot["assistant_id"] == "asst-1"

    def test_a_credential_change_keeps_the_provider_prompt(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _vapi()))
        definition = job.agent_version.agent_definition
        definition.description = "The assistant's prompt."
        definition.save(update_fields=["description"])

        version = service.change_credentials(
            job, secret_values={"VAPI_API_KEY": "val-vapi-2"}, activate=False
        )

        version.refresh_from_db()
        assert version.description == ""
        assert (
            version.configuration_snapshot["description"] == "The assistant's prompt."
        )


class TestSharedProviderAgent:
    def test_environments_on_one_assistant_share_its_agent(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _vapi()))
        definition = first.agent_version.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
            description="first prompt"
        )

        same = _job(_post(client, workspace, _vapi()))
        other_key = _job(_post(client, workspace, _vapi(key="val-vapi-2")))
        other_config = _job(_post(client, workspace, _vapi(target_speaks_first=True)))

        for job in (same, other_key, other_config):
            assert job.agent_version.agent_definition_id == definition.id
        definition.refresh_from_db()
        assert definition.description == "first prompt"
        assert same.agent_version_id == first.agent_version_id
        assert other_key.agent_version_id != first.agent_version_id
        assert other_config.agent_version_id not in (
            first.agent_version_id,
            other_key.agent_version_id,
        )
        first.refresh_from_db()
        assert first.agent_version_id == same.agent_version_id
        assert _side(first.agent_version_id).agent_payload[
            "requested_by_environments"
        ] == [str(first.id), str(same.id)]

    def test_other_targets_get_other_agents(self, client, user, workspace, gates):
        base = _job(_post(client, workspace, _vapi())).agent_version.agent_definition_id
        other_workspace = Workspace.objects.create(
            name="Other", organization=user.organization, created_by=user
        )
        retell = _body(
            "retell",
            mode="connect_only",
            config={"agent_id": "asst-1"},
            values={"RETELL_API_KEY": "val-vapi-1"},
            source=None,
        )
        retell_chat = copy.deepcopy(retell)
        retell_chat["agent"]["connector"] = "retell_chat"
        jobs = [
            _job(_post(client, other_workspace, _vapi())),
            _job(_post(client, workspace, retell)),
            _job(_post(client, workspace, retell_chat)),
            _job(_post(client, workspace, _vapi(phone_number="+14155550100"))),
            _job(_post(client, workspace, _vapi(phone_number="+14155550101"))),
        ]

        definitions = [job.agent_version.agent_definition_id for job in jobs]
        assert len({base, *definitions}) == 6
        chat = AgentDefinition.no_workspace_objects.get(id=definitions[2])
        assert (chat.provider, chat.agent_type) == ("retell", "text")


@pytest.mark.django_db(transaction=True)
def test_concurrent_creates_on_one_assistant_make_one_agent(user, workspace):
    """Two creations for one assistant at once still make one agent."""
    barrier = threading.Barrier(2)
    errors = []
    check = CreationCheck(report={}, required_variable_names=[])

    def create(key):
        try:
            secret_submitted = SubmittedCredentials(
                secret_set=service.CredentialSet(),
                provider_secrets={"VAPI_API_KEY": "val-vapi-1"},
            )
            payload = HarnessJobCreateSerializer(data=_vapi()).run_validation(_vapi())
            payload.pop("credential_values")
            barrier.wait(timeout=10)
            create_hosted_job(
                user.organization,
                payload,
                idempotency_key=key,
                workspace=workspace,
                on_create=partial(
                    ensure_environment_agent, submitted=secret_submitted, check=check
                ),
            )
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            connection.close()

    with override_settings(HARNESS_VERSIONING_ENABLED=True):
        threads = [threading.Thread(target=create, args=(k,)) for k in ("c1", "c2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert not errors
    jobs = HostedHarnessJob.no_workspace_objects.filter(organization=user.organization)
    assert jobs.count() == 2
    assert len({job.agent_version.agent_definition_id for job in jobs}) == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_same_key_creates_replay_one_job(user, workspace, gates):
    """A retry while the first create still runs replays it; credentials are
    checked once."""
    barrier = threading.Barrier(2)
    responses = []

    def slow_probe(*args, **kwargs):
        threading.Event().wait(0.5)
        return []

    gates.probe.side_effect = slow_probe

    def create():
        api = APIClient()
        api.force_authenticate(user=user)
        try:
            barrier.wait(timeout=10)
            responses.append(_post(api, workspace, _vapi(), key="same"))
        finally:
            connection.close()

    with override_settings(HARNESS_VERSIONING_ENABLED=True, HARNESS_PROVIDER="hosted"):
        threads = [threading.Thread(target=create) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert [response.status_code for response in responses] == [202, 202]
    assert len({response.json()["job"]["job_id"] for response in responses}) == 1
    assert gates.probe.call_count == 1
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    assert _definitions(user.organization).count() == 1


class TestPerEnvironmentAgents:
    def test_each_phone_environment_has_its_own_agent(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _phone()))
        second = _job(_post(client, workspace, _phone()))

        assert (
            first.agent_version.agent_definition_id
            != second.agent_version.agent_definition_id
        )
        definition = first.agent_version.agent_definition
        assert definition.description == "You are the clinic line."
        assert first.agent_version.description == "You are the clinic line."
        assert definition.contact_number == "+14155550100"

    def test_a_livekit_agent_keeps_its_name_and_never_a_url_credential(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _livekit()))

        version = job.agent_version
        assert version.agent_definition.agent_type == "voice"
        row = ProviderCredentials.objects.get(agent_version=version)
        assert row.agent_name == "lk-agent"
        assert row.server_url == ""
        assert version.configuration_snapshot["livekit_agent_name"] == "lk-agent"
        runtime = _side(version.id)
        assert "LIVEKIT_URL" not in runtime.credential_names
        assert "LIVEKIT_URL" not in runtime.credential_fingerprints
        assert runtime.required_variable_names == [
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
        ]
        codes = {
            warning["code"] for warning in run_warnings._credential_warnings(runtime)
        }
        assert not codes & {"variable_missing", "provider_key_unavailable"}
        assert PlatformSecretResolver().resolve(job) == {
            "LIVEKIT_API_KEY": "val-lk-key",
            "LIVEKIT_API_SECRET": "val-lk-secret",
        }


def _aged(definition_id):
    """Set the agent's updated time far in the past and return it."""
    long_ago = timezone.now() - timedelta(days=30)
    AgentDefinition.no_workspace_objects.filter(id=definition_id).update(
        updated_at=long_ago
    )
    return long_ago


def _moved_at(definition_id):
    return AgentDefinition.no_workspace_objects.get(id=definition_id).updated_at


def _connected_customer_agent(user, workspace, *, status):
    """A voice agent connected on the Agents page, whose one version has a check
    in ``status``."""
    customer = AgentDefinition.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        agent_name="Customer",
        agent_type="voice",
        inbound=True,
        description="theirs",
        provider="vapi",
        assistant_id="asst-1",
    )
    theirs = customer.create_version(
        description="theirs", commit_message="theirs", status="active"
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=user.organization,
        agent_definition=customer,
        agent_version=theirs,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={"kind": "provider"},
        preflight_status=status,
        agent_payload={"connector": "vapi", "definition_owner": "connected"},
    )
    return customer, theirs


class TestUseOfAnAgentMovesItInTheList:
    """The Agents list orders by ``updated_at``. Reusing an agent for an
    environment, versioning it, or binding a build to it is use of it."""

    def test_the_shared_route_moves_it(self, client, user, workspace, gates):
        first = _job(_post(client, workspace, _vapi()))
        definition_id = first.agent_version.agent_definition_id
        long_ago = _aged(definition_id)

        same = _job(_post(client, workspace, _vapi()))

        assert same.agent_version.agent_definition_id == definition_id
        assert _moved_at(definition_id) > long_ago

    def test_the_requested_route_moves_it(self, client, user, workspace, gates):
        first = _job(_post(client, workspace, _vapi()))
        definition_id = first.agent_version.agent_definition_id
        long_ago = _aged(definition_id)
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(definition_id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id == definition_id
        assert _moved_at(definition_id) > long_ago

    def test_a_pinned_environment_version_moves_it(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _vapi()))
        definition_id = first.agent_version.agent_definition_id
        long_ago = _aged(definition_id)
        body = _vapi()
        body["metadata"] = {
            "agent_definition_id": str(definition_id),
            "agent_version_id": str(first.agent_version_id),
        }

        job = _job(_post(client, workspace, body))

        assert job.agent_version_id == first.agent_version_id
        assert _moved_at(definition_id) > long_ago

    def test_a_connected_agent_bound_to_an_environment_moves_it(
        self, client, user, workspace, gates
    ):
        customer, _ = _connected_customer_agent(
            user, workspace, status=HarnessAgentVersionRuntime.PreflightStatus.PASSED
        )
        long_ago = _aged(customer.id)
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(customer.id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id == customer.id
        assert _moved_at(customer.id) > long_ago

    def test_a_bind_that_is_refused_leaves_the_agent_where_it_was(
        self, client, user, workspace, gates
    ):
        customer, _ = _connected_customer_agent(
            user, workspace, status=HarnessAgentVersionRuntime.PreflightStatus.FAILED
        )
        long_ago = _aged(customer.id)
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(customer.id)}

        response = _post(client, workspace, body)

        assert response.status_code != 202
        assert _moved_at(customer.id) == long_ago

    def test_a_credential_change_moves_it(self, client, user, workspace, gates):
        job = _job(_post(client, workspace, _vapi()))
        definition_id = job.agent_version.agent_definition_id
        long_ago = _aged(definition_id)

        service.change_credentials(
            job, secret_values={"VAPI_API_KEY": "val-vapi-2"}, activate=False
        )

        assert _moved_at(definition_id) > long_ago


class TestRequestedAgent:
    def test_an_environment_owned_agent_with_the_same_key_is_bound(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _vapi()))
        definition_id = first.agent_version.agent_definition_id
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(definition_id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id == definition_id
        assert "requested_agent_definition_id" not in job.payload["metadata"]

    def test_a_customer_agent_is_bound_and_left_untouched(
        self, client, user, workspace, gates, caplog
    ):
        customer = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Customer",
            agent_type="voice",
            inbound=True,
            description="theirs",
            provider="vapi",
            assistant_id="asst-1",
        )
        theirs = customer.create_version(
            description="theirs", commit_message="theirs", status="active"
        )
        # Connected on the Agents page, which gives its version this side row.
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=user.organization,
            agent_definition=customer,
            agent_version=theirs,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            source={"kind": "provider"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            agent_payload={"connector": "vapi", "definition_owner": "connected"},
        )
        before = list(
            AgentVersion.objects.filter(agent_definition=customer).values_list(
                "id", "status"
            )
        )
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(customer.id)}

        with caplog.at_level(logging.INFO):
            job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id == customer.id
        metadata = job.payload["metadata"]
        assert metadata["agent_definition_id"] == str(customer.id)
        assert metadata["agent_definition_owner"] == "connected"
        assert "harness_environment_agent_bound" in caplog.text
        customer.refresh_from_db()
        assert (customer.description, customer.assistant_id) == ("theirs", "asst-1")
        assert before == list(
            AgentVersion.objects.filter(agent_definition=customer).values_list(
                "id", "status"
            )
        )

    def test_an_agent_never_connected_is_left_as_it_is_beside_the_environments(
        self, client, user, workspace, gates, caplog
    ):
        # Made before agents were connected, so it has no side row.
        older = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Older",
            agent_type="voice",
            inbound=True,
            description="theirs",
            provider="vapi",
            assistant_id="asst-1",
        )
        older.create_version(
            description="theirs", commit_message="theirs", status="active"
        )
        before = list(
            AgentVersion.objects.filter(agent_definition=older).values_list(
                "id", "status"
            )
        )
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(older.id)}

        with caplog.at_level(logging.INFO):
            job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id != older.id
        assert job.payload["metadata"]["agent_definition_owner"] == "environment"
        assert job.payload["metadata"]["requested_agent_definition_id"] == str(older.id)
        assert "reason=not_connected" in caplog.text
        # The key the build was given is kept, not dropped for the older agent's.
        assert "VAPI_API_KEY" in job.payload["agent"]["secret_refs"]
        assert PlatformSecretResolver().resolve(job) == {"VAPI_API_KEY": "val-vapi-1"}
        older.refresh_from_db()
        assert (older.description, older.assistant_id) == ("theirs", "asst-1")
        assert before == list(
            AgentVersion.objects.filter(agent_definition=older).values_list(
                "id", "status"
            )
        )
        assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition=older
        ).exists()

        # The next build on the assistant finds the environment's agent, whether
        # it names the older agent again or no agent at all.
        named_again = _vapi(key="val-vapi-2")
        named_again["metadata"] = {"agent_definition_id": str(older.id)}
        for again_body in (named_again, _vapi()):
            again = _job(_post(client, workspace, again_body))
            assert (
                again.agent_version.agent_definition_id
                == job.agent_version.agent_definition_id
            )
        assert (
            AgentDefinition.no_workspace_objects.filter(
                organization=user.organization, assistant_id="asst-1", deleted=False
            ).count()
            == 2
        )

    def _older(self, user, workspace, **version):
        older = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Older",
            agent_type="voice",
            inbound=True,
            description="theirs",
            provider="vapi",
            assistant_id="asst-1",
        )
        theirs = older.create_version(
            description="theirs", commit_message="theirs", status="active", **version
        )
        return older, theirs

    def test_naming_an_agent_never_connected_never_binds_the_assistants_connected_one(
        self, client, user, workspace, gates
    ):
        older, _ = self._older(user, workspace)
        connected = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Connected",
            agent_type="voice",
            inbound=True,
            description="connected",
            provider="vapi",
            assistant_id="asst-1",
        )
        mine = connected.create_version(
            description="connected", commit_message="connected", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=user.organization,
            agent_definition=connected,
            agent_version=mine,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            source={"kind": "provider"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            agent_payload={"connector": "vapi", "definition_owner": "connected"},
        )
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(older.id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id not in (older.id, connected.id)
        assert job.payload["metadata"]["agent_definition_owner"] == "environment"
        assert PlatformSecretResolver().resolve(job) == {"VAPI_API_KEY": "val-vapi-1"}
        assert list(
            AgentVersion.objects.filter(agent_definition=connected).values_list(
                "id", flat=True
            )
        ) == [mine.id]

    def test_a_version_of_an_agent_never_connected_is_refused_up_front(
        self, client, user, workspace, gates
    ):
        older, theirs = self._older(user, workspace)
        body = _vapi()
        body["metadata"] = {
            "agent_definition_id": str(older.id),
            "agent_version_id": str(theirs.id),
        }
        definitions = AgentDefinition.no_workspace_objects.count()

        checked = client.post(
            PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
        built = _post(client, workspace, body)

        assert checked.status_code == 200, checked.content
        report = checked.json()
        version_check = next(one for one in report["checks"] if one["id"] == "version")
        assert version_check["reason_code"] == "version_not_buildable"
        assert "Agents page" in version_check["fix"]
        assert report["ready_to_submit"] is False
        assert built.status_code == 409, built.content
        assert built.json()["error"] == "version_not_buildable"
        assert built.json()["reason"] == "unowned"
        assert AgentDefinition.no_workspace_objects.count() == definitions
        assert not HostedHarnessJob.no_workspace_objects.exists()
        gates.start.assert_not_called()

    def test_an_agent_never_connected_whose_version_is_saved_outside_the_workspace_is_built_beside(
        self, client, user, workspace, gates
    ):
        older, theirs = self._older(user, workspace)
        # Saved before versions carried a workspace; the agent still has a version.
        # The case where another workspace is current is pinned below.
        AgentVersion.no_workspace_objects.filter(id=theirs.id).update(workspace=None)
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(older.id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id != older.id
        assert job.payload["metadata"]["agent_definition_owner"] == "environment"

    def test_an_agent_never_connected_keeps_its_own_key_and_the_build_keeps_its(
        self, client, user, workspace, gates
    ):
        older, theirs = self._older(user, workspace)
        ProviderCredentials.objects.create(
            agent_version=theirs,
            provider_type="vapi",
            api_key="val-vapi-old",
            assistant_id="asst-1",
        )
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(older.id)}

        job = _job(_post(client, workspace, body))

        assert PlatformSecretResolver().resolve(job) == {"VAPI_API_KEY": "val-vapi-1"}
        kept = ProviderCredentials.objects.get(agent_version=theirs)
        assert kept.get_api_key() == "val-vapi-old"

    @pytest.mark.parametrize("adaptation", [None, {"mode": "run"}])
    def test_an_adaptation_of_an_agent_never_connected_is_left_to_the_adaptation(
        self, user, workspace, adaptation
    ):
        older, theirs = self._older(user, workspace)
        payload = _vapi()
        payload["metadata"] = {
            "agent_definition_id": str(older.id),
            "agent_version_id": str(theirs.id),
        }
        if adaptation:
            payload["metadata"]["adaptation"] = adaptation

        refusal = _unowned_named_version_refusal(
            user.organization.id, workspace, payload
        )

        # Adaptations are left to their own checks, as the unstored-agent refusal
        # leaves them; the ownership refusal is for plain builds only.
        if adaptation:
            assert refusal is None
        else:
            assert refusal is not None
            assert refusal.details["reason"] == "unowned"

    @pytest.mark.parametrize("named", ["not_uuid", "unknown", "deleted", "another"])
    def test_an_unreadable_version_of_an_agent_never_connected_is_not_readable(
        self, client, user, workspace, gates, named
    ):
        older, theirs = self._older(user, workspace)
        if named == "deleted":
            AgentVersion.no_workspace_objects.filter(id=theirs.id).update(deleted=True)
            version_id = str(theirs.id)
        elif named == "another":
            _, others = self._older(user, workspace)
            version_id = str(others.id)
        else:
            version_id = "not-a-uuid" if named == "not_uuid" else str(uuid.uuid4())
        body = _vapi()
        body["metadata"] = {
            "agent_definition_id": str(older.id),
            "agent_version_id": version_id,
        }

        checked = client.post(
            PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
        built = _post(client, workspace, body)

        version_check = next(
            one for one in checked.json()["checks"] if one["id"] == "version"
        )
        assert version_check["reason_code"] == "version_not_readable"
        assert "Agents page" not in version_check["fix"]
        assert built.status_code == 409, built.content
        assert built.json()["error"] == "version_not_readable"
        assert not HostedHarnessJob.no_workspace_objects.exists()

    @pytest.mark.parametrize("build", [_phone, _livekit])
    def test_a_bare_draft_of_an_agent_never_connected_is_refused_as_unchecked(
        self, client, user, workspace, gates, build
    ):
        older, theirs = self._older(user, workspace)
        body = build()
        body["metadata"] = {
            "agent_definition_id": str(older.id),
            "agent_version_id": str(theirs.id),
        }

        checked = client.post(
            PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
        built = _post(client, workspace, body)

        version_check = next(
            one for one in checked.json()["checks"] if one["id"] == "version"
        )
        assert version_check["reason_code"] == "version_not_buildable"
        assert "stored settings" in version_check["fix"]
        assert built.status_code == 409, built.content
        assert built.json()["error"] == "version_not_buildable"
        assert built.json()["reason"] == "unchecked"

    def test_an_environment_agent_also_connected_is_never_bound_for_a_named_older_one(
        self, client, user, workspace, gates
    ):
        older, _ = self._older(user, workspace)
        both = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Both",
            agent_type="voice",
            inbound=True,
            description="both",
            provider="vapi",
            assistant_id="asst-1",
        )
        made = both.create_version(
            description="made", commit_message="made", status="active"
        )
        connected = both.create_version(
            description="connected", commit_message="connected", status="active"
        )
        for version, owner in ((made, "environment"), (connected, "connected")):
            HarnessAgentVersionRuntime.no_workspace_objects.create(
                organization=user.organization,
                agent_definition=both,
                agent_version=version,
                source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
                source={"kind": "provider"},
                preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
                agent_payload={"connector": "vapi", "definition_owner": owner},
                hash=owner,
            )
        body = _vapi()
        body["metadata"] = {"agent_definition_id": str(older.id)}

        job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id not in (older.id, both.id)
        assert PlatformSecretResolver().resolve(job) == {"VAPI_API_KEY": "val-vapi-1"}

    @pytest.mark.parametrize("saved", ["no_workspace", "own_workspace"])
    def test_an_agent_never_connected_is_built_beside_whatever_workspace_is_current(
        self, user, workspace, gates, saved
    ):
        older, theirs = self._older(user, workspace)
        if saved == "no_workspace":
            AgentVersion.no_workspace_objects.filter(id=theirs.id).update(
                workspace=None
            )
        payload = _vapi()
        payload["metadata"] = {"agent_definition_id": str(older.id)}
        job = HostedHarnessJob.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest="sha256:" + "0" * 64,
            schema_version="futureagi.harness-job.v1",
            seed=0,
            scenario_count=1,
            artifact_level="full",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            payload=payload,
            state=HostedHarnessJob.State.QUEUED,
        )
        # The bind can run where another workspace is current (a worker, a
        # request for another workspace): the older agent still has a version.
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=user.organization, created_by=user
        )
        set_workspace_context(workspace=elsewhere, organization=user.organization)
        try:
            version = ensure_environment_agent(
                job,
                submitted=SubmittedCredentials(
                    secret_set=CredentialSet(env={"VAPI_API_KEY": "val-vapi-1"}),
                    provider_secrets={},
                ),
                check=CreationCheck(
                    report={"ok": True}, required_variable_names=["VAPI_API_KEY"]
                ),
            )
        finally:
            clear_workspace_context()

        assert version.agent_definition_id != older.id

    @pytest.mark.parametrize("build", [_phone, _livekit])
    def test_an_unstored_agent_is_refused_whatever_workspace_is_current(
        self, user, workspace, build
    ):
        older, _ = self._older(user, workspace)
        payload = build()
        payload["metadata"] = {"agent_definition_id": str(older.id)}
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=user.organization, created_by=user
        )
        set_workspace_context(workspace=elsewhere, organization=user.organization)
        try:
            refusal = _unstored_agent_refusal(user.organization.id, workspace, payload)
        finally:
            clear_workspace_context()

        assert refusal is not None
        assert refusal.code == "version_not_buildable"

    @pytest.mark.parametrize("case", ["other_workspace", "not_uuid", "modality"])
    def test_an_agent_that_cannot_be_bound_falls_through(
        self, client, user, workspace, gates, caplog, case
    ):
        other = Workspace.objects.create(
            name="Other", organization=user.organization, created_by=user
        )
        named = AgentDefinition.no_workspace_objects.create(
            organization=user.organization,
            workspace=other if case == "other_workspace" else workspace,
            agent_name="Named",
            agent_type="text" if case == "modality" else "voice",
            inbound=True,
            description="",
        )
        body = _vapi()
        body["metadata"] = {
            "agent_definition_id": "not-a-uuid" if case == "not_uuid" else str(named.id)
        }

        with caplog.at_level(logging.INFO):
            job = _job(_post(client, workspace, body))

        assert job.agent_version.agent_definition_id != named.id
        reason = "modality" if case == "modality" else "not_found"
        assert f"reason={reason}" in caplog.text


class TestStoredRefs:
    def test_a_staged_credential_file_lands_in_the_set(
        self, client, user, workspace, gates
    ):
        ref = _stored_secret(
            user.organization,
            "harness-google-adc-staged",
            '{"type":"service_account","k":"val-adc"}',
        )
        body = _body(values=VALUES, refs={"GOOGLE_APPLICATION_CREDENTIALS_JSON": ref})

        job = _job(_post(client, workspace, body))

        files = json.loads(_side(job.agent_version_id).get_credentials())["files"]
        assert [one["alias"] for one in files] == [
            "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        ]
        refs = job.payload["agent"]["secret_refs"]
        assert (
            refs["GOOGLE_APPLICATION_CREDENTIALS_JSON"]["key"] == AGENT_VERSION_FILE_KEY
        )
        assert HostedHarnessSecret.objects.filter(
            name="harness-google-adc-staged"
        ).exists()

    def test_an_older_clients_vault_refs_are_read_into_the_set(
        self, client, user, workspace, gates
    ):
        ref = _stored_secret(user.organization, "harness-openai-old", "val-vault")

        job = _job(_post(client, workspace, _body(refs={"OPENAI_API_KEY": ref})))

        assert PlatformSecretResolver().resolve(job) == {"OPENAI_API_KEY": "val-vault"}
        assert job.payload["agent"]["secret_refs"] == {
            "OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")
        }

    def test_a_missing_stored_secret_creates_nothing(
        self, client, user, workspace, gates
    ):
        ref = {
            "manager": "platform-vault",
            "key": "harness-gone",
            "version": "1",
            "purpose": "target_provider",
        }
        counts = (_definitions(user.organization).count(), AgentVersion.objects.count())

        response = _post(client, workspace, _body(refs={"OPENAI_API_KEY": ref}))

        assert response.status_code == 422
        assert response.json()["error"] == "credential_missing"
        assert response.json()["name"] == "OPENAI_API_KEY"
        assert not HostedHarnessJob.no_workspace_objects.exists()
        assert counts == (
            _definitions(user.organization).count(),
            AgentVersion.objects.count(),
        )


class TestRefusals:
    def test_a_failed_check_creates_nothing(self, client, user, workspace, gates):
        gates.probe.return_value = [
            {
                "provider": "vapi",
                "label": "Vapi",
                "aliases": ["VAPI_API_KEY"],
                "ok": False,
                "message": "rejected val-vapi-1",
            }
        ]

        response = _post(client, workspace, _vapi())

        assert response.status_code == 422
        body = response.json()
        assert body["error"] == "agent_preflight_failed"
        assert body["preflight_report"]["invalid"] == ["VAPI_API_KEY"]
        _no_values(json.dumps(body))
        assert not HostedHarnessJob.no_workspace_objects.exists()
        assert not _definitions(user.organization).exists()
        assert not ProviderCredentials.objects.exists()

    def test_credential_reentry_during_environment_agent_save_is_a_422(
        self, client, user, workspace, gates
    ):
        from simulate.services import agent_definition
        from simulate.services.agent_definition import CredentialsNeedReentry

        # The environment agent's identifiers are saved through the voice writer;
        # its refusal is the caller's 422, never the scheduler's 503.
        with patch.object(
            agent_definition,
            "sync_provider_credentials",
            side_effect=CredentialsNeedReentry(
                "Enter the API key again to change the provider or assistant.",
                "credential_destination_changed",
            ),
        ):
            response = _post(client, workspace, _vapi())

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "credentials_need_reentry"
        assert response.json()["message"] == (
            "Enter the API key again to change the provider or assistant."
        )
        assert not HostedHarnessJob.no_workspace_objects.exists()
        assert not _definitions(user.organization).exists()

    def test_a_failure_inside_the_creation_rolls_back_the_job(
        self, client, user, workspace, gates, caplog
    ):
        with (
            caplog.at_level(logging.WARNING),
            patch.object(
                service, "mirror_default_status", side_effect=RuntimeError("boom-msg")
            ),
        ):
            response = _post(client, workspace, _body(values=VALUES))

        assert response.status_code == 503
        assert "harness_create_failed" in caplog.text
        assert "error=RuntimeError" in caplog.text
        assert "boom-msg" not in caplog.text
        assert not HostedHarnessJob.no_workspace_objects.exists()
        assert not HostedHarnessConversation.no_workspace_objects.exists()
        assert not _definitions(user.organization).exists()
        assert not HarnessAgentVersionRuntime.no_workspace_objects.exists()

    def test_a_replay_after_the_workflow_failed_to_start_starts_it(
        self, client, user, workspace, gates
    ):
        gates.start.side_effect = RuntimeError("temporal down")
        failed = _post(client, workspace, _body(values=VALUES), key="start")
        assert failed.status_code == 503
        job = HostedHarnessJob.no_workspace_objects.get()
        assert job.agent_version_id is not None
        gates.start.side_effect = None
        gates.probe.reset_mock()

        again = _post(client, workspace, _body(values=VALUES), key="start")

        assert _job(again).id == job.id
        gates.start.assert_called()
        gates.probe.assert_not_called()
        assert HarnessAgentVersionRuntime.no_workspace_objects.count() == 1
        assert _definitions(user.organization).count() == 1

    def test_an_unclassified_source_scan_still_creates_the_agent(
        self, client, user, workspace, gates
    ):
        with patch(
            "simulate.services.harness_provider._validate_required_credential_files",
            return_value=MagicMock(),
        ):
            job = _job(_post(client, workspace, _body(values=VALUES)))

        report = _side(job.agent_version_id).preflight_report
        assert report["source_scan"] == {
            "api_keys": [],
            "detected_connectors": [],
            "optional_api_keys": [],
            "required_files": [],
            "scanned_files": 0,
        }


class TestFlagOff:
    def test_values_are_stored_as_secrets_after_the_digest(
        self, client, user, workspace, gates, settings
    ):
        settings.HARNESS_VERSIONING_ENABLED = False

        job = _job(_post(client, workspace, _body(values=VALUES), key="off"))

        refs = job.payload["agent"]["secret_refs"]
        assert set(refs) == set(VALUES)
        assert all(ref["key"].startswith("harness-") for ref in refs.values())
        assert not any(
            ref["key"].startswith("harness-agent-version:") for ref in refs.values()
        )
        assert job.agent_version_id is None
        assert "agent_definition_owner" not in job.payload["metadata"]
        assert not _definitions(user.organization).exists()
        assert not HarnessAgentVersionRuntime.no_workspace_objects.exists()
        assert PlatformSecretResolver().resolve(job) == VALUES
        stored = HostedHarnessSecret.objects.count()

        again = _post(client, workspace, _body(values=VALUES), key="off")

        assert _job(again).id == job.id
        assert HostedHarnessSecret.objects.count() == stored

    def test_source_environment_values_are_minted_when_versioning_off(
        self, client, user, workspace, gates, settings
    ):
        settings.HARNESS_VERSIONING_ENABLED = False
        body = _body(values={"GEMINI_API_KEY": "val-gemini-1"})
        body["source"]["environment_values"] = {"MODEL_NAME": "gemini-2.5-flash"}

        job = _job(_post(client, workspace, body, key="off-env"))

        refs = job.payload["agent"]["secret_refs"]
        assert set(refs) == {"GEMINI_API_KEY", "MODEL_NAME"}
        assert all(ref["key"].startswith("harness-") for ref in refs.values())
        assert not any(
            ref["key"].startswith("harness-agent-version:") for ref in refs.values()
        )
        assert PlatformSecretResolver().resolve(job) == {
            "GEMINI_API_KEY": "val-gemini-1",
            "MODEL_NAME": "gemini-2.5-flash",
        }


class TestSerializer:
    def _errors(self, body, serializer=HarnessJobCreateSerializer):
        found = serializer(data=body)
        assert not found.is_valid()
        _no_values(json.dumps(found.errors, default=str))
        return found.errors

    def test_values_stand_for_the_provider_credentials(self):
        valid = HarnessJobCreateSerializer(data=_vapi(phone_number="+14155550100"))
        assert valid.is_valid(), valid.errors

    @pytest.mark.parametrize(
        "values",
        [
            {"SIMULATOR_X": "val-db-1"},
            {"PATH": "val-db-1"},
            {"my-key": "val-db-1"},
            {"1ABC": "val-db-1"},
            {"OPENAI_API_KEY": ""},
            {"VAPI_API_KEY": 123},
            {f"NAME_{index}": "v" for index in range(101)},
            {"BIG": "x" * 60_000, **{f"B{i}": "x" * 60_000 for i in range(17)}},
        ],
    )
    def test_bad_values_are_refused_under_their_field(self, values):
        assert "credential_values" in self._errors(_body(values=values))

    @pytest.mark.parametrize("agent", [None, "vapi", ["vapi"]])
    def test_a_malformed_agent_is_a_400_not_a_500(self, agent):
        body = _body(values=VALUES)
        if agent is None:
            body.pop("agent")
        else:
            body["agent"] = agent
        assert "agent" in self._errors(body)

    def test_a_list_of_values_is_refused(self):
        body = _body()
        body["credential_values"] = ["val-db-1"]
        assert "credential_values" in self._errors(body)

    def test_other_refusals_still_hold(self):
        remote = _body(
            values=VALUES,
            source={"kind": "remote", "endpoint": "https://a.example.com"},
        )
        assert "agent" in self._errors(remote)
        overlap = _body(values=VALUES)
        overlap["source"]["environment_values"] = {"DB_URL": "plain"}
        assert self._errors(overlap)
        for name in (
            "admitted_agent_version_id",
            "agent_definition_owner",
            "build_agent_version_id",
            "requested_agent_definition_id",
        ):
            assert "metadata" in self._errors(_body(metadata={name: "x"}))

    def test_source_environment_values_fold_into_credential_values_preserving_source(
        self,
    ):
        body = _body(values={"GEMINI_API_KEY": "val-gemini-1"})
        body["source"]["environment_values"] = {
            "MODEL_NAME": "gemini-2.5-flash",
            "GOOGLE_GEMINI_BASE_URL": "https://proxy.example.com",
        }
        for serializer_cls in (HarnessJobCreateSerializer, HarnessPreflightSerializer):
            serializer = serializer_cls(data=body)
            assert serializer.is_valid(), serializer.errors
            data = serializer.validated_data
            assert data["credential_values"] == {
                "MODEL_NAME": "gemini-2.5-flash",
                "GOOGLE_GEMINI_BASE_URL": "https://proxy.example.com",
                "GEMINI_API_KEY": "val-gemini-1",
            }
            assert data["source"]["environment_values"] == {
                "MODEL_NAME": "gemini-2.5-flash",
                "GOOGLE_GEMINI_BASE_URL": "https://proxy.example.com",
            }
            assert data["agent"]["secret_refs"][
                "MODEL_NAME"
            ] == agent_version_secret_ref("MODEL_NAME")
            assert data["agent"]["secret_refs"][
                "GOOGLE_GEMINI_BASE_URL"
            ] == agent_version_secret_ref("GOOGLE_GEMINI_BASE_URL")

    def test_distinct_case_names_and_preflight_blank_handling(self):
        # Distinct-case names remain separate entries and each receives a ref.
        body = _body(values={"MODEL_NAME": "from-credentials"})
        body["source"]["environment_values"] = {"model_name": "from-env"}
        serializer = HarnessJobCreateSerializer(data=body)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["credential_values"] == {
            "model_name": "from-env",
            "MODEL_NAME": "from-credentials",
        }
        assert serializer.validated_data["agent"]["secret_refs"] == {
            "MODEL_NAME": agent_version_secret_ref("MODEL_NAME"),
            "model_name": agent_version_secret_ref("model_name"),
        }
        assert serializer.validated_data["source"]["environment_values"] == {
            "model_name": "from-env"
        }

        # On preflight, a blank credential_values entry does not clobber a non-empty
        # value in source.environment_values.
        preflight_body = _body(values={"MODEL_NAME": "", "GEMINI_API_KEY": ""})
        preflight_body["source"]["environment_values"] = {
            "MODEL_NAME": "gemini-2.5-flash"
        }
        preflight_serializer = HarnessPreflightSerializer(data=preflight_body)
        assert preflight_serializer.is_valid(), preflight_serializer.errors
        assert preflight_serializer.validated_data["credential_values"] == {
            "MODEL_NAME": "gemini-2.5-flash",
            "GEMINI_API_KEY": "",
        }

    def test_source_environment_values_rejects_simulator_prefix_and_combined_limit(
        self,
    ):
        sim_body = _body()
        sim_body["source"]["environment_values"] = {"SIMULATOR_MODEL": "override"}
        assert "source" in self._errors(sim_body)

        too_many = _body(values={f"CRED_{i}": "v" for i in range(60)})
        too_many["source"]["environment_values"] = {f"ENV_{i}": "v" for i in range(41)}
        assert "credential_values" in self._errors(too_many)

    def test_non_code_sources_and_phone_targets_do_not_fold_environment_values(self):
        import socket

        cases = [
            _body(
                source={
                    "kind": "remote",
                    "endpoint": "https://a.example.com",
                    "environment_values": {"MODEL_NAME": "gemini-2.5-flash"},
                }
            ),
            _body(
                "livekit",
                mode="connect_only",
                config={
                    "phone_number": "+14155550100",
                    "target_system_prompt": "You are the clinic line.",
                },
                source={
                    "kind": "provider",
                    "visibility": "public",
                    "environment_values": {"FOO_SETTING": "bar"},
                },
            ),
            _body(
                "auto",
                source={
                    "kind": "website",
                    "website": {
                        "url": "https://shop.example.com",
                        "authorization_attested": True,
                    },
                    "environment_values": {"MODEL_NAME": "gemini-2.5-flash"},
                },
            ),
            _body(
                "livekit",
                mode="connect_only",
                config={
                    "phone_number": "+14155550100",
                    "target_system_prompt": "You are the clinic line.",
                },
                source={
                    "kind": "github",
                    "repository": "acme/agent",
                    "visibility": "public",
                    "environment_values": {"FOO_SETTING": "bar"},
                },
            ),
        ]
        with patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ],
        ):
            for body in cases:
                serializer = HarnessJobCreateSerializer(data=body)
                assert serializer.is_valid(), serializer.errors
                assert "credential_values" not in serializer.validated_data
                assert serializer.validated_data["agent"]["secret_refs"] == {}


class TestPreflightParity:
    def _report(self, client, workspace, body):
        return client.post(
            PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
        )

    def _status(self, response, alias):
        for item in response.json()["credentials"]["requirements"]:
            if item["environment_name"] == alias:
                return item["status"]
        return None

    def test_a_typed_alias_is_configured_and_a_blank_one_is_not(
        self, client, workspace, gates
    ):
        typed = self._report(client, workspace, _vapi())
        assert typed.status_code == 200, typed.content
        assert self._status(typed, "VAPI_API_KEY") == "configured"
        response = self._report(client, workspace, _vapi(key=""))
        assert response.status_code == 200, response.content
        assert self._status(response, "VAPI_API_KEY") == "missing"

    @pytest.mark.parametrize(
        "values",
        [
            {"SIMULATOR_X": "v"},
            {"PATH": "v"},
            {"my-key": "v"},
            {f"NAME_{index}": "v" for index in range(101)},
            {"LONG": "x" * (CREDENTIAL_VALUE_MAX_CHARS + 1)},
        ],
    )
    def test_preflight_refuses_bad_values_too(self, values):
        found = HarnessPreflightSerializer(data=_body(values=values))
        assert not found.is_valid()
        assert "credential_values" in found.errors

    @pytest.mark.parametrize(
        "url",
        ["\twss://voice.example.invalid", "wss://voice.example.invalid\n"],
    )
    def test_livekit_checks_url_characters_before_lookup(self, client, workspace, url):
        body = _livekit()
        del body["agent"]["config"]["livekit_url"]
        body["credential_values"]["LIVEKIT_URL"] = url
        with (
            patch("simulate.services.harness_provider._validate_known_hosted_egress"),
            patch("tfc.utils.ssrf_guard._resolve_pinned_ip") as lookup,
            patch.object(
                urllib3.HTTPConnectionPool, "request", side_effect=AssertionError
            ) as send,
        ):
            response = self._report(client, workspace, body)

        assert response.status_code == 200, response.content
        report = response.json()
        assert report["ready_to_submit"] is False
        assert {
            item["provider"]: (item["ok"], item["message"])
            for item in report["credentials"]["probe"]
        } == {
            "livekit": (False, LIVEKIT_URL_REFUSED_MESSAGE),
            "livekit_target": (False, LIVEKIT_URL_REFUSED_MESSAGE),
        }
        lookup.assert_not_called()
        send.assert_not_called()

    def test_blank_livekit_url_uses_config_for_both_checks(self, client, workspace):
        body = _livekit()
        body["credential_values"]["LIVEKIT_URL"] = "   "
        sent = []

        def deny(pool, method, path, **kwargs):
            sent.append(f"{pool.scheme}://{kwargs['headers']['Host']}{path}")
            return urllib3.HTTPResponse(
                status=401, body=BytesIO(), preload_content=False
            )

        with (
            patch("simulate.services.harness_provider._validate_known_hosted_egress"),
            patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="8.8.8.8"),
            patch.object(urllib3.HTTPConnectionPool, "request", deny),
        ):
            response = self._report(client, workspace, body)

        assert response.status_code == 200, response.content
        assert set(sent) == {
            "https://lk.example.test/twirp/livekit.RoomService/ListRooms",
            "https://lk.example.test/twirp/livekit.RoomService/CreateRoom",
        }
        report = response.json()
        assert report["ready_to_submit"] is False
        assert {
            item["provider"]: (item["ok"], item["reason_code"])
            for item in report["credentials"]["probe"]
        } == {
            "livekit": (False, "auth_rejected"),
            "livekit_target": (False, "auth_rejected"),
        }

    def test_preflight_trims_provider_keys_before_checking_length(self):
        key = "x" * CREDENTIAL_VALUE_MAX_CHARS
        found = HarnessPreflightSerializer(data=_vapi(key=f" {key} "))

        assert found.is_valid(), list(found.errors)
        assert found.validated_data["credential_values"] == {"VAPI_API_KEY": key}

    def test_preflight_takes_the_longest_value_create_takes(self):
        values = {"LONG": "x" * CREDENTIAL_VALUE_MAX_CHARS}
        for serializer in (HarnessPreflightSerializer, HarnessJobCreateSerializer):
            found = serializer(data=_body(values=values))
            assert found.is_valid(), list(found.errors)

    def test_preflight_refuses_values_over_one_mib(self):
        values = {f"B{i}": "x" * 11_000 for i in range(100)}
        found = HarnessPreflightSerializer(data=_body(values=values))
        assert not found.is_valid()
        assert found.errors["credential_values"] == [
            "environment values may not exceed 1 MiB"
        ]

    def test_real_refs_without_values_report_as_before(self, client, workspace, gates):
        ref = {
            "manager": "platform-vault",
            "key": "harness-vapi",
            "version": "1",
            "purpose": "target_provider",
        }
        body = _vapi()
        body.pop("credential_values")
        body["agent"]["secret_refs"] = {"VAPI_API_KEY": ref}
        response = self._report(client, workspace, body)
        assert response.status_code == 200
        assert self._status(response, "VAPI_API_KEY") == "configured"

    def test_preflight_uses_gemini_base_url_and_vertex_off_from_source_environment_values(
        self, client, workspace, settings
    ):
        import socket
        from unittest.mock import Mock

        settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
        settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
        settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
        body = _body(values={"GEMINI_API_KEY": "val-gemini-1"})
        body["source"]["environment_values"] = {
            "GOOGLE_GEMINI_BASE_URL": "https://proxy.example.com",
            "GOOGLE_GENAI_USE_VERTEXAI": "false",
            "MODEL_NAME": "gemini-2.5-flash",
        }
        with (
            patch(
                "simulate.services.harness_provider._preflight_source_connectors",
                return_value=(
                    [],
                    ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                    5,
                    [],
                    [],
                    [],
                ),
            ),
            patch(
                "agentcc.services.url_safety.socket.getaddrinfo",
                return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
                ],
            ),
            patch(
                "simulate.services.harness_credential_probes._request",
                return_value=Mock(status_code=200),
            ) as provider_request,
            patch(
                "simulate.services.harness_provider._scan_required_env_spec",
                return_value=(["MODEL_NAME"], []),
            ),
        ):
            response = self._report(client, workspace, body)

        assert response.status_code == 200, response.content
        report = response.json()
        assert report["ready_to_submit"] is True
        assert report["credential_files"] == []
        assert self._status(response, "MODEL_NAME") == "configured"
        assert provider_request.called
        called_urls = [call.args[1] for call in provider_request.call_args_list]
        assert any(url.startswith("https://proxy.example.com/") for url in called_urls)
        assert all("googleapis.com" not in url for url in called_urls)
        gemini_probes = [
            item
            for item in report["credentials"]["probe"]
            if item["provider"] == "gemini"
        ]
        assert len(gemini_probes) == 1
        assert gemini_probes[0]["ok"] is True


class TestSandboxProvider:
    @pytest.fixture(autouse=True)
    def _stub_sandbox_github_head(self, monkeypatch):
        monkeypatch.setattr(
            "simulate.services.agent_versions.branch_head_of",
            lambda *_args, **_kwargs: "a" * 40,
        )

    def test_values_are_stored_for_the_sandbox_server(
        self, client, user, workspace, settings
    ):
        settings.HARNESS_PROVIDER = "sandbox"
        with (
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
                return_value={"job_id": "x"},
            ) as submit,
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.preflight",
                return_value={},
            ) as preflight,
            patch(
                "simulate.services.harness_provider._sandbox_preflight_body",
                return_value={},
            ),
        ):
            created = _post(client, workspace, _body(values=VALUES))
            checked = client.post(
                PREFLIGHT_URL,
                _body(values=VALUES),
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert created.status_code == 202
        assert checked.status_code == 200
        # Create forwards typed values in environment_values with no overlapping
        # secret_refs and stores them encrypted for saved-session reruns.
        created_payload = submit.call_args.args[0]
        assert created_payload["environment_values"] == VALUES
        assert created_payload["secret_refs"] == {}
        assert set(created_payload["environment_values"]).isdisjoint(
            created_payload["secret_refs"]
        )
        assert not HostedHarnessSecret.all_objects.filter(
            organization=user.organization
        ).exists()
        stored = HarnessEnvironmentCredentials.no_workspace_objects.get(
            harness_job_id="x"
        )
        assert stored.get_environment() == VALUES
        # A check's values were for that check only: none of them is kept.
        checked_refs = preflight.call_args.args[0]["secret_refs"]
        assert set(checked_refs) == set(VALUES)
        assert not any(
            ref["key"].startswith("harness-agent-version:")
            for ref in checked_refs.values()
        )
        checked_keys = [ref["key"] for ref in checked_refs.values()]
        assert not HostedHarnessSecret.all_objects.filter(
            name__in=checked_keys
        ).exists()

    def test_a_check_alone_stores_no_values(self, client, user, workspace, settings):
        settings.HARNESS_PROVIDER = "sandbox"
        before = HostedHarnessSecret.all_objects.filter(
            organization=user.organization
        ).count()
        with (
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.preflight",
                return_value={},
            ) as preflight,
            patch(
                "simulate.services.harness_provider._sandbox_preflight_body",
                return_value={},
            ),
        ):
            checked = client.post(
                PREFLIGHT_URL,
                _body(values=VALUES),
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert checked.status_code == 200
        # The sandbox server received refs for the submitted values...
        assert set(preflight.call_args.args[0]["secret_refs"]) == set(VALUES)
        # ...and no vault row is left once the check answered.
        assert (
            HostedHarnessSecret.all_objects.filter(
                organization=user.organization
            ).count()
            == before
        )

    def test_a_check_that_fails_part_way_keeps_no_values(
        self, client, user, workspace, settings
    ):
        from simulate.services import harness_credentials

        settings.HARNESS_PROVIDER = "sandbox"
        before = HostedHarnessSecret.all_objects.filter(
            organization=user.organization
        ).count()
        real_create = HostedHarnessSecret.objects.create
        calls = []

        def fail_on_second(**fields):
            calls.append(fields["name"])
            if len(calls) == 2:
                raise RuntimeError("storage failed part way")
            return real_create(**fields)

        with (
            patch.object(
                harness_credentials.HostedHarnessSecret.objects,
                "create",
                side_effect=fail_on_second,
            ),
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.preflight",
                return_value={},
            ),
            pytest.raises(RuntimeError),
        ):
            client.post(
                PREFLIGHT_URL,
                _body(values=VALUES),
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert len(calls) == 2
        assert (
            HostedHarnessSecret.all_objects.filter(
                organization=user.organization
            ).count()
            == before
        )

    def test_a_job_that_cannot_be_recorded_is_cancelled(
        self, client, user, workspace, settings
    ):
        settings.HARNESS_PROVIDER = "sandbox"
        with (
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
                return_value={"job_id": "unrecorded-job"},
            ),
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.cancel",
                return_value={},
            ) as cancel,
            patch(
                "simulate.services.harness_credentials.save_environment_credentials",
                side_effect=RuntimeError("record failed"),
            ),
        ):
            created = _post(client, workspace, _body(values=VALUES))

        assert created.status_code == 503
        assert b"cancelled" in created.content
        cancel.assert_called_once_with("unrecorded-job")

    def test_source_environment_values_are_minted_for_sandbox_provider(
        self, client, user, workspace, settings
    ):
        settings.HARNESS_PROVIDER = "sandbox"
        body = _body(values={"GEMINI_API_KEY": "val-gemini-1"})
        body["source"]["environment_values"] = {"MODEL_NAME": "gemini-2.5-flash"}
        with (
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.submit",
                return_value={"job_id": "sandbox-env-job"},
            ) as submit,
            patch(
                "simulate.services.harness_sandbox.HarnessSandboxClient.preflight",
                return_value={},
            ) as preflight,
            patch(
                "simulate.services.harness_provider._sandbox_preflight_body",
                return_value={},
            ),
        ):
            created = _post(client, workspace, body)
            checked = client.post(
                PREFLIGHT_URL,
                body,
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert created.status_code == 202
        assert checked.status_code == 200
        expected_env = {
            "GEMINI_API_KEY": "val-gemini-1",
            "MODEL_NAME": "gemini-2.5-flash",
        }
        created_payload = submit.call_args.args[0]
        assert created_payload["environment_values"] == expected_env
        assert created_payload["secret_refs"] == {}
        assert set(created_payload["environment_values"]).isdisjoint(
            created_payload["secret_refs"]
        )
        assert not HostedHarnessSecret.all_objects.filter(
            organization=user.organization
        ).exists()
        stored = HarnessEnvironmentCredentials.no_workspace_objects.get(
            harness_job_id="sandbox-env-job"
        )
        assert stored.get_environment() == expected_env
        checked_refs = preflight.call_args.args[0]["secret_refs"]
        assert set(checked_refs) == set(expected_env)
        assert not any(
            ref["key"].startswith("harness-agent-version:")
            for ref in checked_refs.values()
        )
        checked_keys = [ref["key"] for ref in checked_refs.values()]
        assert not HostedHarnessSecret.all_objects.filter(
            name__in=checked_keys
        ).exists()


class TestSecretHygiene:
    def test_no_value_reaches_logs_bodies_or_reprs(
        self, client, user, workspace, gates, caplog
    ):
        with caplog.at_level(logging.DEBUG):
            response = _post(client, workspace, _vapi())
            job = _job(response)
            PlatformSecretResolver().resolve(job)
        _no_values(caplog.text)
        _no_values(json.dumps(response.json()))
        _no_values(json.dumps(serialize_job(job), default=str))
        masked = _mask_sensitive({"agent": {}, "credential_values": {"A": "val-db-1"}})
        _no_values(json.dumps(masked))
        submitted = submitted_credentials(
            user.organization, {}, {"VAPI_API_KEY": "val-vapi-1", "DB_URL": "val-db-1"}
        )
        _no_values(repr(submitted))


class TestConnectedAgentCreationCheck:
    CHECKED = CreationCheck(report={"checked": True}, required_variable_names=["DB"])

    @pytest.fixture
    def maker(self, monkeypatch):
        calls = SimpleNamespace(asked=[], made=[])

        def check(*args, **_kwargs):
            calls.asked.append(args)
            return self.CHECKED

        def ensure(_job, **kwargs):
            calls.made.append(kwargs["check"])

        monkeypatch.setattr(service, "check_creation_credentials", check)
        monkeypatch.setattr(service, "ensure_environment_agent", ensure)

        def make(organization, agent_definition_id, workspace, connector="auto"):
            payload = {
                "agent": {"secret_refs": {}, "connector": connector},
                "metadata": {"agent_definition_id": agent_definition_id},
            }
            _environment_agent_maker(
                organization, payload, {}, None, None, workspace=workspace
            )(None)
            return calls

        return make

    @pytest.fixture
    def agent(self, user, workspace):
        return AgentDefinition.objects.create(
            agent_name="support",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )

    @pytest.mark.parametrize("reused", [True, False])
    def test_the_maker_tells_the_bind_whether_the_agent_was_reused(
        self, monkeypatch, user, workspace, reused
    ):
        seen = []
        monkeypatch.setattr(service, "check_creation_credentials", lambda *a, **k: None)
        monkeypatch.setattr(
            service,
            "ensure_environment_agent",
            lambda _job, **kwargs: seen.append(kwargs["agent_reused"]),
        )
        payload = {"agent": {"secret_refs": {}, "connector": "auto"}, "metadata": {}}

        _environment_agent_maker(
            user.organization,
            payload,
            {},
            None,
            None,
            workspace=workspace,
            agent_reused=reused,
        )(None)

        assert seen == [reused]

    def test_a_connected_agent_is_bound_without_a_creation_check(
        self, maker, user, agent, workspace
    ):
        _connect(agent)

        calls = maker(user.organization, str(agent.id), workspace)

        assert calls.asked == []
        assert calls.made == [CreationCheck(report={}, required_variable_names=None)]

    def test_an_agent_an_environment_made_is_checked(
        self, maker, user, agent, workspace
    ):
        version = _connect(agent)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload={**runtime.agent_payload, "definition_owner": "environment"}
        )

        calls = maker(user.organization, str(agent.id), workspace)

        assert len(calls.asked) == 1
        assert calls.made == [self.CHECKED]

    def test_another_workspaces_agent_is_checked(self, maker, user, agent):
        from accounts.models.workspace import Workspace

        _connect(agent)
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=user.organization, created_by=user
        )

        calls = maker(user.organization, str(agent.id), elsewhere)

        assert len(calls.asked) == 1
        assert calls.made == [self.CHECKED]

    def test_a_connector_the_agent_cannot_run_is_checked(
        self, maker, user, agent, workspace
    ):
        _connect(agent)

        calls = maker(user.organization, str(agent.id), workspace, connector="vapi")

        assert len(calls.asked) == 1
        assert calls.made == [self.CHECKED]

    @pytest.mark.parametrize("case", ["not_uuid", "unknown", "other_organization"])
    def test_a_creation_naming_no_agent_of_its_own_is_checked(
        self, maker, user, agent, case
    ):
        from accounts.models import Organization

        organization, agent_definition_id = {
            "not_uuid": (user.organization, "not-a-uuid"),
            "unknown": (user.organization, str(uuid.uuid4())),
            "other_organization": (
                Organization.objects.create(name="Other Org"),
                str(agent.id),
            ),
        }[case]

        calls = maker(organization, agent_definition_id, agent.workspace)

        assert len(calls.asked) == 1
        assert calls.made == [self.CHECKED]


def _drawer_build(required_env_names=None):
    body = {
        "schema_version": "futureagi.harness-job.v1",
        "scenario_count": 10,
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
        },
        "metadata": {"name": "Harbor", "authoring_key": "agent"},
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "visibility": "public",
            "ref": "main",
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "credential_values": dict(VALUES),
    }
    if required_env_names is not None:
        body["required_env_names"] = required_env_names
    return body


class TestFormRequiredNames:
    @pytest.fixture
    def made(self, monkeypatch):
        made = []
        monkeypatch.setattr(
            service,
            "check_creation_credentials",
            lambda *_a, **_k: CreationCheck(
                report={"checked": True}, required_variable_names=["DB_URL"]
            ),
        )
        monkeypatch.setattr(
            service,
            "ensure_environment_agent",
            lambda _job, **kwargs: made.append(kwargs["check"]),
        )
        return made

    def _make(self, user, workspace, form_required_names, **kwargs):
        payload = {"agent": {"secret_refs": {}, "connector": "auto"}, "metadata": {}}
        _environment_agent_maker(
            user.organization,
            payload,
            {},
            None,
            None,
            workspace=workspace,
            form_required_names=form_required_names,
            **kwargs,
        )(None)

    def test_the_forms_names_join_the_checks(self, made, user, workspace):
        self._make(user, workspace, ["Z_KEY", "DB_URL", "A_KEY"])

        assert made == [
            CreationCheck(
                report={"checked": True},
                required_variable_names=["A_KEY", "DB_URL", "Z_KEY"],
            )
        ]

    def test_the_forms_choices_are_kept_beside_the_names(self, made, user, workspace):
        self._make(
            user,
            workspace,
            ["A_KEY"],
            form_required_choices=[
                ["OPENAI_API_KEY", "AGENTCC_API_KEY"],
                ["A_KEY", "B_KEY"],
                ["ONLY_KEY"],
            ],
        )

        assert made == [
            CreationCheck(
                report={"checked": True},
                required_variable_names=["A_KEY", "DB_URL"],
                required_variable_choices=[["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
            )
        ]

    def test_a_form_required_name_drops_the_only_choice_it_covers(
        self, made, user, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            service,
            "check_creation_credentials",
            lambda *_a, **_k: CreationCheck(
                report={"checked": True},
                required_variable_names=["DB_URL"],
                required_variable_choices=[["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
            ),
        )

        self._make(user, workspace, ["OPENAI_API_KEY"])

        assert made == [
            CreationCheck(
                report={"checked": True},
                required_variable_names=["DB_URL", "OPENAI_API_KEY"],
                required_variable_choices=None,
            )
        ]

    def test_no_form_names_leave_the_check_as_it_was(self, made, user, workspace):
        self._make(user, workspace, [])

        assert made == [
            CreationCheck(report={"checked": True}, required_variable_names=["DB_URL"])
        ]

    def test_a_check_that_did_not_run_keeps_no_names(self, made, user, workspace):
        self._make(user, workspace, ["A_KEY"], agent_reused=True)

        assert made == [CreationCheck(report={}, required_variable_names=None)]

    def test_a_drawer_build_keeps_the_names_its_form_marked_required(
        self, client, user, workspace, gates
    ):
        job = _job(
            _post(
                client,
                workspace,
                _drawer_build(
                    ["FORM_ONLY_KEY", "SIMULATOR_TOKEN", "1BAD", "FORM_ONLY_KEY"]
                ),
            )
        )

        names = _side(job.agent_version_id).required_variable_names
        assert "FORM_ONLY_KEY" in names
        assert "SIMULATOR_TOKEN" not in names
        assert "1BAD" not in names
        assert names == sorted(set(names))
        assert "required_env_names" not in job.payload

    def test_a_drawer_build_with_no_form_names_adds_none(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _drawer_build()))

        names = _side(job.agent_version_id).required_variable_names
        assert names is not None
        assert "FORM_ONLY_KEY" not in names


def _from_version(job, version_id=None):
    version = job.agent_version
    return _body(
        source={"kind": "provider", "visibility": "public"},
        metadata={
            "name": "from version",
            "agent_definition_id": str(version.agent_definition_id),
            "agent_version_id": str(version_id or version.id),
        },
    )


class TestBuildFromEnvironmentVersion:
    @pytest.mark.parametrize("made", [_vapi, _phone, _livekit])
    def test_pins_the_named_version_and_takes_its_target(
        self, client, user, workspace, gates, made
    ):
        first = _job(_post(client, workspace, made()))
        definition_id = first.agent_version.agent_definition_id
        agents = _definitions(user.organization).count()
        versions = AgentVersion.objects.filter(
            agent_definition_id=definition_id
        ).count()

        job = _job(_post(client, workspace, _from_version(first)))

        side = _side(first.agent_version_id)
        stored = side.agent_payload
        agent = job.payload["agent"]
        assert job.agent_version_id == first.agent_version_id
        assert agent["connector"] == stored["connector"]
        assert agent["config"] == stored["config"]
        assert agent["secret_refs"] == {
            name: agent_version_secret_ref(name)
            for name in service.version_credential_names(side)
        }
        assert job.payload["source"]["kind"] == "provider"
        metadata = job.payload["metadata"]
        assert metadata["agent_definition_owner"] == "environment"
        assert metadata["build_agent_version_id"] == str(first.agent_version_id)
        assert _definitions(user.organization).count() == agents
        assert (
            AgentVersion.objects.filter(agent_definition_id=definition_id).count()
            == versions
        )

    def test_the_version_lends_its_provider_key(self, client, user, workspace, gates):
        first = _job(_post(client, workspace, _vapi()))

        job = _job(_post(client, workspace, _from_version(first)))

        assert job.payload["agent"]["config"]["assistant_id"] == "asst-1"
        assert job.payload["agent"]["secret_refs"] == {
            "VAPI_API_KEY": agent_version_secret_ref("VAPI_API_KEY")
        }
        _no_values(json.dumps(job.payload))

    def test_a_build_of_a_version_keeps_its_connector_whatever_the_scan_finds(
        self, client, user, workspace, gates
    ):
        # Made on ``auto``: its own admission's scan found no voice provider.
        first = _job(_post(client, workspace, _body(values={"VAPI_API_KEY": "v-1"})))
        definition = first.agent_version.agent_definition
        assert definition.agent_type == "text"
        side = _side(first.agent_version_id)
        assert "VAPI_API_KEY" in service.version_credential_names(side)
        agents = _definitions(user.organization).count()
        gates.scan.return_value = (["vapi"], [], 3)

        job = _job(_post(client, workspace, _from_version(first)))

        # The build is not settled apart from the version it builds, so the agent
        # it names is bound and no other is made.
        assert job.agent_version_id == first.agent_version_id
        assert job.payload["agent"]["connector"] == side.agent_payload["connector"]
        assert job.payload["agent"]["connector"] == "auto"
        assert _definitions(user.organization).count() == agents

    def test_a_version_of_another_agent_is_refused(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _vapi()))
        other = _job(_post(client, workspace, _vapi(assistant="asst-2")))
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(
            client, workspace, _from_version(first, other.agent_version_id)
        )

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "version_not_buildable"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_a_version_that_has_not_passed_its_check_is_refused(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _vapi()))
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=first.agent_version_id
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED)
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(client, workspace, _from_version(first))

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "version_not_ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_a_provider_source_without_a_version_is_refused(
        self, client, user, workspace, gates
    ):
        body = _body(source={"kind": "provider", "visibility": "public"})

        response = _post(client, workspace, body)

        assert response.status_code == 400, response.content


GITHUB_LOOKUP = "simulate.services.harness_agent_changes.github_repository"
PINNED = "c" * 40
AGENT_VALUES = {"OPENAI_API_KEY": "val-openai-1"}


@pytest.fixture
def reading_on(settings):
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True


def _connected_from_agents_page(user, workspace, **source):
    from simulate.services.agent_connect import connect_agent
    from simulate.services.harness_github import GitHubResponse

    with patch(
        GITHUB_LOOKUP, return_value=GitHubResponse("ok", {"id": 7, "private": False})
    ):
        return connect_agent(
            organization=user.organization,
            workspace=workspace,
            user=user,
            source={
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "commit_sha": PINNED,
                **source,
            },
            name="Harbor",
            env_values=AGENT_VALUES,
        )


def _repo(values=None, entry=None, **source):
    return _body(
        values=values,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "visibility": "public",
            **source,
        },
        metadata={"name": "Harbor", **({"agent_entry": entry} if entry else {})},
    )


def _authored_as(job, modality):
    # The contract stage the authoring writes: the modality the code was authored as.
    contract = {"kind": "contract", "data": {"modality": modality}}
    outputs = [*(job.stage_outputs or []), contract]
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        stage_outputs=outputs
    )
    job.refresh_from_db()


def _voice_provision():
    return {
        "operation": "provision",
        "name": "Suite",
        "agent_prompt": "P1",
        "modality": "voice",
        "personas": [
            {
                "scenario_key": _key(name),
                "name": name,
                "role": "customer",
                "situation": "s",
                "outcome": "o",
                "persona": {"name": name},
            }
            for name in NAMES[:2]
        ],
    }


ENTRY = "support/agent.py"
OTHER_ENTRY = "billing/agent.py"
# Asked after admission and before the creation's transaction opens.
EGRESS = "simulate.services.harness_provider._validate_known_hosted_egress"


def _check_passed(version):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)


def _make_production(version):
    """``version`` becomes its agent's production version, its check passed."""
    AgentVersion.no_workspace_objects.filter(
        agent_definition_id=version.agent_definition_id,
        status=AgentVersion.StatusChoices.ACTIVE,
    ).update(status=AgentVersion.StatusChoices.ARCHIVED)
    AgentVersion.no_workspace_objects.filter(id=version.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)


def _all_definitions(organization):
    # Removed ones too: a refused build makes none, live or not.
    return AgentDefinition._base_manager.filter(organization=organization)


def _all_versions(organization):
    return set(
        AgentVersion._base_manager.filter(
            agent_definition__organization=organization
        ).values_list("id", flat=True)
    )


@pytest.mark.usefixtures("reading_on")
class TestOneAgentPerRepository:
    def test_two_environments_on_one_repository_share_its_connected_agent(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _repo(values=VALUES)))
        gates.probe.reset_mock()
        second = _job(_post(client, workspace, _repo()))
        other_values = _job(
            _post(client, workspace, _repo(values={"OPENAI_API_KEY": "val-openai-2"}))
        )

        version = first.agent_version
        runtime = _side(version.id)
        assert runtime.trigger == "connect"
        assert runtime.agent_payload["definition_owner"] == "connected"
        assert runtime.preflight_status == "passed"
        assert version.status == "active"
        assert json.loads(runtime.get_credentials())["env"] == VALUES
        assert first.payload["metadata"]["agent_definition_owner"] == "connected"
        for job in (second, other_values):
            assert job.agent_version_id == first.agent_version_id
            assert PlatformSecretResolver().resolve(job) == VALUES
            assert job.payload["agent"]["secret_refs"] == {
                name: agent_version_secret_ref(name) for name in sorted(VALUES)
            }
        gates.probe.assert_not_called()
        assert _definitions(user.organization).count() == 1
        assert AgentVersion.objects.count() == 1
        _no_values(json.dumps(other_values.payload))

    def test_environment_created_repository_agent_does_not_require_found_check(
        self, auth_client, client, user, workspace, gates
    ):
        from simulate.services.agent_connect import found_check_required

        job = _job(_post(client, workspace, _repo(values=VALUES, commit_sha=PINNED)))
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            current_stage="reading_agent",
        )
        definition = AgentDefinition.no_workspace_objects.get(
            id=job.agent_version.agent_definition_id
        )
        assert not AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition_id=definition.id
        ).exists()
        assert definition.found_checked_at is not None
        assert not found_check_required(definition)

        headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
        detail = client.get(f"/simulate/agent-definitions/{definition.id}/", **headers)
        assert detail.status_code == 200, detail.content
        assert detail.json()["found_check"]["required"] is False

        preflight = client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/", **headers
        )
        assert preflight.status_code == 200, preflight.content
        assert preflight.json()["ok"] is True
        assert all(
            check["name"] != "found_check" for check in preflight.json()["checks"]
        )

        confirm = auth_client.post(
            f"/simulate/agent-definitions/{definition.id}/found-check/",
            {},
            format="json",
        )
        assert confirm.status_code == 200, confirm.content

        named_body = _repo(commit_sha=PINNED)
        named_body["metadata"]["agent_definition_id"] = str(definition.id)
        rebuilt = _job(_post(client, workspace, named_body))
        assert rebuilt.agent_version_id == job.agent_version_id

    @pytest.mark.parametrize("soft_deleted", [False, True])
    def test_preexisting_env_created_agent_without_found_checked_at_recovers(
        self, auth_client, client, user, workspace, gates, soft_deleted
    ):
        from simulate.services.agent_connect import found_check_required

        job = _job(_post(client, workspace, _repo(values=VALUES, commit_sha=PINNED)))
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            current_stage="reading_agent",
            deleted=soft_deleted,
        )
        definition = AgentDefinition.no_workspace_objects.get(
            id=job.agent_version.agent_definition_id
        )
        # Simulate an agent created from the Environments tab before found_checked_at
        # was stamped at creation, with the build cancelled before storing a reading.
        AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
            found_checked_at=None
        )
        definition.refresh_from_db()
        assert not AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition_id=definition.id
        ).exists()
        assert not found_check_required(definition)

        headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
        detail = client.get(f"/simulate/agent-definitions/{definition.id}/", **headers)
        assert detail.status_code == 200, detail.content
        assert detail.json()["found_check"]["required"] is False

        preflight = client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/", **headers
        )
        assert preflight.status_code == 200, preflight.content
        assert preflight.json()["ok"] is True
        assert all(
            check["name"] != "found_check" for check in preflight.json()["checks"]
        )

        # Even if a stale tab posts to found-check/, it must not 409 reading_not_finished.
        confirm = auth_client.post(
            f"/simulate/agent-definitions/{definition.id}/found-check/",
            {},
            format="json",
        )
        assert confirm.status_code == 200, confirm.content
        definition.refresh_from_db()
        assert definition.found_checked_at is not None

        named_body = _repo(commit_sha=PINNED)
        named_body["metadata"]["agent_definition_id"] = str(definition.id)
        rebuilt = _job(_post(client, workspace, named_body))
        assert rebuilt.agent_version_id == job.agent_version_id

    @pytest.mark.parametrize("mode", ["connect_only", None])
    def test_a_livekit_build_from_a_repository_keeps_a_voice_agent_of_its_own(
        self, client, user, workspace, gates, mode
    ):
        # The repository's connected agent is a text agent: a LiveKit build bound to
        # it failed scenario provisioning ("modality does not match") on every attempt.
        # The suite's LiveKit agent, with its code in a repository.
        body = _livekit()
        body["source"] = _repo()["source"]
        body["metadata"] = {"name": "Harbor"}
        if mode is None:
            body["agent"].pop("mode")

        job = _job(_post(client, workspace, body))

        definition = job.agent_version.agent_definition
        assert definition.agent_type == "voice"
        assert job.payload["metadata"]["agent_definition_owner"] == "environment"
        assert _side(job.agent_version_id).agent_payload["definition_owner"] == (
            "environment"
        )
        # Its LiveKit agent is named on its own provider row, as without a repository.
        row = ProviderCredentials.objects.get(agent_version=job.agent_version)
        assert row.agent_name == "lk-agent"

        # A later version the environment makes without a source (a key change)
        # keeps the agent's name and is not refused.
        child = create_agent_version(
            definition,
            parent=job.agent_version,
            env=job,
            trigger="credentials",
            secret_values={
                "LIVEKIT_API_KEY": "val-lk-key-2",
                "LIVEKIT_API_SECRET": "val-lk-secret-2",
            },
        )
        child_row = ProviderCredentials.objects.get(agent_version=child)
        assert child_row.agent_name == "lk-agent"

    def test_a_connector_build_of_a_connected_repository_keeps_its_own_agent(
        self, client, user, workspace, gates
    ):
        # Reuse is decided before the creation's transaction: a build through a
        # connector must not take the repository's agent (or its source) there either.
        connected = _connected_from_agents_page(user, workspace)
        body = _repo(values=VALUES)
        # No agent name, so no LiveKit agent key: only the repository could be reused.
        body["agent"] = {
            "connector": "livekit",
            "config": {
                "target_system_prompt": "You are LiveKit support.",
                "livekit_url": "wss://lk.example.test",
            },
            "secret_refs": {},
        }
        body["credential_values"] = {
            **VALUES,
            "LIVEKIT_API_KEY": "val-lk-key",
            "LIVEKIT_API_SECRET": "val-lk-secret",
        }
        gates.probe.reset_mock()

        job = _job(_post(client, workspace, body))

        assert job.agent_version_id != connected.version.id
        definition = job.agent_version.agent_definition
        assert definition.id != connected.definition.id
        assert definition.agent_type == "voice"
        assert job.payload["metadata"]["agent_definition_owner"] == "environment"
        assert "commit_sha" not in job.payload["source"]
        gates.probe.assert_called()

    def test_a_vapi_build_from_a_repository_binds_the_assistants_agent(
        self, client, user, workspace, gates
    ):
        assistant = _job(_post(client, workspace, _vapi())).agent_version
        body = _vapi()
        body["source"] = _repo()["source"]
        body["metadata"] = {"name": "Harbor"}

        job = _job(_post(client, workspace, body))

        definition = job.agent_version.agent_definition
        assert definition.id == assistant.agent_definition_id
        assert (definition.provider, definition.assistant_id) == ("vapi", "asst-1")
        assert AgentDefinition.no_workspace_objects.count() == 1

    def test_a_repository_agent_that_has_run_calls_keeps_its_type(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        definition_id = job.agent_version.agent_definition_id
        run_test = RunTest.no_workspace_objects.create(
            name="Earlier run", organization=user.organization, workspace=workspace
        )
        scenario = Scenarios.no_workspace_objects.create(
            name="Earlier",
            source="test",
            organization=user.organization,
            workspace=workspace,
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test, status="completed", agent_definition_id=definition_id
        )
        CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        _authored_as(job, "voice")
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        with pytest.raises(HostedHarnessError) as refused:
            provision_scenarios(attempt, _voice_provision())

        assert refused.value.code == "scenario_provision_failed"
        assert "is a chat agent" in refused.value.message
        assert "Connect the code as a new agent" in refused.value.message
        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == "text"

    @pytest.mark.parametrize("snapshot", [{}, {"name": "legacy"}])
    def test_alignment_types_a_version_whose_snapshot_has_no_type(
        self, client, user, workspace, gates, snapshot
    ):
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        definition_id = job.agent_version.agent_definition_id
        AgentVersion.no_workspace_objects.filter(id=job.agent_version_id).update(
            configuration_snapshot=snapshot
        )

        assert align_repo_agent_type(definition_id, "voice") is True

        version = AgentVersion.no_workspace_objects.get(id=job.agent_version_id)
        assert version.configuration_snapshot == {**snapshot, "agent_type": "voice"}
        assert (
            AgentDefinition.no_workspace_objects.get(id=definition_id).agent_type
            == "voice"
        )

    @pytest.mark.parametrize("frozen_connector", [None, "livekit"])
    def test_a_repository_agent_authored_as_voice_provisions_as_voice(
        self, client, user, workspace, gates, frozen_connector
    ):
        # The web form builds a repository with connector "auto": its connected agent
        # is made as a text agent, and voice scenarios were refused on every attempt.
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        definition_id = job.agent_version.agent_definition_id
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"
        made = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert made.agent_type == "text"
        _authored_as(job, "voice")
        if frozen_connector:
            # Freezing the authored archive writes the connector the code turned out
            # to use into the job before scenarios are provisioned.
            payload = dict(job.payload)
            payload["agent"] = {**payload["agent"], "connector": frozen_connector}
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                payload=payload
            )
            job.refresh_from_db()
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        provision_scenarios(
            attempt,
            {
                "operation": "provision",
                "name": "Suite",
                "agent_prompt": "P1",
                "modality": "voice",
                "personas": [
                    {
                        "scenario_key": _key(name),
                        "name": name,
                        "role": "customer",
                        "situation": "s",
                        "outcome": "o",
                        "persona": {"name": name},
                    }
                    for name in NAMES[:2]
                ],
            },
        )

        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == "voice"
        job.refresh_from_db()
        version = AgentVersion._base_manager.get(id=job.agent_version_id)
        assert version.configuration_snapshot["agent_type"] == "voice"
        run_test = RunTest.no_workspace_objects.get(id=job.run_test_id)
        assert run_test.agent_definition_id == definition_id

    def test_a_text_run_never_retypes_a_voice_repository_agent(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        definition_id = job.agent_version.agent_definition_id
        AgentDefinition.no_workspace_objects.filter(id=definition_id).update(
            agent_type="voice"
        )
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        with pytest.raises(HostedHarnessError) as refused:
            provision_scenarios(
                attempt,
                {
                    "operation": "provision",
                    "name": "Suite",
                    "agent_prompt": "P1",
                    "modality": "text",
                    "personas": [
                        {
                            "scenario_key": _key(name),
                            "name": name,
                            "role": "customer",
                            "situation": "s",
                            "outcome": "o",
                            "persona": {"name": name},
                        }
                        for name in NAMES[:2]
                    ],
                },
            )

        assert refused.value.code == "scenario_provision_failed"
        assert "is a voice agent" in refused.value.message
        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == "voice"

    @pytest.mark.parametrize(
        "kind", ["read_on_agents_page", "not_connected_by_a_build"]
    )
    def test_an_agents_page_agent_is_never_retyped(
        self, client, user, workspace, gates, kind
    ):
        # Only a repository agent no reading has typed follows its authored modality;
        # a read agent, or one not connected from a repository, keeps its type.
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        version_id = job.agent_version_id
        definition_id = job.agent_version.agent_definition_id
        if kind == "read_on_agents_page":
            AgentVersionSetup.no_workspace_objects.create(
                agent_version_id=version_id,
                status=AgentVersionSetup.Status.STORED,
                origin=AgentVersionSetup.Origin.READING,
            )
        else:
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version_id
            ).update(trigger=HarnessAgentVersionRuntime.Trigger.CREATION)
        _authored_as(job, "voice")
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        with pytest.raises(HostedHarnessError) as refused:
            provision_scenarios(attempt, _voice_provision())

        assert "is a chat agent" in refused.value.message
        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == "text"
        version = AgentVersion._base_manager.get(id=version_id)
        assert version.configuration_snapshot["agent_type"] == "text"

    @pytest.mark.parametrize(
        ("read_as", "modality", "made_as"),
        [("voice", "voice", "text"), ("chat", "text", "voice")],
    )
    def test_a_reading_of_the_runs_own_type_never_stops_the_retype(
        self, client, user, workspace, gates, read_as, modality, made_as
    ):
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        version_id = job.agent_version_id
        definition_id = job.agent_version.agent_definition_id
        AgentDefinition.no_workspace_objects.filter(id=definition_id).update(
            agent_type=made_as
        )
        AgentVersionSetup.no_workspace_objects.create(
            agent_version_id=version_id,
            status=AgentVersionSetup.Status.STORED,
            origin=AgentVersionSetup.Origin.READING,
            agent_type=read_as,
        )
        _authored_as(job, modality)
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        provision_scenarios(attempt, {**_voice_provision(), "modality": modality})

        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == modality
        version = AgentVersion._base_manager.get(id=version_id)
        assert version.configuration_snapshot["agent_type"] == modality

    def test_a_guest_saying_voice_never_retypes_a_text_repository_agent(
        self, client, user, workspace, gates
    ):
        # Only the authored contract decides: a build's own request naming voice
        # must not turn the repository's shared text agent into a voice one.
        job = _job(_post(client, workspace, _repo(values=VALUES)))
        definition_id = job.agent_version.agent_definition_id
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        with pytest.raises(HostedHarnessError) as refused:
            provision_scenarios(attempt, _voice_provision())

        assert refused.value.code == "scenario_provision_failed"
        assert "is a chat agent" in refused.value.message

        definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
        assert definition.agent_type == "text"

    def test_a_repository_connected_on_the_agents_page_is_reused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)

        job = _job(_post(client, workspace, _repo()))

        assert job.agent_version_id == connected.version.id
        assert job.payload["source"]["commit_sha"] == PINNED
        assert job.payload["metadata"]["agent_definition_id"] == str(
            connected.definition.id
        )
        assert PlatformSecretResolver().resolve(job) == AGENT_VALUES
        gates.probe.assert_not_called()
        assert _definitions(user.organization).count() == 1

    def test_first_build_claims_the_entry_of_an_agent_connected_without_one(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)
        assert "entry" not in _side(connected.version.id).agent_payload

        job = _job(_post(client, workspace, _repo(entry=ENTRY)))

        assert job.agent_version_id == connected.version.id
        assert _side(connected.version.id).agent_payload["entry"] == ENTRY
        assert _definitions(user.organization).count() == 1

    def test_repository_reuse_binds_an_uploaded_production_version(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        # Production is an upload of the agent's code, made after it was connected.
        upload = create_agent_version(
            connected.definition,
            parent=connected.version,
            env=None,
            source={"kind": "archive", "archive_artifact_id": str(uuid.uuid4())},
            secret_values=AGENT_VALUES,
            trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
            activate=False,
        )
        _make_production(upload)

        job = _job(_post(client, workspace, _repo(entry=ENTRY)))

        # The version admission matched, from the request as it was sent.
        assert job.agent_version_id == upload.id
        assert job.payload["source"]["kind"] == "archive"
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"
        assert _side(connected.version.id).agent_payload["entry"] == ENTRY
        assert _definitions(user.organization).count() == 1

    def test_an_admitted_source_claimed_by_another_entry_is_refused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)
        jobs = HostedHarnessJob.no_workspace_objects.count()

        def claimed_meanwhile(*args, **kwargs):
            # After admission matched the agent, another entry is recorded on it.
            again = _connected_from_agents_page(user, workspace, entry=OTHER_ENTRY)
            assert again.definition.id == connected.definition.id

        with patch(EGRESS, side_effect=claimed_meanwhile):
            response = _post(client, workspace, _repo(entry=ENTRY))

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "agent_not_found"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert _all_definitions(user.organization).count() == 1
        assert _side(connected.version.id).agent_payload["entry"] == OTHER_ENTRY

    def test_a_build_naming_no_entry_leaves_the_entry_unclaimed(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)

        first = _job(_post(client, workspace, _repo()))

        assert first.agent_version_id == connected.version.id
        # No key at all: an empty entry reads as none, yet no later entry could be
        # recorded on the row.
        assert "entry" not in _side(connected.version.id).agent_payload

        second = _job(_post(client, workspace, _repo(entry=ENTRY)))

        assert second.agent_version.agent_definition_id == connected.definition.id
        assert _side(connected.version.id).agent_payload["entry"] == ENTRY

    @staticmethod
    def _named_build_of(user, workspace, preflight_status):
        """A build naming an Agents-page agent and its version, which has
        ``preflight_status``; what the reading found is confirmed."""
        named = _connected_from_agents_page(user, workspace)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=named.version.id
        ).update(preflight_status=preflight_status)
        AgentDefinition.no_workspace_objects.filter(id=named.definition.id).update(
            found_checked_at=named.definition.created_at
        )
        body = _repo()
        body["metadata"].update(
            agent_definition_id=str(named.definition.id),
            agent_version_id=str(named.version.id),
        )
        return body

    def _refused_as_not_ready(self, client, workspace, body):
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(client, workspace, body)

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "version_not_ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_a_named_build_of_a_failed_version_is_still_refused(
        self, client, user, workspace, gates
    ):
        body = self._named_build_of(
            user, workspace, HarnessAgentVersionRuntime.PreflightStatus.FAILED
        )

        self._refused_as_not_ready(client, workspace, body)

    def test_a_named_build_of_a_pending_version_is_refused_unless_asked_to_hold(
        self, client, user, workspace, gates
    ):
        body = self._named_build_of(
            user, workspace, HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )

        self._refused_as_not_ready(client, workspace, body)
        gates.start.assert_not_called()

    def test_a_named_build_of_a_pending_version_asked_to_hold_is_held(
        self, client, user, workspace, gates
    ):
        body = self._named_build_of(
            user, workspace, HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
        body["hold_until_checked"] = True

        job = _job(_post(client, workspace, body))

        assert job.state == HostedHarnessJob.State.RECEIVED
        assert job.current_stage == HOLD_STAGE
        assert str(job.agent_version_id) == body["metadata"]["agent_version_id"]
        gates.start.assert_not_called()

    def test_an_admitted_reuse_of_a_version_still_being_checked_is_refused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        pending = HarnessAgentVersionRuntime.PreflightStatus.PENDING
        assert _side(connected.version.id).preflight_status == pending
        label = connected.version.version_name or f"v{connected.version.version_number}"
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(client, workspace, _repo())

        assert response.status_code == 409, response.content
        refused = response.json()
        assert refused["error"] == "version_not_ready"
        assert refused["message"].startswith(f"{label} is still being")
        assert "nothing was built" in refused["message"]
        assert refused["preflight_status"] == pending
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert _side(connected.version.id).preflight_status == pending
        gates.start.assert_not_called()

    def test_an_admitted_reuse_of_a_version_still_being_read_is_refused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=connected.version.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
            preflight_report={"step": "reading"},
        )
        label = connected.version.version_name or f"v{connected.version.version_number}"
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(client, workspace, _repo())

        assert response.status_code == 409, response.content
        refused = response.json()
        assert refused["error"] == "version_not_ready"
        assert refused["message"].startswith(
            f"{label} is still being read, so nothing was built."
        )
        assert refused["check_step"] == "reading"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        gates.start.assert_not_called()

    def test_an_admitted_reuse_of_a_version_another_environment_is_reading_is_refused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)
        first = _job(_post(client, workspace, _repo()))
        assert first.agent_version_id == connected.version.id
        metadata = {
            **first.payload["metadata"],
            "design_review": {
                "status": "reading",
                "agent_version_id": str(connected.version.id),
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            name="Support read",
            state=HostedHarnessJob.State.RECEIVED,
            current_stage="understanding_agent",
            payload={**first.payload, "metadata": metadata},
        )
        label = connected.version.version_name or f"v{connected.version.version_number}"
        jobs = HostedHarnessJob.no_workspace_objects.count()
        started = gates.start.call_count

        response = _post(client, workspace, _repo())

        assert response.status_code == 409, response.content
        refused = response.json()
        assert refused["error"] == "version_not_ready"
        assert refused["message"].startswith(
            f'{label} is still being read for the environment "Support read"'
        )
        assert refused["reading_environment"] == {
            "id": str(first.id),
            "name": "Support read",
        }
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert gates.start.call_count == started

    def test_an_admitted_reuse_of_a_failed_version_is_refused(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        failed = HarnessAgentVersionRuntime.PreflightStatus.FAILED
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=connected.version.id
        ).update(preflight_status=failed)
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _post(client, workspace, _repo())

        assert response.status_code == 409, response.content
        refused = response.json()
        assert refused["error"] == "version_not_ready"
        assert "failed its check" in refused["message"]
        assert refused["preflight_status"] == failed
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        gates.start.assert_not_called()

    def test_a_build_makes_the_agent_the_agents_page_then_finds(
        self, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _repo(values=VALUES, entry="agent.py")))

        again = _connected_from_agents_page(user, workspace, entry="agent.py")

        assert again.created is False
        assert again.definition.id == job.agent_version.agent_definition_id

    def test_a_build_on_the_default_branch_naming_no_entry_is_the_agents_page_agent(
        self, client, user, workspace, gates
    ):
        body = _repo(values=VALUES)
        del body["source"]["ref"]
        with patch(
            "simulate.services.agent_connect._default_branch", return_value="main"
        ):
            job = _job(_post(client, workspace, body))
            again = _connected_from_agents_page(user, workspace, entry="agent.py")

        assert again.created is False
        assert again.definition.id == job.agent_version.agent_definition_id
        assert _definitions(user.organization).count() == 1

    @pytest.mark.parametrize(
        ("base_entry", "other"),
        [
            (None, {"subfolder": "billing"}),
            ("support/agent.py", {"entry": "billing/agent.py"}),
            (None, {"ref": "dev"}),
        ],
        ids=["folder", "entry", "branch"],
    )
    def test_another_folder_entry_or_branch_gets_its_own_agent(
        self, client, user, workspace, gates, base_entry, other
    ):
        base = _job(_post(client, workspace, _repo(values=VALUES, entry=base_entry)))
        entry = other.pop("entry", None)

        job = _job(_post(client, workspace, _repo(values=VALUES, entry=entry, **other)))

        assert (
            job.agent_version.agent_definition_id
            != base.agent_version.agent_definition_id
        )
        assert _side(job.agent_version_id).agent_payload["definition_owner"] == (
            "connected"
        )

    def test_another_workspace_gets_its_own_agent(self, client, user, workspace, gates):
        base = _job(_post(client, workspace, _repo(values=VALUES)))
        other = Workspace.objects.create(
            name="Other", organization=user.organization, created_by=user
        )

        job = _job(_post(client, other, _repo(values=VALUES)))

        assert (
            job.agent_version.agent_definition_id
            != base.agent_version.agent_definition_id
        )

    def test_an_upload_keeps_an_agent_of_its_own(self, client, user, workspace, gates):
        upload = _body(
            values=VALUES,
            source={"kind": "archive", "archive_artifact_id": str(uuid.uuid4())},
        )

        first = _job(_post(client, workspace, upload))
        second = _job(_post(client, workspace, copy.deepcopy(upload)))

        for job in (first, second):
            runtime = _side(job.agent_version_id)
            assert runtime.agent_payload["definition_owner"] == "environment"
        assert (
            first.agent_version.agent_definition_id
            != second.agent_version.agent_definition_id
        )

    def test_a_named_agent_wins_over_the_repositorys(
        self, client, user, workspace, gates
    ):
        _connected_from_agents_page(user, workspace)
        named = _connected_from_agents_page(user, workspace, repository="acme/other")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=named.version.id
        ).update(preflight_status="passed")
        AgentDefinition.no_workspace_objects.filter(id=named.definition.id).update(
            found_checked_at=named.definition.created_at
        )
        body = _repo()
        body["metadata"]["agent_definition_id"] = str(named.definition.id)

        job = _job(_post(client, workspace, body))

        assert job.agent_version_id == named.version.id

    @staticmethod
    def _named_legacy(user, workspace, names):
        """An Agents-page agent whose version's row is legacy: names, no values."""
        named = _connected_from_agents_page(user, workspace)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=named.version.id
        ).update(
            preflight_status="legacy",
            credential_blob=None,
            credential_names=list(names),
            credential_fingerprints={},
        )
        AgentDefinition.no_workspace_objects.filter(id=named.definition.id).update(
            found_checked_at=named.definition.created_at
        )
        body = _repo()
        body["metadata"]["agent_definition_id"] = str(named.definition.id)
        return named, body

    def test_a_named_legacy_version_with_credential_names_is_refused(
        self, client, user, workspace, gates
    ):
        names = [
            "LIVEKIT_URL",
            "ANTHROPIC_API_KEY",
            "LIVEKIT_API_SECRET",
            "DEEPGRAM_API_KEY",
            "LIVEKIT_API_KEY",
        ]
        _named, body = self._named_legacy(user, workspace, names)
        jobs = HostedHarnessJob.no_workspace_objects.count()
        conversations = HostedHarnessConversation.no_workspace_objects.count()
        versions = AgentVersion.objects.count()
        agents = _definitions(user.organization).count()

        response = _post(client, workspace, body)

        assert response.status_code == 422, response.content
        refusal = response.json()
        assert refusal["error"] == "credential_missing"
        assert refusal["names"] == sorted(names)
        assert "saved before credentials" in refusal["message"]
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert HostedHarnessConversation.no_workspace_objects.count() == conversations
        assert AgentVersion.objects.count() == versions
        assert _definitions(user.organization).count() == agents

    def test_a_reused_legacy_version_with_credential_names_is_refused(
        self, client, user, workspace, gates
    ):
        names = [
            "LIVEKIT_URL",
            "ANTHROPIC_API_KEY",
            "LIVEKIT_API_SECRET",
            "DEEPGRAM_API_KEY",
            "LIVEKIT_API_KEY",
        ]
        # The repository's connected agent is found, not named: the build takes it
        # through its source, so it is reused and its production version is built.
        self._named_legacy(user, workspace, names)
        body = _repo()
        assert "agent_definition_id" not in body["metadata"]
        jobs = HostedHarnessJob.no_workspace_objects.count()
        conversations = HostedHarnessConversation.no_workspace_objects.count()
        versions = AgentVersion.objects.count()
        agents = _definitions(user.organization).count()

        response = _post(client, workspace, body)

        assert response.status_code == 422, response.content
        refusal = response.json()
        assert refusal["error"] == "credential_missing"
        assert refusal["names"] == sorted(names)
        assert "saved before credentials" in refusal["message"]
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert HostedHarnessConversation.no_workspace_objects.count() == conversations
        assert AgentVersion.objects.count() == versions
        assert _definitions(user.organization).count() == agents

    def test_a_named_legacy_version_without_credential_names_is_bound(
        self, client, user, workspace, gates
    ):
        named, body = self._named_legacy(user, workspace, [])

        job = _job(_post(client, workspace, body))

        assert job.agent_version_id == named.version.id
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"
        assert job.payload["agent"]["secret_refs"] == {}

    def test_with_readings_off_the_environment_keeps_its_own_agent(
        self, client, user, workspace, gates, settings
    ):
        settings.HARNESS_AGENT_READING_ENABLED = False

        first = _job(_post(client, workspace, _repo(values=VALUES)))
        second = _job(_post(client, workspace, _repo(values=VALUES)))

        for job in (first, second):
            assert job.payload["metadata"]["agent_definition_owner"] == "environment"
        assert (
            first.agent_version.agent_definition_id
            != second.agent_version.agent_definition_id
        )

    def test_preflight_reads_the_agents_names_as_given(
        self, client, user, workspace, gates
    ):
        _job(_post(client, workspace, _repo(values=VALUES)))
        gates.scan.return_value = (["openai"], [], 3)

        response = client.post(
            PREFLIGHT_URL,
            _repo(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200, response.content
        present = {check["id"]: check["status"] for check in response.json()["checks"]}
        assert present["credentials_present"] == "passed"

    def test_preflight_names_the_connected_agents_rejected_keys_from_its_check(
        self, client, user, workspace, gates
    ):
        connected = _connected_from_agents_page(user, workspace)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=connected.version.id
        ).update(preflight_report={"rejected": ["OPENAI_API_KEY", "VAPI_API_KEY"]})

        with patch(STORED_PROBES) as probes:
            response = client.post(
                PREFLIGHT_URL,
                _repo(values={"VAPI_API_KEY": "val-vapi-1"}),
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        probes.assert_not_called()
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["ready_to_submit"] is False
        assert body["rejected"] == ["OPENAI_API_KEY", "VAPI_API_KEY"]
        assert body["agent_definition_id"] == str(connected.definition.id)
        keys = next(
            check for check in body["checks"] if check["id"] == "connected_agent_keys"
        )
        assert keys["status"] == "failed"
        assert keys["missing"] == ["OPENAI_API_KEY", "VAPI_API_KEY"]

    def test_a_build_sending_a_live_key_is_refused_on_the_agents_dead_key(
        self, client, user, workspace, gates
    ):
        from simulate.services.harness_credential_probes import ProbeResult

        connected = _connected_from_agents_page(user, workspace)
        _check_passed(connected.version)
        jobs = HostedHarnessJob.no_workspace_objects.count()

        def dead_stored_key(values):
            if values.get("OPENAI_API_KEY") != AGENT_VALUES["OPENAI_API_KEY"]:
                return []
            return [
                ProbeResult(
                    "openai",
                    "OpenAI",
                    ("OPENAI_API_KEY",),
                    False,
                    "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
                    rejected=True,
                )
            ]

        with patch(STORED_PROBES, side_effect=dead_stored_key):
            response = _post(
                client, workspace, _repo(values={"OPENAI_API_KEY": "val-openai-live"})
            )

        assert response.status_code == 422, response.content
        body = response.json()
        assert body["error"] == "agent_preflight_failed"
        assert body["preflight_report"]["rejected"] == ["OPENAI_API_KEY"]
        assert body["agent_definition_id"] == str(connected.definition.id)
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_an_adaptation_keeps_the_version_it_adapts(self, user, workspace):
        _connected_from_agents_page(user, workspace)
        body = _repo()
        scope = (user.organization.id, workspace.id)

        reused = service.reused_agent_runtime(*scope, body)
        body["metadata"]["adaptation"] = {"agent_version_id": str(uuid.uuid4())}
        adapted = service.reused_agent_runtime(*scope, body)

        assert reused is not None
        assert adapted is None


STORED_PROBES = "simulate.services.harness_agent_versions._probe_values"


class TestPreflightRejectedNames:
    def test_every_key_a_provider_refused_is_named_once(self, client, workspace, gates):
        from simulate.services.harness_credential_probes import ProbeResult

        gates.scan.return_value = ([], ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], 3)
        gates.probe.return_value = [
            ProbeResult(
                "vapi_target",
                "Vapi assistant",
                ("VAPI_API_KEY",),
                False,
                "Vapi assistant lookup rejected VAPI_API_KEY (HTTP 401)",
                rejected=True,
            ).as_dict(),
            ProbeResult(
                "openai",
                "OpenAI",
                ("OPENAI_API_KEY",),
                False,
                "Couldn't reach OpenAI (ConnectTimeout); try again",
                retryable=True,
            ).as_dict(),
        ]

        response = client.post(
            PREFLIGHT_URL,
            _vapi(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["rejected"] == ["VAPI_API_KEY"]
        assert body["credential_files"] == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]


def _agents_page_vapi(auth_client, **overrides):
    from simulate.tests.test_agent_definition_api import _connect_vapi
    from simulate.tests.test_provider_sync import GET, VAPI, provider_answer

    with patch(GET, return_value=provider_answer(200, VAPI)):
        return _connect_vapi(auth_client, "Harbor", **overrides)


class TestOneAgentPerAssistant:
    def test_connecting_an_assistant_twice_answers_its_agent(self, auth_client, user):
        first = _agents_page_vapi(auth_client)
        again = _agents_page_vapi(auth_client, api_key="sk-vapi-other-654321")

        assert first.status_code == 201, first.content
        assert first.json()["exists"] is False
        assert again.status_code == 200, again.content
        assert again.json()["exists"] is True
        assert again.json()["agent"]["id"] == first.json()["agent"]["id"]
        assert _definitions(user.organization).count() == 1
        row = ProviderCredentials.objects.get(
            agent_version__agent_definition_id=first.json()["agent"]["id"]
        )
        assert row.get_api_key() == "sk-vapi-key-123456"

    def test_an_environment_build_binds_the_agents_page_agent(
        self, auth_client, client, user, workspace, gates
    ):
        agent_id = _agents_page_vapi(auth_client).json()["agent"]["id"]
        _check_passed(
            AgentDefinition.no_workspace_objects.get(id=agent_id).latest_version
        )

        job = _job(_post(client, workspace, _vapi()))

        assert str(job.agent_version.agent_definition_id) == agent_id
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"
        assert PlatformSecretResolver().resolve(job) == {
            "VAPI_API_KEY": "sk-vapi-key-123456"
        }
        assert _definitions(user.organization).count() == 1

    def test_the_agents_page_finds_an_environments_agent(
        self, auth_client, client, user, workspace, gates
    ):
        job = _job(_post(client, workspace, _vapi()))

        response = _agents_page_vapi(auth_client)

        assert response.status_code == 200, response.content
        assert response.json()["exists"] is True
        assert response.json()["agent"]["id"] == str(
            job.agent_version.agent_definition_id
        )
        assert _definitions(user.organization).count() == 1

    @pytest.mark.parametrize(
        "other",
        [
            {"contact_number": "+14155550100"},
            {"agent_type": "text", "provider": "retell_chat"},
        ],
        ids=["phone_number", "agent_type"],
    )
    def test_another_number_or_type_gets_its_own_agent(
        self, auth_client, client, user, workspace, gates, other
    ):
        job = _job(_post(client, workspace, _vapi()))

        response = _agents_page_vapi(auth_client, **other)

        assert response.status_code == 201, response.content
        assert response.json()["agent"]["id"] != str(
            job.agent_version.agent_definition_id
        )

    def test_another_workspaces_agent_is_not_reused(
        self, auth_client, client, user, workspace, gates
    ):
        agent_id = _agents_page_vapi(auth_client).json()["agent"]["id"]
        other = Workspace.objects.create(
            name="Other", organization=user.organization, created_by=user
        )

        job = _job(_post(client, other, _vapi()))

        assert str(job.agent_version.agent_definition_id) != agent_id

    def test_both_sides_take_one_lock(
        self, auth_client, client, user, workspace, gates
    ):
        taken = []
        recording = [True]
        real = service.advisory_xact_lock
        agents = AgentDefinition._meta.db_table

        def record(name):
            if recording[0]:
                taken.append(name)
            real(name)

        def agent_row_locks(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if (
                recording[0]
                and re.search(r"\bFOR (?:NO KEY )?UPDATE\b", sql)
                and re.search(rf'\bFROM\s+"{agents}"', sql)
                and (context["cursor"].rowcount or 0) > 0
            ):
                taken.append(AGENT_ROW)
            return result

        with patch.object(service, "advisory_xact_lock", side_effect=record):
            agent_id = _agents_page_vapi(auth_client).json()["agent"]["id"]
            page = [name for name in taken if name.startswith("harness-agent:")]
        definition = AgentDefinition.no_workspace_objects.get(id=agent_id)
        admitted = definition.active_version or definition.latest_version
        _check_passed(admitted)

        newer = []

        def production_moves(*args, **kwargs):
            # After admission matched the agent, a new version becomes production.
            recording[0] = False
            newer.append(
                create_agent_version(
                    definition,
                    parent=admitted,
                    env=None,
                    trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
                    secret_values={"VAPI_API_KEY": "sk-vapi-key-654321"},
                    activate=False,
                )
            )
            _make_production(newer[0])
            recording[0] = True

        taken.clear()
        with (
            patch.object(service, "advisory_xact_lock", side_effect=record),
            patch(EGRESS, side_effect=production_moves),
            connection.execute_wrapper(agent_row_locks),
        ):
            job = _job(_post(client, workspace, _vapi()))
        build = [name for name in taken if name.startswith("harness-agent:")]

        assert page
        assert build
        assert set(page) == set(build)
        # The assistant's lock is taken before the agent's row.
        assert AGENT_ROW in taken
        assert taken.index(build[0]) < taken.index(AGENT_ROW)
        # The version admission matched, though production moved since.
        assert newer and newer[0].id != admitted.id
        definition.refresh_from_db()
        assert definition.active_version.id == newer[0].id
        assert job.agent_version_id == admitted.id

    def test_the_build_form_finds_the_connected_agent_and_its_key_names(
        self, auth_client, user
    ):
        agent_id = _agents_page_vapi(auth_client).json()["agent"]["id"]

        found = auth_client.get(
            "/simulate/agents/connected/",
            {"connector": "vapi", "assistant_id": "asst-1"},
        )
        missing = auth_client.get(
            "/simulate/agents/connected/",
            {"connector": "vapi", "assistant_id": "asst-2"},
        )

        assert found.status_code == 200, found.content
        assert found.json()["agent_id"] == agent_id
        assert found.json()["secret_refs"] == {
            "VAPI_API_KEY": agent_version_secret_ref("VAPI_API_KEY")
        }
        assert "sk-vapi-key-123456" not in found.content.decode()
        assert missing.json()["agent_id"] is None
        assert missing.json()["secret_refs"] == {}

    def test_the_build_form_gets_no_stored_name_a_build_request_refuses(
        self, auth_client, user
    ):
        agent_id = _agents_page_vapi(auth_client).json()["agent"]["id"]
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=agent_id
        ).update(credential_names=["GIT_TOKEN", "NODE_OPTIONS", "VAPI_API_KEY"])

        found = auth_client.get(
            "/simulate/agents/connected/",
            {"connector": "vapi", "assistant_id": "asst-1"},
        )

        assert found.status_code == 200, found.content
        assert found.json()["secret_refs"] == {
            name: agent_version_secret_ref(name)
            for name in ("GIT_TOKEN", "VAPI_API_KEY")
        }


def _agents_page_livekit(auth_client, url="wss://lk.example.test"):
    return auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_type": "voice",
            "agent_name": "Front desk",
            "provider": "livekit_bridge",
            "languages": ["en"],
            "commit_message": "Connected from Agents",
            "inbound": True,
            "target_speaks_first": True,
            "description": "Greet callers.",
            "livekit_agent_name": "lk-agent",
            "livekit_url": url,
            "livekit_api_key": "lk-key-123456",
            "livekit_api_secret": "lk-secret-123456",
            "livekit_config_json": {},
            "livekit_max_concurrency": 5,
        },
        format="json",
    )


class TestOneLiveKitAgentPerNameAndUrl:
    def test_environments_on_one_livekit_agent_share_it(
        self, client, user, workspace, gates
    ):
        first = _job(_post(client, workspace, _livekit()))
        second = _job(_post(client, workspace, _livekit()))

        assert (
            first.agent_version.agent_definition_id
            == second.agent_version.agent_definition_id
        )

    def test_the_agents_page_and_builds_share_one_livekit_agent(
        self, auth_client, client, user, workspace, gates
    ):
        first = _agents_page_livekit(auth_client)
        again = _agents_page_livekit(auth_client)
        elsewhere = _agents_page_livekit(auth_client, url="wss://other.example.test")
        # The connected version is built once its check passed.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=first.json()["agent"]["id"]
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)

        job = _job(_post(client, workspace, _livekit()))

        agent_id = first.json()["agent"]["id"]
        assert first.status_code == 201, first.content
        assert again.status_code == 200, again.content
        assert again.json()["exists"] is True
        assert again.json()["agent"]["id"] == agent_id
        assert elsewhere.status_code == 201, elsewhere.content
        assert elsewhere.json()["agent"]["id"] != agent_id
        assert str(job.agent_version.agent_definition_id) == agent_id
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"

    def test_livekit_reuse_binds_under_the_key_admission_matched(
        self, auth_client, client, user, workspace, gates
    ):
        url = "wss://lk.example.test"
        connected = _agents_page_livekit(auth_client, url=url)
        assert connected.status_code == 201, connected.content
        agent_id = connected.json()["agent"]["id"]
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_definition_id=agent_id
        )
        stored = dict(runtime.agent_payload or {})
        config = dict(stored.get("config") or {})
        # A version saved before the URL was a setting of its own: its settings
        # name the agent, and the URL is read from its provider credentials row.
        config.pop("livekit_url", None)
        config["url"] = url
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload={**stored, "config": config},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        )
        assert ProviderCredentials.objects.filter(
            agent_version_id=runtime.agent_version_id,
            agent_name="lk-agent",
            server_url__in=(url, f"{url}/"),
        ).exists()
        key = service.provider_agent_key("livekit", "lk-agent", "voice", "", url)
        expected = []
        with patch.object(service, "advisory_xact_lock", side_effect=expected.append):
            service.lock_provider_identity(user.organization.id, workspace.id, key)
        taken = []
        real = service.advisory_xact_lock

        def record(name):
            taken.append(name)
            real(name)

        with patch.object(service, "advisory_xact_lock", side_effect=record):
            job = _job(_post(client, workspace, _livekit()))

        assert str(job.agent_version.agent_definition_id) == agent_id
        assert job.agent_version_id == runtime.agent_version_id
        assert job.payload["metadata"]["agent_definition_owner"] == "connected"
        # The lock the Agents page takes for this LiveKit agent.
        assert expected and expected[0] in taken

    def test_a_build_never_reuses_a_livekit_version_whose_check_is_pending(
        self, auth_client, client, user, workspace, gates
    ):
        connected = _agents_page_livekit(auth_client)
        assert connected.status_code == 201, connected.content
        agent_id = connected.json()["agent"]["id"]
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_definition_id=agent_id
        )
        assert (
            runtime.preflight_status
            == HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
        jobs = HostedHarnessJob.no_workspace_objects.count()

        refused = _post(client, workspace, _livekit())

        assert refused.status_code == 409, refused.content
        assert refused.json()["error"] == "version_not_ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        gates.start.assert_not_called()
        assert AgentVersion.objects.filter(agent_definition_id=agent_id).count() == 1

    def test_the_binder_refuses_a_livekit_version_whose_check_is_pending(
        self, auth_client, client, user, workspace, gates
    ):
        # Connected after admission found nothing to reuse: the bind itself refuses.
        connected = _agents_page_livekit(auth_client)
        agent_id = connected.json()["agent"]["id"]
        jobs = HostedHarnessJob.no_workspace_objects.count()

        with patch.object(service, "admit_reuse", return_value=None):
            refused = _post(client, workspace, _livekit())

        assert refused.status_code == 409, refused.content
        assert refused.json()["error"] == "version_not_ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        gates.start.assert_not_called()
        assert AgentVersion.objects.filter(agent_definition_id=agent_id).count() == 1

    def test_the_preflight_lists_a_livekit_version_whose_check_is_pending(
        self, auth_client, client, user, workspace, gates
    ):
        connected = _agents_page_livekit(auth_client)
        assert connected.status_code == 201, connected.content

        response = client.post(
            PREFLIGHT_URL,
            _livekit(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["ready_to_submit"] is False
        version = next(check for check in body["checks"] if check["id"] == "version")
        assert version["status"] == "failed"
        assert version["reason_code"] == "version_not_ready"
        assert "still being checked" in version["detail"]

    def test_the_binder_refuses_a_livekit_version_with_no_stored_settings(
        self, auth_client, client, user, workspace, gates
    ):
        connected = _agents_page_livekit(auth_client)
        agent_id = connected.json()["agent"]["id"]
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=agent_id
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
        # Production moves to a version saved with nothing stored to build from.
        bare = AgentDefinition.no_workspace_objects.get(id=agent_id).create_version(
            description="Greet callers.", commit_message="v2", status="active"
        )
        assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=bare.id
        ).exists()
        jobs = HostedHarnessJob.no_workspace_objects.count()

        refused = _post(client, workspace, _livekit())

        assert refused.status_code == 409, refused.content
        assert refused.json()["error"] == "version_not_buildable"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        gates.start.assert_not_called()


ADMITTED_MATCH_CHANGES = [
    "provider_agent_deleted",
    "repository_agent_deleted",
    "out_of_scope",
    "environment_made",
    "version_deleted",
    "provider_moved",
]


@pytest.mark.usefixtures("reading_on")
class TestAdmittedMatch:
    @pytest.mark.parametrize("change", ADMITTED_MATCH_CHANGES)
    def test_an_admitted_match_that_no_longer_stands_is_refused(
        self, client, user, workspace, gates, change
    ):
        from simulate.services.agent_versions import change_version
        from simulate.tests.test_agent_move_api import _hosted_vapi_agent

        if change == "repository_agent_deleted":
            connected = _connected_from_agents_page(user, workspace)
            _check_passed(connected.version)
            agent, body = connected.definition, _repo()
        else:
            agent, admitted = _hosted_vapi_agent(user.organization, workspace)
            body = _vapi("asst_v1")
        if change == "version_deleted":
            # V2 is production, and admission matches it; V1 stays.
            admitted = create_agent_version(
                agent,
                parent=admitted,
                env=None,
                trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
                secret_values={"VAPI_API_KEY": "vapi-second-key"},
                activate=False,
            )
            _make_production(admitted)
        jobs = HostedHarnessJob.no_workspace_objects.count()
        agents = _all_definitions(user.organization).count()
        versions = _all_versions(user.organization)
        made = set()

        def changed_meanwhile(*args, **kwargs):
            # After admission matched the agent, before the creation's transaction.
            if change in ("provider_agent_deleted", "repository_agent_deleted"):
                AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
                    deleted=True
                )
            elif change == "out_of_scope":
                other = Workspace.objects.create(
                    name="Other", organization=user.organization, created_by=user
                )
                AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
                    workspace=other
                )
            elif change == "environment_made":
                runtime = _side(admitted.id)
                HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    id=runtime.id
                ).update(
                    agent_payload={
                        **runtime.agent_payload,
                        "definition_owner": "environment",
                    }
                )
            elif change == "version_deleted":
                AgentVersion.no_workspace_objects.filter(id=admitted.id).update(
                    deleted=True
                )
            else:
                # Moved to another assistant, its key entered again.
                moved = change_version(
                    agent,
                    kind="move",
                    provider="vapi",
                    assistant_id="asst_v2",
                    secret_values={"VAPI_API_KEY": "vapi-moved-key"},
                )
                made.add(moved.version.id)

        with patch(EGRESS, side_effect=changed_meanwhile):
            response = _post(client, workspace, body)

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "agent_not_found"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert _all_definitions(user.organization).count() == agents
        assert _all_versions(user.organization) - versions == made

    def test_a_reuse_without_its_match_is_refused(self, user, workspace):
        from simulate.tests.test_agent_move_api import _hosted_vapi_agent

        # The job's assistant has a connected agent, which nothing here names.
        _hosted_vapi_agent(user.organization, workspace)
        payload = HarnessJobCreateSerializer(data=_vapi("asst_v1")).run_validation(
            _vapi("asst_v1")
        )
        payload.pop("credential_values")
        submitted = SubmittedCredentials(
            secret_set=service.CredentialSet(), provider_secrets={}
        )
        agents = _all_definitions(user.organization).count()
        versions = _all_versions(user.organization)

        def make(job):
            ensure_environment_agent(
                job,
                submitted=submitted,
                check=CreationCheck(report={}, required_variable_names=None),
                agent_reused=True,
            )

        with pytest.raises(HostedHarnessError) as refused:
            create_hosted_job(
                user.organization,
                payload,
                idempotency_key="reused-without-a-match",
                workspace=workspace,
                on_create=make,
            )

        assert refused.value.code == "agent_not_found"
        assert refused.value.status_code == 409
        assert _all_definitions(user.organization).count() == agents
        assert _all_versions(user.organization) == versions
        assert not HostedHarnessJob.no_workspace_objects.filter(
            idempotency_key="reused-without-a-match"
        ).exists()
