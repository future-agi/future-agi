"""Agents written before agent versions were checked, and rows older code left
behind: a prompt edit of an old LiveKit or phone agent, the build check's advice,
an unpinned environment following production, a LiveKit server change, a commit
stored without a workspace, GitHub's request limit and an unreadable provider."""

import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from integrations.services import github_app
from integrations.services.github_app import GitHubAppError, GitHubRateLimited
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CodeArchive,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    RunTest,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services import agent_versions
from simulate.services.agent_reading_sandbox import read_version_contract
from simulate.services.agent_versions import (
    branch_head_of,
    connected_payload,
    manual_version,
    set_environment_policy,
)
from simulate.services.code_archives import (
    store_commit_archive,
    stored_commit_archive,
)
from simulate.services.harness_agent_versions import (
    POLICY_FOLLOW,
    POLICY_KEY,
    create_agent_version,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.provider_profile import (
    _safe,
    profile_document,
    profile_for_version,
)
from simulate.tests.test_agent_definition_api import (
    _connect_livekit,
    _created_version,
    _pass_check,
)
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_code_archives import COMMIT, REPOSITORY, _store
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _completed, _connect
from simulate.tests.test_provider_sync import VAPI

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
MOVE = "simulate.services.harness_versioning.versions.move_default"
READ = "simulate.services.provider_profile.read_profile"
SANDBOX = "simulate.services.agent_reading_sandbox"
CONNECTED = "integrations.services.github_app.installation_connected"
PRIVATE_HEAD = "integrations.services.github_app.branch_head"
Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind
PRIVATE = {
    "visibility": "private",
    "installation_id": "42",
    "repository": "acme/agent",
    "repository_id": 7,
    "ref": "main",
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _runtime_of(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _change(client, agent, **body):
    return client.post(f"{AGENTS}{agent.id}/versions/change/", body, format="json")


def _definition(organization, workspace, **fields):
    return AgentDefinition.objects.create(
        agent_name=fields.pop("agent_name", "front desk"),
        agent_type=fields.pop("agent_type", AgentDefinition.AgentTypeChoices.VOICE),
        inbound=fields.pop("inbound", True),
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _old_livekit(organization, workspace, provider, *, row_on="version"):
    definition = _definition(organization, workspace, provider=provider)
    version = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    owner = (
        {"agent_version": version}
        if row_on == "version"
        else {"agent_definition": definition}
    )
    ProviderCredentials.objects.create(
        **owner,
        provider_type="livekit",
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://lk.example.com",
        agent_name="front-desk",
    )
    if row_on == "version":
        version.configuration_snapshot = version.create_snapshot(version.commit_message)
        version.save(update_fields=["configuration_snapshot"])
    return definition


class TestOldConfiguredAgentPromptEdit:
    @pytest.mark.parametrize("provider", ["livekit", "livekit_bridge"])
    def test_an_old_livekit_agent_gets_a_connect_only_livekit_payload(
        self, organization, workspace, provider
    ):
        definition = _old_livekit(organization, workspace, provider)

        version = manual_version(definition, prompt="Greet callers by name.")

        runtime = _runtime_of(version)
        payload = runtime.agent_payload
        assert runtime.source_kind == SourceKind.LIVEKIT
        assert payload["connector"] == "livekit"
        assert payload["mode"] == "connect_only"
        assert payload["call_direction"] == "inbound"
        assert payload["config"]["livekit_url"] == "wss://lk.example.com"
        assert "url" not in payload["config"]
        assert payload["config"]["agent_name"] == "front-desk"
        assert payload["config"]["target_system_prompt"] == "Greet callers by name."

    def test_an_old_livekit_agent_takes_its_name_from_the_agents_own_row(
        self, organization, workspace
    ):
        definition = _old_livekit(organization, workspace, "livekit", row_on="agent")
        assert not ProviderCredentials.objects.filter(
            agent_version__agent_definition=definition
        ).exists()

        version = manual_version(definition, prompt="Greet callers by name.")

        config = _runtime_of(version).agent_payload["config"]
        assert config["agent_name"] == "front-desk"
        assert config["livekit_url"] == "wss://lk.example.com"

    def test_an_old_phone_agent_gets_a_phone_payload(self, organization, workspace):
        definition = _definition(
            organization,
            workspace,
            provider="others",
            contact_number="+14155550100",
            inbound=False,
        )
        definition.create_version(
            description="Answer the clinic line.", commit_message="v1", status="active"
        )

        version = manual_version(definition, prompt="Answer the clinic line kindly.")

        runtime = _runtime_of(version)
        payload = runtime.agent_payload
        assert runtime.source_kind == SourceKind.PHONE
        assert payload["connector"] == "phone"
        assert payload["mode"] == "connect_only"
        assert payload["call_direction"] == "outbound"
        assert payload["config"]["phone_number"] == "+14155550100"
        assert (
            payload["config"]["target_system_prompt"]
            == "Answer the clinic line kindly."
        )

    def test_an_others_agent_with_a_socket_is_not_read_as_a_phone(
        self, organization, workspace
    ):
        definition = _definition(
            organization,
            workspace,
            provider="others",
            contact_number="+14155550100",
            websocket_url="wss://agent.example.com/socket",
        )
        definition.create_version(
            description="Answer the line.", commit_message="v1", status="active"
        )

        version = manual_version(definition, prompt="Answer the line kindly.")

        assert version.description == "Answer the line kindly."
        runtime = _runtime_of(version)
        assert runtime.source_kind != SourceKind.PHONE
        assert runtime.agent_payload.get("connector") != "phone"

    def test_a_connected_livekit_agent_keeps_its_own_payload(self, auth_client):
        connected = _created_version(
            _connect_livekit(auth_client, "Front desk", reserve_project=True)
        )
        _pass_check(connected)
        before = _runtime_of(connected).agent_payload

        version = manual_version(
            connected.agent_definition, prompt="Greet callers by name."
        )

        after = _runtime_of(version).agent_payload
        assert version.id != connected.id
        assert after["connector"] == before["connector"] == "livekit"
        assert after["mode"] == before["mode"]
        assert after["call_direction"] == before["call_direction"]
        assert after["config"] == {
            **before["config"],
            "target_system_prompt": "Greet callers by name.",
        }

    def test_an_old_livekit_agent_creates_a_runtime_version_without_editing_a_field(
        self, organization, workspace
    ):
        definition = _old_livekit(organization, workspace, "livekit")
        parent = definition.versions.get(version_number=1)
        assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=parent
        ).exists()

        version = manual_version(definition, prompt=parent.description)

        assert version.id != parent.id
        runtime = _runtime_of(version)
        assert runtime is not None
        assert runtime.source_kind == SourceKind.LIVEKIT
        assert runtime.agent_payload["connector"] == "livekit"
        assert runtime.agent_payload["config"]["agent_name"] == "front-desk"

    def test_an_old_phone_agent_creates_a_runtime_version_without_editing_a_field(
        self, organization, workspace
    ):
        definition = _definition(
            organization,
            workspace,
            provider="others",
            contact_number="+14155550100",
            inbound=False,
        )
        parent = definition.create_version(
            description="Answer the clinic line.", commit_message="v1", status="active"
        )
        assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=parent
        ).exists()

        version = manual_version(definition, prompt=parent.description)

        assert version.id != parent.id
        runtime = _runtime_of(version)
        assert runtime is not None
        assert runtime.source_kind == SourceKind.PHONE
        assert runtime.agent_payload["connector"] == "phone"
        assert runtime.agent_payload["config"]["phone_number"] == "+14155550100"


def _sources(client, **params):
    response = client.get(AGENTS, {"limit": 50, **params})
    assert response.status_code == status.HTTP_200_OK, response.content
    return {row["agent_name"]: row["source"] for row in response.json()["results"]}


class TestOldConfiguredAgentSource:
    def test_old_phone_and_livekit_bridge_agents_list_by_what_they_connect_as(
        self, auth_client, organization, workspace
    ):
        phone = _definition(
            organization,
            workspace,
            agent_name="clinic line",
            provider="others",
            contact_number="+14155550100",
        )
        phone.create_version(
            description="Answer the clinic line.", commit_message="v1", status="active"
        )
        bridge = _old_livekit(organization, workspace, "livekit_bridge")
        socket = _definition(
            organization,
            workspace,
            agent_name="socket agent",
            provider="others",
            contact_number="+14155550101",
            websocket_url="wss://agent.example.com/socket",
        )
        socket.create_version(
            description="Answer the line.", commit_message="v1", status="active"
        )

        listed = _sources(auth_client)
        detail = auth_client.get(f"{AGENTS}{phone.id}/")

        assert (listed["clinic line"], listed[bridge.agent_name]) == (
            "phone",
            "livekit",
        )
        assert listed["socket agent"] == "others"
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["source"] == "phone"
        assert set(_sources(auth_client, source="phone")) == {"clinic line"}
        assert set(_sources(auth_client, source="livekit")) == {bridge.agent_name}


class TestBuildCheckForAVersionMadeBeforeChecks:
    PREFIX = "v1 can't be built from here: it has no checked settings to build from"

    @pytest.mark.parametrize(
        "fields, advice",
        [
            (
                {"provider": "livekit_bridge"},
                ". Add a version of the agent to make a version that can be built",
            ),
            (
                {"provider": "others", "contact_number": "+14155550100"},
                ". Add a version of the agent to make a version that can be built",
            ),
            (
                {"provider": "vapi", "assistant_id": "asst-1"},
                ". Sync the agent to make a version that can be built",
            ),
            (
                {"provider": "retell", "assistant_id": "agent-1"},
                ". Sync the agent to make a version that can be built",
            ),
            (
                {"provider": "bland", "assistant_id": "pathway-1"},
                ", and this agent's source can't be synced",
            ),
        ],
        ids=["livekit-bridge", "others-phone", "vapi", "retell", "bland"],
    )
    def test_the_advice_matches_what_the_agent_can_do(
        self, auth_client, organization, workspace, settings, fields, advice
    ):
        settings.HARNESS_RECORD_VERSION_AT_BUILD = False
        definition = _definition(organization, workspace, **fields)
        version = definition.create_version(
            description="p", commit_message="before versions", status="active"
        )

        body = auth_client.get(f"{AGENTS}{definition.id}/build-preflight/").json()

        assert body["ok"] is False
        assert body["version_id"] == str(version.id)
        assert body["checks"][0] == {
            "name": "version",
            "status": "blocked",
            "message": self.PREFIX + advice,
        }

    def test_a_checked_version_is_not_given_the_advice(
        self, auth_client, organization, workspace
    ):
        definition = _definition(
            organization,
            workspace,
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        )
        version = _connect(definition)
        with patch(NUDGE):
            _preflight(version)

        body = auth_client.get(f"{AGENTS}{definition.id}/build-preflight/").json()

        assert body["checks"][0] == {
            "name": "version",
            "status": "ok",
            "message": "v1 is ready",
        }


@pytest.fixture
def code_agent(organization, workspace):
    return _definition(
        organization,
        workspace,
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
    )


@pytest.fixture
def production(code_agent):
    version = _connect(code_agent)
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return version


def _moved(locked, *_args, **_kwargs):
    return locked


class TestFollowProductionWithoutAPin:
    def test_an_environment_known_only_by_its_run_test_follows_production(
        self, code_agent, production
    ):
        environment = _completed(_environment(code_agent, 1))
        RunTest.all_objects.filter(id=environment.run_test_id).update(
            agent_version=production
        )
        assert environment.agent_version_id is None

        with patch(MOVE, side_effect=_moved) as move:
            set_environment_policy(environment, policy=POLICY_FOLLOW)

        move.assert_called_once()
        assert move.call_args.args[1:] == ("agent", production.id)
        assert move.call_args.kwargs["expected_default_id"] is None
        environment.refresh_from_db()
        assert environment.payload["metadata"][POLICY_KEY] == POLICY_FOLLOW

    def test_a_pinned_environment_moves_from_its_pin_to_production(
        self, code_agent, production
    ):
        draft = _connect(
            code_agent, parent=production, commit="b", trigger=Trigger.SYNC
        )
        environment = _completed(_environment(code_agent, 1), draft)

        with patch(MOVE, side_effect=_moved) as move:
            set_environment_policy(environment, policy=POLICY_FOLLOW)

        move.assert_called_once()
        assert move.call_args.args[1:] == ("agent", production.id)
        assert move.call_args.kwargs["expected_default_id"] == draft.id
        environment.refresh_from_db()
        assert environment.payload["metadata"][POLICY_KEY] == POLICY_FOLLOW

    def test_an_environment_without_a_pin_or_a_run_test_moves_nowhere(
        self, code_agent, production
    ):
        environment = _completed(_environment(code_agent, 1))
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            run_test=None
        )
        environment.refresh_from_db()

        with patch(MOVE, side_effect=_moved) as move:
            set_environment_policy(environment, policy=POLICY_FOLLOW)

        move.assert_not_called()


class TestLiveKitServerChange:
    NEW_URL = "wss://lk-new.example.com"

    @pytest.fixture
    def livekit_production(self, auth_client):
        version = _created_version(
            _connect_livekit(auth_client, "Front desk", reserve_project=True)
        )
        _pass_check(version)
        return version

    def test_a_new_server_url_reaches_the_new_versions_payload(
        self, auth_client, livekit_production
    ):
        response = _change(
            auth_client,
            livekit_production.agent_definition,
            kind="credentials",
            secret_values={
                "LIVEKIT_URL": self.NEW_URL,
                "LIVEKIT_API_KEY": "lk-key-654321",
                "LIVEKIT_API_SECRET": "lk-secret-654321",
            },
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        version = AgentVersion.objects.get(id=response.json()["version"]["id"])
        config = _runtime_of(version).agent_payload["config"]
        assert config["livekit_url"] == self.NEW_URL
        assert config["agent_name"] == "front-desk"
        assert _runtime_of(livekit_production).agent_payload["config"][
            "livekit_url"
        ] == ("wss://lk.example.com")

    def test_new_keys_on_the_same_server_keep_its_url(
        self, auth_client, livekit_production
    ):
        response = _change(
            auth_client,
            livekit_production.agent_definition,
            kind="credentials",
            secret_values={
                "LIVEKIT_API_KEY": "lk-key-654321",
                "LIVEKIT_API_SECRET": "lk-secret-654321",
            },
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        version = AgentVersion.objects.get(id=response.json()["version"]["id"])
        assert (
            _runtime_of(version).agent_payload["config"]
            == _runtime_of(livekit_production).agent_payload["config"]
        )

    def test_a_code_agent_given_a_livekit_url_keeps_its_payload(
        self, auth_client, code_agent, production
    ):
        response = _change(
            auth_client,
            code_agent,
            kind="credentials",
            secret_values={
                "LIVEKIT_URL": self.NEW_URL,
                "LIVEKIT_API_KEY": "lk-key-654321",
                "LIVEKIT_API_SECRET": "lk-secret-654321",
            },
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        version = AgentVersion.objects.get(id=response.json()["version"]["id"])
        payload = _runtime_of(version).agent_payload
        before = _runtime_of(production).agent_payload
        assert payload["connector"] == before["connector"]
        assert payload["config"] == before["config"]
        assert "livekit_url" not in payload["config"]


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _stored(organization, workspace_id):
    return stored_commit_archive(
        organization_id=organization.id,
        workspace_id=workspace_id,
        repository=REPOSITORY,
        commit_sha=COMMIT,
    )


@pytest.mark.usefixtures("storage")
class TestCommitStoredWithoutAWorkspace:
    def test_the_default_workspace_finds_it(self, organization, workspace):
        _store(organization, body=b"no-workspace", workspace_id=None)

        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id__isnull=True
        ).exists()
        assert _stored(organization, workspace.id) == b"no-workspace"

    def test_another_workspace_does_not_find_it(
        self, organization, workspace, other_workspace
    ):
        _store(organization, body=b"no-workspace", workspace_id=None)

        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id__isnull=True
        ).exists()
        assert _stored(organization, other_workspace.id) is None

    def test_the_default_workspaces_own_row_wins(self, organization, workspace):
        _store(organization, body=b"no-workspace", workspace_id=None)
        _store(organization, body=b"own", workspace_id=workspace.id)

        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id__isnull=True
        ).exists()
        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id=workspace.id
        ).exists()
        assert _stored(organization, workspace.id) == b"own"

    def test_another_workspace_reads_only_its_own_row(
        self, organization, workspace, other_workspace
    ):
        _store(organization, body=b"no-workspace", workspace_id=None)
        _store(organization, body=b"other", workspace_id=other_workspace.id)

        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id__isnull=True
        ).exists()
        assert _stored(organization, other_workspace.id) == b"other"


