import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Pinned from futureagi/simulate/services/harness_versioning/versions.py (record_authoring) and
// futureagi/simulate/services/hosted_harness_gateway.py (authoring_stage_outputs_from_archive, which reads
// artifacts/build.json).
const SEED_SCRIPT = `
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import HostedHarnessJob, HostedHarnessStageOutput
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness_gateway import authoring_stage_outputs_from_archive

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
table = os.environ["SEED_TABLE"]
before = environment.environment_version_id
files = archives.read_archive(archives.get_archive(environment.payload["metadata"]["authoring_object_key"]))
contract = json.loads(files["contract.json"])
contract["data_schema"] = {table: json.loads(os.environ["SEED_DECLARATION"])}
files["contract.json"] = json.dumps(contract).encode()
body = archives.pack_archive(files)
record_authoring(environment, body, origin="authoring")
environment.refresh_from_db()
if environment.environment_version_id == before:
    raise SystemExit("world table columns seed: the rebuild recorded no new environment version")

build = {
    "stores": [
        {
            "capability": "sessions",
            "engine": "postgres",
            "strategy": "template_database",
            "row_counts": {table: int(os.environ["SEED_ROWS"])},
        }
    ]
}
outputs = {
    output["kind"]: output
    for output in [
        *authoring_stage_outputs_from_archive(body),
        *authoring_stage_outputs_from_archive(
            archives.pack_archive({"artifacts/build.json": json.dumps(build).encode()})
        ),
    ]
}
HostedHarnessStageOutput.no_workspace_objects.filter(job=environment, kind="contract").update(
    data=outputs["contract"]["data"]
)
HostedHarnessStageOutput.no_workspace_objects.create(
    job=environment,
    kind="stores",
    title=outputs["stores"]["title"],
    summary=outputs["stores"].get("summary") or "",
    data=outputs["stores"]["data"],
)
print(json.dumps({"environmentVersionId": str(environment.environment_version_id)}))
sys.stdout.flush()
sys.stderr.flush()
os._exit(0)
`;

export function seedDeclaredTable(opts: {
  organizationId: string;
  environmentId: string;
  table: string;
  rows: number;
  declaration: { fields: Record<string, string>; primary_key: string[] };
}): { environmentVersionId: string } {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-world-columns-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `world-columns-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_TABLE: opts.table,
      SEED_ROWS: String(opts.rows),
      SEED_DECLARATION: JSON.stringify(opts.declaration),
    }) as { environmentVersionId: string };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
