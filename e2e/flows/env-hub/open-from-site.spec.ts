import { randomUUID } from 'node:crypto';
import type { Locator, Page, TestInfo } from '@playwright/test';
import { test, expect } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import type { StateProbe } from '../../lib/state-probe';

// One browser action's first-paint budget (e2e/README.md).
const UI_READY = 60_000;
const THEME_SETTLE_TIMEOUT = 15_000;

const DESKTOP_VIEWPORT = { width: 1440, height: 900 } as const;
const MOBILE_VIEWPORT = { width: 390, height: 844 } as const;
const CAPTURE_COLOR_SCHEMES = ['light', 'dark'] as const;
const CAPTURE_VIEWPORTS = [
  { label: '1440', size: DESKTOP_VIEWPORT },
  { label: '390', size: MOBILE_VIEWPORT },
] as const;

// Pinned from futureagi/simulate/serializers/env_hub.py,
// futureagi/simulate/services/harness_catalogue.py, and
// frontend/src/sections/simulate/environments/PrebuiltEnvironmentsBrowse.jsx.
const TEMPLATES_PATH = '/dashboard/simulate/environments/templates';
const TRAIN_FROM_SITE_URL = `${TEMPLATES_PATH}?hub=@futureagi/retail&intent=train`;
const UNKNOWN_HUB_FROM_SITE_URL = `${TEMPLATES_PATH}?hub=@futureagi/does-not-exist-e2e&intent=train`;
const RETAIL_ENTRY_KEY = 'futureagi:retail';
const RETAIL_TITLE = 'Retail Customer Support';

// Pinned from frontend/src/sections/simulate/environments/catalogue/CatalogueEntryDrawer.jsx.
const DRAWER_METADATA_TEST_ID = 'entry-drawer-metadata';
const DRAWER_METADATA_KEY = {
  AGENT_TYPE: 'agent_type',
  CATEGORY: 'category',
  LICENCE: 'licence',
} as const;

// Pinned from frontend/src/sections/simulate/environments/buildDrawer/starts/ReadyEnvironmentPanel.jsx.
const READY_USE_FOOTER_TEST_ID = 'ready-use-footer';
const ADAPT_BUTTON_LABEL = 'Adapt to my agent';
const RUN_CASES_BUTTON_LABEL = 'Run the same cases';

// Pinned from futureagi/simulate/services/env_hub/env_hub_official.json and publishing.py.
const OFFICIAL_HANDLE = 'futureagi';
const RETAIL_NAME = 'retail';
const RETAIL_VERSION = '1.0.0';
const RETAIL_SEMVER_KEY = '000001.000000.000000';
const RETAIL_LICENSE_SPDX = 'Apache-2.0';
const RETAIL_ENV_DIGEST = `sha256:e2e1${'0'.repeat(59)}1`;
const RETAIL_SUITE_DIGEST = `sha256:e2e2${'0'.repeat(59)}2`;
const RETAIL_PACKAGE_DIGEST = `sha256:e2e3${'0'.repeat(59)}3`;

const MUTATION_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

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
        title: RETAIL_TITLE,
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
       NULL, NULL, $4,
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
    [randomUUID(), publisher.id, RETAIL_NAME, RETAIL_TITLE],
  );
  const [entry] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM simulate_env_hub_entry WHERE publisher_id = $1 AND name = $2',
    [publisher.id, RETAIL_NAME],
  );

  // Fixed timestamps keep parallel upserts byte-identical across concurrent specs.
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
       'certified', $12::timestamptz, 'withheld', '["tests/heldout/secret_heldout_task_999/*","verifiers/secret_grader_999.py"]'::jsonb,
       $7::jsonb, $8, $9, $10, $11,
       '', $12::timestamptz, ''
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

async function captureResponsiveThemes(
  page: Page,
  testInfo: TestInfo,
  stepPrefix: string,
): Promise<void> {
  for (const colorScheme of CAPTURE_COLOR_SCHEMES) {
    await page.emulateMedia({ colorScheme });
    await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme, {
      timeout: THEME_SETTLE_TIMEOUT,
    });
    for (const viewport of CAPTURE_VIEWPORTS) {
      await page.setViewportSize(viewport.size);
      await page.screenshot({
        path: testInfo.outputPath(`${stepPrefix}-${viewport.label}-${colorScheme}.png`),
      });
    }
  }
  await page.emulateMedia({ colorScheme: 'light' });
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light', {
    timeout: THEME_SETTLE_TIMEOUT,
  });
  await page.setViewportSize(DESKTOP_VIEWPORT);
}

