import { randomUUID } from 'node:crypto';
import type { Locator, Page, TestInfo } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import type { StateProbe } from '../../lib/state-probe';
import { exactPath } from '../../lib/url';

// One browser action's first-paint budget (e2e/README.md).
const UI_READY = 60_000;
const NAV_ATTEMPT_TIMEOUT = 10_000;
const THEME_SETTLE_TIMEOUT = 15_000;

const DESKTOP_VIEWPORT = { width: 1440, height: 900 } as const;
const MOBILE_VIEWPORT = { width: 390, height: 844 } as const;
const CAPTURE_COLOR_SCHEMES = ['light', 'dark'] as const;
const CAPTURE_VIEWPORTS = [
  { label: '1440', size: DESKTOP_VIEWPORT },
  { label: '390', size: MOBILE_VIEWPORT },
] as const;

// Pinned from frontend/src/layouts/dashboard/config-navigation.jsx and routes/paths.js.
const NAV_ENVIRONMENTS = 'Environments';
const ENVIRONMENTS_PATH = '/dashboard/simulate/environments';

// Pinned from futureagi/simulate/views/harness_release.py and services/harness_catalogue.py.
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const RETAIL_ENTRY_KEY = 'futureagi:retail';
const RETAIL_TITLE = 'Retail Customer Support';
const CLINIC_SCHEDULING_HUB_NAME = 'clinic-scheduling';
const CLINIC_SCHEDULING_ENTRY_KEY = 'futureagi:clinic_scheduling';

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
const RETAIL_LICENSE_NOTICE =
  'Copyright Future AGI. Licensed under the Apache License, Version 2.0.';
const RETAIL_ENV_DIGEST = `sha256:e2e1${'0'.repeat(59)}1`;
const RETAIL_SUITE_DIGEST = `sha256:e2e2${'0'.repeat(59)}2`;
const RETAIL_PACKAGE_DIGEST = `sha256:e2e3${'0'.repeat(59)}3`;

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

interface CatalogueEntryPayload {
  id: string;
  entry_key: string;
  name: string;
  source_kind: string;
  agent_type: string | null;
  agent_type_label: string | null;
  task_type: string | null;
  task_type_label: string | null;
  category: string | null;
  category_label: string | null;
  license_spdx: string | null;
  license_notice: string;
  support_status: string;
  support_label: string;
  can_run: boolean;
  system: boolean;
}

interface CatalogueResponsePayload {
  results: CatalogueEntryPayload[];
  total: number;
  filtered_total: number;
}

interface SeededReadyHubRow {
  entry_id: string;
  name: string;
  visibility: string;
  status: string;
  version_id: string;
  domain: string;
  modalities: string[];
  license_spdx: string;
  environment_release_id: string | null;
  suite_release_id: string | null;
  published_at: string | null;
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

