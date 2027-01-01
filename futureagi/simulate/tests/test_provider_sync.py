"""Provider Sync for a Vapi or Retell agent: what is kept of the provider's
profile, the document it maps to, and how a Sync decides there is a new version."""

import copy
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services import agent_versions
from simulate.services.agent_contracts import stored_read_contract
from simulate.services.agent_reading_sandbox import PROFILE_PATH
from simulate.services.agent_setup import AgentStoreError, stored_agent
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.harness_design_review import (
    AWAITING_APPROVAL,
    begin_design_review,
    stored_review,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.provider_profile import (
    _MAX_BODY_BYTES,
    CONNECT_SDK_VERSION,
    PLATFORM_SDK_VERSION,
    _safe,
    _secret_key,
    connect_document,
    profile_bytes_for_version,
    profile_digest,
    profile_document,
    profile_for_version,
    read_profile,
)
from simulate.tasks.harness_agent_versions import (
    read_harness_agent_version_contract,
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_design_review import CONTRACT
from simulate.tests.test_harness_design_review_reading import _received
from simulate.tests.test_hosted_harness_conversation import storage  # noqa: F401

pytestmark = pytest.mark.django_db

Trigger = HarnessAgentVersionRuntime.Trigger
READ = "simulate.services.provider_profile.read_profile"
STORE = "simulate.services.agent_setup.store_agent"
GET = "simulate.services.provider_profile.requests.get"
TASKS = "simulate.tasks.harness_agent_versions"
SCHEDULE_READING = f"{TASKS}.schedule_agent_contract_reading"
SCHEDULE_DESIGN_READING = f"{TASKS}.schedule_design_reading"
PREFLIGHT = "simulate.services.harness_agent_versions._schedule_preflight"
SANDBOX = "simulate.services.agent_reading_sandbox"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
READ_CONTRACT = {**copy.deepcopy(CONTRACT), "reading_inputs": {}}
read_contract_activity = read_harness_agent_version_contract._original_func

VAPI = {
    "name": "Harbor Hotels",
    "model": {
        "provider": "openai",
        "model": "gpt-4o",
        "maxTokens": 250,
        "temperature": 0.3,
        "messages": [{"role": "system", "content": "Book rooms politely."}],
        "tools": [{"type": "function", "function": {"name": "check_rooms"}}],
    },
    "voice": {"provider": "11labs", "voiceId": "v-1"},
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="harbor",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="asst-1",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    create_agent_version(
        definition,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload={"connector": "vapi", "config": {"assistant_id": "asst-1"}},
        trigger=Trigger.CONNECT,
    )
    return definition


def _versions(definition):
    return list(
        AgentVersion.no_workspace_objects.filter(agent_definition=definition)
        .order_by("version_number")
        .values_list("version_number", flat=True)
    )


def _parent_row(definition):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version__agent_definition=definition,
        agent_version__version_number=1,
    )


def provider_answer(status, body=None, *, chunks=None, headers=None):
    response = MagicMock(status_code=status, headers=headers or {})
    response.iter_content.return_value = (
        chunks
        if chunks is not None
        else [json.dumps(body if body is not None else {}).encode()]
    )
    return response


def _sync(definition, profile):
    with patch(READ, return_value=_safe(copy.deepcopy(profile))):
        return agent_versions.sync_version(definition)


class TestSecretFilter:
    @pytest.mark.parametrize(
        "key",
        [
            "X-API-Key",
            "x-api-key",
            "apiKey",
            "api_key",
            "password",
            "secretToken",
            "accessToken",
            "authorization",
            "privateKey",
            "cookie",
            "key",
            "publicKey",
            "auth",
            "bearerToken",
            "jwt",
            "signature",
        ],
    )
    def test_a_secret_key_is_redacted(self, key):
        assert _secret_key(key)
        assert _safe("value", key) == "[redacted]"

    @pytest.mark.parametrize(
        "key", ["maxTokens", "max_tokens", "tokenizer", "keywords", "model"]
    )
    def test_an_ordinary_key_is_kept(self, key):
        assert not _secret_key(key)
        assert _safe(250, key) == 250

    def test_every_header_value_is_redacted(self):
        kept = _safe({"server": {"headers": {"X-Custom": "abc", "Accept": "json"}}})

        assert kept == {
            "server": {"headers": {"X-Custom": "[redacted]", "Accept": "[redacted]"}}
        }

    @pytest.mark.parametrize("name", ["query_params", "queryParams"])
    def test_every_query_param_value_is_redacted(self, name):
        kept = _safe({"server": {name: {"code": "fn-key", "v": "1"}}})

        assert kept == {"server": {name: {"code": "[redacted]", "v": "[redacted]"}}}

    def test_a_url_loses_its_query(self):
        kept = _safe({"url": "https://hooks.example.com/a?token=abc"})

        assert kept == {"url": "https://hooks.example.com/a"}

    def test_a_tools_parameter_names_are_kept(self):
        profile = copy.deepcopy(VAPI)
        profile["model"]["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "check_rooms",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "token": {"type": "string"},
                            "apiKey": {"type": "string", "default": "sk-live-1"},
                        },
                        "required": ["token"],
                    },
                },
                "server": {
                    "url": "https://hooks.example.com/rooms?sig=abc",
                    "secret": "s3cret",
                    "headers": {"X-API-Key": "abc"},
                },
                "credentialId": "cred-1",
            }
        ]

        kept = _safe(profile)
        document = profile_document("vapi", "asst-1", kept, modality="voice")

        tool = kept["model"]["tools"][0]
        assert tool["function"]["parameters"] == {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "apiKey": {"type": "string", "default": "[redacted]"},
            },
            "required": ["token"],
        }
        assert tool["server"] == {
            "url": "https://hooks.example.com/rooms",
            "secret": "[redacted]",
            "headers": {"X-API-Key": "[redacted]"},
        }
        assert tool["credentialId"] == "[redacted]"
        assert set(document["tools"][0]["parameters"]["properties"]) == {
            "token",
            "apiKey",
        }
        assert "sk-live-1" not in str(document)

    def test_a_max_tokens_change_moves_the_digest(self):
        more = copy.deepcopy(VAPI)
        more["model"]["maxTokens"] = 4000

        assert profile_digest(_safe(VAPI)) != profile_digest(_safe(more))


