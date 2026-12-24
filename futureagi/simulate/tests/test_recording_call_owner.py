"""The organization an SDK run's recordings belong to, from the database.

A recording an SDK run uploads is kept at
``alk-sim/recordings/<call>/<kind>/<sha>.<ext>``; the audio readers find its
organization through the call's test run (``_organization_of_call``). Names
and ids are synthetic.
"""

import pytest

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, CallExecution, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from tfc.utils.storage import (
    _organization_of_call,
    is_unowned_recording_key,
    own_storage_key_of_other_org,
    own_storage_key_organization,
)
from tracer.models.project import Project

DIGEST = "0f" * 32
# An id no call has.
UNKNOWN = "7c7c7c7c-7c7c-4c7c-8c7c-7c7c7c7c7c7c"


def _call(organization, workspace) -> CallExecution:
    agent_definition: AgentDefinition = AgentDefinition.objects.create(
        agent_name="Synthetic recording agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for recording owner tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario: Scenarios = Scenarios.objects.create(
        name="Synthetic recording scenario",
        description="Scenario for recording owner tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test: RunTest = RunTest.objects.create(
        name="Synthetic recording run",
        description="Run for recording owner tests",
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution: SimulationTestExecution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_definition,
    )
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )


def _recording(call_id: object) -> str:
    return f"alk-sim/recordings/{call_id}/combined/{DIGEST}.wav"


def _project(organization: Organization, name: str, **fields) -> Project:
    return Project.with_simulation.create(
        name=name,
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        **fields,
    )


@pytest.mark.django_db
class TestOrganizationOfCall:
    def test_a_call_names_the_organization_of_its_run(self, organization, workspace):
        other: Organization = Organization.objects.create(name="Synthetic other org")
        call: CallExecution = _call(organization, workspace)

        assert _organization_of_call(str(call.id)) == str(organization.id)
        assert not own_storage_key_of_other_org(_recording(call.id), organization.id)
        assert own_storage_key_of_other_org(_recording(call.id), other.id)

    def test_a_deleted_call_run_and_execution_still_name_it(
        self, organization, workspace
    ):
        other: Organization = Organization.objects.create(name="Synthetic other org")
        call: CallExecution = _call(organization, workspace)
        execution_id = call.test_execution_id
        run_test_id = SimulationTestExecution.objects.get(id=execution_id).run_test_id
        CallExecution._base_manager.filter(id=call.id).update(deleted=True)
        SimulationTestExecution._base_manager.filter(id=execution_id).update(
            deleted=True
        )
        RunTest._base_manager.filter(id=run_test_id).update(deleted=True)

        assert _organization_of_call(str(call.id)) == str(organization.id)
        assert own_storage_key_of_other_org(_recording(call.id), other.id)
        assert not own_storage_key_of_other_org(_recording(call.id), organization.id)

    @pytest.mark.parametrize("project", ["none", "simulation", "other_organization"])
    def test_the_agents_project_does_not_change_it(
        self, organization, workspace, project
    ):
        # The run's organization decides, whatever project the agent has: none,
        # its simulation project, or a project of another organization.
        other: Organization = Organization.objects.create(name="Synthetic other org")
        call: CallExecution = _call(organization, workspace)
        agent_id = SimulationTestExecution.objects.get(
            id=call.test_execution_id
        ).agent_definition_id
        if project == "simulation":
            _project(
                organization,
                "synthetic-simulation-project",
                simulation_agent_id=agent_id,
            )
        elif project == "other_organization":
            elsewhere: Project = _project(other, "synthetic-other-project")
            AgentDefinition._base_manager.filter(id=agent_id).update(
                production_project=elsewhere
            )

        assert _organization_of_call(str(call.id)) == str(organization.id)
        assert own_storage_key_of_other_org(_recording(call.id), other.id)
        assert not own_storage_key_of_other_org(_recording(call.id), organization.id)

    def test_a_voice_calls_recording_belongs_to_the_calls_organization(
        self, organization, workspace
    ):
        call: CallExecution = _call(organization, workspace)

        for key in (
            # LiveKit; Vapi, Retell and Bland for an agent with no project; a
            # writer that knew no organization.
            f"call-recordings/{organization.id}/{call.id}/1_recording.mp3",
            f"call-recordings/unknown-project/vapi/{call.id}/v1-recording.wav",
            f"call-recordings/{call.id}/1_recording.mp3",
        ):
            assert own_storage_key_organization(key) == str(organization.id), key
        no_call: str = f"call-recordings/unknown-project/vapi/{UNKNOWN}/v1.wav"
        assert own_storage_key_organization(no_call) is None

    def test_only_an_id_that_is_nobodys_makes_a_recording_unowned(
        self, organization, workspace
    ):
        call: CallExecution = _call(organization, workspace)
        project: Project = _project(organization, "synthetic-recordings")
        CallExecution._base_manager.filter(id=call.id).update(deleted=True)
        Project.with_simulation.filter(id=project.id).update(deleted=True)

        # A deleted call or project still names its organization.
        for owner in (call.id, project.id, organization.id):
            for spelling in (str(owner), str(owner).upper(), owner.hex):
                key: str = f"call-recordings/{spelling}/1_recording.mp3"
                assert not is_unowned_recording_key(key), key
        # The voice provider's own call id, a UUID or not.
        for provider_call in (UNKNOWN, "call_0f0f0f0f0f0f0f0f"):
            key = f"call-recordings/{provider_call}/1_recording.mp3"
            assert is_unowned_recording_key(key), key

    def test_an_id_no_call_has_names_none(self, organization):
        assert _organization_of_call(UNKNOWN) is None
        assert _organization_of_call(None) is None
        # Every key there names its call: an unknown call is not the reader's.
        assert own_storage_key_of_other_org(_recording(UNKNOWN), organization.id)
