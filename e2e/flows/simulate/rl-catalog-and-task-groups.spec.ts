import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { publishLockForTraining } from './rl-weighted-reward.seed';

// Coverage this flow does not claim, and what covers it instead:
// - Sealed multi-domain RL corpus download, tar extraction, license SHA-256 verification,
//   and S3/MinIO object staging: futureagi/simulate/tests/test_rl_catalog_seed.py and
//   test_wave2_bench_and_corpora.py.
// - Full BYO corpus archive registration when RL_BYO_CORPORA=True (including non-commercial
//   acknowledgement and org-scoped bucket read grants): futureagi/simulate/tests/test_wave2_bench_and_corpora.py.
// - Visual replay panels (DocumentGradePanel, GeoReplayPanel, ProofTracePanel, AestheticVerdictPanel)
//   and LicenseBadge commercial/BYO formatting: frontend Vitest suites under
//   frontend/src/sections/simulate/environments/.

const UI_READY = 60_000;

// Pinned from simulate/rl_root_urls.py (mounted at simulate/urls.py _RL = api/rl/v1/)
// and simulate/urls.py (api/harness-corpora/, api/harness-releases/catalogue/).
const RL = `${E2E.apiUrl}/simulate/api/rl/v1`;
const TASK_GROUPS = (envName: string, split?: string) =>
  `${RL}/${encodeURIComponent(envName)}/task_groups/${split ? `?split=${encodeURIComponent(split)}` : ''}`;
const HARNESS_CORPORA = '/simulate/api/harness-corpora/';
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const LOCK = (env: string) => `/simulate/api/harness-environments/${env}/versions/lock/`;
const MINT = '/accounts/key/generate_secret_key/';
const ENVIRONMENTS_CATALOGUE = '/dashboard/simulate/environments?view=worlds';

// Scorable scenarios required for a lock (at least 4).
const REFUNDS = 6;
const LOOKUPS = 6;

interface MintedKey {
  result: { key_id: string; api_key: string; secret_key: string };
}
interface LockedVersion {
  id: string;
  unlocked_at: string | null;
}
interface Versions {
  locked_versions: LockedVersion[];
}
interface TaskGroupsResponse {
  groups: unknown[];
  env_name: string;
}
interface Refusal {
  error: string;
  message: string;
  retryable?: boolean;
}
interface CatalogueListPayload {
  results: { id: string; entry_key: string; name: string }[];
  total: number;
  filtered_total: number;
}