class TestDocument:
    def test_a_vapi_profile_maps_its_prompt_tools_and_model(self):
        document = profile_document("vapi", "asst-1", _safe(VAPI), modality="voice")

        assert document["kind"] == "hosted"
        assert document["provider_ref"] == {
            "provider": "vapi",
            "id": "asst-1",
            "version": None,
        }
        assert document["behaviour"][0]["instructions"] == "Book rooms politely."
        assert [tool["name"] for tool in document["tools"]] == ["check_rooms"]
        assert document["model"]["max_tokens"] == 250
        assert document["setup_hash"].startswith("sh1:")


class TestSync:
    def test_a_failed_first_store_is_tried_again(self, agent):
        before = _parent_row(agent).source

        with patch(STORE, side_effect=AgentStoreError("agent_invalid")):
            assert _sync(agent, VAPI).version_number == 1
        assert not AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition=agent
        ).exists()

        assert _sync(agent, VAPI).version_number == 1
        assert AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition=agent, agent_version__version_number=1
        ).exists()
        assert _parent_row(agent).source == before

    def test_the_first_look_leaves_the_parent_identity_alone(self, agent):
        row = _parent_row(agent)
        before = (row.source, row.updated_at)

        _sync(agent, VAPI)
        _sync(agent, VAPI)

        row.refresh_from_db()
        assert (row.source, row.updated_at) == before
        assert "profile_digest" not in row.source
        assert _versions(agent) == [1]

    def test_a_change_at_the_provider_makes_a_version(self, agent):
        _sync(agent, VAPI)
        changed = copy.deepcopy(VAPI)
        changed["model"]["messages"][0]["content"] = "Book rooms and upsell."

        version = _sync(agent, changed)

        assert version.version_number == 2
        assert version.description == "Book rooms and upsell."
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.trigger == Trigger.PROVIDER_SYNC
        assert runtime.source["profile_digest"] == profile_digest(_safe(changed))
        assert AgentVersionSetup.no_workspace_objects.filter(
            agent_version=version
        ).exists()

    def test_the_same_profile_again_makes_nothing(self, agent):
        _sync(agent, VAPI)
        changed = copy.deepcopy(VAPI)
        changed["voice"]["voiceId"] = "v-2"
        _sync(agent, changed)

        again = _sync(agent, changed)

        assert again.version_number == 2
        assert _versions(agent) == [1, 2]


