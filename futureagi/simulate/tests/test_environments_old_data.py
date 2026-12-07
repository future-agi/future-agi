import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.models import (
    AgentDefinition,
    AgentVersionSetup,
    CallExecution,
    HarnessAgentVersionRuntime,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services.agent_overview import version_list_context
from simulate.services.harness_agent_versions import (
    discard_agent_version,
    provider_agent,
    provider_agent_key,
)
from simulate.services.harness_environment import _agent as overview_agent
from simulate.services.hosted_harness import (
    HostedHarnessError,
    _environment_definition_for,
    environment_agent_versions,
    unpinned_agent_version,
)
from simulate.services.hosted_harness_gateway import prepare_dispatch_payload
from simulate.services.hosted_sandbox.base import SandboxProviderConfigurationError
from simulate.temporal.activities.agent_version import _run_db
from simulate.temporal.types.agent_version import AgentVersionFailure
from simulate.tests.test_agent_overview_api import (
    START,
    _agent,
    _environment,
    _run_test,
)
from simulate.tests.test_agent_version_workflow import FakeActivities
from simulate.tests.test_agent_version_workflow import _run as _run_workflow
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_environment_list_filters import _get, _set
from simulate.tests.test_harness_versioning_runs import _run, _versioned
from simulate.tests.test_harness_versioning_runs import (
    storage as storage,  # noqa: F401 - fixture
)


def _versions(agent, count=5):
    versions = [
        agent.create_version(description="p", commit_message=f"v{number}")
        for number in range(1, count)
    ]
    versions.append(
        agent.create_version(
            description="p", commit_message=f"v{count}", status="active"
        )
    )
    return versions


def _runtime(version, owner=None):
    return HarnessAgentVersionRuntime.objects.create(
        agent_version=version,
        agent_definition=version.agent_definition,
        organization=version.agent_definition.organization,
        workspace=version.agent_definition.workspace,
        hash="sha256:" + uuid.uuid4().hex * 2,
        source_kind="provider",
        trigger="creation",
        agent_payload={"definition_owner": owner} if owner else {},
    )


def _composition(agent, minutes, run_test_version):
    environment = _environment(agent, minutes)
    RunTest._base_manager.filter(id=environment.run_test_id).update(
        agent_version=run_test_version
    )
    environment.refresh_from_db()
    return environment


def _unlinked_build(agent, minutes, version):
    return _set(_environment(agent, minutes), run_test=None, agent_version=version)


@pytest.mark.django_db
def test_an_unlinked_build_names_the_agent_of_its_version(
    auth_client, organization, workspace
):
    """Old shape: run_test NULL with agent_version set listed no agent."""
    agent = _agent(organization, workspace, "Northwind")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    build = _unlinked_build(agent, 1, version)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}

    assert rows[str(build.id)]["agent"] == {"id": str(agent.id), "name": "Northwind"}


@pytest.mark.django_db
def test_a_linked_environment_and_a_deleted_agent_s_build_list_as_before(
    auth_client, organization, workspace
):
    """New shape: a row with a run test names its test's agent; a build of a deleted agent names none."""
    agent = _agent(organization, workspace, "Northwind")
    linked = _environment(agent, 1)
    gone = _agent(organization, workspace, "Gone")
    orphan = _unlinked_build(
        gone,
        2,
        gone.create_version(description="p", commit_message="v1", status="active"),
    )
    AgentDefinition._base_manager.filter(id=gone.id).update(deleted=True)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}

    assert rows[str(linked.id)]["agent"] == {"id": str(agent.id), "name": "Northwind"}
    assert rows[str(orphan.id)]["agent"] is None