  // Deliberately omit agent_type, channel, task_type, and category from the release manifest
  // so the in-app catalogue must source them from simulate_env_hub_version.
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

test(
  'HUB-E2E-002: In-app Environment Catalogue reads published Hub metadata and licence for retail while withholding unpublished Hub rows',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-002',
      area: 'env-hub',
      userGoal:
        'A signed-in customer opens Environments -> Catalogue via the UI, sees published official @futureagi/retail enriched strictly from public_versions() (with unpublished Hub rows excluded) and opens the retail drawer showing Agent type, Category, and Licence cleanly at desktop and 390 px viewports',
      steps: [
        'verify postgres-schema-bootstrap seeded unpublished @futureagi/clinic-scheduling Hub row (published_at IS NULL) without manual insertion',
        'seed official @futureagi/retail release pair and published EnvHubEntry/EnvHubVersion in Postgres without hardcoded manifest category/agent_type/task_type',
        'sign in through the sign-in page',
        'navigate to Environments from the sidebar and open the Environment Catalogue via Browse all',
        'verify catalogue API returns Hub-sourced Agent type, Task type, Category, and Licence for published retail while excluding unpublished clinic-scheduling Hub metadata',
        'filter by Hub-sourced Agent type Chat, Task type Customer support, and Category Retail, and inspect the retail card',
        'open the retail drawer, verify Agent type, Category, and Licence metadata badges on screen before screenshot capture, and assert 390 px metadata and footer layout without horizontal overflow',
        'verify backing Postgres Hub tables for retail',
      ],
      browserChecks: [
        'Environments -> Catalogue opens inside the right-hand drawer with Retail Customer Support and Clinic scheduling visible',
        'Agent type = Chat, Task type = Customer support, and Category = Retail filters produce active chips, retain Retail Customer Support with its Chat badge, and exclude unpublished clinic_scheduling',
        'clicking Retail Customer Support opens the ready-environment drawer showing entry-drawer-metadata badges (Agent type: Chat, Category: Retail, Licence: Apache-2.0), Ready to run, Use with my agent, chat agent prompt, and release retail',
        'at 390 px width, the metadata strip, its 3 badges, the ready-use-footer, and both Adapt/Run buttons stay within the 390 px viewport, stack vertically, and produce no horizontal drawer overflow',
      ],
      backendChecks: [
        'Postgres simulate_env_hub_entry and simulate_env_hub_version hold bootstrap-seeded unpublished @futureagi/clinic-scheduling (published_at IS NULL, domain=healthcare, license_spdx=Apache-2.0, environment_release_id IS NOT NULL)',
        'GET /simulate/api/harness-releases/catalogue/ returns Hub-sourced metadata and licence (Chat, Customer support, Retail, Apache-2.0, license_notice) for published futureagi:retail and returns license_spdx=null (and empty license_notice) for unpublished futureagi:clinic_scheduling',
        'Postgres simulate_env_hub_entry and simulate_env_hub_version hold the published @futureagi/retail row with domain, modalities, license_spdx, license_notice, and data_licenses',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const bootstrapUnpublishedHubRows = await probe.pg<SeededReadyHubRow>(
      `SELECT e.id::text AS entry_id,
              e.name,
              e.visibility,
              e.status,
              v.id::text AS version_id,
              v.domain,
              v.modalities,
              v.license_spdx,
              v.environment_release_id::text AS environment_release_id,
              v.suite_release_id::text AS suite_release_id,
              v.published_at::text AS published_at
         FROM simulate_env_hub_entry e
         JOIN simulate_env_hub_version v
           ON v.entry_id = e.id AND v.deleted = false AND v.yanked_at IS NULL
         JOIN omega_hub_publisher p ON p.id = e.publisher_id
        WHERE p.handle = $1
          AND e.name = $2
          AND e.deleted = false
        ORDER BY v.semver_key DESC, v.updated_at DESC`,
      [OFFICIAL_HANDLE, CLINIC_SCHEDULING_HUB_NAME],
    );
    const clinicHubRow = bootstrapUnpublishedHubRows[0];
    expect(clinicHubRow).toBeDefined();
    expect(clinicHubRow).toMatchObject({
      name: CLINIC_SCHEDULING_HUB_NAME,
      visibility: 'public',
      status: 'listed',
      domain: 'healthcare',
      license_spdx: RETAIL_LICENSE_SPDX,
      published_at: null,
    });
    expect(clinicHubRow?.modalities).toContain('audio');
    expect(clinicHubRow?.environment_release_id).toBeTruthy();

    const seeded = await seedOfficialRetail(probe, actor.organizationId);
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        ...seeded,
        bootstrapUnpublishedHub: {
          clinicScheduling: {
            entryId: clinicHubRow?.entry_id,
            versionId: clinicHubRow?.version_id,
            environmentReleaseId: clinicHubRow?.environment_release_id,
            publishedAt: clinicHubRow?.published_at,
          },
        },
      }),
    });

    await test.step(
      'sign in through the sign-in page',
      async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await expect(page).toHaveURL(/\/dashboard\/get-started/, { timeout: UI_READY });
        await expect(page.getByText('Get started').first()).toBeVisible({ timeout: UI_READY });
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'open Environments from the sidebar',
      async () => {
        await expect(async () => {
          if (new URL(page.url()).pathname !== ENVIRONMENTS_PATH) {
            await page
              .getByRole('link', { name: NAV_ENVIRONMENTS, exact: true })
              .click({ timeout: NAV_ATTEMPT_TIMEOUT });
          }
          await expect(page).toHaveURL(exactPath(ENVIRONMENTS_PATH), {
            timeout: NAV_ATTEMPT_TIMEOUT,
          });
        }).toPass({ timeout: UI_READY });

        const buildButton = page.getByRole('button', { name: 'Build environment', exact: true });
        const inlineBrowseButton = page.getByRole('button', { name: /^Browse all(?:\s+\d+)?$/ });
        await expect(buildButton.or(inlineBrowseButton)).toBeVisible({ timeout: UI_READY });
        await captureResponsiveThemes(page, testInfo, 'B5-01-environments');
      },
      { timeout: 2 * UI_READY },
    );

    const catalogueDrawer = page
      .locator('.MuiDrawer-paper')
      .filter({ has: page.locator('[data-catalogue-surface="drawer"]') });
    const retailCard = catalogueDrawer.locator(`li[data-entry-key="${RETAIL_ENTRY_KEY}"]`);
    const clinicCard = catalogueDrawer.locator(
      `li[data-entry-key="${CLINIC_SCHEDULING_ENTRY_KEY}"]`,
    );

    await test.step(
      'open Catalogue, verify strict public_versions() Hub metadata and licence, and filter by Hub facets',
      async () => {
        const catalogueResponsePromise = page.waitForResponse(
          (response) =>
            response.request().method() === 'GET' &&
            new URL(response.url()).pathname.endsWith(CATALOGUE_API),
          { timeout: UI_READY },
        );

        const buildButton = page.getByRole('button', { name: 'Build environment', exact: true });
        if (await buildButton.isVisible()) {
          await buildButton.click();
          await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS_PATH}?build=`), { timeout: UI_READY });
          const drawerBrowseButton = page
            .locator('.MuiDrawer-paper')
            .getByRole('button', { name: /^Browse all(?:\s+\d+)?$/ });
          await expect(drawerBrowseButton).toBeVisible({ timeout: UI_READY });
          await drawerBrowseButton.click();
        } else {
          await page.getByRole('button', { name: /^Browse all(?:\s+\d+)?$/ }).click();
        }

        const catalogueResponse = await catalogueResponsePromise;
        expect(catalogueResponse.status()).toBe(200);
        const catalogueBody = (await catalogueResponse.json()) as CatalogueResponsePayload;
        const retailApiEntry = catalogueBody.results.find(
          (entry) => entry.entry_key === RETAIL_ENTRY_KEY,
        );
        expect(retailApiEntry).toMatchObject({
          entry_key: RETAIL_ENTRY_KEY,
          name: RETAIL_TITLE,
          source_kind: 'futureagi',
          agent_type: 'chat',
          agent_type_label: 'Chat',
          task_type: 'customer_support',
          task_type_label: 'Customer support',
          category: 'retail',
          category_label: 'Retail',
          license_spdx: RETAIL_LICENSE_SPDX,
          license_notice: RETAIL_LICENSE_NOTICE,
          support_status: 'ready_to_run',
          support_label: 'Ready to run',
          can_run: true,
          system: true,
        });

        // Unpublished bootstrap Hub rows (published_at IS NULL) must not leak public Hub metadata.
        const clinicApiEntry = catalogueBody.results.find(
          (entry) => entry.entry_key === CLINIC_SCHEDULING_ENTRY_KEY,
        );
        expect(clinicApiEntry).toMatchObject({
          entry_key: CLINIC_SCHEDULING_ENTRY_KEY,
          source_kind: 'futureagi',
          task_type: null,
          task_type_label: null,
          category: 'general',
          category_label: 'General',
          license_spdx: null,
          license_notice: '',
          system: true,
        });

        await expect(catalogueDrawer).toBeVisible({ timeout: UI_READY });
        await expect(catalogueDrawer.getByRole('heading', { name: 'Catalogue' })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(retailCard).toBeVisible({ timeout: UI_READY });
        await expect(clinicCard).toBeVisible({ timeout: UI_READY });

        // Select Hub-sourced Agent type (Chat), Task type (Customer support), and Category (Retail).
        await catalogueDrawer.getByRole('combobox', { name: 'Agent type' }).click();
        await page.getByRole('option', { name: /^Chat\b/ }).click();
        await catalogueDrawer.getByRole('combobox', { name: 'Task type' }).click();
        await page.getByRole('option', { name: /^Customer support\b/ }).click();
        await catalogueDrawer.getByRole('combobox', { name: 'Category' }).click();
        await page.getByRole('option', { name: /^Retail\b/ }).click();

        const chipBar = catalogueDrawer.getByLabel('Active filters');
        await expect(chipBar.getByText('Agent type: Chat', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(
          chipBar.getByText('Task type: Customer support', { exact: true }),
        ).toBeVisible({
          timeout: UI_READY,
        });
        await expect(chipBar.getByText('Category: Retail', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
          timeout: UI_READY,
        });
        await expect(retailCard).toBeVisible({ timeout: UI_READY });
        await expect(retailCard).toContainText(RETAIL_TITLE);
        await expect(retailCard).toContainText('Chat');
        await expect(retailCard).toContainText('Ready to run');
        await expect(clinicCard).toHaveCount(0);

        await captureResponsiveThemes(page, testInfo, 'B5-02-catalogue-open');
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'open the retail drawer, verify Agent type/Category/Licence metadata, and assert 390 px layout without overflow',
      async () => {
        await retailCard.getByRole('button', { name: `Open ${RETAIL_TITLE}` }).click();

        const entryDrawer = page
          .locator('.MuiDrawer-paper')
          .filter({ has: page.locator('[data-catalogue-surface="entry-drawer"]') });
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
          entryDrawer.getByText('Choose a chat agent, or connect one here.', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(entryDrawer.getByText('Loading agents…')).toBeHidden({
          timeout: UI_READY,
        });
        await expect(entryDrawer).toContainText(`release ${RETAIL_NAME}`);

        await captureResponsiveThemes(page, testInfo, 'B5-03-retail-drawer-open');
        await assertMobileDrawerFooterLayout(page, entryDrawer);
      },
      { timeout: 2 * UI_READY },
    );

    // Storage lane: assert backing official Hub entry and version rows in Postgres.
    const hubRows = await probe.pg<{
      entry_id: string;
      visibility: string;
      status: string;
      latest_version_id: string;
      version_id: string;
      domain: string;
      modalities: string[];
      license_spdx: string;
      license_notice: string;
      data_licenses: Array<{ scope: string; spdx: string }>;
      environment_release_id: string;
      suite_release_id: string;
      published_at: string | null;
    }>(
      `SELECT e.id::text AS entry_id, e.visibility, e.status,
              e.latest_version_id::text AS latest_version_id,
              v.id::text AS version_id, v.domain, v.modalities,
              v.license_spdx, v.license_notice, v.data_licenses,
              v.environment_release_id::text AS environment_release_id,
              v.suite_release_id::text AS suite_release_id,
              v.published_at::text AS published_at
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
      version_id: seeded.versionId,
      domain: 'retail',
      modalities: ['text', 'tools'],
      license_spdx: RETAIL_LICENSE_SPDX,
      license_notice: RETAIL_LICENSE_NOTICE,
      environment_release_id: seeded.environmentReleaseId,
      suite_release_id: seeded.suiteReleaseId,
    });
    expect(hubRows[0]?.published_at).toBeTruthy();
    expect(hubRows[0]?.data_licenses).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ scope: 'package', spdx: RETAIL_LICENSE_SPDX }),
        expect.objectContaining({ scope: 'data', spdx: RETAIL_LICENSE_SPDX }),
      ]),
    );
  },
);