@pytest.mark.usefixtures("storage")
class TestCommitStoredInTheDefaultWorkspace:
    def test_an_agent_without_a_workspace_finds_it(self, organization, workspace):
        _store(organization, body=b"default", workspace_id=workspace.id)

        assert _stored(organization, None) == b"default"

    def test_an_agent_without_a_workspace_does_not_find_another_workspaces_row(
        self, organization, other_workspace
    ):
        _store(organization, body=b"other", workspace_id=other_workspace.id)

        assert _stored(organization, None) is None

    def test_the_row_without_a_workspace_wins(self, organization, workspace):
        _store(organization, body=b"default", workspace_id=workspace.id)
        _store(organization, body=b"no-workspace", workspace_id=None)

        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id__isnull=True
        ).exists()
        assert CodeArchive.no_workspace_objects.filter(
            organization=organization, workspace_id=workspace.id
        ).exists()
        assert _stored(organization, None) == b"no-workspace"

    def test_the_build_check_finds_it_for_an_agent_without_a_workspace(
        self, organization, workspace, code_agent
    ):
        version = _connect(code_agent)
        store_commit_archive(
            organization_id=organization.id,
            workspace_id=workspace.id,
            repository="acme/agent",
            commit_sha="a" * 40,
            body=b"default",
        )
        AgentDefinition.no_workspace_objects.filter(pk=code_agent.pk).update(
            workspace=None
        )
        code_agent.refresh_from_db()

        checks = agent_versions.build_preflight(code_agent, version)["checks"]

        assert {
            "name": "code",
            "status": "ok",
            "message": "the commit's code is stored",
        } in checks


