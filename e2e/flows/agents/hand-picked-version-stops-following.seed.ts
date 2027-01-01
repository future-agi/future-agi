import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Takes the stopped first build of flows/simulate/first-build-newer-version.seed.ts, whose agent has v1 and a checked
// v2, to where it follows production on v2: v2 is the agent's active version and v1 the archived one, as
// futureagi/simulate/services/agent_versions.py promote_to_production leaves them, and the environment's default, its
// build pin and its policy (harness_agent_versions.POLICY_KEY) name v2 and follow. A stopped build moves its default
// at once, where a finished one waits for a check no sandbox on this stack can run.
const SEED_SCRIPT = `
import copy
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.models import AgentVersion, HostedHarnessJob
from simulate.services.harness_agent_versions import POLICY_FOLLOW, POLICY_KEY, environment_owned
from simulate.services.hosted_harness import BUILD_PIN_KEY

environments = HostedHarnessJob.no_workspace_objects.filter(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
environment = environments.get()
previous = environment.agent_version
versions = AgentVersion.no_workspace_objects.filter(agent_definition_id=previous.agent_definition_id)
if environment_owned(previous.agent_definition_id):
    raise SystemExit("following environment seed: the agent has no production of its own")
versions.filter(id=previous.id).update(status=AgentVersion.StatusChoices.ARCHIVED)
promoted = versions.filter(id=os.environ["SEED_PRODUCTION_VERSION_ID"]).update(
    status=AgentVersion.StatusChoices.ACTIVE, activated_at=timezone.now()
)
if promoted != 1:
    raise SystemExit("following environment seed: the production version is not this agent's")
payload = copy.deepcopy(environment.payload or {})
payload["metadata"] = {
    **(payload.get("metadata") or {}),
    BUILD_PIN_KEY: os.environ["SEED_PRODUCTION_VERSION_ID"],
    POLICY_KEY: POLICY_FOLLOW,
}
environments.update(agent_version_id=os.environ["SEED_PRODUCTION_VERSION_ID"], payload=payload)
print(json.dumps({"agentDefinitionId": str(previous.agent_definition_id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface FollowingEnvironmentSeed { agentDefinitionId: string }

export function followProductionOn(opts: {
  organizationId: string;
  environmentId: string;
  productionVersionId: string;
}): FollowingEnvironmentSeed {
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `following-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_PRODUCTION_VERSION_ID: opts.productionVersionId,
  }) as FollowingEnvironmentSeed;
}