@pytest.mark.django_db
def test_list_query_count_does_not_grow_with_unlinked_builds_and_compositions(
    auth_client, organization, workspace, django_assert_num_queries
):
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent, 12)
    jobs = {}
    for minute in range(12):
        version = versions[minute]
        job = (
            _unlinked_build(agent, minute, version)
            if minute % 2 == 0
            else _composition(agent, minute, version)
        )
        jobs[str(job.id)] = version

    _get(auth_client, workspace, limit=2)
    _get(auth_client, workspace, limit=len(jobs))
    with CaptureQueriesContext(connection) as small:
        first = _get(auth_client, workspace, limit=2)
    with django_assert_num_queries(len(small)):
        page = _get(auth_client, workspace, limit=len(jobs))

    assert len(first["results"]) == 2
    assert len(page["results"]) == len(jobs)
    for row in page["results"]:
        assert row["agent"] == {"id": str(agent.id), "name": "Northwind"}
        assert row["agent_version"] == {
            "id": str(jobs[row["id"]].id),
            "version_number": jobs[row["id"]].version_number,
        }


@pytest.mark.django_db
def test_an_unpinned_composition_reports_its_test_s_version(
    auth_client, organization, workspace
):
    """Old shape: agent_version NULL, run_test.agent_version v3, active v5: the list said null and the overview v5."""
    agent = _agent(organization, workspace, "Northwind")
    v3 = _versions(agent)[2]
    environment = _composition(agent, 1, v3)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}

    assert v3.version_number == 3
    assert rows[str(environment.id)]["agent_version"] == {
        "id": str(v3.id),
        "version_number": 3,
    }
    assert overview_agent(environment)["active_version"] == "v3"


@pytest.mark.django_db
def test_an_environment_whose_test_names_no_version_reports_the_one_it_runs(
    auth_client, organization, workspace, settings
):
    """Old shape: agent_version NULL and run_test.agent_version NULL, active v5: the
    list said null, v5 counted 0 and could be discarded, while the overview said v5."""
    settings.HARNESS_VERSIONING_ENABLED = False
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent)
    v5 = versions[-1]
    runtime = _runtime(v5)
    environment = _environment(agent, 1)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    counts = version_list_context(versions)["environments_count"]
    with pytest.raises(HostedHarnessError) as refused:
        discard_agent_version(v5)

    assert environment.agent_version_id is None
    assert environment.run_test.agent_version_id is None
    assert unpinned_agent_version(environment) == v5
    assert rows[str(environment.id)]["agent_version"] == {
        "id": str(v5.id),
        "version_number": 5,
    }
    assert overview_agent(environment)["active_version"] == "v5"
    assert counts.get(v5.id) == 1
    assert refused.value.code == "agent_version_in_use"
    runtime.refresh_from_db()
    assert runtime.preflight_status == "pending"


@pytest.mark.django_db
def test_with_versioning_the_list_overview_and_count_name_the_same_unheld_version(
    auth_client, organization, workspace, settings
):
    """Versioning on, v5 has a credential set of its own: the run takes v4, the latest
    unheld one, and the list, overview and count say v4 too."""
    settings.HARNESS_VERSIONING_ENABLED = True
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent)
    v4, v5 = versions[3], versions[4]
    _runtime(v5)
    environment = _environment(agent, 1)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    counts = version_list_context(versions)["environments_count"]

    assert unpinned_agent_version(environment) == v4
    assert rows[str(environment.id)]["agent_version"] == {
        "id": str(v4.id),
        "version_number": 4,
    }
    assert overview_agent(environment)["active_version"] == "v4"
    assert counts.get(v4.id) == 1
    assert counts.get(v5.id) is None


@pytest.mark.django_db
def test_with_versioning_an_agent_with_every_version_held_names_none_anywhere(
    auth_client, organization, workspace, settings
):
    """Versioning on, every version has a credential set of its own: the run has no
    version to take, and the overview card does not name the active one either."""
    settings.HARNESS_VERSIONING_ENABLED = True
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent, 2)
    for version in versions:
        _runtime(version)
    environment = _environment(agent, 1)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    counts = version_list_context(versions)["environments_count"]

    assert unpinned_agent_version(environment) is None
    assert rows[str(environment.id)]["agent_version"] is None
    assert overview_agent(environment)["active_version"] is None
    assert counts == {}


