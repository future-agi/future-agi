import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// Puts a second environment (lib/environment-seed.ts) on the agent of a first one, then leaves it as
// futureagi/simulate/services/hosted_harness.py request_cancellation leaves an environment a person asked to cancel
// while its sandbox is still being removed: cleaning_up, cancel_requested_at set, cancel_reason user_canceled. It
// refuses an environment whose attempt names a sandbox: the stack cannot remove one, and delete_environment then hides
// the environment whatever its cancel_reason is.
const SEED_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import AgentVersion, HostedHarnessAttempt, HostedHarnessJob, RunTest

organization_id = os.environ["SEED_ORG_ID"]
version = AgentVersion.no_workspace_objects.get(id=os.environ["SEED_AGENT_VERSION_ID"], organization_id=organization_id)
environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=organization_id
)
attempts = HostedHarnessAttempt.no_workspace_objects.filter(job=environment)
if attempts.exclude(provider_ref__isnull=True).exclude(provider_ref="").exists():
    raise SystemExit("cancelling environment seed: an attempt names a sandbox")
linked = RunTest.objects.filter(id=environment.run_test_id).update(agent_definition_id=version.agent_definition_id)
if linked != 1:
    raise SystemExit("cancelling environment seed: the environment has no test")
HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
    agent_version=version,
    state=HostedHarnessJob.State.CLEANING_UP,
    current_stage=HostedHarnessJob.State.CLEANING_UP,
    cancel_requested_at=timezone.now(),
    cancel_reason=USER_CANCELED,
    terminal_at=None,
)
print(json.dumps({"agentDefinitionId": str(version.agent_definition_id)}))
sys.stdout.flush()
os._exit(0)
`;

export interface CancellingEnvironmentSeed { agentDefinitionId: string }

export function leaveEnvironmentCancelling(opts: {
  organizationId: string;
  environmentId: string;
  agentVersionId: string;
}): CancellingEnvironmentSeed {
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `cancelling-environment-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_AGENT_VERSION_ID: opts.agentVersionId,
  }) as CancellingEnvironmentSeed;
}
