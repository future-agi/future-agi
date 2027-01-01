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

from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import SimulateEvalConfig
from simulate.models.test_execution import CallExecution
from simulate.utils.eval_summary import derive_kpi_output_type

options = json.loads(os.environ["SEED_OPTIONS"])
required = SimulateEvalConfig.objects.select_related("eval_template", "run_test").get(
    id=options["evalConfigId"], run_test__organization_id=os.environ["SEED_ORG_ID"]
)
required.eval_template.output_type_normalized = "percentage"
required.eval_template.save(update_fields=["output_type_normalized"])
required.config = {"required": True, "pass_threshold": options["required"]["passThreshold"]}
required.save(update_fields=["config"])
optional = SimulateEvalConfig.objects.create(
    name=options["optional"]["name"],
    eval_template=EvalTemplate.objects.create(
        name=options["optional"]["name"] + "-template",
        config=required.eval_template.config,
        output_type_normalized="percentage",
        owner=OwnerChoices.USER.value,
        organization=required.eval_template.organization,
        workspace=required.eval_template.workspace,
    ),
    run_test_id=required.run_test_id,
    mapping=required.mapping,
    config={"required": False, "pass_threshold": options["optional"]["passThreshold"]},
    status=StatusType.COMPLETED.value,
)
for channel, call_type in (
    ("text", CallExecution.SimulationCallType.TEXT),
    ("voice", CallExecution.SimulationCallType.VOICE),
):
    call = CallExecution.objects.get(
        id=options["callIds"][channel], test_execution__run_test_id=required.run_test_id
    )
    call.simulation_call_type = call_type
    call.eval_outputs = {
        **call.eval_outputs,
        **{
            str(config.id): {
                "status": "completed",
                "output": options[kind]["score"],
                "output_type": derive_kpi_output_type(config.eval_template),
                "name": config.name,
            }
            for kind, config in (("required", required), ("optional", optional))
        },
    }
    call.save(update_fields=["simulation_call_type", "eval_outputs"])
print(json.dumps({"optionalConfigId": str(optional.id)}))
`;

interface EvalSeed { passThreshold: number; score: number }

export function seedRequiredAndOptionalEvals(opts: {
  organizationId: string;
  evalConfigId: string;
  callIds: { text: string; voice: string };
  required: EvalSeed;
  optional: EvalSeed & { name: string };
}): { optionalConfigId: string } {
  const { organizationId, ...options } = opts;
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-eval-labels-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `eval-labels-${suffix}.py`, {
      SEED_ORG_ID: organizationId,
      SEED_OPTIONS: JSON.stringify(options),
    }) as { optionalConfigId: string };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
