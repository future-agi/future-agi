import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Leaves a finished environment on v1 with a move to v2 still waiting on its check, as Make default on v2 leaves it.
// The first call finishes the stopped first build of flows/simulate/first-build-newer-version.seed.ts on the versions
// lib/environment-seed.ts gave it; every call then asks for the move through the product's own
// futureagi/simulate/services/harness_versioning/versions.py move_agent_default. Only validation._dispatch is
// replaced: it starts the check's workflow, and the stack has no sandbox to run it, so the check would end at once.
const SEED_SCRIPT = `
import copy
import json
import os
import sys
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import AgentVersion, HostedHarnessJob
from simulate.services.harness_versioning import validation
from simulate.services.harness_versioning.versions import move_agent_default
from simulate.services.hosted_harness import BUILD_PIN_KEY

environments = HostedHarnessJob.no_workspace_objects.filter(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
environment = environments.get()
if environment.state == HostedHarnessJob.State.FAILED:
    payload = copy.deepcopy(environment.payload or {})
    (payload.get("metadata") or {}).pop(BUILD_PIN_KEY, None)
    environments.update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        environment_version_id=os.environ["SEED_ENVIRONMENT_VERSION_ID"],
        suite_version_id=os.environ["SEED_SUITE_VERSION_ID"],
        payload=payload,
        terminal_at=None,
        failure=None,
    )
    environment = environments.get()
target = AgentVersion.no_workspace_objects.get(
    id=os.environ["SEED_NEXT_VERSION_ID"], organization_id=environment.organization_id
)
with mock.patch.object(validation, "_dispatch"):
    _, check = move_agent_default(environment, target.id, expected_default_id=environment.agent_version_id)
if check is None or check.job is None:
    raise SystemExit("waiting move seed: the move did not wait for a check; is HARNESS_BUNDLE_CERTIFY_ENABLED on?")
print(json.dumps({"agentDefinitionId": str(target.agent_definition_id), "checkJobId": str(check.job.id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface WaitingMoveSeed { agentDefinitionId: string; checkJobId: string }

export function leaveMoveWaiting(opts: {
  organizationId: string;
  environmentId: string;
  environmentVersionId: string;
  suiteVersionId: string;
  nextVersionId: string;
}): WaitingMoveSeed {
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `waiting-move-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_ENVIRONMENT_VERSION_ID: opts.environmentVersionId,
    SEED_SUITE_VERSION_ID: opts.suiteVersionId,
    SEED_NEXT_VERSION_ID: opts.nextVersionId,
  }) as WaitingMoveSeed;
}
