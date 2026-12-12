import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Turns a seeded built environment (lib/environment-seed.ts, agentVersion: true) into a first build that stopped
// before it finished, as a failed /health check leaves one: state failed, no environment or suite version, its build
// pinned to v1 (metadata.build_agent_version_id, hosted_harness.BUILD_PIN_KEY). Then saves v2 of the same agent with
// its check passed, as a pushed fix the connected agent synced. The stack starts no sandbox to check a version, so
// v2 is made with activate=False (nothing queued) and its check is marked passed, the state preflight_agent_version
// leaves (simulate/tests/test_harness_first_build_offer.py::_stopped_first_build builds the same state).
const SEED_SCRIPT = `
import copy
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.hosted_harness import BUILD_PIN_KEY

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
v1 = environment.agent_version
v2 = create_agent_version(
    v1.agent_definition,
    parent=v1,
    env=environment,
    prompt=f"You are the support agent, fixed in {os.environ['SEED_SUFFIX']}.",
    trigger="prompt",
    activate=False,
    force_new=True,
)
HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=v2).update(
    preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    preflighted_at=timezone.now(),
)
payload = copy.deepcopy(environment.payload or {})
metadata = payload.setdefault("metadata", {})
metadata[BUILD_PIN_KEY] = str(v1.id)
HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
    state=HostedHarnessJob.State.FAILED,
    current_stage="failed",
    environment_version=None,
    suite_version=None,
    payload=payload,
    terminal_at=timezone.now(),
    failure={
        "domain": "agent",
        "stage": "validating_environment",
        "code": "health_check_failed",
        "message": "The agent did not answer its health check.",
        "retryable": True,
    },
)
print(json.dumps({"v1": str(v1.id), "v2": str(v2.id), "v2Number": v2.version_number}))
`;

export interface StoppedFirstBuildSeed { v1: string; v2: string; v2Number: number }

export function seedStoppedFirstBuild(opts: { organizationId: string; environmentId: string }): StoppedFirstBuildSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-first-build-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `first-build-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_SUFFIX: suffix,
    }) as StoppedFirstBuildSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