async function assertRetailDrawerMetadataVisible(
  entryDrawer: Locator,
): Promise<void> {
  const metadataStrip = entryDrawer.getByTestId(DRAWER_METADATA_TEST_ID);
  const agentTypeBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.AGENT_TYPE}"]`,
  );
  const categoryBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.CATEGORY}"]`,
  );
  const licenceBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.LICENCE}"]`,
  );

  await expect(metadataStrip).toBeVisible({ timeout: UI_READY });
  await expect(agentTypeBadge).toBeVisible({ timeout: UI_READY });
  await expect(agentTypeBadge).toHaveText('Agent type: Chat', { timeout: UI_READY });
  await expect(categoryBadge).toBeVisible({ timeout: UI_READY });
  await expect(categoryBadge).toHaveText('Category: Retail', { timeout: UI_READY });
  await expect(licenceBadge).toBeVisible({ timeout: UI_READY });
  await expect(licenceBadge).toHaveText(`Licence: ${RETAIL_LICENSE_SPDX}`, {
    timeout: UI_READY,
  });
}

async function assertMobileDrawerFooterLayout(
  page: Page,
  entryDrawer: Locator,
): Promise<void> {
  await page.setViewportSize(MOBILE_VIEWPORT);

  const metadataStrip = entryDrawer.getByTestId(DRAWER_METADATA_TEST_ID);
  const agentTypeBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.AGENT_TYPE}"]`,
  );
  const categoryBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.CATEGORY}"]`,
  );
  const licenceBadge = metadataStrip.locator(
    `[data-metadata-key="${DRAWER_METADATA_KEY.LICENCE}"]`,
  );
  const footer = entryDrawer.getByTestId(READY_USE_FOOTER_TEST_ID);
  const adaptButton = entryDrawer.getByRole('button', {
    name: ADAPT_BUTTON_LABEL,
    exact: true,
  });
  const runButton = entryDrawer.getByRole('button', {
    name: RUN_CASES_BUTTON_LABEL,
    exact: true,
  });

  await expect(metadataStrip).toBeVisible({ timeout: UI_READY });
  await expect(agentTypeBadge).toBeVisible({ timeout: UI_READY });
  await expect(categoryBadge).toBeVisible({ timeout: UI_READY });
  await expect(licenceBadge).toBeVisible({ timeout: UI_READY });
  await expect(footer).toBeVisible({ timeout: UI_READY });
  await expect(adaptButton).toBeVisible({ timeout: UI_READY });
  await expect(runButton).toBeVisible({ timeout: UI_READY });

  await expect(async () => {
    const metadataBox = await metadataStrip.boundingBox();
    const agentTypeBox = await agentTypeBadge.boundingBox();
    const categoryBox = await categoryBadge.boundingBox();
    const licenceBox = await licenceBadge.boundingBox();
    const footerBox = await footer.boundingBox();
    const adaptBox = await adaptButton.boundingBox();
    const runBox = await runButton.boundingBox();

    const boxes = [
      metadataBox,
      agentTypeBox,
      categoryBox,
      licenceBox,
      footerBox,
      adaptBox,
      runBox,
    ];
    for (const boundingBox of boxes) {
      expect(boundingBox).not.toBeNull();
      expect(boundingBox!.x).toBeGreaterThanOrEqual(0);
      expect(boundingBox!.x + boundingBox!.width).toBeLessThanOrEqual(
        MOBILE_VIEWPORT.width,
      );
    }
    expect(runBox!.y).toBeGreaterThanOrEqual(adaptBox!.y + adaptBox!.height - 1);
  }).toPass({ timeout: THEME_SETTLE_TIMEOUT });

  // journey: read-only layout assertion verifying the 390 px drawer has no horizontal overflow
  const overflowMetrics = await entryDrawer.evaluate((drawerElement) => {
    const surfaceElement = drawerElement.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    const headerElement = surfaceElement?.children?.[0] ?? drawerElement;
    const scrollBodyElement = surfaceElement?.children?.[1] ?? drawerElement;
    return {
      drawerScrollWidth: drawerElement.scrollWidth,
      drawerClientWidth: drawerElement.clientWidth,
      headerScrollWidth: headerElement.scrollWidth,
      headerClientWidth: headerElement.clientWidth,
      bodyScrollWidth: scrollBodyElement.scrollWidth,
      bodyClientWidth: scrollBodyElement.clientWidth,
    };
  });
  expect(overflowMetrics.drawerScrollWidth).toBeLessThanOrEqual(
    overflowMetrics.drawerClientWidth,
  );
  expect(overflowMetrics.headerScrollWidth).toBeLessThanOrEqual(
    overflowMetrics.headerClientWidth,
  );
  expect(overflowMetrics.bodyScrollWidth).toBeLessThanOrEqual(
    overflowMetrics.bodyClientWidth,
  );

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

