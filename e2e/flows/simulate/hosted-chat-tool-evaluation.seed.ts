import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Pinned from futureagi/ee/agenthub/tool_eval_agent/adapters.py (_recorded_tool_call_rows reads
// provider_call_data.livekit.tool_calls) and futureagi/simulate/services/regrade_snapshot.py (GRADING_SNAPSHOT_KEY).
const SEED_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.regrade_snapshot import GRADING_SNAPSHOT_KEY, build_grading_snapshot

run_test = RunTest.no_workspace_objects.get(
    id=os.environ["SEED_RUN_TEST_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
execution = TestExecution.objects.get(id=os.environ["SEED_EXECUTION_ID"], run_test_id=run_test.id)
call = CallExecution.objects.get(id=os.environ["SEED_CALL_ID"], test_execution_id=execution.id)
call.provider_call_data = {
    "livekit": {"tool_calls": [{**json.loads(os.environ["SEED_TOOL_CALL"]), "call_execution_id": str(call.id)}]}
}
call.save(update_fields=["provider_call_data"])
execution.execution_metadata = {
    **(execution.execution_metadata or {}),
    GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test),
}
execution.save(update_fields=["execution_metadata"])
print(json.dumps({"runTestName": run_test.name, "snapshot": execution.execution_metadata[GRADING_SNAPSHOT_KEY]}))
sys.stdout.flush()
sys.stderr.flush()
os._exit(0)
`;

export interface RecordedToolCall {
  name: string;
  tool_call_id: string;
  arguments: Record<string, unknown>;
  result: Record<string, unknown>;
  start_time_ms: number;
}

export interface RecordedToolCallSeed {
  runTestName: string;
  snapshot: { eval_hashes: Record<string, string>; enable_tool_evaluation: boolean };
}

export function seedRecordedToolCall(opts: {
  organizationId: string;
  runTestId: string;
  executionId: string;
  callId: string;
  toolCall: RecordedToolCall;
}): RecordedToolCallSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-hosted-tool-call-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `hosted-tool-call-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_RUN_TEST_ID: opts.runTestId,
      SEED_EXECUTION_ID: opts.executionId,
      SEED_CALL_ID: opts.callId,
      SEED_TOOL_CALL: JSON.stringify(opts.toolCall),
    }) as RecordedToolCallSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
