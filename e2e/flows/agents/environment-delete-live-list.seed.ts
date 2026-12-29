import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Puts a second environment (lib/environment-seed.ts) on the agent of a first one: its test runs that agent and its
// default agent version is that agent's version, which is how OWNER in
// futureagi/simulate/selectors/agent_environments.py reads which environments test an agent.
const SEED_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import AgentVersion, HostedHarnessJob, RunTest

organization_id = os.environ["SEED_ORG_ID"]
version = AgentVersion.no_workspace_objects.get(id=os.environ["SEED_AGENT_VERSION_ID"], organization_id=organization_id)
environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=organization_id
)
linked = RunTest.objects.filter(id=environment.run_test_id).update(agent_definition_id=version.agent_definition_id)
if linked != 1:
    raise SystemExit("shared agent seed: the environment has no test")
HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(agent_version=version)
print(json.dumps({"agentDefinitionId": str(version.agent_definition_id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface SharedAgentSeed { agentDefinitionId: string }

export function putEnvironmentOnAgent(opts: {
  organizationId: string;
  environmentId: string;
  agentVersionId: string;
}): SharedAgentSeed {
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `shared-agent-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_AGENT_VERSION_ID: opts.agentVersionId,
  }) as SharedAgentSeed;
}
