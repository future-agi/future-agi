import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Hands an environment whose design waits for approval (lib/design-review-seed.ts) to the agent version that seed
// saved, as a build started from the agent leaves it: no test linked (run_test NULL) and the job's agent_version set,
// so the agent owns it through OWNER in futureagi/simulate/selectors/agent_environments.py. Nothing runs, so the
// environment has no run. The environment gets its own name: that seed names it after the agent, and the Agents
// list's Used in column shows it beside the agent's name.
const SEED_SCRIPT = `
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import AgentVersion, HostedHarnessJob

organization_id = os.environ["SEED_ORG_ID"]
version = AgentVersion.no_workspace_objects.get(id=os.environ["SEED_AGENT_VERSION_ID"], organization_id=organization_id)
linked = HostedHarnessJob.no_workspace_objects.filter(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=organization_id, run_test__isnull=True
).update(agent_version=version, name=os.environ["SEED_ENVIRONMENT_NAME"])
if linked != 1:
    raise SystemExit("next steps seed: the environment was not handed to the agent version")
print(json.dumps({"agentDefinitionId": str(version.agent_definition_id)}))
`;

export interface EnvironmentOwnerSeed { agentDefinitionId: string }

export function giveEnvironmentToAgent(opts: {
  organizationId: string;
  environmentId: string;
  agentVersionId: string;
  environmentName: string;
}): EnvironmentOwnerSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-next-steps-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `next-steps-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_AGENT_VERSION_ID: opts.agentVersionId,
      SEED_ENVIRONMENT_NAME: opts.environmentName,
    }) as EnvironmentOwnerSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