test(
  'SIM-E2E-122: RL front-door task_groups lists train groups, refuses held-out test splits, BYO corpora fails closed when disabled, and the catalogue loads',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-122',
      area: 'simulate',
      userGoal:
        'A trainer queries the new RL front-door task_groups endpoint for a locked published environment without leaking held-out test tasks, confirms BYO corpus registration fails closed when disabled without writing DB rows, and opens the Environment Catalogue cleanly in the browser',
      steps: [
        'seed a built, versioned environment with 12 scorable scenarios, lock its default versions, publish the lock as sealed releases, and mint a workspace API key',
        'call GET /simulate/api/rl/v1/{env_name}/task_groups/ as the trainer and verify 200 with env_name and groups array',
        'call GET /simulate/api/rl/v1/{env_name}/task_groups/?split=test and verify 403 test_split_refused refusal',
        'call POST /simulate/api/harness-corpora/ while RL_BYO_CORPORA is disabled and verify 404 byo_corpora_disabled with zero rows in simulate_harness_corpus_source',
        'verify GET /simulate/api/harness-releases/catalogue/ answers 200 and open /dashboard/simulate/environments?view=worlds in the browser',
      ],
      backendChecks: [
        'GET /simulate/api/rl/v1/{env_name}/task_groups/ returns 200 with env_name matching the published release and a groups array',
        'GET /simulate/api/rl/v1/{env_name}/task_groups/?split=test returns 403 test_split_refused so held-out test tasks never leak',
        'POST /simulate/api/harness-corpora/ returns 404 byo_corpora_disabled when RL_BYO_CORPORA is off and writes 0 rows to simulate_harness_corpus_source',
        'GET /simulate/api/harness-releases/catalogue/ returns 200 with a valid results list',
      ],
      browserChecks: [
        '/dashboard/simulate/environments?view=worlds mounts the Environment Catalogue drawer without errors',
      ],
    }),
  },
  async ({ page, actor, probe, request }, testInfo) => {
    test.setTimeout(240_000);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: REFUNDS,
      lookups: LOOKUPS,
    });
    const env = seed.environmentId;

    const locked = await actor.api.request<Versions>('post', LOCK(env), {
      data: {
        environment_version_id: seed.environmentVersionId,
        suite_version_id: seed.suiteVersionId,
      },
    });
    expect(locked.status).toBe(200);
    expect(locked.body.locked_versions.filter((one) => one.unlocked_at === null)).toHaveLength(1);

    const releaseName = `e2e_rlc_${testInfo.workerIndex}_${Date.now().toString(36)}`;
    const published = publishLockForTraining({
      organizationId: actor.organizationId,
      environmentId: env,
      releaseName,
    });
    const minted = await actor.api.post<MintedKey>(MINT, { key_name: `${releaseName}-key` });
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        environmentId: env,
        releaseName,
        ...published,
        keyId: minted.result.key_id,
      }),
    });

    const trainerHeaders = {
      'X-API-Key': `${minted.result.api_key}:${minted.result.secret_key}`,
      'X-Deployment': releaseName,
    };

    await test.step('api: task_groups returns train groups and refuses held-out test split', async () => {
      const ok = await request.get(TASK_GROUPS(releaseName), { headers: trainerHeaders });
      const okBody = (await ok.json()) as TaskGroupsResponse;
      expect(ok.status(), JSON.stringify(okBody)).toBe(200);
      expect(okBody.env_name).toBe(releaseName);
      expect(Array.isArray(okBody.groups)).toBe(true);

      const refused = await request.get(TASK_GROUPS(releaseName, 'test'), {
        headers: trainerHeaders,
      });
      const refusedBody = (await refused.json()) as Refusal;
      // A held-out test split is refused with 403 test_split_refused
      // (rl_sessions.require_train_split); 400 invalid_split is only for a
      // split that is neither train nor test.
      expect(refused.status(), JSON.stringify(refusedBody)).toBe(403);
      expect(refusedBody.error).toBe('test_split_refused');
    });

    await test.step('api: BYO corpus registration fails closed when feature flag is off', async () => {
      const beforeRows = await probe.pg<{ cnt: string }>(
        `SELECT COUNT(*)::text AS cnt FROM simulate_harness_corpus_source WHERE organization_id = $1`,
        [actor.organizationId],
      );
      const res = await actor.api.request<Refusal>('post', HARNESS_CORPORA, {
        data: {},
      });
      expect(res.status).toBe(404);
      expect(res.body.error).toBe('byo_corpora_disabled');
      const afterRows = await probe.pg<{ cnt: string }>(
        `SELECT COUNT(*)::text AS cnt FROM simulate_harness_corpus_source WHERE organization_id = $1`,
        [actor.organizationId],
      );
      expect(afterRows[0]?.cnt).toBe(beforeRows[0]?.cnt);
    });

    await test.step('api & ui: Environment Catalogue endpoint responds and drawer renders cleanly', async () => {
      const cat = await actor.api.request<CatalogueListPayload>('get', CATALOGUE_API);
      expect(cat.status).toBe(200);
      expect(Array.isArray(cat.body.results)).toBe(true);

      await page.goto(ENVIRONMENTS_CATALOGUE);
      await expect(
        page.getByText(
          'Find every environment we can run, and see at a glance which ones run here.',
        ),
      ).toBeVisible({ timeout: UI_READY });
    });
  },
);