@pytest.mark.django_db
def test_list_query_count_does_not_grow_with_environments_following_their_agent(
    auth_client, organization, workspace, django_assert_num_queries
):
    expected = {}
    for minute in range(6):
        agent = _agent(organization, workspace, f"Agent {minute}")
        _, v2 = _versions(agent, 2)
        expected[str(_environment(agent, minute).id)] = v2

    _get(auth_client, workspace, limit=2)
    _get(auth_client, workspace, limit=len(expected))
    with CaptureQueriesContext(connection) as small:
        first = _get(auth_client, workspace, limit=2)
    with django_assert_num_queries(len(small)):
        page = _get(auth_client, workspace, limit=len(expected))

    assert len(first["results"]) == 2
    assert len(page["results"]) == len(expected)
    for row in page["results"]:
        assert row["agent_version"] == {
            "id": str(expected[row["id"]].id),
            "version_number": 2,
        }


@pytest.mark.django_db
def test_a_pinned_environment_still_reports_its_own_pin(
    auth_client, organization, workspace
):
    """New shape: the environment's pin wins over its test's version."""
    agent = _agent(organization, workspace, "Northwind")
    _, v2, v3, _, _ = _versions(agent)
    environment = _set(_composition(agent, 1, v3), agent_version=v2)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}

    assert rows[str(environment.id)]["agent_version"] == {
        "id": str(v2.id),
        "version_number": 2,
    }
    assert overview_agent(environment)["active_version"] == "v2"


@pytest.mark.django_db
def test_a_version_an_unpinned_composition_runs_is_not_discarded(
    organization, workspace
):
    """Old shape: a version held only through run_test.agent_version was discarded."""
    agent = _agent(organization, workspace, "Northwind")
    v3 = _versions(agent)[2]
    runtime = _runtime(v3)
    _composition(agent, 1, v3)

    with pytest.raises(HostedHarnessError) as refused:
        discard_agent_version(v3)

    assert (refused.value.code, refused.value.status_code) == (
        "agent_version_in_use",
        422,
    )
    runtime.refresh_from_db()
    assert runtime.preflight_status == "pending"


@pytest.mark.django_db
def test_an_unpinned_environment_whose_test_is_deleted_names_no_version_anywhere(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent)
    v3 = versions[2]
    runtime = _runtime(v3)
    environment = _composition(agent, 1, v3)
    RunTest._base_manager.filter(id=environment.run_test_id).update(deleted=True)
    environment.refresh_from_db()

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    counts = version_list_context(versions)["environments_count"]

    assert environment.run_test.deleted is True
    assert unpinned_agent_version(environment) is None
    assert environment_agent_versions([environment])[environment.id] is None
    assert (
        rows.get(str(environment.id), {"agent_version": None})["agent_version"] is None
    )
    assert overview_agent(environment) is None
    assert counts == {}
    discard_agent_version(v3)
    runtime.refresh_from_db()
    assert runtime.preflight_status == "discarded"


@pytest.mark.django_db
def test_a_pinned_version_is_kept_and_an_unused_one_is_discarded(
    organization, workspace
):
    """New shape: a pinned default is refused as before; a version nothing holds is discarded."""
    agent = _agent(organization, workspace, "Northwind")
    _, _, v3, v4, _ = _versions(agent)
    pinned = _runtime(v3)
    unused = _runtime(v4)
    _set(_environment(agent, 1), agent_version=v3)

    with pytest.raises(HostedHarnessError) as refused:
        discard_agent_version(v3)
    discard_agent_version(v4)

    assert refused.value.code == "agent_version_in_use"
    pinned.refresh_from_db()
    unused.refresh_from_db()
    assert pinned.preflight_status == "pending"
    assert unused.preflight_status == "discarded"


