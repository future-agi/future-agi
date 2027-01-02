import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import type { StateProbe } from '../../lib/state-probe';

// Flag-OFF 404 verification across all public routes is covered by
// futureagi/simulate/tests/test_env_hub_public_api.py; the E2E stack runs with
// ENV_HUB_PUBLIC_API=true (e2e/stack/e2e.env).

// Pinned from futureagi/simulate/urls.py and futureagi/simulate/views/env_hub.py.
const PUBLIC_ENVIRONMENTS_API = '/simulate/api/hub/public/environments/';
const EXPECTED_SCHEMA = 'futureagi.env-catalog.v1';
const EXPECTED_CACHE_CONTROL = 'public, max-age=60, s-maxage=300';

// Pinned from futureagi/simulate/services/env_hub/env_hub_official.json and publishing.py.
const OFFICIAL_HANDLE = 'futureagi';
const RETAIL_NAME = 'retail';
const RETAIL_REF = '@futureagi/retail';
const RETAIL_VERSION = '1.0.0';
const RETAIL_SEMVER_KEY = '000001.000000.000000';
const RETAIL_ENV_DIGEST = `sha256:e2e1${'0'.repeat(59)}1`;
const RETAIL_SUITE_DIGEST = `sha256:e2e2${'0'.repeat(59)}2`;
const RETAIL_PACKAGE_DIGEST = `sha256:e2e3${'0'.repeat(59)}3`;

// Held-out sentinel strings stored in withheld_globs; must never appear in any public response.
const HELD_OUT_TASK_SENTINEL = 'secret_heldout_task_999';
const HELD_OUT_VERIFIER_SENTINEL = 'secret_grader_999';

const RETAIL_LICENSES = [
  {
    scope: 'package',
    spdx: 'Apache-2.0',
    holder: 'Future AGI',
    source_url: 'https://github.com/future-agi/agent-learning-kit',
    attribution: 'Copyright Future AGI. Licensed under the Apache License, Version 2.0.',
  },
  {
    scope: 'data',
    spdx: 'Apache-2.0',
    holder: 'Future AGI',
    source_url: 'https://github.com/future-agi/agent-learning-kit',
    attribution: 'Synthetic retail customer support scenarios and seed data by Future AGI, licensed under Apache-2.0.',
  },
];

const RETAIL_PREVIEW = {
  tasks: [
    {
      id: 'retail-train-001',
      title: 'Refund a duplicate charge',
      split: 'train',
      instruction: 'Locate the duplicate charge for order #1042 and issue a refund after verifying the customer.',
      category: 'retail',
      modalities: ['text', 'tools'],
      tools: ['find_order', 'issue_refund'],
    },
  ],
};

interface CatalogLicense {
  scope: string;
  spdx: string;
  holder: string;
  source_url: string;
  attribution: string;
}

interface CatalogPreviewTask {
  id: string;
  title: string;
  split: string;
  instruction: string;
  category: string;
  modalities: string[];
  tools: string[];
}

interface CatalogEntry {
  ref: string;
  handle: string;
  name: string;
  ors_name: string | null;
  title: string;
  summary: string;
  tier: string;
  group: string;
  status: string;
  version: string;
  domain: string;
  modalities: string[];
  licenses: CatalogLicense[];
  notice: string;
  data_source: string;
  task_count: number | null;
  split_counts: { train?: number; test?: number };
  answer_exposure: string;
  withheld: { test_tasks: number; kinds: string[] };
  preview: { tasks: CatalogPreviewTask[] };
  links: { page: string; open_in_app: string; upstream?: string };
}

interface PublicListPayload {
  schema: string;
  generated_at: string;
  entries: CatalogEntry[];
  total: number;
  page: number;
  page_size: number;
}

interface PublicDetailPayload {
  schema: string;
  entry: CatalogEntry;
  versions: Array<{ version: string; is_latest: boolean }>;
}

interface PublicTasksPayload {
  schema: string;
  ref: string;
  version: string;
  tasks: CatalogPreviewTask[];
  withheld: { test_tasks: number; kinds: string[]; answer_exposure: string };
}

interface PublicReplaysPayload {
  schema: string;
  ref: string;
  version: string;
  replays: Array<{
    id: string;
    task_id: string;
    outcome: string;
    reward: number | null;
    document: Record<string, unknown>;
  }>;
}

