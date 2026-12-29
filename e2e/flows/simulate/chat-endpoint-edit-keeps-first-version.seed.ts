import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Puts a connected agent's version in production whatever its check answered, as _live_endpoint in
// futureagi/simulate/tests/test_chat_endpoint_edit_versioning.py does: only the version's status is written, and a
// version already in production stays as it is.
const SEED_SCRIPT = `
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import AgentVersion

versions = AgentVersion.no_workspace_objects.filter(
    id=os.environ["SEED_AGENT_VERSION_ID"],
    agent_definition_id=os.environ["SEED_AGENT_ID"],
    organization_id=os.environ["SEED_ORG_ID"],
)
if versions.update(status=AgentVersion.StatusChoices.ACTIVE) != 1:
    raise SystemExit("chat endpoint seed: the version was not put in production")
print(json.dumps({"status": versions.get().status}))
`;

export interface ProductionVersionSeed { status: string }

export function putVersionInProduction(opts: {
  organizationId: string;
  agentId: string;
  agentVersionId: string;
}): ProductionVersionSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-chat-endpoint-edit-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `chat-endpoint-edit-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_AGENT_ID: opts.agentId,
      SEED_AGENT_VERSION_ID: opts.agentVersionId,
    }) as ProductionVersionSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
