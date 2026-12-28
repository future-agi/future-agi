import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Gives a seeded finished run (lib/simulate-seed.ts, seedHarnessEnvironment with completedRuns, one trial on each of
// three scenarios) the receipts of three calls that ended without a score. The harness reports the first two alike,
// with domain simulator and code evidence_missing:
// - fresh: stored through the ingest's own _sanitize_receipt_for_storage, as a receipt that arrives now;
// - stored: written as the ingest stored it before evidence_missing had its own domain and copy;
// - caller: the simulated caller really stalled (simulator_stalled), stored through the same ingest function.
// The stack starts no sandbox to run a trial, so the receipts are written here, each kept twice as the ingest keeps it
// (hosted_harness_ingestion.py: HostedHarnessReceipt.body and the call's hosted_harness_receipt metadata).
const SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.models.test_execution import CallExecution
from simulate.services.harness_failure_attribution import public_sentence_for_receipt_failure
from simulate.services.hosted_harness_ingestion import (
    _sanitize_receipt_for_storage,
    receipt_outcome_status,
)

EVIDENCE_MISSING = {
    "domain": "simulator",
    "stage": "running",
    "code": "evidence_missing",
    "message": "tool capture failed for this scenario's call",
}
CALLER_STALLED = {
    "domain": "simulator",
    "stage": "running",
    "code": "simulator_stalled",
    "message": "the simulated caller stopped responding",
}
GENERIC_ERROR = "Something went wrong on our side."

run = HostedHarnessJob.no_workspace_objects.select_related(
    "environment__run_test", "test_execution"
).get(id=os.environ["SEED_RUN_ID"], organization_id=os.environ["SEED_ORG_ID"])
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
trials = {
    trial.source_scenario.scenario_key: trial
    for trial in HostedHarnessExecution.no_workspace_objects.select_related(
        "source_scenario", "call_execution"
    ).filter(job=run)
}
call_ids = {}
for name, failure in (
    ("fresh", EVIDENCE_MISSING),
    ("stored", EVIDENCE_MISSING),
    ("caller", CALLER_STALLED),
):
    trial = trials[os.environ[f"SEED_{name.upper()}_KEY"]]
    call = trial.call_execution
    reported = {
        "scenario_key": trial.execution_key,
        "status": "errored",
        "call": {
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "duration_ms": 15000,
            "turns": 4,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
        "failure": failure,
    }
    body = reported if name == "stored" else _sanitize_receipt_for_storage(reported)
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
    CallExecution.no_workspace_objects.filter(id=call.id).update(
        started_at=started,
        ended_at=ended,
        completed_at=ended,
        duration_seconds=15,
        error_message=(
            GENERIC_ERROR
            if name == "stored"
            else public_sentence_for_receipt_failure(body["failure"])
        ),
        call_metadata={
            **call.call_metadata,
            "hosted_harness_receipt": body,
            "harness_outcome_status": receipt_outcome_status(body),
        },
    )
    call_ids[name] = str(call.id)
print(json.dumps(call_ids))
`;

export interface UnscoredCallsSeed { fresh: string; stored: string; caller: string }

export function seedUnscoredCalls(opts: {
  organizationId: string;
  runId: string;
  keys: UnscoredCallsSeed;
}): UnscoredCallsSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-evidence-missing-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `evidence-missing-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_RUN_ID: opts.runId,
      SEED_FRESH_KEY: opts.keys.fresh,
      SEED_STORED_KEY: opts.keys.stored,
      SEED_CALLER_KEY: opts.keys.caller,
    }) as UnscoredCallsSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