interface PublicGonePayload {
  schema: string;
  status: string;
  category: string;
  ref: string;
  handle: string;
  name: string;
  notice: CatalogEntry;
}

async function seedOfficialRetail(
  probe: StateProbe,
  fallbackOwnerOrgId: string,
): Promise<{
  publisherId: string;
  environmentReleaseId: string;
  suiteReleaseId: string;
  entryId: string;
  versionId: string;
}> {
  await probe.pg(
    `INSERT INTO omega_hub_publisher (
       id, created_at, updated_at, deleted, handle, kind, owner_user_id, organization_id,
       display_name, bio, website, github_login, avatar_key, tier,
       verification_note, suspended_reason
     ) VALUES (
       $1, NOW(), NOW(), false, $2, 'organization', NULL, $3,
       'Future AGI', 'Official Future AGI RL environments and benchmarks.',
       'https://futureagi.com', '', '', 'official', '', ''
     )
     ON CONFLICT (handle) DO NOTHING`,
    [randomUUID(), OFFICIAL_HANDLE, fallbackOwnerOrgId],
  );
  const [publisher] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM omega_hub_publisher WHERE handle = $1',
    [OFFICIAL_HANDLE],
  );

  const environmentManifest = {
    name: RETAIL_NAME,
    metadata: {
      version: RETAIL_VERSION,
      catalogue: {
        title: 'Retail Customer Support',
        summary:
          'Multi-turn retail customer service environment covering orders, returns, exchanges, and refunds over a live PostgreSQL database.',
        records: { orders: 25 },
        apps: [],
        example_requests: ['I need a refund for a duplicate charge on order #1042.'],
        split_counts: { train: 30, test: 10 },
      },
    },
  };
  const environmentTools = [
    { name: 'find_order', description: 'Look up a customer order', mutates_state: false },
    { name: 'issue_refund', description: 'Issue a refund for an order', mutates_state: true },
  ];
  const environmentPolicy = {
    rules: [
      {
        id: 'verify_identity',
        class: 'agent_policy',
        text: 'Verify customer email before issuing a refund.',
      },
    ],
  };

  await probe.pg(
    `INSERT INTO simulate_harness_environment_release (
       id, created_at, updated_at, deleted, organization_id, workspace_id,
       digest, name, object_key, manifest, tools, policy, visibility
     ) VALUES (
       $1, NOW(), NOW(), false, NULL, NULL,
       $2, $3, 'harness-releases/e2e/env/retail.tar.gz',
       $4::jsonb, $5::jsonb, $6::jsonb, 'private'
     )
     ON CONFLICT (digest) WHERE organization_id IS NULL DO NOTHING`,
    [
      randomUUID(),
      RETAIL_ENV_DIGEST,
      RETAIL_NAME,
      JSON.stringify(environmentManifest),
      JSON.stringify(environmentTools),
      JSON.stringify(environmentPolicy),
    ],
  );
  const [environmentRelease] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM simulate_harness_environment_release WHERE organization_id IS NULL AND digest = $1',
    [RETAIL_ENV_DIGEST],
  );

  const suiteManifest = {
    name: 'retail_base',
    data_source: 'full',
    scenarios: [
      { key: 'retail-train-001', path: 'scenarios/retail-train-001', origin: 'base', split: 'train' },
      { key: 'retail-train-002', path: 'scenarios/retail-train-002', origin: 'base', split: 'train' },
    ],
  };

  await probe.pg(
    `INSERT INTO simulate_harness_suite_release (
       id, created_at, updated_at, deleted, organization_id, workspace_id,
       digest, name, environment_id, object_key, manifest, personas
     ) VALUES (
       $1, NOW(), NOW(), false, NULL, NULL,
       $2, 'retail_base', $3, 'harness-releases/e2e/suite/retail_base.tar.gz',
       $4::jsonb, '[]'::jsonb
     )
     ON CONFLICT (digest) WHERE organization_id IS NULL DO NOTHING`,
    [
      randomUUID(),
      RETAIL_SUITE_DIGEST,
      environmentRelease.id,
      JSON.stringify(suiteManifest),
    ],
  );
  const [suiteRelease] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM simulate_harness_suite_release WHERE organization_id IS NULL AND digest = $1',
    [RETAIL_SUITE_DIGEST],
  );

  await probe.pg(
    `INSERT INTO simulate_env_hub_entry (
       id, created_at, updated_at, deleted, publisher_id, name, visibility,
       owner_org_id, owner_workspace_id, title, summary, status
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, 'public',
       NULL, NULL, 'Retail Customer Support',
       'Multi-turn retail customer service environment covering orders, returns, exchanges, and refunds over a live PostgreSQL database.',
       'listed'
     )
     ON CONFLICT (publisher_id, name) DO UPDATE SET
       visibility = 'public',
       owner_org_id = NULL,
       owner_workspace_id = NULL,
       title = EXCLUDED.title,
       summary = EXCLUDED.summary,
       status = 'listed',
       deleted = false,
       updated_at = NOW()`,
    [randomUUID(), publisher.id, RETAIL_NAME],
  );
  const [entry] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM simulate_env_hub_entry WHERE publisher_id = $1 AND name = $2',
    [publisher.id, RETAIL_NAME],
  );

  const withheldGlobs = [
    `tests/heldout/${HELD_OUT_TASK_SENTINEL}/*`,
    `verifiers/${HELD_OUT_VERIFIER_SENTINEL}.py`,
  ];

  // Fixed timestamps keep parallel upserts byte-identical so ETag checks never race across workers.
  const publishedTimestamp = '2026-12-20T00:00:00Z';

  await probe.pg(
    `INSERT INTO simulate_env_hub_version (
       id, created_at, updated_at, deleted, entry_id, version, semver_key,
       package_digest, archive_sha256, packaging_kind, runtime_kind,
       license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
       domain, modalities, task_count, split_counts,
       certification_status, certified_at, answer_exposure, withheld_globs, preview,
       environment_release_id, suite_release_id, environment_digest, suite_digest,
       object_key, published_at, yanked_reason
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, $4,
       $5, '', 'release_pair', 'postgres_world',
       'Apache-2.0', 'Copyright Future AGI. Licensed under the Apache License, Version 2.0.',
       $6::jsonb, true, false,
       'retail', '["text","tools"]'::jsonb, 40, '{"train":30,"test":10}'::jsonb,
       'certified', $13::timestamptz, 'withheld', $7::jsonb, $8::jsonb,
       $9, $10, $11, $12,
       '', $13::timestamptz, ''
     )
     ON CONFLICT (entry_id, version) DO UPDATE SET
       deleted = false,
       package_digest = EXCLUDED.package_digest,
       packaging_kind = EXCLUDED.packaging_kind,
       runtime_kind = EXCLUDED.runtime_kind,
       license_spdx = EXCLUDED.license_spdx,
       license_notice = EXCLUDED.license_notice,
       data_licenses = EXCLUDED.data_licenses,
       commercial_safe = EXCLUDED.commercial_safe,
       byo_only = EXCLUDED.byo_only,
       domain = EXCLUDED.domain,
       modalities = EXCLUDED.modalities,
       task_count = EXCLUDED.task_count,
       split_counts = EXCLUDED.split_counts,
       certification_status = EXCLUDED.certification_status,
       certified_at = EXCLUDED.certified_at,
       answer_exposure = EXCLUDED.answer_exposure,
       withheld_globs = EXCLUDED.withheld_globs,
       preview = EXCLUDED.preview,
       environment_release_id = EXCLUDED.environment_release_id,
       suite_release_id = EXCLUDED.suite_release_id,
       environment_digest = EXCLUDED.environment_digest,
       suite_digest = EXCLUDED.suite_digest,
       object_key = EXCLUDED.object_key,
       published_at = EXCLUDED.published_at,
       yanked_at = NULL,
       yanked_reason = '',
       updated_at = NOW()`,
    [
      randomUUID(),
      entry.id,
      RETAIL_VERSION,
      RETAIL_SEMVER_KEY,
      RETAIL_PACKAGE_DIGEST,
      JSON.stringify(RETAIL_LICENSES),
      JSON.stringify(withheldGlobs),
      JSON.stringify(RETAIL_PREVIEW),
      environmentRelease.id,
      suiteRelease.id,
      RETAIL_ENV_DIGEST,
      RETAIL_SUITE_DIGEST,
      publishedTimestamp,
    ],
  );
  const [version] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM simulate_env_hub_version WHERE entry_id = $1 AND version = $2',
    [entry.id, RETAIL_VERSION],
  );

  await probe.pg(
    'UPDATE simulate_env_hub_entry SET latest_version_id = $1, updated_at = NOW() WHERE id = $2',
    [version.id, entry.id],
  );

  return {
    publisherId: publisher.id,
    environmentReleaseId: environmentRelease.id,
    suiteReleaseId: suiteRelease.id,
    entryId: entry.id,
    versionId: version.id,
  };
}

