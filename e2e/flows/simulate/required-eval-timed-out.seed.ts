import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// futureagi/simulate/services/scoring_status.py close_due_scoring: the row the scoring sweep stores on a finished call
// whose evaluation made no progress.
const SEED_SCRIPT = `
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.utils import timezone

from simulate.models import SimulateEvalConfig
from simulate.models.test_execution import CallExecution
from simulate.services.scoring_status import REASON_EVAL_TIMED_OUT_RUNNING

options = json.loads(os.environ["SEED_OPTIONS"])
config = SimulateEvalConfig.objects.get(
    id=options["evalConfigId"], run_test__organization_id=os.environ["SEED_ORG_ID"]
)
config.config = {"required": True}
config.save(update_fields=["config"])
call = CallExecution.objects.get(
    id=options["callId"], test_execution__run_test_id=config.run_test_id
)
call.eval_outputs = {
    **call.eval_outputs,
    str(config.id): {
        "output": None,
        "reason": REASON_EVAL_TIMED_OUT_RUNNING,
        "output_type": None,
        "name": config.name,
        "status": "timed_out",
        "timestamp": timezone.now().isoformat(),
    },
}
call.save(update_fields=["eval_outputs"])
print(json.dumps({"evalConfigId": str(config.id), "callId": str(call.id)}))
`;

export function seedTimedOutRequiredEval(opts: {
  organizationId: string;
  evalConfigId: string;
  callId: string;
}): void {
  const { organizationId, ...options } = opts;
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-timed-out-eval-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    runSeedScript(container, scriptPath, `timed-out-eval-${suffix}.py`, {
      SEED_ORG_ID: organizationId,
      SEED_OPTIONS: JSON.stringify(options),
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