@pytest.fixture
def classic_agent(organization, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="harbor classic",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="asst-1",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="Book rooms politely.", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        api_key="sk-vapi-key-123456",
        assistant_id="asst-1",
    )
    return definition


class TestSyncWithoutSideRow:
    def test_the_first_sync_makes_a_checked_provider_version(self, classic_agent):
        version = _sync(classic_agent, VAPI)

        assert version.version_number == 2
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.trigger == Trigger.PROVIDER_SYNC
        assert runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.PROVIDER
        assert runtime.source == {
            "provider": "vapi",
            "assistant_id": "asst-1",
            "profile_digest": profile_digest(_safe(VAPI)),
        }
        assert runtime.agent_payload["connector"] == "vapi"
        assert runtime.agent_payload["config"]["assistant_id"] == "asst-1"
        assert set(runtime.credential_fingerprints) == {"VAPI_API_KEY"}
        assert (
            ProviderCredentials.objects.get(agent_version=version).get_api_key()
            == "sk-vapi-key-123456"
        )
        assert AgentVersionSetup.no_workspace_objects.filter(
            agent_version=version
        ).exists()
        assert _sync(classic_agent, VAPI).id == version.id
        assert _versions(classic_agent) == [1, 2]

    def test_a_sync_that_finds_no_change_unblocks_the_build(self, classic_agent):
        from tracer.models.project import Project

        project = Project.no_workspace_objects.create(
            name=f"classic-prod-{classic_agent.id.hex[:8]}",
            organization=classic_agent.organization,
            workspace=classic_agent.workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        AgentDefinition.objects.filter(id=classic_agent.id).update(
            production_project=project
        )
        classic_agent.refresh_from_db()
        first = AgentVersion.no_workspace_objects.get(agent_definition=classic_agent)
        agent_versions.store_provider_document(
            first,
            profile_document("vapi", "asst-1", _safe(VAPI), modality="voice"),
            at_connect=True,
        )
        before = agent_versions.build_preflight(classic_agent, None)
        # Not yet checked: v1 is checked when a build names it.
        assert before["checks"][0]["status"] == "warning", before

        version = _sync(classic_agent, VAPI)
        with patch(NUDGE):
            _preflight(version)

        first.refresh_from_db()
        version.refresh_from_db()
        assert version.version_number == 2
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert first.status == AgentVersion.StatusChoices.ARCHIVED
        preflight = agent_versions.build_preflight(classic_agent, None)
        assert preflight["ok"] is True
        assert preflight["version_id"] == str(version.id)
        assert preflight["checks"][0]["message"] == "v2 is ready"

    def test_a_change_at_the_provider_makes_a_provider_version(self, classic_agent):
        first = _sync(classic_agent, VAPI)
        with patch(NUDGE):
            _preflight(first)
        changed = copy.deepcopy(VAPI)
        changed["model"]["messages"][0]["content"] = "Book rooms and upsell."

        version = _sync(classic_agent, changed)

        assert version.version_number == 3
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.source["profile_digest"] == profile_digest(_safe(changed))
        assert set(runtime.credential_fingerprints) == {"VAPI_API_KEY"}
        assert _versions(classic_agent) == [1, 2, 3]


@pytest.fixture
def hosted_review(settings):
    settings.HARNESS_DESIGN_REVIEW_ENABLED = True
    settings.HARNESS_SEED_CONTRACT_ENABLED = True
    settings.ALK_HOSTED_BUILDER_SESSION = True
    settings.HARNESS_HOSTED_DESIGN_REVIEW_ENABLED = True
    return settings


def _sync_queued(definition, profile, capture):
    with (
        patch(SCHEDULE_READING) as schedule,
        patch(PREFLIGHT),
        capture(execute=True),
    ):
        version = _sync(definition, profile)
    return version, [call.args[0] for call in schedule.call_args_list]


def _read(version_id, *, reading=None, crash=None):
    with (
        patch(f"{TASKS}.close_old_connections"),
        patch(ACTIVITY_INFO, return_value=None),
        patch(f"{SANDBOX}.require_harness_authoring"),
        patch(
            f"{SANDBOX}.run_reading",
            return_value=reading,
            side_effect=crash,
        ) as run,
        patch("simulate.services.harness_evals.briefing_evals", return_value=[]),
        patch(f"{TASKS}.logger") as logger,
    ):
        status = read_contract_activity(str(version_id))
    return status, run, logger


def _read_contract_of(version_id):
    return _read(version_id, reading=(None, {}, copy.deepcopy(READ_CONTRACT), None))


@pytest.mark.usefixtures("hosted_review", "storage")
class TestSyncReading:
    def test_the_first_sync_queues_a_reading_of_the_parent(
        self, agent, django_capture_on_commit_callbacks
    ):
        version, queued = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)

        assert version.version_number == 1
        assert queued == [str(version.id)]

    def test_a_changed_profile_makes_a_version_and_queues_its_reading(
        self, agent, django_capture_on_commit_callbacks
    ):
        _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)
        changed = copy.deepcopy(VAPI)
        changed["model"]["messages"][0]["content"] = "Book rooms and upsell."

        version, queued = _sync_queued(
            agent, changed, django_capture_on_commit_callbacks
        )

        assert version.version_number == 2
        assert queued == [str(version.id)]

    def test_an_unchanged_profile_queues_nothing(
        self, agent, django_capture_on_commit_callbacks
    ):
        _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)

        version, queued = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)

        assert version.version_number == 1
        assert queued == []

    def test_a_reading_stores_the_read_contract_beside_the_synced_document(
        self, agent, django_capture_on_commit_callbacks
    ):
        version, _ = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)
        synced = stored_agent(version.id, include_stale=True)
        pinned = profile_bytes_for_version(version)

        status, run, _logger = _read_contract_of(version.id)

        assert status == "stored"
        assert run.call_args.kwargs["files"] == {PROFILE_PATH: pinned}
        assert stored_read_contract(version.id) == READ_CONTRACT
        assert stored_agent(version.id, include_stale=True) == synced

    def test_a_failed_reading_keeps_the_synced_document(
        self, agent, django_capture_on_commit_callbacks
    ):
        version, _ = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)
        synced = stored_agent(version.id, include_stale=True)

        status, _run, logger = _read(version.id, crash=RuntimeError("sandbox died"))

        assert status == "failed"
        assert logger.warning.call_args_list[0].kwargs["exc_info"] is True
        assert stored_read_contract(version.id) is None
        assert stored_agent(version.id, include_stale=True) == synced

    def test_a_version_already_read_is_not_read_again(
        self, agent, django_capture_on_commit_callbacks
    ):
        version, _ = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)
        _read_contract_of(version.id)

        status, run, _logger = _read_contract_of(version.id)

        assert status == "skipped"
        run.assert_not_called()

    def test_a_build_of_a_synced_version_opens_its_review_at_once(
        self, agent, user, workspace, django_capture_on_commit_callbacks
    ):
        version, _ = _sync_queued(agent, VAPI, django_capture_on_commit_callbacks)
        _read_contract_of(version.id)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        job = _received(user, workspace)

        with (
            patch(READ, return_value=_safe(copy.deepcopy(VAPI))),
            patch(SCHEDULE_DESIGN_READING) as schedule,
        ):
            begin_design_review(job, runtime, None)

        job.refresh_from_db()
        assert stored_review(job)["status"] == AWAITING_APPROVAL
        schedule.assert_not_called()