// journey: starts signed out on the external RL Environment Hub "Train on Future AGI" link, which redirects to /auth/jwt/login?returnTo=... where the user signs in through the login form
test(
  'HUB-E2E-003: Train on Future AGI link signs the customer in, opens the retail ready-environment drawer on Start/Train, and creates nothing before a click',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-003',
      area: 'env-hub',
      userGoal:
        'A signed-out customer follows the RL Environment Hub "Train on Future AGI" link for @futureagi/retail, signs in through the login page, lands on the templates catalogue with the retail drawer open on Use with my agent showing Agent type, Category, and Licence, and zero backend resources are created before a click',
      steps: [
        'seed official @futureagi/retail release pair and published Hub entry/version in Postgres',
        'follow the external "Train on Future AGI" link while signed out and confirm AuthGuard redirects to /auth/jwt/login with returnTo preserved',
        'sign in through the login form using actor credentials',
        'confirm landing on /dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train with the retail drawer open on Use with my agent, entry-drawer-metadata badges visible, and responsive 390 px metadata and footer layout',
        'follow an unknown official hub link and confirm the catalogue renders Retail Customer Support with no drawer and no error alert',
        'assert zero mutation requests to /simulate/, zero environments created for the actor org, and matching official Hub rows in Postgres',
      ],
      browserChecks: [
        'signed-out visit to /dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train redirects to /auth/jwt/login with the exact returnTo query param',
        'post-login landing opens the Retail Customer Support drawer showing entry-drawer-metadata badges (Agent type: Chat, Category: Retail, Licence: Apache-2.0), Use with my agent active (aria-selected="true"), and metadata and footer buttons within the 390 px viewport without horizontal overflow',
        'unknown hub query param renders the catalogue with Retail Customer Support visible, no open drawer, and no error alert',
      ],
      backendChecks: [
        'zero POST/PUT/PATCH/DELETE requests are sent to /simulate/ during or after sign-in',
        'zero simulate_hosted_harness_job and simulate_harness_agent_binding rows exist in Postgres for actor.organizationId',
        'backing official @futureagi/retail rows exist in simulate_env_hub_entry and simulate_env_hub_version in Postgres',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const seeded = await seedOfficialRetail(probe, actor.organizationId);
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        ...seeded,
      }),
    });

    const simulateMutations: Array<{ method: string; url: string }> = [];
    page.on('request', (req) => {
      if (MUTATION_METHODS.has(req.method())) {
        const pathname = new URL(req.url()).pathname;
        if (pathname.startsWith('/simulate/')) {
          simulateMutations.push({ method: req.method(), url: req.url() });
        }
      }
    });

    await test.step(
      'follow the external Train on Future AGI link while signed out and reach /auth/jwt/login with returnTo preserved',
      async () => {
        // journey: follows the external RL Environment Hub site link with returnTo while signed out
        await page.goto(TRAIN_FROM_SITE_URL, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });

        await expect(page).toHaveURL(
          (url) =>
            url.pathname === '/auth/jwt/login' &&
            url.searchParams.get('returnTo') === TRAIN_FROM_SITE_URL,
          { timeout: UI_READY },
        );
        await expect(page.getByLabel(/email/i)).toBeEditable({ timeout: UI_READY });
        await captureResponsiveThemes(page, testInfo, 'B5b-01-sign-in-from-site');
      },
      { timeout: 2 * UI_READY },
    );

    const entryDrawer = page
      .locator('.MuiDrawer-paper')
      .filter({ has: page.locator('[data-catalogue-surface="entry-drawer"]') });

    await test.step(
      'sign in through the login form and land on templates with the retail drawer open on Use with my agent',
      async () => {
        await page.getByLabel(/email/i).fill(actor.email);
        await page.getByLabel('Password', { exact: true }).fill(actor.password);
        await page.getByRole('button', { name: 'Log in', exact: true }).click();

        await expect(page).toHaveURL(
          (url) =>
            url.pathname === TEMPLATES_PATH &&
            url.searchParams.get('hub') === '@futureagi/retail' &&
            url.searchParams.get('intent') === 'train',
          { timeout: UI_READY },
        );

        await expect(entryDrawer).toBeVisible({ timeout: UI_READY });
        await expect(entryDrawer.getByText(RETAIL_TITLE, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(entryDrawer.getByText('Ready to run', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await assertRetailDrawerMetadataVisible(entryDrawer);
        await expect(
          entryDrawer.getByRole('tab', { name: 'Use with my agent' }),
        ).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        await expect(
          entryDrawer.getByText('Use it with your agent', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(entryDrawer.getByText('Loading agents…')).toBeHidden({
          timeout: UI_READY,
        });

        await captureResponsiveThemes(page, testInfo, 'B5b-02-templates-drawer-open');
        await assertMobileDrawerFooterLayout(page, entryDrawer);
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'unknown hub reference renders the catalogue without opening a drawer or showing an error',
      async () => {
        // journey: follows an external RL Environment Hub link carrying an unknown official ref
        await page.goto(UNKNOWN_HUB_FROM_SITE_URL, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });

        await expect(page.locator('[data-catalogue-surface="page"]')).toBeVisible({
          timeout: UI_READY,
        });
        await expect(
          page.getByRole('heading', { name: 'Catalogue' }),
        ).toBeVisible({ timeout: UI_READY });
        const retailCard = page.locator(`li[data-entry-key="${RETAIL_ENTRY_KEY}"]`);
        await expect(retailCard).toBeVisible({ timeout: UI_READY });
        await expect(retailCard.getByText(RETAIL_TITLE, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(retailCard.getByText('Chat', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(entryDrawer).toHaveCount(0);
        await expect(page.getByRole('alert')).toHaveCount(0);

        await captureResponsiveThemes(page, testInfo, 'B5b-03-unknown-hub-no-drawer');
      },
      { timeout: 2 * UI_READY },
    );

    // Backend & storage lane: zero mutations, zero environments created, official Hub rows present.
    expect(simulateMutations).toEqual([]);

    const createdJobs = await probe.pg<{ total: string }>(
      'SELECT count(*)::text AS total FROM simulate_hosted_harness_job WHERE organization_id = $1 AND deleted = false',
      [actor.organizationId],
    );
    expect(createdJobs[0]?.total).toBe('0');

    const createdBindings = await probe.pg<{ total: string }>(
      'SELECT count(*)::text AS total FROM simulate_harness_agent_binding WHERE organization_id = $1 AND deleted = false',
      [actor.organizationId],
    );
    expect(createdBindings[0]?.total).toBe('0');

    const hubRows = await probe.pg<{
      entry_id: string;
      visibility: string;
      status: string;
      latest_version_id: string;
      domain: string;
      license_spdx: string;
      published_at: string | null;
    }>(
      `SELECT e.id::text AS entry_id, e.visibility, e.status,
              e.latest_version_id::text AS latest_version_id,
              v.domain, v.license_spdx, v.published_at::text AS published_at
         FROM simulate_env_hub_entry e
         JOIN simulate_env_hub_version v ON v.id = e.latest_version_id
         JOIN omega_hub_publisher p ON p.id = e.publisher_id
        WHERE p.handle = $1 AND e.name = $2 AND e.deleted = false`,
      [OFFICIAL_HANDLE, RETAIL_NAME],
    );
    expect(hubRows).toHaveLength(1);
    expect(hubRows[0]).toMatchObject({
      entry_id: seeded.entryId,
      visibility: 'public',
      status: 'listed',
      latest_version_id: seeded.versionId,
      domain: 'retail',
      license_spdx: 'Apache-2.0',
    });
    expect(hubRows[0]?.published_at).toBeTruthy();
  },
);
