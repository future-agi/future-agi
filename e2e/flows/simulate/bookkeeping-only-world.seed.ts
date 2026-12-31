import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Pinned from futureagi/simulate/services/hosted_harness_gateway.py (authoring_stage_outputs_from_archive, which
// reads the build's row counts from artifacts/build.json).
const SEED_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import HostedHarnessJob, HostedHarnessStageOutput
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness_gateway import authoring_stage_outputs_from_archive

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
build = {
    "stores": [
        {
            "capability": "sessions",
            "engine": "postgres",
            "strategy": "template_database",
            "row_counts": json.loads(os.environ["SEED_ROW_COUNTS"]),
        }
    ]
}
[stores] = [
    output
    for output in authoring_stage_outputs_from_archive(
        archives.pack_archive({"artifacts/build.json": json.dumps(build).encode()})
    )
    if output["kind"] == "stores"
]
HostedHarnessStageOutput.no_workspace_objects.create(
    job=environment,
    kind="stores",
    title=stores["title"],
    summary=stores.get("summary") or "",
    data=stores["data"],
)
print(json.dumps({"tables": [table["name"] for store in stores["data"] for table in store["tables"]]}))
sys.stdout.flush()
sys.stderr.flush()
os._exit(0)
`;

export function seedBuiltStore(opts: {
  organizationId: string;
  environmentId: string;
  rowCounts: Record<string, number>;
}): { tables: string[] } {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-bookkeeping-world-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `bookkeeping-world-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_ROW_COUNTS: JSON.stringify(opts.rowCounts),
    }) as { tables: string[] };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
