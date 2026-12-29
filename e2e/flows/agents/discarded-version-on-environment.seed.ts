import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Finishes the stopped first build of flows/simulate/first-build-newer-version.seed.ts again on the versions
// lib/environment-seed.ts gave it, so a finished environment on v1 has a newer agent version v2, and leaves v2 as a
// check that found a credential missing leaves it: preflight_status failed, with a report that names it
// (futureagi/simulate/services/agent_version_steps.py check_failure reads that report).
const SEED_SCRIPT = `
import copy
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.hosted_harness import BUILD_PIN_KEY

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
payload = copy.deepcopy(environment.payload or {})
(payload.get("metadata") or {}).pop(BUILD_PIN_KEY, None)
HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
    state=HostedHarnessJob.State.COMPLETED,
    current_stage="completed",
    environment_version_id=os.environ["SEED_ENVIRONMENT_VERSION_ID"],
    suite_version_id=os.environ["SEED_SUITE_VERSION_ID"],
    payload=payload,
    terminal_at=None,
    failure=None,
)
failed = HarnessAgentVersionRuntime.no_workspace_objects.filter(
    agent_version_id=os.environ["SEED_FAILED_VERSION_ID"], organization_id=environment.organization_id
).update(
    preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
    preflight_report={"checks": [], "missing": ["ORDERS_API_KEY"]},
    preflighted_at=timezone.now(),
)
if failed != 1:
    raise SystemExit("failed version seed: the version has no side row")
print(json.dumps({"agentDefinitionId": str(environment.agent_version.agent_definition_id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface FailedVersionSeed { agentDefinitionId: string }

export function finishBuildWithFailedNewerVersion(opts: {
  organizationId: string;
  environmentId: string;
  environmentVersionId: string;
  suiteVersionId: string;
  failedVersionId: string;
}): FailedVersionSeed {
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `failed-version-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_ENVIRONMENT_VERSION_ID: opts.environmentVersionId,
    SEED_SUITE_VERSION_ID: opts.suiteVersionId,
    SEED_FAILED_VERSION_ID: opts.failedVersionId,
  }) as FailedVersionSeed;
}
