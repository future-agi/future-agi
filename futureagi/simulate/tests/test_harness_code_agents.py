"""A connected code agent on a ready environment: fit, adapt and run it as a Retell or Vapi agent is,
from the reading of its code (contract §7.5)."""

import copy

import pytest

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_setup import AgentTool, AgentVersionSetup
from simulate.services import harness_agent_versions, harness_code_agents
from simulate.services.harness_fit import agent_of
from simulate.services.harness_releases import CODE_AGENT, MCP_CLIENT
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_release_fit import (  # noqa: F401 - fixtures
    ADAPTATIONS,
    fitted,
    retail,
)


@pytest.fixture
def suite(request):
    """The ready Retail suite, with how its tools are read stubbed (`fitted`)."""
    request.getfixturevalue("fitted")
    return request.getfixturevalue("retail")


RUNTIME = {
    "language": "python",
    "command": ["python", "app.py"],
    "requirements_files": ["requirements.txt"],
    "interface": {
        "kind": "http",
        "path": "/chat",
        "port": 8000,
        "protocol": "json_template",
        "request_template": {
            "message": "{{new_message_content}}",
            "session_id": "{{thread_id}}",
        },
        "response_path": "reply",
    },
}
CONTRACT = {
    "agent": "northwind-support-agent",
    "system_prompt_excerpt": "You are Northwind's support assistant.",
    "tools": [
        {
            "name": "lookup_order",
            "description": "Find an order by its number and postal code.",
            "args": ["order_id", "postal_code"],
            "arg_types": {"order_id": "string", "postal_code": "str"},
            "arg_required": ["order_id", "postal_code"],
        },
        {
            "name": "check_return",
            "description": "Check whether items can be returned.",
            "args": ["order_id", "items", "reason"],
            "arg_types": {"order_id": "string", "items": "list[dict]"},
            "arg_values": {"reason": ["damaged", "wrong_size"]},
            "arg_required": ["order_id", "items"],
        },
        # Not a name a model can call: left out of the declaration.
        {"name": "store.lookup", "description": "", "args": []},
    ],
    "runtime": RUNTIME,
    "tool_entrypoints": [
        {
            "mode": "import",
            "tool": "lookup_order",
            "module": "tools",
            "callable": "lookup_order",
        },
        {
            "mode": "import",
            "tool": "check_return",
            "module": "tools",
            "callable": "check_return",
        },
    ],
    "runtime_dependencies": [{"kind": "inference", "name": "anthropic"}],
}
VALUES = {
    "ANTHROPIC_API_KEY": "test-anthropic-key",
    "STORE_API_URL": "https://store.test",
}
# Saved with the agent for running it elsewhere; the run chooses the port itself.
SAVED = {**VALUES, "PORT": "8000"}


@pytest.fixture
def northwind(organization, workspace, monkeypatch):
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name="northwind-support-agent",
        agent_type="text",
        provider="",
        inbound=True,
        organization=organization,
        workspace=workspace,
        description="",
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=1,
        version_name="v1",
        organization=organization,
        workspace=workspace,
        description="",
        commit_message="",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "c" * 64,
        source_kind="archive",
        trigger="connect",
        source={"archive_artifact_id": "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e"},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    setup = AgentVersionSetup.no_workspace_objects.create(
        agent_version=version,
        status=AgentVersionSetup.Status.STORED,
        agent_type="text",
        agent_kind="source",
        name="northwind-support-agent",
        raw_setup={"framework": {"name": "claude_agent_sdk", "version": "0.2.189"}},
    )
    AgentTool.no_workspace_objects.create(
        setup=setup,
        position=0,
        name="lookup_order",
        description="Find an order by its number and postal code.",
        kind="builtin",
        parameters={
            "type": "object",
            "required": ["order_id", "postal_code"],
            "properties": {"order_id": {}, "postal_code": {}},
        },
    )
    from simulate.services import agent_contracts, hosted_harness_gateway

    # The upload the agent was connected from.
    monkeypatch.setattr(
        hosted_harness_gateway,
        "load_source_archive",
        lambda organization_id, artifact: (
            hosted_harness_gateway._empty_source_archive()
        ),
    )
    monkeypatch.setattr(
        agent_contracts,
        "stored_version_contract",
        lambda version_id: (
            copy.deepcopy(CONTRACT) if str(version_id) == str(version.id) else None
        ),
    )
    monkeypatch.setattr(
        harness_agent_versions,
        "_version_values",
        lambda organization_id, version_id: (
            dict(SAVED) if str(version_id) == str(version.id) else None
        ),
    )
    return version


