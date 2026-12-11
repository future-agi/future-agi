import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

/**
 * Seeds a hosted Vapi connected agent with:
 * - encrypted v1 Vapi credentials (`ProviderCredentials` via `create_agent_version` + `make_production`)
 * - a linked Observe tracing project (`reserve_production_project`)
 * - one completed `HostedHarnessJob` environment testing v1 (so delete is blocked and names it)
 *
 * Connecting a real Vapi assistant hits the live Vapi API, which this stack does
 * not call. Seeding through the Django ORM with the product's own services keeps
 * encryption, runtime metadata, and environment links identical to production.
 * The minted secret strings are kept out of reports by callers.
 */
export interface AgentConnectionsSeed {
  agentDefinitionId: string;
  agentName: string;
  v1Id: string;
  vapiAssistantId: string;
  vapiSecret: string;
  retellAgentId: string;
  retellSecret: string;
  observeProjectId: string;
  observeProjectName: string;
  environmentId: string;
  environmentName: string;
}

const SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    RunTest,
    Scenarios,
)
from simulate.services.agent_versions import connected_payload
from simulate.services.harness_agent_versions import create_agent_version, make_production
from simulate.services.production_project import reserve_production_project


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]

    vapi_assistant_id = f"asst_e2e_vapi_{suffix}"
    vapi_secret = f"vapi-e2e-secret-{suffix}-9042"
    retell_agent_id = f"agent_e2e_retell_{suffix}"
    retell_secret = f"retell-e2e-secret-{suffix}-4411"
    agent_name = f"e2e-connections-{suffix}"
    env_name = f"e2e-blocker-env-{suffix}"
    project_name = f"e2e-conn-observe-{suffix}"

    agent = AgentDefinition.objects.create(
        agent_name=agent_name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id=vapi_assistant_id,
        inbound=True,
        target_speaks_first=False,
        description="e2e SIM-E2E-068 seed: hosted agent connections tab",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    payload = connected_payload(
        "vapi",
        target=vapi_assistant_id,
        inbound=True,
        speaks_first=False,
        prompt="You help callers with billing questions.",
    )
    v1 = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={"kind": "provider"},
        prompt="You help callers with billing questions.",
        agent_payload=payload,
        secret_values={"VAPI_API_KEY": vapi_secret},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        activate=False,
    )
    make_production(v1)
    project = reserve_production_project(
        agent_definition=agent, name=project_name, workspace=workspace
    )

    scenario = Scenarios.objects.create(
        name=f"e2e-conn-scenario-{suffix}",
        description="e2e SIM-E2E-068 scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-conn-run-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    env = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        agent_version=v1,
        name=env_name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"source": {"kind": "provider"}, "metadata": {"name": env_name}},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
    )

    print(json.dumps({
        "agentDefinitionId": str(agent.id),
        "agentName": agent_name,
        "v1Id": str(v1.id),
        "vapiAssistantId": vapi_assistant_id,
        "vapiSecret": vapi_secret,
        "retellAgentId": retell_agent_id,
        "retellSecret": retell_secret,
        "observeProjectId": str(project.id),
        "observeProjectName": project.name,
        "environmentId": str(env.id),
        "environmentName": env_name,
    }))


main()
`;

export function seedHostedConnectionsAgent(opts: {
  organizationId: string;
  workspaceId: string;
}): AgentConnectionsSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-sim68-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `agent-connections-seed-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
    }) as AgentConnectionsSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
