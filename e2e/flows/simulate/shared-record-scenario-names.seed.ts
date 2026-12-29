import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Pinned from futureagi/simulate/services/harness_scenarios.py (index_scenarios keeps a scenario's name on its own row,
// and _as_pinned reads a pinned run's names from its suite members). The run's agent, start and payload are set as
// flows/simulate/evidence-missing-call.seed.ts sets them.
const SEED_SCRIPT = `
import json
import os
from datetime import timedelta

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import (
    HarnessSuiteMember,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.test_execution import CallExecution

names = json.loads(os.environ["SEED_NAMES"])
run = HostedHarnessJob.no_workspace_objects.select_related(
    "environment__run_test", "test_execution"
).get(id=os.environ["SEED_RUN_ID"], organization_id=os.environ["SEED_ORG_ID"])
ended = run.test_execution.completed_at
started = ended - timedelta(seconds=15)
TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
    agent_definition_id=run.environment.run_test.agent_definition_id, started_at=started
)
HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
    payload=run.environment.payload, current_stage="completed", terminal_at=ended
)
call_ids = {}
for trial in HostedHarnessExecution.no_workspace_objects.select_related("source_scenario").filter(job=run):
    key = trial.source_scenario.scenario_key
    HostedHarnessScenario.no_workspace_objects.filter(id=trial.source_scenario_id).update(name=names[key])
    member = HarnessSuiteMember.no_workspace_objects.get(
        suite_version_id=run.suite_version_id, scenario_key=key
    )
    HarnessSuiteMember.no_workspace_objects.filter(id=member.id).update(
        content={**member.content, "name": names[key]}
    )
    CallExecution.no_workspace_objects.filter(id=trial.call_execution_id).update(
        started_at=started, ended_at=ended, completed_at=ended, duration_seconds=15
    )
    call_ids[key] = str(trial.call_execution_id)
print(json.dumps(call_ids))
`;

export function nameRunScenarios(opts: {
  organizationId: string;
  runId: string;
  names: Record<string, string>;
}): Record<string, string> {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-shared-record-names-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `shared-record-names-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_RUN_ID: opts.runId,
      SEED_NAMES: JSON.stringify(opts.names),
    }) as Record<string, string>;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
