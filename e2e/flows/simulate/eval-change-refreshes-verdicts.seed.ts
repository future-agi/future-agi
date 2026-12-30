import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

const SEED_SCRIPT = `
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import SimulateEvalConfig
from simulate.models.test_execution import CallExecution
from simulate.utils.eval_summary import derive_kpi_output_type

options = json.loads(os.environ["SEED_OPTIONS"])
config = SimulateEvalConfig.objects.select_related("eval_template").get(
    id=options["evalConfigId"], run_test__organization_id=os.environ["SEED_ORG_ID"]
)
config.eval_template.output_type_normalized = "percentage"
config.eval_template.save(update_fields=["output_type_normalized"])
config.config = {"required": True, "pass_threshold": options["passThreshold"]}
config.save(update_fields=["config"])
call = CallExecution.objects.get(
    id=options["callId"], test_execution__run_test_id=config.run_test_id
)
call.eval_outputs = {
    **call.eval_outputs,
    str(config.id): {
        "status": "completed",
        "output": options["score"],
        "output_type": derive_kpi_output_type(config.eval_template),
        "name": config.name,
    },
}
call.save(update_fields=["eval_outputs"])
print(json.dumps({"evalConfigId": str(config.id), "callId": str(call.id)}))
`;

export function seedScoredRequiredEval(opts: {
  organizationId: string;
  evalConfigId: string;
  callId: string;
  passThreshold: number;
  score: number;
}): void {
  const { organizationId, ...options } = opts;
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-scored-eval-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    runSeedScript(container, scriptPath, `scored-eval-${suffix}.py`, {
      SEED_ORG_ID: organizationId,
      SEED_OPTIONS: JSON.stringify(options),
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