class TestProfileForVersion:
    def test_a_version_without_a_side_row_is_read_from_its_provider(
        self, classic_agent
    ):
        version = AgentVersion.no_workspace_objects.get(agent_definition=classic_agent)

        with patch(READ, return_value=_safe(VAPI)) as read:
            profile = profile_for_version(version)

        assert profile == _safe(VAPI)
        assert read.call_args.kwargs["assistant_id"] == "asst-1"
        assert read.call_args.kwargs["api_key"] == "sk-vapi-key-123456"

    def test_a_stored_document_is_read_without_the_provider(self, classic_agent):
        version = AgentVersion.no_workspace_objects.get(agent_definition=classic_agent)
        agent_versions.store_provider_document(
            version, profile_document("vapi", "asst-1", _safe(VAPI), modality="voice")
        )

        with patch(READ, side_effect=AssertionError("read the provider")):
            profile = profile_for_version(version)

        assert profile == _safe(VAPI)

    def _connected(self, classic_agent):
        version = AgentVersion.no_workspace_objects.get(agent_definition=classic_agent)
        agent_versions.store_provider_document(
            version,
            profile_document("vapi", "asst-1", _safe(VAPI), modality="voice"),
            at_connect=True,
        )
        return version

    def _changed(self):
        changed = copy.deepcopy(VAPI)
        changed["model"]["messages"][0]["content"] = "Book rooms and upsell."
        return _safe(changed)

    def _sdk(self, version):
        return AgentVersionSetup.no_workspace_objects.get(
            agent_version=version
        ).sdk_version

    def test_a_document_only_connect_stored_is_read_again(self, classic_agent):
        version = self._connected(classic_agent)

        with patch(READ, return_value=self._changed()) as read:
            profile = profile_for_version(version)

        assert read.call_count == 1
        assert profile == self._changed()
        assert stored_agent(version.id, with_raw_setup=True)["extension"][
            "profile"
        ] == _safe(VAPI)
        assert self._sdk(version) == CONNECT_SDK_VERSION

    def test_a_build_replaces_a_document_only_connect_stored(self, classic_agent):
        version = self._connected(classic_agent)

        with patch(READ, return_value=self._changed()):
            profile_for_version(version, at_build=True)
        with patch(READ, side_effect=AssertionError("read the provider")):
            profile = profile_for_version(version)

        assert profile == self._changed()
        assert (
            stored_agent(version.id, with_raw_setup=True)["extension"]["profile"]
            == self._changed()
        )
        assert self._sdk(version) == PLATFORM_SDK_VERSION

    def test_a_build_that_finds_no_change_keeps_the_connect_document(
        self, classic_agent
    ):
        version = self._connected(classic_agent)

        with patch(READ, return_value=_safe(VAPI)):
            profile_for_version(version, at_build=True)
        with patch(READ, side_effect=AssertionError("read the provider")):
            profile = profile_for_version(version)

        assert profile == _safe(VAPI)
        assert self._sdk(version) == PLATFORM_SDK_VERSION

    def test_a_connect_document_stands_when_the_provider_cant_be_read(
        self, classic_agent
    ):
        version = self._connected(classic_agent)
        down = HostedHarnessError("provider_unreachable", "down", status_code=503)

        with patch(READ, side_effect=down):
            profile = profile_for_version(version, at_build=True)

        assert profile == _safe(VAPI)
        assert self._sdk(version) == CONNECT_SDK_VERSION

    def test_a_document_of_another_assistant_is_not_used(self, classic_agent):
        version = AgentVersion.no_workspace_objects.get(agent_definition=classic_agent)
        agent_versions.store_provider_document(
            version, profile_document("vapi", "asst-1", _safe(VAPI), modality="voice")
        )
        AgentDefinition.objects.filter(id=classic_agent.id).update(
            assistant_id="asst-2"
        )

        with patch(READ, return_value=self._changed()) as read:
            profile = profile_for_version(version)

        assert profile == self._changed()
        assert read.call_args.kwargs["assistant_id"] == "asst-2"


