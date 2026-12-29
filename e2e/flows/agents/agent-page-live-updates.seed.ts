import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from '../../lib/simulate-seed';

// The stack starts no sandbox, so these scripts write what a build and a run leave as they progress. REWIND puts a
// built environment (lib/environment-seed.ts, agentVersion: true) back to building with .update(), which sends no
// event. The other two write with .save(), whose post_save receiver (futureagi/simulate/signals.py,
// _HARNESS_JOB_NOTIFY_FIELDS) publishes the live event an open page listens for, and save the same fields again 3 s
// later, for a page whose socket joined its group after the first event. The run's rows are the ones
// lib/harness_environment_seed.py _seed_completed_runs writes, still running.
const SETUP = `
import json
import os
import sys
import time

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.models import HostedHarnessJob, TestExecution


def save_twice(job, fields):
    job.save(update_fields=[*fields, "updated_at"])
    time.sleep(3)
    job.save(update_fields=[*fields, "updated_at"])


def finish(result):
    print(json.dumps(result))
    sys.stdout.flush()
    os._exit(0)


environment = HostedHarnessJob.no_workspace_objects.select_related("agent_version").get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
`;

const REWIND_SCRIPT = `${SETUP}
HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
    state=HostedHarnessJob.State.PROVISIONING, current_stage="building_environment", terminal_at=None
)
finish({"agentDefinitionId": str(environment.agent_version.agent_definition_id)})
`;

const FINISH_BUILD_SCRIPT = `${SETUP}
import uuid
from datetime import timedelta

now = timezone.now()
execution = TestExecution.no_workspace_objects.create(
    run_test_id=environment.run_test_id,
    agent_definition_id=environment.agent_version.agent_definition_id,
    agent_version=environment.agent_version,
    status=TestExecution.ExecutionStatus.RUNNING,
    total_scenarios=environment.scenario_count,
    total_calls=environment.scenario_count,
    started_at=now,
)
run = HostedHarnessJob.no_workspace_objects.create(
    organization=environment.organization,
    workspace=environment.workspace,
    environment=environment,
    run_test_id=environment.run_test_id,
    test_execution=execution,
    agent_version=environment.agent_version,
    environment_version=environment.environment_version,
    suite_version=environment.suite_version,
    run_id=uuid.uuid4(),
    idempotency_key=f"e2e-live-run-{environment.id}",
    request_digest="sha256:e2e",
    schema_version="1",
    payload={},
    state=HostedHarnessJob.State.RUNNING,
    current_stage="running",
    seed=1,
    scenario_count=environment.scenario_count,
    artifact_level="minimal",
    max_artifact_bytes=1024,
    deadline_at=now + timedelta(hours=1),
)
environment.state = HostedHarnessJob.State.COMPLETED
environment.current_stage = "completed"
environment.terminal_at = now
save_twice(environment, ["state", "current_stage", "terminal_at"])
finish({"runId": str(run.id), "testExecutionId": str(execution.id)})
`;

const FINISH_RUN_SCRIPT = `${SETUP}
run = HostedHarnessJob.no_workspace_objects.get(id=os.environ["SEED_RUN_ID"], environment=environment)
now = timezone.now()
ended = TestExecution.no_workspace_objects.filter(
    id=run.test_execution_id, status=TestExecution.ExecutionStatus.RUNNING
).update(
    status=TestExecution.ExecutionStatus.COMPLETED, completed_calls=run.scenario_count, completed_at=now, updated_at=now
)
if ended != 1:
    raise SystemExit("finished run seed: the run is not running")
run.state = HostedHarnessJob.State.COMPLETED
run.current_stage = "completed"
run.completed_count = run.scenario_count
run.terminal_at = now
save_twice(run, ["state", "current_stage", "completed_count", "terminal_at"])
finish({"runId": str(run.id)})
`;

export interface BuildingEnvironmentSeed { agentDefinitionId: string }
export interface StartedRunSeed { runId: string; testExecutionId: string }

export interface EnvironmentRef { organizationId: string; environmentId: string }

const run = (script: string, name: string, environment: EnvironmentRef, env: Record<string, string> = {}) =>
  runEnvironmentScript(resolveBackendContainer(), script, `${name}-${seedSuffix()}.pyz`, {
    SEED_ORG_ID: environment.organizationId,
    SEED_ENVIRONMENT_ID: environment.environmentId,
    ...env,
  });

export const rewindToBuilding = (environment: EnvironmentRef) =>
  run(REWIND_SCRIPT, 'live-rewind', environment) as BuildingEnvironmentSeed;

export const finishBuildAndStartRun = (environment: EnvironmentRef) =>
  run(FINISH_BUILD_SCRIPT, 'live-build', environment) as StartedRunSeed;

export const finishRun = (environment: EnvironmentRef, runId: string) => {
  run(FINISH_RUN_SCRIPT, 'live-run', environment, { SEED_RUN_ID: runId });
};