SECONDARY_LIMIT = (
    '{"message": "You have exceeded a secondary rate limit. Please wait a few'
    ' minutes before you try again."}'
)


def _answer(status_code, headers=None, text=""):
    return SimpleNamespace(status_code=status_code, headers=headers or {}, text=text)


def _head(response):
    with (
        patch(
            "integrations.services.github_app.installation_credential",
            lambda _installation_id: nullcontext("installation-token"),
        ),
        patch("integrations.services.github_app._send", return_value=response),
    ):
        return github_app.branch_head(
            "42", repository="acme/agent", repository_id=7, ref="main"
        )


class TestGitHubRateLimit:
    def test_an_exhausted_limit_names_when_it_resets(self):
        reset = float(int(time.time()) + 900)

        with pytest.raises(GitHubRateLimited) as raised:
            _head(
                _answer(
                    403,
                    {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
                )
            )

        assert raised.value.reset_at == reset
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is True

    def test_a_retry_after_answer_waits_that_long(self):
        before = time.time()

        with pytest.raises(GitHubRateLimited) as raised:
            _head(_answer(429, {"Retry-After": "120"}))

        assert before + 120 <= raised.value.reset_at <= time.time() + 120

    def test_a_refusal_without_limit_headers_is_not_a_rate_limit(self):
        with pytest.raises(GitHubAppError) as raised:
            _head(_answer(403))

        assert not isinstance(raised.value, GitHubRateLimited)
        assert raised.value.code == "github_head_unreadable"
        assert raised.value.retryable is False

    def test_a_secondary_limit_without_headers_waits_a_minute(self):
        before = time.time()

        with pytest.raises(GitHubRateLimited) as raised:
            _head(_answer(403, text=SECONDARY_LIMIT))

        assert before + 60 <= raised.value.reset_at <= time.time() + 60

    def test_a_readable_head_is_its_commit(self):
        assert _head(_answer(200, text=f"{'a' * 40}\n")) == "a" * 40

    def _head_of(self, failure):
        with (
            patch(CONNECTED, return_value=True),
            patch(PRIVATE_HEAD, side_effect=failure),
            pytest.raises(HostedHarnessError) as raised,
        ):
            branch_head_of("org", "workspace", PRIVATE)
        return raised.value

    def test_a_sync_at_the_limit_says_when_to_try_again(self):
        refused = self._head_of(GitHubRateLimited(time.time() + 600))

        assert refused.code == "github_rate_limited"
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert refused.retryable is True
        assert 590 <= refused.details["retry_after"] <= 600
        assert "10 minutes" in refused.message

    def _token_refused(self, answer, *, suspended=False, unreadable=False):
        read = (
            {
                "side_effect": GitHubAppError(
                    "github_installation_unreadable", "GitHub did not answer"
                )
            }
            if unreadable
            else {"return_value": ("acme", suspended)}
        )
        with (
            patch(CONNECTED, return_value=True),
            patch("integrations.services.github_app._app_jwt", return_value="jwt"),
            patch("integrations.services.github_app._send", return_value=answer),
            patch(
                "integrations.services.github_app._installation_account", **read
            ) as state,
            pytest.raises(HostedHarnessError) as raised,
        ):
            branch_head_of("org", "workspace", PRIVATE)
        self.state_reads = state.call_args_list
        return raised.value

    def test_a_removed_installation_reads_as_revoked(self):
        refused = self._token_refused(_answer(404, text='{"message": "Not Found"}'))

        assert refused.code == "github_installation_revoked"
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert self.state_reads == []

    def test_a_forbidden_token_request_on_a_suspended_installation_reads_as_revoked(
        self,
    ):
        refused = self._token_refused(
            _answer(403, text='{"message": "Resource not accessible by integration"}'),
            suspended=True,
        )

        assert refused.code == "github_installation_revoked"
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert [call.args for call in self.state_reads] == [("42",)]

    def test_a_forbidden_token_request_on_an_unreadable_installation_stays_an_error(
        self,
    ):
        refused = self._token_refused(
            _answer(403, text='{"message": "Resource not accessible by integration"}'),
            unreadable=True,
        )

        assert [call.args for call in self.state_reads] == [("42",)]
        assert refused.code == "source_unreachable"
        assert refused.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_a_forbidden_token_request_on_a_live_installation_stays_an_error(self):
        refused = self._token_refused(
            _answer(403, text='{"message": "This installation has been suspended"}')
        )

        assert [call.args for call in self.state_reads] == [("42",)]
        assert refused.code == "source_unreachable"
        assert refused.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert refused.retryable is False
        assert refused.details == {"status": "github_installation_token_failed"}

    def test_a_rejected_app_token_stays_an_error(self):
        refused = self._token_refused(
            _answer(401, text='{"message": "A JSON web token could not be decoded"}')
        )

        assert refused.code == "source_unreachable"
        assert refused.retryable is False
        assert refused.details == {"status": "github_installation_token_failed"}

    def test_a_rate_limited_token_request_says_when_to_try_again(self):
        refused = self._token_refused(
            _answer(
                403,
                {
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(time.time()) + 600),
                },
            )
        )

        assert refused.code == "github_rate_limited"
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert refused.retryable is True
        assert 590 <= refused.details["retry_after"] <= 600

    @pytest.mark.parametrize(
        "body",
        [
            SECONDARY_LIMIT,
            '{"message": "API rate limit exceeded for installation ID 42."}',
        ],
        ids=["secondary", "primary"],
    )
    def test_a_limit_without_headers_on_the_token_request_is_not_revoked(self, body):
        refused = self._token_refused(_answer(403, text=body))

        assert refused.code == "github_rate_limited"
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert refused.retryable is True

    def test_a_token_outage_stays_retryable(self):
        refused = self._head_of(
            GitHubAppError(
                "github_installation_token_failed",
                "GitHub rejected installation 42",
                retryable=True,
            )
        )

        assert refused.code == "source_unreachable"
        assert refused.retryable is True
        assert refused.details == {"status": "github_installation_token_failed"}


