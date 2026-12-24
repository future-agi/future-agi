import { mkdtempSync, rmSync, copyFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Path from futureagi/simulate/views/harness_job.py (extend).
const HARNESS_JOBS = '/simulate/api/harness-jobs';
// Tables from futureagi/simulate/models/hosted_harness.py.
const CONVERSATIONS_TABLE = 'simulate_hosted_harness_conversation';
const MESSAGES_TABLE = 'simulate_hosted_harness_conversation_message';
const SEED_PY = fileURLToPath(new URL('../../lib/composition_extend_seed.py', import.meta.url));

interface CompositionSeed {
  jobId: string;
  hasAuthoringSnapshot: boolean;
  isComposition: boolean;
}

function seedBuiltComposition(organizationId: string, workspaceId: string): CompositionSeed {
  const suffix = seedSuffix();
  const name = `composition-extend-${suffix}.py`;
  const dir = mkdtempSync(join(tmpdir(), 'e2e-composition-extend-'));
  try {
    const path = join(dir, name);
    copyFileSync(SEED_PY, path);
    return runSeedScript(resolveBackendContainer(), path, name, {
      SEED_ORG_ID: organizationId,
      SEED_WORKSPACE_ID: workspaceId,
      SEED_SUFFIX: suffix,
    }) as CompositionSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test(
  'SIM-E2E-127: Extend on a built agent composition asks its builder for the scenarios',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-127',
      area: 'simulate',
      userGoal:
        'A user who composed their own agent with a suite asks Extend for more scenarios and the builder '
        + 'is asked to add them, instead of a refusal for a missing authoring snapshot',
      steps: [
        'seed a built agent composition of a two-scenario suite (e2e/lib/composition_extend_seed.py)',
        'POST extend with count 2 and guidance',
        'read the conversation messages from Postgres',
      ],
      backendChecks: [
        'the seeded composition has release_composition metadata and no authoring_object_key',
        'POST /simulate/api/harness-jobs/<id>/extend/ returns 200, not 409 extend_authoring_snapshot_missing',
        'simulate_hosted_harness_conversation_message holds one user message "Add 2 scenarios: refunds" with payload._origin = extend',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    test.setTimeout(120_000);
    const seed = seedBuiltComposition(actor.organizationId, actor.workspaceId);
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });
    expect(seed.isComposition).toBe(true);
    expect(seed.hasAuthoringSnapshot).toBe(false);

    await test.step('api: Extend on the composition is accepted', async () => {
      const response = await actor.api.request<{ code?: string }>(
        'post',
        `${HARNESS_JOBS}/${seed.jobId}/extend/`,
        {
          data: {
            count: 2,
            guidance: 'refunds',
            client_request_id: `e2e-extend-${Date.now()}`,
          },
        },
      );
      expect(response.status, JSON.stringify(response.body)).toBe(200);
    });

    await test.step('storage: the builder is asked for the scenarios', async () => {
      const rows = await probe.pg<{ content: string; origin: string | null }>(
        `SELECT m.content, m.payload->>'_origin' AS origin
         FROM ${MESSAGES_TABLE} m
         JOIN ${CONVERSATIONS_TABLE} c ON c.id = m.conversation_id
         WHERE c.job_id = $1 AND m.role = 'user'`,
        [seed.jobId],
      );
      expect(rows).toEqual([{ content: 'Add 2 scenarios: refunds', origin: 'extend' }]);
    });
  },
);
