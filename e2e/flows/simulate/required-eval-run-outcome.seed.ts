import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Gives a seeded finished run (lib/simulate-seed.ts, seedHarnessEnvironment with completedRuns, one trial) the passed
// receipt its call sealed and a required evaluation the call failed. The stack starts no sandbox to run a trial, so the
// receipt is written here, kept twice as the ingest keeps it (hosted_harness_ingestion.py: HostedHarnessReceipt.body
// and the call's hosted_harness_receipt metadata).
const SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.test_execution import CallExecution
from simulate.services.hosted_harness_ingestion import (
    _sanitize_receipt_for_storage,
    receipt_outcome_status,
)
from simulate.utils.eval_summary import derive_kpi_output_type

options = json.loads(os.environ["SEED_OPTIONS"])
run = HostedHarnessJob.no_workspace_objects.select_related(
    "environment__run_test", "test_execution"
).get(id=options["runId"], organization_id=os.environ["SEED_ORG_ID"])
ended = run.test_execution.completed_at
started = ended - timedelta(seconds=15)
# What starting a run sets that completedRuns leaves out (hosted_harness.create_selected_harness_run).
TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
    agent_definition_id=run.environment.run_test.agent_definition_id, started_at=started
)
HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
    payload=run.environment.payload,
    current_attempt_number=1,
    current_stage="completed",
    terminal_at=ended,
)
attempt = HostedHarnessAttempt.no_workspace_objects.create(
    job=run,
    attempt_number=1,
    token_hash=uuid.uuid4().hex,
    fence_hash=uuid.uuid4().hex,
    expires_at=ended + timedelta(hours=1),
    state=HostedHarnessAttempt.State.COMPLETED,
    terminal_event_received=True,
)
trial = HostedHarnessExecution.no_workspace_objects.select_related(
    "source_scenario", "call_execution"
).get(job=run)
body = _sanitize_receipt_for_storage(
    {
        "scenario_key": trial.execution_key,
        "status": "passed",
        "call": {
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "duration_ms": 15000,
            "turns": 4,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
    }
)
HostedHarnessReceipt.no_workspace_objects.create(
    job=run,
    attempt=attempt,
    scenario=trial.source_scenario,
    execution=trial,
    attempt_number=1,
    digest="sha256:" + uuid.uuid4().hex * 2,
    status=body["status"],
    body=body,
)
template = EvalTemplate.objects.create(
    name=options["evalName"] + "-template",
    config={"prompt": "Judge the summary", "required_keys": ["summary"]},
    output_type_normalized="pass_fail",
    owner=OwnerChoices.USER.value,
    organization=run.environment.organization,
    workspace=run.environment.workspace,
)
config = SimulateEvalConfig.objects.create(
    name=options["evalName"],
    eval_template=template,
    run_test_id=run.environment.run_test_id,
    mapping={"summary": "call.call_summary"},
    config={"required": True},
    status=StatusType.COMPLETED.value,
)
call = trial.call_execution
CallExecution.no_workspace_objects.filter(id=call.id).update(
    started_at=started,
    ended_at=ended,
    completed_at=ended,
    duration_seconds=15,
    eval_outputs={
        str(config.id): {
            "status": "completed",
            "output": "Failed",
            "output_type": derive_kpi_output_type(template),
            "name": config.name,
            "reason": "The agent promised a refund it never issued.",
        },
    },
    call_metadata={
        **call.call_metadata,
        "hosted_harness_receipt": body,
        "harness_outcome_status": receipt_outcome_status(body),
        "eval_started": True,
        "eval_completed": True,
    },
)
print(json.dumps({"evalConfigId": str(config.id), "callId": str(call.id)}))
`;

export interface FailedRequiredEvalSeed { evalConfigId: string; callId: string }

export function seedPassedReceiptWithFailedRequiredEval(opts: {
  organizationId: string;
  runId: string;
  evalName: string;
}): FailedRequiredEvalSeed {
  const { organizationId, ...options } = opts;
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-required-eval-outcome-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `required-eval-outcome-${suffix}.py`, {
      SEED_ORG_ID: organizationId,
      SEED_OPTIONS: JSON.stringify(options),
    }) as FailedRequiredEvalSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