@pytest.mark.django_db
def test_version_counts_take_compositions_and_unlinked_builds(organization, workspace):
    """Old shape: an unpinned composition and a build with no test counted 0."""
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent)
    _, _, v3, v4, _ = versions
    _composition(agent, 1, v3)
    _unlinked_build(agent, 2, v4)

    counts = version_list_context(versions)["environments_count"]

    assert counts.get(v3.id) == 1
    assert counts.get(v4.id) == 1


@pytest.mark.django_db
def test_a_pinned_environment_counts_once_for_its_pin(organization, workspace):
    """New shape: a pin counts once, for the pin, not for its test's version."""
    agent = _agent(organization, workspace, "Northwind")
    versions = _versions(agent)
    _, _, v3, _, v5 = versions
    _set(_composition(agent, 1, v3), agent_version=v5)

    counts = version_list_context(versions)["environments_count"]

    assert counts.get(v5.id) == 1
    assert counts.get(v3.id) is None


def _made_with_environment(organization, workspace, connector, provider=None):
    agent = _agent(organization, workspace, "Made", provider=provider)
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    _runtime(version, "environment")
    job = _set(
        _environment(agent, 1),
        run_test=None,
        agent_version=version,
        payload={
            "source": {"kind": "github"},
            "agent": {"connector": connector},
            "metadata": {},
        },
    )
    return agent, job


@pytest.mark.django_db
def test_a_providerless_agent_on_a_livekit_connector_becomes_voice(
    organization, workspace
):
    """Old shape: provider NULL, type text, connector livekit: the type stayed text."""
    agent, job = _made_with_environment(organization, workspace, "livekit")

    result = _environment_definition_for(job, "text")

    agent.refresh_from_db()
    job.agent_version.refresh_from_db()
    assert result == (str(agent.id), "voice")
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    assert (
        job.agent_version.configuration_snapshot["agent_type"]
        == AgentDefinition.AgentTypeChoices.VOICE
    )


@pytest.mark.django_db
def test_a_providerless_agent_that_has_run_calls_keeps_its_type(
    organization, workspace
):
    """An agent that has run calls keeps its type, as the repository agent's
    alignment at scenario setup does."""
    agent, job = _made_with_environment(organization, workspace, "livekit")
    execution = TestExecution.no_workspace_objects.create(
        run_test=_run_test(agent), status="completed", agent_definition=agent
    )
    CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=Scenarios.no_workspace_objects.create(
            name="Earlier",
            source="test",
            organization=organization,
            workspace=workspace,
        ),
        status="completed",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )

    _environment_definition_for(job, "text")

    agent.refresh_from_db()
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT


@pytest.mark.django_db
def test_an_agent_with_a_provider_keeps_its_type(organization, workspace):
    """New shape: an agent with a provider is not retyped by its connector."""
    agent, job = _made_with_environment(
        organization, workspace, "livekit", provider="livekit"
    )

    result = _environment_definition_for(job, "text")

    agent.refresh_from_db()
    assert result == (str(agent.id), "voice")
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT


@pytest.mark.django_db
def test_an_auto_connector_still_takes_the_authored_modality(organization, workspace):
    """New shape: an auto agent follows the modality it was authored as."""
    agent, job = _made_with_environment(organization, workspace, "auto")

    result = _environment_definition_for(job, "voice")

    agent.refresh_from_db()
    job.agent_version.refresh_from_db()
    assert result == (str(agent.id), "voice")
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    assert (
        job.agent_version.configuration_snapshot["agent_type"]
        == AgentDefinition.AgentTypeChoices.VOICE
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "connector, modality", [("livekit", "text"), ("auto", "voice")]
)
def test_an_agent_with_a_stored_document_of_the_other_type_keeps_its_type(
    organization, workspace, connector, modality
):
    """A stored setup document of the other type fixes an agent's type, matching
    align_repo_agent_type."""
    agent, job = _made_with_environment(organization, workspace, connector)
    AgentVersionSetup.no_workspace_objects.create(
        agent_version=job.agent_version,
        status=AgentVersionSetup.Status.STORED,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
    )

    result = _environment_definition_for(job, modality)

    agent.refresh_from_db()
    job.agent_version.refresh_from_db()
    assert result == (str(agent.id), "voice")
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT
    assert (
        job.agent_version.configuration_snapshot.get("agent_type")
        != AgentDefinition.AgentTypeChoices.VOICE
    )