@pytest.mark.django_db
class TestCodeAgentFit:
    def test_its_tools_are_read_from_its_code_each_with_a_typed_schema(self, northwind):
        agent = agent_of(northwind)

        assert [tool["name"] for tool in agent["tools"]] == [
            "lookup_order",
            "check_return",
        ]
        assert agent["platform_actions"] == []
        lookup, check = agent["tools"]
        assert lookup["kind"] == "custom"
        assert lookup["parameters"] == {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "postal_code": {"type": "string"},
            },
            "required": ["order_id", "postal_code"],
        }
        assert check["parameters"]["properties"] == {
            "order_id": {"type": "string"},
            "items": {"type": "array"},
            "reason": {"enum": ["damaged", "wrong_size"]},
        }
        assert check["parameters"]["required"] == ["order_id", "items"]
        assert "Northwind" in agent["instructions"]

    def test_a_tool_whose_reading_records_no_required_argument_requires_none(
        self, organization, northwind, monkeypatch
    ):
        from simulate.services import agent_contracts

        setup = AgentVersionSetup.no_workspace_objects.get(agent_version=northwind)
        AgentTool.no_workspace_objects.create(
            setup=setup,
            position=1,
            name="search_threads",
            description="Search support email threads.",
            kind="builtin",
            parameters={
                "type": "object",
                "required": ["query", "pageSize"],
                "properties": {"query": {}, "pageSize": {}},
            },
        )
        contract = copy.deepcopy(CONTRACT)
        contract["tools"].append(
            {
                "name": "search_threads",
                "description": "Search support email threads.",
                "args": ["query", "pageSize"],
                "arg_types": {"query": "string", "pageSize": "int"},
            }
        )
        monkeypatch.setattr(
            agent_contracts,
            "stored_version_contract",
            lambda version_id: (
                copy.deepcopy(contract)
                if str(version_id) == str(northwind.id)
                else None
            ),
        )

        expected = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "pageSize": {"type": "integer"},
            },
        }
        fit_tools = {tool["name"]: tool for tool in agent_of(northwind)["tools"]}
        assert "required" not in fit_tools["search_threads"]["parameters"]
        assert fit_tools["search_threads"]["parameters"] == expected

        declared = harness_code_agents.declaration(northwind)
        declared_tools = {tool["name"]: tool for tool in declared["tools"]}
        assert "required" not in declared_tools["search_threads"]["parameters"]
        assert declared_tools["search_threads"]["parameters"] == expected

        connection, *_ = harness_code_agents.code_agent_connection(
            organization, northwind
        )
        assert connection["config"] == declared

    def test_a_code_agent_not_read_yet_says_so(self, northwind, monkeypatch):
        from simulate.services import agent_contracts
        from simulate.tasks import harness_agent_versions as version_tasks

        started = []
        monkeypatch.setattr(
            agent_contracts, "stored_version_contract", lambda version_id: None
        )
        monkeypatch.setattr(
            version_tasks,
            "schedule_agent_contract_reading",
            lambda version_id: started.append(version_id),
        )
        with pytest.raises(HostedHarnessError) as refused:
            agent_of(northwind)
        assert refused.value.code == "agent_tools_unavailable"
        assert "reading" in refused.value.message.lower()
        assert "definition tab" not in refused.value.message.lower()
        assert started == [northwind.id]

    def test_fit_check_on_stored_document_without_contract_starts_reading(
        self,
        auth_client,
        suite,
        northwind,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from simulate.services import agent_contracts
        from simulate.tasks import harness_agent_versions as version_tasks

        started = []
        monkeypatch.setattr(
            agent_contracts, "stored_version_contract", lambda version_id: None
        )
        monkeypatch.setattr(
            version_tasks,
            "schedule_agent_contract_reading",
            lambda version_id, **_kw: started.append(str(version_id)),
        )
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                "/simulate/api/harness-releases/fit/",
                {"suite_id": str(suite.id), "agent_version_id": str(northwind.id)},
                format="json",
            )
        assert response.status_code == 409, response.content
        body = response.json()
        assert body["error"] == "agent_reading_pending"
        assert "reading" in body["message"].lower()
        assert "definition tab" not in body["message"].lower()
        assert started == [str(northwind.id)]

    def test_fit_check_with_stored_contract_having_no_tools_does_not_restart_reading(
        self, northwind, monkeypatch
    ):
        from simulate.services import agent_contracts
        from simulate.tasks import harness_agent_versions as version_tasks

        started = []
        monkeypatch.setattr(
            agent_contracts,
            "stored_version_contract",
            lambda version_id: {**CONTRACT, "tools": []},
        )
        monkeypatch.setattr(
            version_tasks,
            "schedule_agent_contract_reading",
            lambda version_id: started.append(version_id),
        )
        assert agent_of(northwind)["tools"] == []
        assert started == []

    def test_stored_document_without_contract_counts_as_unread_for_code_version(
        self, northwind, monkeypatch
    ):
        from simulate.services import agent_version_steps
        from simulate.services.agent_reading_sandbox import ReadOutcome

        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=northwind
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING)
        AgentVersionSetup.no_workspace_objects.filter(agent_version=northwind).update(
            contract_object_key=""
        )

        read_calls = []

        def fake_read(version_id, *, check_id=None):
            read_calls.append(version_id)
            AgentVersionSetup.no_workspace_objects.filter(
                agent_version_id=version_id
            ).update(contract_object_key="contracts/northwind-v1.json")
            return ReadOutcome("stored")

        monkeypatch.setattr(agent_version_steps, "read_version", fake_read)

        outcome = agent_version_steps.read(northwind.id)
        assert outcome.status == "done"
        assert read_calls == [northwind.id]

        # Once a contract key is stored, a subsequent read skips as already_read.
        second = agent_version_steps.read(northwind.id)
        assert (second.status, second.code) == ("skipped", "already_read")
        assert read_calls == [northwind.id]

    def test_credentials_version_of_parent_without_contract_gets_contract_after_check(
        self, northwind, organization, workspace, monkeypatch
    ):
        from simulate.services import agent_version_steps
        from simulate.services.agent_reading_sandbox import ReadOutcome

        parent_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=northwind
        )
        AgentVersionSetup.no_workspace_objects.filter(agent_version=northwind).update(
            contract_object_key=""
        )
        child = AgentVersion.no_workspace_objects.create(
            agent_definition=northwind.agent_definition,
            version_number=2,
            version_name="v2",
            organization=organization,
            workspace=workspace,
            description="",
            commit_message="Credentials updated",
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=child,
            agent_definition=northwind.agent_definition,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "d" * 64,
            source_kind="archive",
            trigger="credentials",
            parent=parent_runtime,
            source=dict(parent_runtime.source),
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
        )

        monkeypatch.setattr(
            agent_version_steps, "stored_read_contract", lambda version_id: None
        )
        read_calls = []

        def fake_read(version_id, *, check_id=None):
            read_calls.append(version_id)
            AgentVersionSetup.no_workspace_objects.update_or_create(
                agent_version_id=version_id,
                defaults={
                    "status": AgentVersionSetup.Status.STORED,
                    "agent_type": "text",
                    "agent_kind": "source",
                    "name": "northwind-support-agent",
                    "contract_object_key": "contracts/northwind-v2.json",
                },
            )
            return ReadOutcome("stored")

        monkeypatch.setattr(agent_version_steps, "read_version", fake_read)

        # Parent has stored document but no contract -> child must NOT reuse; it reads and gets a contract.
        assert agent_version_steps.reuse_parent_reading(child.id) is None
        outcome = agent_version_steps.read(child.id)
        assert outcome.status == "done"
        assert read_calls == [child.id]
        child_setup = AgentVersionSetup.no_workspace_objects.get(agent_version=child)
        assert child_setup.contract_object_key == "contracts/northwind-v2.json"

        # Control: a credentials child of a parent WITH a stored read contract reuses both document & contract.
        child3 = AgentVersion.no_workspace_objects.create(
            agent_definition=northwind.agent_definition,
            version_number=3,
            version_name="v3",
            organization=organization,
            workspace=workspace,
            description="",
            commit_message="Credentials updated again",
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=child3,
            agent_definition=northwind.agent_definition,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "e" * 64,
            source_kind="archive",
            trigger="credentials",
            parent=parent_runtime,
            source=dict(parent_runtime.source),
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
        )
        stored_contracts = []
        stored_docs = []
        monkeypatch.setattr(
            agent_version_steps,
            "store_agent",
            lambda **kwargs: stored_docs.append(kwargs),
        )
        monkeypatch.setattr(
            agent_version_steps,
            "stored_read_contract",
            lambda version_id: (
                {**CONTRACT, "reading_inputs": {"archive_artifact_id": "a"}}
                if str(version_id) == str(northwind.id)
                else None
            ),
        )
        monkeypatch.setattr(
            agent_version_steps,
            "store_version_contract",
            lambda **kwargs: stored_contracts.append(kwargs) or True,
        )
        reused_outcome = agent_version_steps.read(child3.id)
        assert (reused_outcome.status, reused_outcome.code) == ("skipped", "reused")
        assert len(stored_docs) == 1
        assert stored_docs[0]["agent_version_id"] == child3.id
        assert len(stored_contracts) == 1
        assert stored_contracts[0]["agent_version_id"] == child3.id

    def test_how_it_fits_is_served_for_a_code_agent(
        self, auth_client, suite, northwind
    ):
        response = auth_client.post(
            "/simulate/api/harness-releases/fit/",
            {"suite_id": str(suite.id), "agent_version_id": str(northwind.id)},
            format="json",
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert sorted(tool["name"] for tool in body["agent_tools"]) == [
            "check_return",
            "lookup_order",
        ]


@pytest.mark.django_db
class TestCodeAgentAdaptation:
    @pytest.fixture
    def submit(self, auth_client, suite, northwind, monkeypatch):
        from simulate.services import harness_provider
        from simulate.temporal import client

        started = []
        monkeypatch.setattr(
            client,
            "start_hosted_harness_gateway_workflow",
            lambda job_id, *args: started.append(job_id),
        )
        monkeypatch.setattr(
            harness_provider, "_validate_known_hosted_egress", lambda *args: None
        )
        suite.personas = [{"name": "Gareth Hughes"}]
        suite.save(update_fields=["personas"])

        def send(key="adapt-code", **changed):
            return auth_client.post(
                f"{ADAPTATIONS}/",
                {
                    "suite_id": str(suite.id),
                    "agent_version_id": str(northwind.id),
                    "name": "Retail",
                    "idempotency_key": key,
                    **changed,
                },
                format="json",
            )

        send.started = started
        return send

    def test_it_is_adapted_as_a_declared_agent_with_its_code_and_keys(
        self, submit, northwind
    ):
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver

        response = submit()

        assert response.status_code == 202, response.content
        job = HostedHarnessJob.no_workspace_objects.get(idempotency_key="adapt-code")
        agent = job.payload["agent"]
        assert agent["connector"] == MCP_CLIENT
        assert agent["config"]["agent_id"] == str(northwind.agent_definition_id)
        assert [tool["name"] for tool in agent["config"]["tools"]] == [
            "lookup_order",
            "check_return",
        ]
        assert job.payload["source"]["kind"] == "archive"
        assert (
            job.payload["source"]["archive_artifact_id"]
            == "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e"
        )
        code_agent = job.payload["metadata"][CODE_AGENT]
        assert code_agent["runtime"]["interface"]["path"] == "/chat"
        assert code_agent["framework"] == "claude_agent_sdk"
        assert [one["tool"] for one in code_agent["tool_entrypoints"]] == [
            "lookup_order",
            "check_return",
        ]
        adaptation = job.payload["metadata"]["adaptation"]
        assert adaptation["agent"]["connector"] == MCP_CLIENT
        # The version's keys travel as the job's secrets, never in its payload.
        # Its saved PORT is not one: the run serves the agent on a port of its own.
        assert sorted(agent["secret_refs"]) == sorted(VALUES)
        assert "test-anthropic-key" not in str(job.payload)
        assert PlatformSecretResolver().resolve(job) == VALUES

    def test_every_name_saved_with_the_agent_goes_with_it(self, submit, monkeypatch):
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver

        saved = {
            **VALUES,
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ENV": "production",
            "GIT_SHA": "a" * 40,
            "LD_LIBRARY_PATH": "/opt/lib",
            "NODE_OPTIONS": "--max-old-space-size=4096",
            "TMPDIR": "/var/tmp",
        }
        monkeypatch.setattr(
            harness_agent_versions,
            "_version_values",
            lambda organization_id, version_id: dict(saved),
        )

        response = submit()

        assert response.status_code == 202, response.content
        job = HostedHarnessJob.no_workspace_objects.get(idempotency_key="adapt-code")
        assert sorted(job.payload["agent"]["secret_refs"]) == sorted(saved)
        assert PlatformSecretResolver().resolve(job) == saved

    def test_a_connection_given_for_a_code_agent_is_refused(self, submit):
        response = submit(
            agent={
                "connector": "retell_chat",
                "mode": "provider_import",
                "config": {"agent_id": "x"},
            }
        )

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "agent_connection_mismatch"

    def test_its_composition_keeps_its_code_and_runs_start_it(
        self, submit, organization, workspace, northwind, suite, monkeypatch
    ):
        from simulate.services import harness_releases
        from simulate.services.hosted_harness import create_selected_harness_run
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver
        from simulate.tests.test_harness_compositions import _personas, _targz
        from simulate.tests.test_harness_release_fit import SHA

        assert submit().status_code == 202
        job = HostedHarnessJob.no_workspace_objects.get(idempotency_key="adapt-code")
        suite.manifest = {
            "scenarios": [{"key": "a", "path": "scenarios/a", "origin": "base"}]
        }
        suite.personas = _personas(["a"])
        suite.save(update_fields=["manifest", "personas"])
        archive = _targz({"scenarios/a/scenario.json": b'{"name": "a"}'})
        monkeypatch.setattr(harness_releases, "_download", lambda key: archive)
        agent = job.payload["agent"]
        binding = harness_releases._with_digest(
            {
                **{
                    key: value
                    for key, value in harness_releases.hosted_agent_binding(
                        northwind, {}, suite.environment.digest
                    ).items()
                    if key != "digest"
                },
                "agent": {
                    **harness_releases.agent_reference(
                        northwind, agent["connector"], agent["config"]
                    ),
                    "provider_target_id": agent["config"]["agent_id"],
                    "provider_digest": SHA,
                },
            }
        )
        composition = harness_releases.create_composition(
            organization,
            workspace,
            suite=suite,
            agent=agent,
            agent_version=northwind,
            name="Retail",
            idempotency_key=f"adaptation:{job.id}",
            binding=binding,
            source=job.payload["source"],
            code_agent=job.payload["metadata"][CODE_AGENT],
        )
        run, _ = create_selected_harness_run(
            composition, scenario_keys=["a"], trials=1, idempotency_key="run"
        )

        for one in (composition, run):
            assert (
                one.payload["source"]["archive_artifact_id"]
                == "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e"
            )
            assert one.payload["metadata"][CODE_AGENT]["runtime"] == RUNTIME
            assert PlatformSecretResolver().resolve(one) == VALUES
        launch = harness_releases.release_launch_for(run)
        assert launch.bundle_command.endswith("--source /work/source")

    def test_a_code_agent_is_composed_only_with_its_code(
        self, organization, workspace, northwind, suite
    ):
        from simulate.services import harness_releases

        suite.personas = [{"name": "Gareth Hughes"}]
        suite.save(update_fields=["personas"])
        with pytest.raises(HostedHarnessError) as refused:
            harness_releases.create_composition(
                organization,
                workspace,
                suite=suite,
                agent={
                    "connector": MCP_CLIENT,
                    "config": harness_code_agents.declaration(northwind),
                },
                agent_version=northwind,
                name="Retail",
                idempotency_key="no-code",
                binding={},
                source={
                    "kind": "archive",
                    "archive_artifact_id": "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e",
                },
            )
        assert refused.value.code == "compose_unsupported", refused.value.message


@pytest.mark.django_db
def test_a_code_agent_is_never_a_plain_hosted_job():
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    serializer = HarnessJobCreateSerializer(
        data={
            "agent": {"connector": MCP_CLIENT, "config": {"name": "n", "tools": []}},
            "source": {
                "kind": "archive",
                "archive_artifact_id": "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e",
            },
            "artifacts": {"level": "full"},
        }
    )

    assert not serializer.is_valid()
    assert "connector" in str(serializer.errors)