class TestConnectDocument:
    def _connect(self, connector="vapi", agent_type="voice", **ids):
        return connect_document(
            connector,
            assistant_id=ids.get("assistant_id", "asst-1"),
            api_key=ids.get("api_key", "sk-vapi-key-123456"),
            agent_type=agent_type,
        )

    def test_a_known_assistant_gives_the_document_a_sync_would_store(self):
        with patch(GET, return_value=provider_answer(200, VAPI)) as get:
            document = self._connect()

        assert get.call_args.args[0] == "https://api.vapi.ai/assistant/asst-1"
        assert [tool["name"] for tool in document["tools"]] == ["check_rooms"]
        assert document["extension"]["profile"]["source_target_id"] == "asst-1"
        assert (
            document["setup_hash"]
            == profile_document(
                "vapi",
                "asst-1",
                document["extension"]["profile"],
                modality="voice",
            )["setup_hash"]
        )

    def test_a_function_tool_without_a_server_calls_the_assistants(self):
        assistant = copy.deepcopy(VAPI)
        assistant["server"] = {"url": "https://hooks.example.com/vapi"}
        assistant["model"]["tools"].append({"type": "endCall"})
        with patch(GET, return_value=provider_answer(200, assistant)):
            document = self._connect()

        tools = {tool["name"]: tool for tool in document["tools"]}
        assert (tools["check_rooms"]["kind"], tools["check_rooms"]["endpoint"]) == (
            "http",
            {"url": "https://hooks.example.com/vapi"},
        )
        assert tools["endCall"]["kind"] == "builtin"

    @pytest.mark.parametrize("status", [404, 400])
    def test_an_assistant_vapi_does_not_know_is_refused(self, status):
        with patch(GET, return_value=provider_answer(status)):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect(assistant_id="00000000-0000-0000-0000-000000000000")

        assert refused.value.code == "provider_agent_not_found"
        assert refused.value.status_code == 422
        assert refused.value.message == (
            "Vapi has no assistant with this ID; check the ID and try again"
        )

    def test_a_key_vapi_refuses_is_refused(self):
        with patch(GET, return_value=provider_answer(401)):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect()

        assert refused.value.code == "provider_key_rejected"
        assert refused.value.status_code == 422
        assert refused.value.message == (
            "Vapi refused this API key; check the key and try again"
        )

    @pytest.mark.parametrize(
        "answer",
        [
            {"side_effect": requests.ConnectionError("down")},
            {"return_value": provider_answer(502)},
        ],
    )
    def test_a_provider_that_cant_be_reached_can_be_tried_again(self, answer):
        with patch(GET, **answer):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect()

        assert refused.value.code == "provider_unreachable"
        assert refused.value.status_code == 503
        assert refused.value.retryable

    def test_a_retell_chat_agent_is_read_as_a_chat_agent(self):
        with patch(GET, return_value=provider_answer(404)) as get:
            with pytest.raises(HostedHarnessError) as refused:
                self._connect(connector="retell", agent_type="text")

        assert get.call_args.args[0] == (
            "https://api.retellai.com/get-chat-agent/asst-1"
        )
        assert refused.value.message == (
            "Retell has no agent with this ID; check the ID and try again"
        )

    def test_a_retell_agent_whose_engine_cant_be_read_still_connects(self):
        agent = {"agent_name": "front desk", "response_engine": {"type": "custom-llm"}}

        with patch(GET, return_value=provider_answer(200, agent)) as get:
            assert self._connect(connector="retell") is None

        assert get.call_args.args[0] == "https://api.retellai.com/get-agent/asst-1"

    @pytest.mark.parametrize(
        "connector, ids",
        [
            ("vapi", {"api_key": ""}),
            ("vapi", {"assistant_id": ""}),
            ("livekit_bridge", {}),
            ("others", {}),
        ],
    )
    def test_nothing_is_read_without_an_id_and_a_key_of_vapi_or_retell(
        self, connector, ids
    ):
        with patch(GET) as get:
            assert self._connect(connector=connector, **ids) is None

        get.assert_not_called()

    @pytest.mark.parametrize("status", [400, 401, 404, 422])
    def test_a_refused_tool_read_connects_without_the_document(self, status):
        assistant = copy.deepcopy(VAPI)
        assistant["model"]["toolIds"] = ["tool-gone"]
        answers = [provider_answer(200, assistant), provider_answer(status)]

        with patch(GET, side_effect=answers) as get:
            assert self._connect() is None

        assert get.call_args.args[0] == "https://api.vapi.ai/tool/tool-gone"

    @pytest.mark.parametrize(
        "engine, path",
        [
            ({"type": "retell-llm", "llm_id": "llm-1"}, "get-retell-llm/llm-1"),
            (
                {"type": "conversation-flow", "conversation_flow_id": "flow-1"},
                "get-conversation-flow/flow-1",
            ),
        ],
    )
    def test_a_refused_retell_engine_read_connects_without_the_document(
        self, engine, path
    ):
        agent = {"agent_name": "front desk", "response_engine": engine}
        answers = [provider_answer(200, agent), provider_answer(404)]

        with patch(GET, side_effect=answers) as get:
            assert self._connect(connector="retell") is None

        assert get.call_args.args[0] == f"https://api.retellai.com/{path}"

    def test_a_tool_read_the_provider_cant_answer_can_be_tried_again(self):
        assistant = copy.deepcopy(VAPI)
        assistant["model"]["toolIds"] = ["tool-1"]
        answers = [provider_answer(200, assistant), provider_answer(502)]

        with patch(GET, side_effect=answers):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect()

        assert refused.value.code == "provider_unreachable"
        assert refused.value.retryable

    def test_a_key_that_cant_be_sent_is_refused_as_a_key(self):
        unsendable = UnicodeEncodeError("latin-1", "sk-é", 3, 4, "not latin-1")

        with patch(GET, side_effect=unsendable):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect(api_key="sk-é")

        assert refused.value.code == "provider_key_rejected"
        assert refused.value.status_code == 422
        assert refused.value.message == (
            "Vapi refused this API key; check the key and try again"
        )

    def test_a_key_with_a_line_break_is_refused_as_a_key(self):
        with pytest.raises(HostedHarnessError) as refused:
            self._connect(api_key="sk-vapi\nX-Other: 1")

        assert refused.value.code == "provider_key_rejected"

    @pytest.mark.parametrize(
        "tool_ids, read",
        [
            ("tool-1", []),
            ({"id": "tool-1"}, []),
            ([7, None, "", " tool-1 ", ["tool-2"]], ["tool-1"]),
        ],
    )
    def test_only_tool_ids_that_are_text_are_read(self, tool_ids, read):
        assistant = copy.deepcopy(VAPI)
        assistant["model"]["toolIds"] = tool_ids
        tool = {"type": "function", "function": {"name": "book_room"}}
        answers = [provider_answer(200, assistant)] + [
            provider_answer(200, tool) for _ in read
        ]

        with patch(GET, side_effect=answers) as get:
            document = self._connect()

        assert [call.args[0] for call in get.call_args_list[1:]] == [
            f"https://api.vapi.ai/tool/{tool_id}" for tool_id in read
        ]
        assert document is not None

    def test_a_rate_limited_read_can_be_tried_again(self):
        with patch(GET, return_value=provider_answer(429)):
            with pytest.raises(HostedHarnessError) as refused:
                self._connect()

        assert refused.value.code == "provider_rate_limited"
        assert refused.value.status_code == 503
        assert refused.value.retryable
        assert "try again" in refused.value.message

    @pytest.mark.parametrize(
        "answer",
        [
            {"headers": {"Content-Length": str(_MAX_BODY_BYTES + 1)}},
            {"chunks": [b"{" + b" " * _MAX_BODY_BYTES, b"}"]},
        ],
    )
    def test_an_answer_past_the_size_limit_is_refused(self, answer):
        with patch(GET, return_value=provider_answer(200, VAPI, **answer)) as get:
            with pytest.raises(HostedHarnessError) as refused:
                self._connect()

        assert refused.value.code == "provider_response_invalid"
        assert get.call_args.kwargs["stream"] is True
        get.return_value.close.assert_called_once()


class TestReadDeadline:
    def test_every_read_shares_one_deadline(self):
        assistant = copy.deepcopy(VAPI)
        assistant["model"]["toolIds"] = ["tool-1", "tool-2"]
        clock = MagicMock()
        clock.monotonic.side_effect = [100.0, 100.0, 100.0, 120.0, 120.0, 131.0]
        answers = [
            provider_answer(200, assistant),
            provider_answer(200, {"type": "function"}),
        ]

        with (
            patch("simulate.services.provider_profile.time", clock),
            patch(GET, side_effect=answers) as get,
        ):
            with pytest.raises(HostedHarnessError) as refused:
                read_profile(
                    "vapi",
                    assistant_id="asst-1",
                    api_key="sk-vapi-key-123456",
                    modality="voice",
                    deadline_seconds=30,
                )

        assert refused.value.code == "provider_unreachable"
        assert refused.value.retryable
        assert get.call_count == 2
        assert get.call_args_list[0].kwargs["timeout"] == (5, 30)
        assert get.call_args_list[1].kwargs["timeout"] == (5, 10.0)