@pytest.fixture
def old_vapi_agent(organization, workspace):
    definition = _definition(
        organization,
        workspace,
        agent_name="harbor classic",
        provider="vapi",
        assistant_id="asst-1",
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
    return version


@pytest.fixture
def connected_vapi(organization, workspace):
    definition = _definition(
        organization,
        workspace,
        agent_name="harbor",
        provider="vapi",
        assistant_id="asst-1",
    )
    return create_agent_version(
        definition,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload=connected_payload(
            "vapi", target="asst-1", inbound=True, speaks_first=False
        ),
        secret_values={"VAPI_API_KEY": "sk-vapi-key-123456"},
        trigger=Trigger.CONNECT,
    )


KEY_REJECTED = HostedHarnessError("provider_key_rejected", "401", status_code=502)


class TestUnreadableProvider:
    @pytest.mark.parametrize(
        "failure, code",
        [
            (KEY_REJECTED, "provider_key_rejected"),
            (
                HostedHarnessError(
                    "provider_request_failed", "404", details={"status": 404}
                ),
                "provider_agent_not_found",
            ),
        ],
        ids=["key", "assistant"],
    )
    def test_a_refused_read_raises_when_asked_to(self, old_vapi_agent, failure, code):
        with (
            patch(READ, side_effect=failure),
            pytest.raises(HostedHarnessError) as raised,
        ):
            profile_for_version(old_vapi_agent, raise_unreadable=True)

        assert raised.value.code == code
        assert raised.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert raised.value.message.startswith("Vapi ")

    def test_an_outage_raises_as_it_came(self, old_vapi_agent):
        down = HostedHarnessError(
            "provider_unreachable", "down", status_code=503, retryable=True
        )

        with (
            patch(READ, side_effect=down),
            pytest.raises(HostedHarnessError) as raised,
        ):
            profile_for_version(old_vapi_agent, raise_unreadable=True)

        assert raised.value is down

    def test_by_default_an_unreadable_provider_is_none(self, old_vapi_agent):
        with patch(READ, side_effect=KEY_REJECTED):
            assert profile_for_version(old_vapi_agent) is None

    def test_a_stored_connect_document_stands_when_asked_to_raise(self, old_vapi_agent):
        agent_versions.store_provider_document(
            old_vapi_agent,
            profile_document("vapi", "asst-1", _safe(VAPI), modality="voice"),
            at_connect=True,
        )

        with patch(READ, side_effect=KEY_REJECTED):
            profile = profile_for_version(old_vapi_agent, raise_unreadable=True)

        assert profile == _safe(VAPI)

    @pytest.mark.parametrize(
        "failure, code, retryable",
        [
            (KEY_REJECTED, "provider_key_rejected", False),
            (
                HostedHarnessError(
                    "provider_unreachable", "down", status_code=503, retryable=True
                ),
                "provider_unreachable",
                True,
            ),
        ],
        ids=["key", "outage"],
    )
    def test_a_reading_of_an_unreadable_provider_fails_with_its_reason(
        self, connected_vapi, failure, code, retryable
    ):
        with (
            patch(f"{SANDBOX}.require_harness_authoring"),
            patch(READ, side_effect=failure),
            patch(f"{SANDBOX}.run_reading") as run,
        ):
            outcome = read_version_contract(connected_vapi.id)

        assert (outcome.status, outcome.code, outcome.retryable) == (
            "failed",
            code,
            retryable,
        )
        assert outcome.message
        run.assert_not_called()

    def test_a_reading_with_no_definition_says_the_provider_is_unavailable(
        self, connected_vapi
    ):
        with (
            patch(f"{SANDBOX}.require_harness_authoring"),
            patch(f"{SANDBOX}._pinned_profile", return_value=None),
            patch(f"{SANDBOX}.run_reading") as run,
        ):
            outcome = read_version_contract(connected_vapi.id)

        assert (outcome.status, outcome.code, outcome.retryable) == (
            "failed",
            "provider_profile_unavailable",
            True,
        )
        run.assert_not_called()