def _assistant(organization, workspace, owner, minutes):
    agent = AgentDefinition.objects.create(
        agent_name=f"{owner}-{minutes}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="prompt",
        provider="vapi",
        assistant_id="asst-shared",
        organization=organization,
        workspace=workspace,
    )
    _runtime(
        agent.create_version(description="p", commit_message="v1", status="active"),
        owner,
    )
    AgentDefinition._base_manager.filter(id=agent.id).update(
        created_at=START + timedelta(minutes=minutes)
    )
    return agent


def _shared_assistant(organization, workspace):
    key = provider_agent_key("vapi", "asst-shared", "voice", "")
    return provider_agent(organization.id, workspace.id, key, lock=False)


@pytest.mark.django_db
def test_the_connected_agent_wins_over_an_older_environment_copy(
    organization, workspace
):
    """Old shape: the older environment-owned copy was returned."""
    _assistant(organization, workspace, "environment", 1)
    connected = _assistant(organization, workspace, "connected", 2)

    assert _shared_assistant(organization, workspace) == connected


@pytest.mark.django_db
def test_the_oldest_of_two_environment_copies_still_wins(organization, workspace):
    """New shape: with no connected agent, the oldest copy is returned."""
    _assistant(organization, workspace, "environment", 2)
    oldest = _assistant(organization, workspace, "environment", 1)

    assert _shared_assistant(organization, workspace) == oldest


def _unbound_member(user, workspace, storage, key):
    environment = _versioned(user, workspace, key, storage)
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=_key(NAMES[0])
    ).update(scenario=None, dataset_row=None)
    return environment


@pytest.mark.django_db
def test_a_failed_bind_names_the_missing_dataset_column(
    user, workspace, storage, settings, monkeypatch
):
    """Old shape: a dataset missing its persona, situation or outcome column said try again."""
    from simulate.services import hosted_harness_conversation

    settings.HARNESS_VERSIONING_ENABLED = True
    environment = _unbound_member(user, workspace, storage, "old-data-bind")

    def fail(environment, rows=None):
        raise HostedHarnessError(
            "scenario_provision_failed", "provisioning failed", status_code=422
        )

    monkeypatch.setattr(hosted_harness_conversation, "_bind_added_scenarios", fail)

    with pytest.raises(HostedHarnessError) as error:
        _run(environment)

    assert (error.value.code, error.value.status_code) == ("scenario_unavailable", 409)
    assert error.value.message == (
        "some selected scenarios can't be run: the environment's scenario"
        " dataset is missing its persona, situation or outcome column"
    )