test(
  'HUB-E2E-001: Public Environment Hub API serves official catalog with ETag caching, withholds private/held-out data, and returns 410 for removed entries',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-001',
      area: 'env-hub',
      userGoal:
        'An anonymous caller reads the public Environment Hub API for @futureagi/retail, gets cached list/detail/tasks/replays responses without held-out or private leaks, gets 404 for private and unknown entries, and gets 410 notice for removed entries',
      steps: [
        'seed official @futureagi/retail release pair, Hub entry/version/replay, plus unique private and removed Hub entries in Postgres',
        'GET /simulate/api/hub/public/environments/ anonymously and revalidate with If-None-Match',
        'GET detail, tasks, and replays routes for @futureagi/retail anonymously',
        'GET private, unknown, and removed entries anonymously and attempt a POST write',
        'verify matching simulate_env_hub_entry and simulate_env_hub_version rows in Postgres',
      ],
      backendChecks: [
        'anonymous GET /simulate/api/hub/public/environments/ returns 200 with schema futureagi.env-catalog.v1, Cache-Control, ETag (304 on If-None-Match), @futureagi/retail with empty preview.tasks, and excludes private and removed entries',
        'anonymous GET detail, tasks, and replays routes return 200 with train-only preview tasks, withheld counts/kinds, licence attribution, published replay without media_key, and zero held-out sentinel strings',
        'anonymous GET on private and unknown refs return identical 404 responses, removed entry returns 410 with emptied notice fields, and POST returns 405',
        'Postgres simulate_env_hub_entry and simulate_env_hub_version rows match the public API contract',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    test.setTimeout(120_000);

    const runSuffix = `${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 12);
    const privateEntryName = `priv-${runSuffix}`;
    const removedEntryName = `gone-${runSuffix}`;
    const privateSecretTitle = `Private Secret Title ${runSuffix}`;
    const removedSecretTitle = `Removed Secret Title ${runSuffix}`;
    const replayTaskId = `retail-train-replay-${runSuffix}`;
    const replayInternalMediaKey = `harness-releases/e2e/internal-media-${runSuffix}.mp4`;

    const official = await seedOfficialRetail(probe, actor.organizationId);

    // Seed unique replay on @futureagi/retail, plus unique private and removed entries for this test.
    const replayId = randomUUID();
    await probe.pg(
      `INSERT INTO simulate_env_hub_replay (
         id, created_at, updated_at, deleted, version_id, task_id, outcome,
         reward, document, media_key, published_at
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'complete',
         1.0, '{"steps":[{"turn":1,"action":"find_order"}]}'::jsonb, $4, NOW()
       )`,
      [replayId, official.versionId, replayTaskId, replayInternalMediaKey],
    );

    const privateEntryId = randomUUID();
    const privateVersionId = randomUUID();
    await probe.pg(
      `INSERT INTO simulate_env_hub_entry (
         id, created_at, updated_at, deleted, publisher_id, name, visibility,
         owner_org_id, owner_workspace_id, title, summary, status
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'private',
         $4, $5, $6, 'Private organization environment.', 'listed'
       )`,
      [
        privateEntryId,
        official.publisherId,
        privateEntryName,
        actor.organizationId,
        actor.workspaceId,
        privateSecretTitle,
      ],
    );
    await probe.pg(
      `INSERT INTO simulate_env_hub_version (
         id, created_at, updated_at, deleted, entry_id, version, semver_key,
         package_digest, archive_sha256, packaging_kind, runtime_kind,
         license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
         domain, modalities, task_count, split_counts,
         certification_status, answer_exposure, withheld_globs, preview,
         environment_digest, suite_digest, object_key, published_at, yanked_reason
       ) VALUES (
         $1, NOW(), NOW(), false, $2, '1.0.0', $3,
         '', '', 'release_pair', 'postgres_world',
         'Apache-2.0', 'Private notice.', '[]'::jsonb, true, false,
         'retail', '["text"]'::jsonb, 5, '{"train":5}'::jsonb,
         'none', 'withheld', '[]'::jsonb, '{"tasks":[]}'::jsonb,
         '', '', '', NOW(), ''
       )`,
      [privateVersionId, privateEntryId, RETAIL_SEMVER_KEY],
    );
    await probe.pg(
      'UPDATE simulate_env_hub_entry SET latest_version_id = $1 WHERE id = $2',
      [privateVersionId, privateEntryId],
    );

    const removedEntryId = randomUUID();
    const removedVersionId = randomUUID();
    await probe.pg(
      `INSERT INTO simulate_env_hub_entry (
         id, created_at, updated_at, deleted, publisher_id, name, visibility,
         owner_org_id, owner_workspace_id, title, summary, status
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'public',
         NULL, NULL, $4, 'Removed content must never appear.', 'removed'
       )`,
      [removedEntryId, official.publisherId, removedEntryName, removedSecretTitle],
    );
    await probe.pg(
      `INSERT INTO simulate_env_hub_version (
         id, created_at, updated_at, deleted, entry_id, version, semver_key,
         package_digest, archive_sha256, packaging_kind, runtime_kind,
         license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
         domain, modalities, task_count, split_counts,
         certification_status, answer_exposure, withheld_globs, preview,
         environment_digest, suite_digest, object_key, published_at, yanked_reason
       ) VALUES (
         $1, NOW(), NOW(), false, $2, '1.0.0', $3,
         '', '', 'release_pair', 'postgres_world',
         'Apache-2.0', 'Removed notice.', '[]'::jsonb, true, false,
         'retail', '["text"]'::jsonb, 5, '{"train":5}'::jsonb,
         'none', 'withheld', '[]'::jsonb, '{"tasks":[]}'::jsonb,
         '', '', '', NOW(), ''
       )`,
      [removedVersionId, removedEntryId, RETAIL_SEMVER_KEY],
    );
    await probe.pg(
      'UPDATE simulate_env_hub_entry SET latest_version_id = $1 WHERE id = $2',
      [removedVersionId, removedEntryId],
    );

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        official,
        replayId,
        replayTaskId,
        privateEntryId,
        privateEntryName,
        removedEntryId,
        removedEntryName,
      }),
    });

    const anonClient = await newBackendRequest({ baseURL: E2E.apiUrl });
    try {
      // 1. Anonymous catalog list + caching headers + 304 conditional GET.
      const listResponse = await anonClient.get(PUBLIC_ENVIRONMENTS_API);
      expect(listResponse.status()).toBe(200);
      expect(listResponse.headers()['cache-control']).toBe(EXPECTED_CACHE_CONTROL);
      const listEtag = listResponse.headers()['etag'];
      expect(listEtag).toMatch(/^"[0-9a-f]{32}"$/);

      const listRawText = await listResponse.text();
      expect(listRawText).not.toContain(HELD_OUT_TASK_SENTINEL);
      expect(listRawText).not.toContain(HELD_OUT_VERIFIER_SENTINEL);
      expect(listRawText).not.toContain('tests/heldout');
      expect(listRawText).not.toContain(privateEntryName);
      expect(listRawText).not.toContain(privateSecretTitle);
      expect(listRawText).not.toContain(removedEntryName);
      expect(listRawText).not.toContain(removedSecretTitle);

      const listBody = JSON.parse(listRawText) as PublicListPayload;
      await testInfo.attach('public-list-response', {
        contentType: 'application/json',
        body: JSON.stringify(listBody),
      });
      expect(listBody.schema).toBe(EXPECTED_SCHEMA);
      expect(listBody.entries.map((item) => item.ref)).toContain(RETAIL_REF);

      const retailListEntry = listBody.entries.find((item) => item.ref === RETAIL_REF);
      expect(retailListEntry).toBeDefined();
      expect(retailListEntry).toMatchObject({
        ref: RETAIL_REF,
        handle: OFFICIAL_HANDLE,
        name: RETAIL_NAME,
        ors_name: 'retail@retail_base',
        tier: 'official',
        group: 'environments',
        status: 'listed',
        version: RETAIL_VERSION,
        domain: 'retail',
        modalities: ['text', 'tools'],
        data_source: 'full',
        task_count: 40,
        split_counts: { train: 30, test: 10 },
        answer_exposure: 'withheld',
        withheld: {
          test_tasks: 10,
          kinds: ['held-out tasks', 'verifier code'],
        },
        preview: { tasks: [] },
      });

      const notModifiedList = await anonClient.get(PUBLIC_ENVIRONMENTS_API, {
        headers: { 'If-None-Match': listEtag },
      });
      expect(notModifiedList.status()).toBe(304);
      expect(notModifiedList.headers()['etag']).toBe(listEtag);
      expect(notModifiedList.headers()['cache-control']).toBe(EXPECTED_CACHE_CONTROL);

      // 2. Detail route: train-only preview, withheld counts, licence attribution, ETag 304.
      const detailPath = `${PUBLIC_ENVIRONMENTS_API}${OFFICIAL_HANDLE}/${RETAIL_NAME}/`;
      const detailResponse = await anonClient.get(detailPath);
      expect(detailResponse.status()).toBe(200);
      expect(detailResponse.headers()['cache-control']).toBe(EXPECTED_CACHE_CONTROL);
      const detailEtag = detailResponse.headers()['etag'];
      expect(detailEtag).toMatch(/^"[0-9a-f]{32}"$/);

      const detailRawText = await detailResponse.text();
      expect(detailRawText).not.toContain(HELD_OUT_TASK_SENTINEL);
      expect(detailRawText).not.toContain(HELD_OUT_VERIFIER_SENTINEL);
      expect(detailRawText).not.toContain('tests/heldout');
      expect(detailRawText).not.toContain(replayInternalMediaKey);

      const detailBody = JSON.parse(detailRawText) as PublicDetailPayload;
      expect(detailBody.schema).toBe(EXPECTED_SCHEMA);
      expect(detailBody.entry.ref).toBe(RETAIL_REF);
      expect(detailBody.entry.preview.tasks.length).toBeGreaterThan(0);
      expect(detailBody.entry.preview.tasks.every((task) => task.split === 'train')).toBe(true);
      expect(detailBody.entry.preview.tasks[0]?.id).toBe('retail-train-001');
      expect(detailBody.entry.withheld).toEqual({
        test_tasks: 10,
        kinds: ['held-out tasks', 'verifier code'],
      });
      expect(detailBody.entry.licenses).toEqual(RETAIL_LICENSES);
      expect(detailBody.entry.notice).toContain('Apache License, Version 2.0');
      expect(detailBody.entry.links.open_in_app).toContain(
        '/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=open',
      );

      const notModifiedDetail = await anonClient.get(detailPath, {
        headers: { 'If-None-Match': detailEtag },
      });
      expect(notModifiedDetail.status()).toBe(304);

      // 3. Tasks route: train-only tasks + withheld summary, zero held-out leaks.
      const tasksResponse = await anonClient.get(`${detailPath}tasks/`);
      expect(tasksResponse.status()).toBe(200);
      const tasksRawText = await tasksResponse.text();
      expect(tasksRawText).not.toContain(HELD_OUT_TASK_SENTINEL);
      expect(tasksRawText).not.toContain(HELD_OUT_VERIFIER_SENTINEL);
      expect(tasksRawText).not.toContain('tests/heldout');
      const tasksBody = JSON.parse(tasksRawText) as PublicTasksPayload;
      expect(tasksBody.schema).toBe(EXPECTED_SCHEMA);
      expect(tasksBody.ref).toBe(RETAIL_REF);
      expect(tasksBody.tasks.length).toBeGreaterThan(0);
      expect(tasksBody.tasks.every((task) => task.split === 'train')).toBe(true);
      expect(tasksBody.withheld).toEqual({
        test_tasks: 10,
        kinds: ['held-out tasks', 'verifier code'],
        answer_exposure: 'withheld',
      });

      // 4. Replays route: returns published replay without internal media_key.
      const replaysResponse = await anonClient.get(`${detailPath}replays/`);
      expect(replaysResponse.status()).toBe(200);
      const replaysRawText = await replaysResponse.text();
      expect(replaysRawText).not.toContain('media_key');
      expect(replaysRawText).not.toContain(replayInternalMediaKey);
      const replaysBody = JSON.parse(replaysRawText) as PublicReplaysPayload;
      expect(replaysBody.schema).toBe(EXPECTED_SCHEMA);
      expect(replaysBody.ref).toBe(RETAIL_REF);
      expect(replaysBody.replays).toContainEqual(
        expect.objectContaining({
          id: replayId,
          task_id: replayTaskId,
          outcome: 'complete',
          reward: 1,
        }),
      );

      // 5. Private entry and unknown entry return identical 404 responses.
      const privateResponse = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${OFFICIAL_HANDLE}/${privateEntryName}/`,
      );
      const unknownResponse = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${OFFICIAL_HANDLE}/nonexistent-${runSuffix}/`,
      );
      expect(privateResponse.status()).toBe(404);
      expect(unknownResponse.status()).toBe(404);
      expect(await privateResponse.text()).toBe(await unknownResponse.text());

      // 6. Removed entry returns 410 Gone with emptied notice fields.
      const removedResponse = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${OFFICIAL_HANDLE}/${removedEntryName}/`,
      );
      expect(removedResponse.status()).toBe(410);
      const removedRawText = await removedResponse.text();
      expect(removedRawText).not.toContain(removedSecretTitle);
      const removedBody = JSON.parse(removedRawText) as PublicGonePayload;
      expect(removedBody.schema).toBe(EXPECTED_SCHEMA);
      expect(removedBody.status).toBe('removed');
      expect(removedBody.ref).toBe(`@${OFFICIAL_HANDLE}/${removedEntryName}`);
      expect(removedBody.notice.title).toBe('');
      expect(removedBody.notice.summary).toBe('');
      expect(removedBody.notice.preview).toEqual({ tasks: [] });

      // 7. Public read routes refuse writes with 405.
      const postResponse = await anonClient.post(PUBLIC_ENVIRONMENTS_API, {
        data: { name: 'should-not-create' },
      });
      expect(postResponse.status()).toBe(405);

      // 8. Storage lane: assert backing Postgres rows match the public API state.
      const retailRows = await probe.pg<{
        entry_id: string;
        visibility: string;
        status: string;
        latest_version_id: string;
        version_id: string;
        version: string;
        domain: string;
        license_spdx: string;
        published_at: string | null;
      }>(
        `SELECT e.id::text AS entry_id, e.visibility, e.status,
                e.latest_version_id::text AS latest_version_id,
                v.id::text AS version_id, v.version, v.domain, v.license_spdx,
                v.published_at::text AS published_at
           FROM simulate_env_hub_entry e
           JOIN simulate_env_hub_version v ON v.id = e.latest_version_id
           JOIN omega_hub_publisher p ON p.id = e.publisher_id
          WHERE p.handle = $1 AND e.name = $2 AND e.deleted = false`,
        [OFFICIAL_HANDLE, RETAIL_NAME],
      );
      expect(retailRows).toHaveLength(1);
      expect(retailRows[0]).toMatchObject({
        entry_id: official.entryId,
        visibility: 'public',
        status: 'listed',
        latest_version_id: official.versionId,
        version_id: official.versionId,
        version: RETAIL_VERSION,
        domain: 'retail',
        license_spdx: 'Apache-2.0',
      });
      expect(retailRows[0]?.published_at).toBeTruthy();

      const statusRows = await probe.pg<{
        name: string;
        visibility: string;
        status: string;
        owner_org_id: string | null;
      }>(
        `SELECT name, visibility, status, owner_org_id::text AS owner_org_id
           FROM simulate_env_hub_entry
          WHERE id IN ($1, $2) AND deleted = false
          ORDER BY name`,
        [privateEntryId, removedEntryId],
      );
      expect(statusRows).toEqual(
        [
          {
            name: privateEntryName,
            visibility: 'private',
            status: 'listed',
            owner_org_id: actor.organizationId,
          },
          {
            name: removedEntryName,
            visibility: 'public',
            status: 'removed',
            owner_org_id: null,
          },
        ].sort((left, right) => left.name.localeCompare(right.name)),
      );
    } finally {
      await anonClient.dispose();
      await probe.pg('DELETE FROM simulate_env_hub_replay WHERE id = $1', [replayId]);
      await probe.pg(
        'UPDATE simulate_env_hub_entry SET latest_version_id = NULL WHERE id IN ($1, $2)',
        [privateEntryId, removedEntryId],
      );
      await probe.pg(
        'DELETE FROM simulate_env_hub_version WHERE id IN ($1, $2)',
        [privateVersionId, removedVersionId],
      );
      await probe.pg(
        'DELETE FROM simulate_env_hub_entry WHERE id IN ($1, $2)',
        [privateEntryId, removedEntryId],
      );
    }
  },
);
