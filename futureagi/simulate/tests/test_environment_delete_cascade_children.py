"""Deleting a hosted environment cascades soft-delete to its owned children."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentBinding,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedAgentSpec,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models.test_execution import TestExecution as TestExecutionModel
from simulate.services import harness_releases as releases
from simulate.services.alk_simulate_ingestion import provision_alk_sim_run_test
from simulate.services.hosted_harness import (
    DELETE_CANCEL_REASON,
    create_selected_harness_run,
    delete_environment,
    finish_deferred_delete,
)

pytestmark = pytest.mark.django_db

CANCEL = "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
ENVIRONMENTS = "/simulate/api/harness-environments/"
HOSTED_CONFIG = {
    "name": "Desk",
    "instructions": "Help customers.",
    "model": "vertex_ai/gemini-3.7-flash",
}


def _sha(letter: str) -> str:
    return "sha256:" + letter * 64


def _targz(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


@pytest.fixture
def archives(monkeypatch):
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)
    return stored


def _env_release(organization, name: str = "retail", letter: str = "e"):
    return HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest=_sha(letter),
        name=name,
        object_key=f"releases/{letter}",
        manifest={},
        tools=[{"name": "get_order", "description": "", "parameters": {}}],
        policy={},
    )


def _suite_release(archives, environment, keys: list[str], letter: str = "a"):
    archives[f"releases/suite-{letter}"] = _targz(
        {
            f"scenarios/{key}/scenario.json": json.dumps(
                {"name": key, "tests": f"tests {key}"}
            ).encode()
            for key in keys
        }
    )
    return HarnessSuiteRelease.no_workspace_objects.create(
        organization=environment.organization,
        digest=_sha(letter),
        name="retail_base",
        environment=environment,
        object_key=f"releases/suite-{letter}",
        manifest={
            "scenarios": [
                {"key": key, "path": f"scenarios/{key}", "origin": "base"}
                for key in keys
            ]
        },
        personas=[
            {
                "scenario_key": key,
                "scenario_name": f"Use case of {key}",
                "name": "Gareth",
                "situation": f"Wants {key}",
                "outcome": "Done",
            }
            for key in keys
        ],
    )


def _hosted_composition(organization, workspace, suite, key: str = "compose"):
    return releases.create_hosted_agent_composition(
        organization,
        workspace,
        suite=suite,
        idempotency_key=key,
        **HOSTED_CONFIG,
    )


def _provider_version(organization, workspace):
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name="ShopMate",
        agent_type="text",
        provider="retell",
        assistant_id="agent_shopmate",
        inbound=True,
        organization=organization,
        workspace=workspace,
        description="",
    )
    return AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=1,
        version_name="v1",
        organization=organization,
        description="",
        commit_message="",
    )


def _provider_connection(target: str = "agent_shopmate") -> dict:
    return {
        "connector": "retell_chat",
        "mode": "provider_import",
        "config": {"agent_id": target},
        "secret_refs": {
            "RETELL_API_KEY": {
                "manager": "platform-vault",
                "key": str(uuid.uuid4()),
                "purpose": "target_provider",
            }
        },
    }


def _canonical_binding(version, connection, environment) -> dict:
    return releases._with_digest(
        {
            "schema_version": releases.AGENT_BINDING_SCHEMA,
            "agent": {
                **releases.agent_reference(
                    version, connection["connector"], connection["config"]
                ),
                "provider_target_id": connection["config"]["agent_id"],
                "provider_digest": _sha("9"),
            },
            "environment": {"digest": environment.digest},
            "mode": "canonical",
            "agent_tools": [],
            "tools": [],
            "fixtures": {},
            "aliases": {},
            "rendering": {},
            "prompt_changes": [],
        }
    )


def _env_job(
    organization, workspace, *, run_test=None, state=None, payload=None, **fields
):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"env-cascade-{uuid.uuid4()}",
        request_digest=_sha("0"),
        schema_version="1.4",
        payload={} if payload is None else payload,
        state=state or HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
        **fields,
    )


def test_delete_environment_cascades_to_all_owned_children(
    auth_client, organization, workspace, archives
):
    env_rel = _env_release(organization)
    suite = _suite_release(archives, env_rel, ["gone", "kept"])
    composition = _hosted_composition(organization, workspace, suite)
    run, _created = create_selected_harness_run(
        composition,
        scenario_keys=["gone", "kept"],
        trials=1,
        idempotency_key=f"run-{uuid.uuid4()}",
    )

    run_test = composition.run_test
    assert run_test is not None
    agent_version = run_test.agent_version
    assert agent_version is not None
    spec = HostedAgentSpec.no_workspace_objects.get(agent_version=agent_version)
    rel_comp = composition.payload["metadata"]["release_composition"]
    binding_digest = rel_comp["binding"]["digest"]
    binding = HarnessAgentBinding.no_workspace_objects.get(
        organization=organization, digest=binding_digest
    )
    registrations = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=composition)
    )
    assert len(registrations) == 2
    scenarios = list(run_test.scenarios.all())
    assert len(scenarios) == 1
    scenario = scenarios[0]
    assert scenario.dataset_id is not None
    dataset_id = scenario.dataset_id
    assert scenario.simulator_agent_id is not None
    simulator_id = scenario.simulator_agent_id
    execution_id = run.test_execution_id
    assert execution_id is not None
    call_ids = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=execution_id
        ).values_list("id", flat=True)
    )
    assert len(call_ids) == 2

    with patch(CANCEL):
        response = auth_client.delete(f"{ENVIRONMENTS}{composition.id}/")

    assert response.status_code == 204
    assert HostedHarnessJob._base_manager.get(id=composition.id).deleted is True
    deleted_run_test = RunTest._base_manager.get(id=run_test.id)
    assert deleted_run_test.deleted is True
    assert deleted_run_test.deleted_at is not None

    deleted_execution = TestExecutionModel._base_manager.get(id=execution_id)
    assert deleted_execution.deleted is True
    assert deleted_execution.deleted_at is not None

    deleted_calls = list(CallExecution._base_manager.filter(id__in=call_ids))
    assert len(deleted_calls) == 2
    assert all(call.deleted and call.deleted_at is not None for call in deleted_calls)

    reg_ids = [reg.id for reg in registrations]
    deleted_regs = list(HostedHarnessScenario._base_manager.filter(id__in=reg_ids))
    assert all(reg.deleted and reg.deleted_at is not None for reg in deleted_regs)

    deleted_scenario = Scenarios._base_manager.get(id=scenario.id)
    assert deleted_scenario.deleted is True
    assert deleted_scenario.deleted_at is not None

    deleted_dataset = Dataset._base_manager.get(id=dataset_id)
    assert deleted_dataset.deleted is True
    assert deleted_dataset.deleted_at is not None

    deleted_simulator = SimulatorAgent._base_manager.get(id=simulator_id)
    assert deleted_simulator.deleted is True
    assert deleted_simulator.deleted_at is not None

    deleted_binding = HarnessAgentBinding._base_manager.get(id=binding.id)
    assert deleted_binding.deleted is True
    assert deleted_binding.deleted_at is not None

    deleted_spec = HostedAgentSpec._base_manager.get(id=spec.id)
    assert deleted_spec.deleted is True
    assert deleted_spec.deleted_at is not None

    # The user-managed agent definition and version stay intact.
    agent_def_id = agent_version.agent_definition_id
    assert AgentDefinition._base_manager.get(id=agent_def_id).deleted is False
    assert AgentVersion._base_manager.get(id=agent_version.id).deleted is False
    assert auth_client.delete(f"{ENVIRONMENTS}{composition.id}/").status_code == 404


def test_delete_environment_preserves_shared_binding_and_revives_after_last_delete(
    auth_client, organization, workspace, archives
):
    env_rel = _env_release(organization, letter="b")
    suite = _suite_release(archives, env_rel, ["s1"], letter="c")
    version = _provider_version(organization, workspace)
    connection = _provider_connection()
    binding_doc = _canonical_binding(version, connection, env_rel)

    env_a = releases.create_composition(
        organization,
        workspace,
        suite=suite,
        agent=connection,
        agent_version=version,
        name="Retail A",
        idempotency_key=f"compose-a-{uuid.uuid4()}",
        binding=binding_doc,
    )
    env_b = releases.create_composition(
        organization,
        workspace,
        suite=suite,
        agent=connection,
        agent_version=version,
        name="Retail B",
        idempotency_key=f"compose-b-{uuid.uuid4()}",
        binding=binding_doc,
    )
    binding = HarnessAgentBinding.no_workspace_objects.get(
        organization=organization, digest=binding_doc["digest"]
    )
    dataset_a_id = env_a.run_test.scenarios.get().dataset_id
    dataset_b_id = env_b.run_test.scenarios.get().dataset_id

    with patch(CANCEL):
        assert auth_client.delete(f"{ENVIRONMENTS}{env_a.id}/").status_code == 204

    assert Dataset._base_manager.get(id=dataset_a_id).deleted is True
    assert Dataset._base_manager.get(id=dataset_b_id).deleted is False
    assert HarnessAgentBinding._base_manager.get(id=binding.id).deleted is False

    with patch(CANCEL):
        assert auth_client.delete(f"{ENVIRONMENTS}{env_b.id}/").status_code == 204

    deleted_binding = HarnessAgentBinding._base_manager.get(id=binding.id)
    assert deleted_binding.deleted is True
    assert deleted_binding.deleted_at is not None

    # Re-composing the same binding digest revives the soft-deleted row cleanly.
    env_c = releases.create_composition(
        organization,
        workspace,
        suite=suite,
        agent=connection,
        agent_version=version,
        name="Retail C",
        idempotency_key=f"compose-c-{uuid.uuid4()}",
        binding=binding_doc,
    )
    assert env_c.deleted is False
    revived = HarnessAgentBinding._base_manager.get(id=binding.id)
    assert revived.deleted is False
    assert revived.deleted_at is None


def test_delete_environment_preserves_reused_user_scenario_dataset_and_simulator(
    organization, workspace
):
    agent_def = AgentDefinition.no_workspace_objects.create(
        agent_name="Reused Scenario Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    user_dataset = Dataset.no_workspace_objects.create(
        name="User Owned Dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
    )
    user_simulator = SimulatorAgent.no_workspace_objects.create(
        name="User Simulator",
        prompt="Simulate user.",
        voice_provider="livekit",
        voice_name="user-sim",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    reused_with_sim = Scenarios.no_workspace_objects.create(
        name="User Scenario With Sim",
        source="user prompt",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_def,
        organization=organization,
        workspace=workspace,
        dataset=user_dataset,
        simulator_agent=user_simulator,
        status=StatusType.COMPLETED.value,
    )
    run_test_1, _scenarios_1, _def_1 = provision_alk_sim_run_test(
        organization,
        workspace=workspace,
        name="Env Reusing Sim",
        scenario_ids=[reused_with_sim.id],
        agent_definition=agent_def,
        modality="text",
    )
    env_1 = _env_job(organization, workspace, run_test=run_test_1)
    reg_1 = HostedHarnessScenario.no_workspace_objects.create(
        job=env_1, scenario_key="reused-1", scenario=reused_with_sim
    )
    exec_1 = TestExecutionModel.no_workspace_objects.create(
        run_test=run_test_1,
        status=TestExecutionModel.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        agent_definition=agent_def,
        simulator_agent=user_simulator,
    )
    call_1 = CallExecution.no_workspace_objects.create(
        test_execution=exec_1,
        scenario=reused_with_sim,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
    )

    with patch(CANCEL):
        delete_environment(env_1)

    assert RunTest._base_manager.get(id=run_test_1.id).deleted is True
    assert TestExecutionModel._base_manager.get(id=exec_1.id).deleted is True
    assert CallExecution._base_manager.get(id=call_1.id).deleted is True
    assert HostedHarnessScenario._base_manager.get(id=reg_1.id).deleted is True
    assert Scenarios._base_manager.get(id=reused_with_sim.id).deleted is False
    assert Dataset._base_manager.get(id=user_dataset.id).deleted is False
    assert SimulatorAgent._base_manager.get(id=user_simulator.id).deleted is False

    # When a reused scenario lacks a simulator, provision creates an env-owned one.
    reused_no_sim = Scenarios.no_workspace_objects.create(
        name="User Scenario No Sim",
        source="user prompt",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_def,
        organization=organization,
        workspace=workspace,
        dataset=user_dataset,
        simulator_agent=None,
        status=StatusType.COMPLETED.value,
    )
    run_test_2, _scenarios_2, _def_2 = provision_alk_sim_run_test(
        organization,
        workspace=workspace,
        name="Env Own Sim",
        scenario_ids=[reused_no_sim.id],
        agent_definition=agent_def,
        modality="text",
    )
    assert run_test_2.simulator_agent_id is not None
    own_sim_id = run_test_2.simulator_agent_id
    env_2 = _env_job(organization, workspace, run_test=run_test_2)

    with patch(CANCEL):
        delete_environment(env_2)

    assert SimulatorAgent._base_manager.get(id=own_sim_id).deleted is True
    assert Scenarios._base_manager.get(id=reused_no_sim.id).deleted is False
    assert Dataset._base_manager.get(id=user_dataset.id).deleted is False


def test_deferred_delete_cascades_children_while_child_run_preserves_them(
    organization, workspace, archives
):
    env_rel = _env_release(organization, letter="d")
    suite = _suite_release(archives, env_rel, ["s1"], letter="f")
    composition = _hosted_composition(organization, workspace, suite, key="deferred")
    run, _created = create_selected_harness_run(
        composition,
        scenario_keys=["s1"],
        trials=1,
        idempotency_key=f"run-deferred-{uuid.uuid4()}",
    )

    run_test = composition.run_test
    assert run_test is not None
    scenario = run_test.scenarios.get()
    dataset_id = scenario.dataset_id
    simulator_id = scenario.simulator_agent_id
    assert dataset_id is not None
    assert simulator_id is not None
    spec = HostedAgentSpec.no_workspace_objects.get(
        agent_version=run_test.agent_version
    )
    rel_comp = composition.payload["metadata"]["release_composition"]
    binding_digest = rel_comp["binding"]["digest"]
    binding = HarnessAgentBinding.no_workspace_objects.get(
        organization=organization, digest=binding_digest
    )
    reg = HostedHarnessScenario.no_workspace_objects.get(job=composition)
    call = CallExecution.no_workspace_objects.get(
        test_execution_id=run.test_execution_id
    )

    # A child simulation run finishing deferred delete must never hide env children.
    run.state = HostedHarnessJob.State.CANCELED
    run.cancel_reason = DELETE_CANCEL_REASON
    run_fields = finish_deferred_delete(run)
    run.save(update_fields=[*run_fields, "state", "cancel_reason", "updated_at"])
    assert run_fields == ["deleted", "deleted_at"]
    assert RunTest._base_manager.get(id=run_test.id).deleted is False
    assert CallExecution._base_manager.get(id=call.id).deleted is False
    assert HostedHarnessScenario._base_manager.get(id=reg.id).deleted is False
    assert Dataset._base_manager.get(id=dataset_id).deleted is False
    assert SimulatorAgent._base_manager.get(id=simulator_id).deleted is False
    assert HarnessAgentBinding._base_manager.get(id=binding.id).deleted is False
    assert HostedAgentSpec._base_manager.get(id=spec.id).deleted is False

    # Deferred delete of the parent environment itself cascades to all children.
    composition.state = HostedHarnessJob.State.CANCELED
    composition.cancel_reason = DELETE_CANCEL_REASON
    env_fields = finish_deferred_delete(composition)
    composition.save(
        update_fields=[*env_fields, "state", "cancel_reason", "updated_at"]
    )
    assert env_fields == ["deleted", "deleted_at"]
    assert RunTest._base_manager.get(id=run_test.id).deleted is True
    assert CallExecution._base_manager.get(id=call.id).deleted is True
    assert HostedHarnessScenario._base_manager.get(id=reg.id).deleted is True
    assert Scenarios._base_manager.get(id=scenario.id).deleted is True
    assert Dataset._base_manager.get(id=dataset_id).deleted is True
    assert SimulatorAgent._base_manager.get(id=simulator_id).deleted is True
    assert HarnessAgentBinding._base_manager.get(id=binding.id).deleted is True
    assert HostedAgentSpec._base_manager.get(id=spec.id).deleted is True


def test_delete_environment_without_run_test_still_cascades_scenarios_binding_and_spec(
    organization, workspace
):
    env_rel = _env_release(organization, letter="1")
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name="No RunTest Hosted",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="Hosted agent spec",
        commit_message="Created for test",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    spec = HostedAgentSpec.no_workspace_objects.create(
        agent_version=version,
        digest=releases.canonical_digest(HOSTED_CONFIG),
        document=HOSTED_CONFIG,
    )
    binding_doc = releases.hosted_agent_binding(version, HOSTED_CONFIG, env_rel.digest)
    binding = HarnessAgentBinding.no_workspace_objects.create(
        organization=organization,
        digest=binding_doc["digest"],
        agent_version=version,
        environment=env_rel,
        mode=binding_doc["mode"],
        document=binding_doc,
    )
    environment = _env_job(
        organization,
        workspace,
        run_test=None,
        agent_version=version,
        payload={"metadata": {"release_composition": {"binding": binding_doc}}},
    )
    reg = HostedHarnessScenario.no_workspace_objects.create(
        job=environment, scenario_key="orphan-scenario"
    )

    with patch(CANCEL):
        delete_environment(environment)

    assert HostedHarnessScenario._base_manager.get(id=reg.id).deleted is True
    assert HarnessAgentBinding._base_manager.get(id=binding.id).deleted is True
    assert HostedAgentSpec._base_manager.get(id=spec.id).deleted is True


def test_delete_environment_preserves_shared_hosted_agent_spec(
    organization, workspace, archives
):
    env_rel = _env_release(organization, letter="2")
    suite = _suite_release(archives, env_rel, ["s1"], letter="3")
    env_a = _hosted_composition(organization, workspace, suite, key="shared-spec-a")
    assert env_a.run_test is not None
    version = env_a.run_test.agent_version
    assert version is not None
    spec = HostedAgentSpec.no_workspace_objects.get(agent_version=version)
    binding_doc = releases.hosted_agent_binding(
        version, dict(spec.document), env_rel.digest
    )
    env_b = releases.create_composition(
        organization,
        workspace,
        suite=suite,
        agent={"connector": releases.HOSTED_AGENT, "config": dict(spec.document)},
        agent_version=version,
        name="Desk Copy",
        idempotency_key=f"shared-spec-b-{uuid.uuid4()}",
        binding=binding_doc,
    )

    with patch(CANCEL):
        delete_environment(env_a)

    assert HostedAgentSpec._base_manager.get(id=spec.id).deleted is False

    with patch(CANCEL):
        delete_environment(env_b)

    assert HostedAgentSpec._base_manager.get(id=spec.id).deleted is True