@pytest.mark.django_db
def test_a_member_still_unbound_says_try_again(
    user, workspace, storage, settings, monkeypatch
):
    """New shape: a member left without a scenario keeps the try-again message."""
    from simulate.services import hosted_harness_conversation

    settings.HARNESS_VERSIONING_ENABLED = True
    environment = _unbound_member(user, workspace, storage, "old-data-unbound")
    monkeypatch.setattr(
        hosted_harness_conversation,
        "_bind_added_scenarios",
        lambda environment, rows=None: None,
    )

    with pytest.raises(HostedHarnessError) as error:
        _run(environment)

    assert error.value.code == "scenario_unavailable"
    assert error.value.message == (
        f"{_key(NAMES[0])} can't be run yet; try again in a moment"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable", [True, False])
async def test_a_refused_step_carries_its_code_to_the_workflow(retryable):
    """Old shape: a HostedHarnessError left the activity as a bare error."""

    def refuse():
        raise HostedHarnessError(
            "agent_source_missing", "The repository is gone", retryable=retryable
        )

    with pytest.raises(ApplicationError) as raised:
        await _run_db(refuse)

    assert raised.value.type == "HostedHarnessError"
    assert raised.value.details == (
        "agent_source_missing",
        "The repository is gone",
        retryable,
    )
    assert raised.value.non_retryable is (not retryable)


@pytest.mark.asyncio
async def test_other_errors_and_results_pass_through_the_step():
    """New shape: anything but a HostedHarnessError is raised as it was."""

    def broken():
        raise ValueError("boom")

    assert await _run_db(lambda: "done") == "done"
    with pytest.raises(ValueError, match="boom"):
        await _run_db(broken)


class _RefusingRead(FakeActivities):
    def __init__(self, error):
        super().__init__()
        self.error = error

    @activity.defn(name="read_agent_version")
    async def read(self, _input):
        self.ran.append("read_agent_version")

        def refuse():
            raise self.error

        await _run_db(refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (
            HostedHarnessError("agent_source_missing", "The repository is gone"),
            ("agent_source_missing", "The repository is gone", False),
        ),
        (
            SandboxProviderConfigurationError("E2B_API_KEY is not set"),
            (
                "sandbox_provider_not_configured",
                "Reading the agent couldn't finish: this server's sandbox provider"
                " is not set up. Ask your admin to set it up.",
                False,
            ),
        ),
        (
            ApplicationError("boom", "a", "b", "c", non_retryable=True),
            (
                "agent_reading_unavailable",
                "Reading the agent couldn't finish. Try again.",
                True,
            ),
        ),
    ],
)
async def test_a_step_that_gives_up_fails_the_version_with_its_reason(
    temporal_test_server_options, error, failure
):
    """Old shape: every refusal became agent_reading_unavailable; a plain error still does."""
    activities = _RefusingRead(error)

    result = await _run_workflow(activities, temporal_test_server_options)

    code, message, retryable = failure
    assert result.status == "failed"
    assert activities.failures == [
        AgentVersionFailure(
            version_id="version-1", code=code, message=message, retryable=retryable
        )
    ]


def test_a_livekit_target_takes_the_url_from_its_secret():
    """Old shape: a stored config livekit_url won over the run's LIVEKIT_URL secret."""
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"livekit_url": "wss://stale.livekit.cloud"},
        }
    }

    dispatched = prepare_dispatch_payload(
        payload, {"LIVEKIT_URL": "wss://customer.livekit.cloud"}
    )

    assert dispatched["agent"]["config"] == {
        "livekit_url": "wss://customer.livekit.cloud"
    }
    assert payload["agent"]["config"] == {"livekit_url": "wss://stale.livekit.cloud"}


def test_a_livekit_target_without_the_secret_keeps_its_config_url():
    """New shape: with no LIVEKIT_URL secret the stored URL stays."""
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"livekit_url": "wss://customer.livekit.cloud"},
        }
    }

    dispatched = prepare_dispatch_payload(payload, {})

    assert dispatched["agent"]["config"] == {
        "livekit_url": "wss://customer.livekit.cloud"
    }


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_a_provider_target_keeps_its_config_url(connector):
    """New shape: a provider voice target's stored URL is not replaced by the platform's."""
    payload = {
        "agent": {
            "connector": connector,
            "config": {"livekit_url": "wss://configured.example"},
        }
    }

    dispatched = prepare_dispatch_payload(
        payload, {}, simulator_secrets={"LIVEKIT_URL": "wss://platform.example"}
    )

    assert dispatched["agent"]["config"] == {"livekit_url": "wss://configured.example"}
