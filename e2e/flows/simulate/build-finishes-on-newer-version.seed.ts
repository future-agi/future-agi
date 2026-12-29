import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Both scripts act on the stopped first build of first-build-newer-version.seed.ts, whose agent has v1 and a checked
// v2. The first makes that agent the environment's own, as a build that made its agent leaves it
// (definition_owner in futureagi/simulate/services/harness_agent_versions.py environment_owned).
const OWN_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
definition_id = environment.agent_version.agent_definition_id
runtimes = HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_definition_id=definition_id)
for runtime in runtimes:
    runtime.agent_payload = {**(runtime.agent_payload or {}), "definition_owner": "environment"}
    runtime.save(update_fields=["agent_payload", "updated_at"])
if runtimes.count() != 2:
    raise SystemExit("environment-owned agent seed: expected the side rows of v1 and v2")
print(json.dumps({"agentDefinitionId": str(definition_id)}))
sys.stdout.flush()
os._exit(0)
`;

// The second resumes the build on v2 and finishes it through the product's own services: move_build_to, which every
// resume with changed settings calls (services/harness_design_review.py), then record_authoring on the archive
// lib/environment-seed.ts packed for this environment, which records the first build's versions. The stack starts no
// sandbox, so only the states around the two calls are written here.
const FINISH_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.harness_design_review import move_build_to
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import record_authoring

environments = HostedHarnessJob.no_workspace_objects.filter(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
environments.update(
    state=HostedHarnessJob.State.RUNNING, current_stage="building_environment", terminal_at=None, failure=None
)
environment = environments.get()
if environment.environment_version_id is not None:
    raise SystemExit("finished build seed: the build already recorded its versions")
runtime = HarnessAgentVersionRuntime.no_workspace_objects.select_related("agent_version").get(
    agent_version_id=os.environ["SEED_NEXT_VERSION_ID"], organization_id=environment.organization_id
)
move_build_to(environment, runtime)
archive = archives.get_archive(environment.payload["metadata"]["authoring_object_key"])
if record_authoring(environment, archive, origin="authoring") is None:
    raise SystemExit("finished build seed: no versions were recorded; is HARNESS_VERSIONING_ENABLED on?")
environments.update(state=HostedHarnessJob.State.COMPLETED, current_stage="completed")
print(json.dumps({"finished": str(environment.id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface OwnedAgentSeed { agentDefinitionId: string }

export function giveAgentToEnvironment(opts: { organizationId: string; environmentId: string }): OwnedAgentSeed {
  return runEnvironmentScript(resolveBackendContainer(), OWN_SCRIPT, `owned-agent-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
  }) as OwnedAgentSeed;
}

export function finishBuildOnVersion(opts: {
  organizationId: string;
  environmentId: string;
  nextVersionId: string;
}): void {
  runEnvironmentScript(resolveBackendContainer(), FINISH_SCRIPT, `finished-build-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_NEXT_VERSION_ID: opts.nextVersionId,
  });
}
