import { createHash, randomUUID } from 'node:crypto';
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

// Pinned from futureagi/simulate/views/harness_release.py and futureagi/simulate/views/env_hub.py.
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const HUB_ENVIRONMENTS_API_PREFIX = '/simulate/api/hub/environments/';

// Pinned from frontend/src/sections/simulate/environments/hub/ForkAction.jsx
// and frontend/src/sections/simulate/environments/catalogue/EnvironmentCatalogueView.jsx.
const TEST_ID = {
  FORK_SECTION: 'fork-action-section',
  FORK_RESULT: 'fork-action-result',
  FORK_ERROR: 'fork-action-error',
  FORKED_BANNER: 'catalogue-forked-banner',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const LICENSE_SPDX = 'Apache-2.0';
const LICENSE_NOTICE = 'Copyright E2E Organization. Licensed under Apache-2.0.';

interface ForkResponsePayload {
  created: boolean;
  entry_id: string;
  version_id: string;
  ref: string;
  handle: string;
  name: string;
  version: string;
  title: string;
  visibility: string;
  parent_version_id: string | null;
  forked_from: {
    ref: string;
    version: string;
    package_digest: string;
  } | null;
  environment_release_id: string | null;
  suite_release_id: string | null;
  public_suite_release_id: string | null;
  digests: {
    environment_digest: string;
    suite_digest: string;
    public_suite_digest: string;
  };
}

interface CataloguePayload {
  results: Array<{
    entry_key: string;
    name: string;
    source_kind: string;
    hub_ref: string | null;
    hub_handle: string | null;
    hub_name: string | null;
    hub_version: string | null;
    can_run: boolean;
    can_fork: boolean;
  }>;
  features: {
    private_registry: boolean;
    community_hub: boolean;
  };
}

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

async function ensureOrganizationPublisher(
  probe: StateProbe,
  organizationId: string,
  fallbackHandle: string,
): Promise<{ id: string; handle: string }> {
  // Match publishing._resolve_target_publisher_for_fork ordering so the forked copy
  // lands under the exact publisher this spec inspects even when workers share an actor.
  const existing = await probe.pg<{ id: string; handle: string }>(
    `SELECT id::text AS id, handle
       FROM omega_hub_publisher
      WHERE organization_id = $1
        AND kind = 'organization'
        AND deleted = false
        AND suspended_at IS NULL
        AND erased_at IS NULL
      ORDER BY created_at ASC, id ASC
      LIMIT 1`,
    [organizationId],
  );
  if (existing.length > 0) {
    return existing[0];
  }

  const publisherId = randomUUID();
  await probe.pg(
    `INSERT INTO omega_hub_publisher (
       id, created_at, updated_at, deleted, handle, kind, owner_user_id, organization_id,
       display_name, bio, website, github_login, avatar_key, tier,
       verification_note, suspended_reason
     ) VALUES (
       $1, NOW(), NOW(), false, $2, 'organization', NULL, $3,
       'E2E Fork Organization', 'Organization publisher for E2E fork flow.',
       'https://futureagi.com', '', '', 'community', '', ''
     )`,
    [publisherId, fallbackHandle, organizationId],
  );
  return { id: publisherId, handle: fallbackHandle };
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

async function assertMobileDrawerNoOverflow(
  page: Page,
  entryDrawer: Locator,
): Promise<void> {
  await page.setViewportSize(MOBILE_VIEWPORT);
  await expect(entryDrawer).toBeVisible({ timeout: UI_READY });

  // journey: read-only layout assertion verifying the 390 px drawer with ForkAction has no horizontal overflow
  const metrics = await entryDrawer.evaluate((drawerElement) => {
    const surfaceElement = drawerElement.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    const bodyElement = surfaceElement?.children?.[1] ?? drawerElement;
    return {
      drawerScrollWidth: drawerElement.scrollWidth,
      drawerClientWidth: drawerElement.clientWidth,
      bodyScrollWidth: bodyElement.scrollWidth,
      bodyClientWidth: bodyElement.clientWidth,
    };
  });
  expect(metrics.drawerScrollWidth).toBeLessThanOrEqual(metrics.drawerClientWidth);
  expect(metrics.bodyScrollWidth).toBeLessThanOrEqual(metrics.bodyClientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

test(
  'HUB-E2E-006: Forking a private Organization catalogue entry creates a certified private copy with parent_version and matching digests',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-006',
      area: 'env-hub',
      userGoal:
        'A signed-in customer navigates to Environments -> Catalogue, filters Source = Organization, opens a private certified entry, clicks Fork, sees the created copy confirmation and returns to the Organization catalogue, with the forked Hub entry, parent_version_id, certified status, matching digests, and org-owned releases persisted in Postgres',
      steps: [
        'seed an organization publisher, org-owned environment/full-suite/public-suite releases, and a certified private EnvHubEntry/EnvHubVersion in Postgres',
        'sign in through the sign-in page',
        'navigate to Environments from the sidebar and open the Environment Catalogue via Browse all',
        'filter Source = Organization and verify the seeded private entry appears with active Source: Organization chip',
        'open the entry drawer, verify ForkAction is visible, and click Fork',
        'verify real POST .../fork/ with Idempotency-Key returns 201 and the drawer displays the forked copy ref, lineage, and matching digests',
        'click View in Organization catalogue and verify the forked notice banner and Organization catalogue state',
        'verify forked simulate_env_hub_entry, simulate_env_hub_version (parent_version_id, certified, digests), and org-owned releases in Postgres',
      ],
      browserChecks: [
        'Source = Organization filter displays the seeded private entry and produces active chip Source: Organization',
        'entry drawer shows ForkAction with source ref, Fork button, and clean 390 px layout with no horizontal overflow',
        'clicking Fork renders fork-action-result with Forked copy created, @handle/name-fork ref, Forked from lineage, and environment/suite digests',
        'clicking View in Organization catalogue closes the drawer, keeps Source: Organization active, displays catalogue-forked-banner naming the forked ref, and renders the highlighted forked card with the forked ref alongside the original card',
      ],
      backendChecks: [
        'POST /simulate/api/hub/environments/{handle}/{name}/fork/ carries an Idempotency-Key header and returns 201 with created=true, parent_version_id, and matching digests',
        'Postgres simulate_env_hub_entry holds the forked private entry owned by actor.organizationId and actor.workspaceId with latest_version_id set',
        'Postgres simulate_env_hub_version holds the forked version with parent_version_id equal to the source version id, certification_status=certified, certified_at, published_at, and matching environment_digest and suite_digest',
        'backing simulate_harness_environment_release and simulate_harness_suite_release rows belong to actor.organizationId (never NULL)',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 10);
    const publisher = await ensureOrganizationPublisher(
      probe,
      actor.organizationId,
      `e2e-fork-${runSuffix}`,
    );

    // Keep sourceHubName <= 35 chars so `${sourceHubName}-fork` stays within 40 chars.
    const sourceHubName = `ops-world-${runSuffix}`;
    const expectedForkName = `${sourceHubName}-fork`;
    const expectedForkRef = `@${publisher.handle}/${expectedForkName}`;
    const sourceRef = `@${publisher.handle}/${sourceHubName}`;
    const sourceTitle = `Org Ops World ${runSuffix}`;
    const forkTitle = `${sourceTitle} (fork)`;
    const sourceReleaseName = `ops_world_${runSuffix.replace(/-/g, '_')}`;

    const sourceEnvReleaseId = randomUUID();
    const sourceSuiteReleaseId = randomUUID();
    const sourcePublicSuiteReleaseId = randomUUID();
    const sourceEntryId = randomUUID();
    const sourceVersionId = randomUUID();
    const sourceEnvDigest = sha256Digest(`b10-env-${runSuffix}`);
    const sourceSuiteDigest = sha256Digest(`b10-suite-${runSuffix}`);
    const sourcePublicSuiteDigest = sha256Digest(`b10-pub-suite-${runSuffix}`);
    const sourcePackageDigest = sha256Digest(`b10-pkg-${runSuffix}`);
    const sourceArchiveSha256 = sha256Digest(`b10-arc-${runSuffix}`);
    const expectedSourceEntryKey = `release:${sourceEnvDigest}`;
    const expectedForkEntryKey = `hub:${publisher.handle}/${expectedForkName}`;

    await probe.pg(
      `INSERT INTO simulate_harness_environment_release (
         id, created_at, updated_at, deleted, organization_id, workspace_id,
         digest, name, object_key, manifest, tools, policy, visibility
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3,
         $4, $5, $6, $7::jsonb, $8::jsonb, $9::jsonb, 'private'
       )`,
      [
        sourceEnvReleaseId,
        actor.organizationId,
        actor.workspaceId,
        sourceEnvDigest,
        sourceReleaseName,
        `harness-releases/${actor.organizationId}/environment/${sourceEnvDigest}.tar.gz`,
        JSON.stringify({
          schema_version: 'futureagi.harness.environment_release.v1',
          name: sourceReleaseName,
          digest: sourceEnvDigest,
          source: 'env_package',
          world_runtime: 'env_package_world',
          metadata: {
            version: VERSION_NUMBER,
            catalogue: {
              title: sourceTitle,
              summary: 'Private certified operations environment for Organization fork E2E.',
              records: { shipments: 18 },
              apps: [],
              example_requests: ['Reroute shipment #208 to the backup warehouse.'],
              split_counts: { train: 18, test: 6 },
            },
          },
        }),
        JSON.stringify([
          {
            name: 'reroute_shipment',
            description: 'Reroute a shipment to another warehouse',
            mutates_state: true,
          },
        ]),
        JSON.stringify({
          rules: [
            {
              id: 'confirm_warehouse_capacity',
              class: 'agent_policy',
              text: 'Verify target warehouse capacity before rerouting a shipment.',
            },
          ],
        }),
      ],
    );

    await probe.pg(
      `INSERT INTO simulate_harness_suite_release (
         id, created_at, updated_at, deleted, organization_id, workspace_id,
         digest, name, environment_id, object_key, manifest, personas, splits
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3,
         $4, $5, $6, $7, $8::jsonb, '[]'::jsonb, '{"train-001":"train","test-001":"test"}'::jsonb
       )`,
      [
        sourceSuiteReleaseId,
        actor.organizationId,
        actor.workspaceId,
        sourceSuiteDigest,
        `${sourceReleaseName}_base`,
        sourceEnvReleaseId,
        `harness-releases/${actor.organizationId}/suite/${sourceSuiteDigest}.tar.gz`,
        JSON.stringify({
          schema_version: 'futureagi.harness.suite_release.v1',
          name: `${sourceReleaseName}_base`,
          digest: sourceSuiteDigest,
          source: 'env_package',
          environment: { digest: sourceEnvDigest },
          scenarios: [
            { key: 'train-001', path: 'scenarios/train-001', origin: 'base', split: 'train' },
            { key: 'test-001', path: 'scenarios/test-001', origin: 'base', split: 'test' },
          ],
        }),
      ],
    );

    await probe.pg(
      `INSERT INTO simulate_harness_suite_release (
         id, created_at, updated_at, deleted, organization_id, workspace_id,
         digest, name, environment_id, object_key, manifest, personas, splits
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3,
         $4, $5, $6, $7, $8::jsonb, '[]'::jsonb, '{"train-001":"train"}'::jsonb
       )`,
      [
        sourcePublicSuiteReleaseId,
        actor.organizationId,
        actor.workspaceId,
        sourcePublicSuiteDigest,
        `${sourceReleaseName}_public`,
        sourceEnvReleaseId,
        `harness-releases/${actor.organizationId}/suite/${sourcePublicSuiteDigest}.tar.gz`,
        JSON.stringify({
          schema_version: 'futureagi.harness.suite_release.v1',
          name: `${sourceReleaseName}_public`,
          digest: sourcePublicSuiteDigest,
          source: 'env_package',
          environment: { digest: sourceEnvDigest },
          scenarios: [
            { key: 'train-001', path: 'scenarios/train-001', origin: 'base', split: 'train' },
          ],
        }),
      ],
    );

    await probe.pg(
      `INSERT INTO simulate_env_hub_entry (
         id, created_at, updated_at, deleted, publisher_id, name, visibility,
         owner_org_id, owner_workspace_id, title, summary, status
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'private',
         $4, $5, $6, 'Private certified operations environment for Organization fork E2E.', 'listed'
       )`,
      [
        sourceEntryId,
        publisher.id,
        sourceHubName,
        actor.organizationId,
        actor.workspaceId,
        sourceTitle,
      ],
    );

    await probe.pg(
      `INSERT INTO simulate_env_hub_version (
         id, created_at, updated_at, deleted, entry_id, version, semver_key,
         package_digest, archive_sha256, packaging_kind, runtime_kind,
         license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
         domain, modalities, task_count, split_counts,
         certification_status, certified_at, answer_exposure, withheld_globs, preview,
         environment_release_id, suite_release_id, public_suite_release_id,
         environment_digest, suite_digest, object_key, published_at, yanked_reason
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, $4,
         $5, $6, 'python_wheel', 'env_package_world',
         $7, $8, '[]'::jsonb, true, false,
         'logistics', '["text","tools"]'::jsonb, 24, '{"train":18,"test":6}'::jsonb,
         'certified', NOW(), 'withheld', '["tests/held/**"]'::jsonb, '{"tasks":[]}'::jsonb,
         $9, $10, $11,
         $12, $13, '', NOW(), ''
       )`,
      [
        sourceVersionId,
        sourceEntryId,
        VERSION_NUMBER,
        VERSION_SEMVER_KEY,
        sourcePackageDigest,
        sourceArchiveSha256,
        LICENSE_SPDX,
        LICENSE_NOTICE,
        sourceEnvReleaseId,
        sourceSuiteReleaseId,
        sourcePublicSuiteReleaseId,
        sourceEnvDigest,
        sourceSuiteDigest,
      ],
    );
    await probe.pg(
      'UPDATE simulate_env_hub_entry SET latest_version_id = $1, updated_at = NOW() WHERE id = $2',
      [sourceVersionId, sourceEntryId],
    );

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        publisher,
        sourceEntryId,
        sourceVersionId,
        sourceRef,
        expectedForkRef,
        sourceEnvReleaseId,
        sourceSuiteReleaseId,
        sourcePublicSuiteReleaseId,
        sourceEnvDigest,
        sourceSuiteDigest,
      }),
    });

    await test.step(
      'sign in through the sign-in page',
      async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await expect(page).toHaveURL(/\/dashboard\/get-started/, { timeout: UI_READY });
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
      },
      { timeout: 2 * UI_READY },
    );

    const catalogueDrawer = page
      .locator('.MuiDrawer-paper')
      .filter({ has: page.locator('[data-catalogue-surface="drawer"]') });
    const orgCard = catalogueDrawer.locator(`li[data-entry-key="${expectedSourceEntryKey}"]`);
    const forkedCard = catalogueDrawer.locator(`li[data-entry-key="${expectedForkEntryKey}"]`);

    await test.step(
      'open Environment Catalogue and filter Source = Organization',
      async () => {
        const buildButton = page.getByRole('button', { name: 'Build environment', exact: true });
        if (await buildButton.isVisible()) {
          await buildButton.click();
          await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS_PATH}?build=`), {
            timeout: UI_READY,
          });
          const drawerBrowseButton = page
            .locator('.MuiDrawer-paper')
            .getByRole('button', { name: /^Browse all(?:\s+\d+)?$/ });
          await expect(drawerBrowseButton).toBeVisible({ timeout: UI_READY });
          await drawerBrowseButton.click();
        } else {
          await page.getByRole('button', { name: /^Browse all(?:\s+\d+)?$/ }).click();
        }

        await expect(catalogueDrawer).toBeVisible({ timeout: UI_READY });
        await expect(catalogueDrawer.getByRole('heading', { name: 'Catalogue' })).toBeVisible({
          timeout: UI_READY,
        });

        const orgFilterResponsePromise = page.waitForResponse(
          (response) => {
            const url = new URL(response.url());
            return (
              response.request().method() === 'GET' &&
              url.pathname.endsWith(CATALOGUE_API) &&
              url.searchParams.get('source') === 'organization'
            );
          },
          { timeout: UI_READY },
        );

        await catalogueDrawer.getByRole('combobox', { name: 'Source' }).click();
        await page.getByRole('option', { name: /^Organization\b/ }).click();

        const orgFilterResponse = await orgFilterResponsePromise;
        expect(orgFilterResponse.status()).toBe(200);
        const catalogueBody = (await orgFilterResponse.json()) as CataloguePayload;
        expect(catalogueBody.features.private_registry).toBe(true);
        const matchingApiEntry = catalogueBody.results.find(
          (item) => item.entry_key === expectedSourceEntryKey,
        );
        expect(matchingApiEntry).toMatchObject({
          entry_key: expectedSourceEntryKey,
          name: sourceTitle,
          source_kind: 'organization',
          hub_ref: sourceRef,
          hub_handle: publisher.handle,
          hub_name: sourceHubName,
          hub_version: VERSION_NUMBER,
          can_fork: true,
        });

        const chipBar = catalogueDrawer.getByLabel('Active filters');
        await expect(chipBar.getByText('Source: Organization', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
          timeout: UI_READY,
        });
        await expect(orgCard).toBeVisible({ timeout: UI_READY });
        await expect(orgCard).toContainText(sourceTitle);
        await expect(orgCard).toContainText(sourceRef);

        await captureResponsiveThemes(page, testInfo, 'B10-01-org-catalogue');
      },
      { timeout: 2 * UI_READY },
    );

    const entryDrawer = page
      .locator('.MuiDrawer-paper')
      .filter({ has: page.locator('[data-catalogue-surface="entry-drawer"]') });
    let forkResponseBody: ForkResponsePayload | null = null;

    await test.step(
      'open the Organization entry drawer and fork via real POST .../fork/',
      async () => {
        await orgCard.getByRole('button', { name: `Open ${sourceTitle}` }).click();

        await expect(entryDrawer).toBeVisible({ timeout: UI_READY });
        await expect(entryDrawer.getByText(sourceTitle, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });

        const forkSection = entryDrawer.getByTestId(TEST_ID.FORK_SECTION);
        await expect(forkSection).toBeVisible({ timeout: UI_READY });
        await expect(forkSection).toContainText(`${sourceRef} · v${VERSION_NUMBER}`);

        const forkButton = forkSection.getByRole('button', { name: 'Fork', exact: true });
        await expect(forkButton).toBeVisible({ timeout: UI_READY });
        await expect(forkButton).toBeEnabled({ timeout: UI_READY });

        await captureResponsiveThemes(page, testInfo, 'B10-02-drawer-fork-ready');

        const expectedForkPath = `${HUB_ENVIRONMENTS_API_PREFIX}${publisher.handle}/${sourceHubName}/fork/`;
        const forkResponsePromise = page.waitForResponse(
          (response) =>
            response.request().method() === 'POST' &&
            new URL(response.url()).pathname.endsWith(expectedForkPath),
          { timeout: UI_READY },
        );

        await forkButton.click();

        const forkResponse = await forkResponsePromise;
        const sentIdempotencyKey = forkResponse.request().headers()['idempotency-key'];
        expect(sentIdempotencyKey).toBeTruthy();
        expect(forkResponse.status()).toBe(201);

        const forkBody = (await forkResponse.json()) as ForkResponsePayload;
        forkResponseBody = forkBody;
        expect(forkBody).toMatchObject({
          created: true,
          ref: expectedForkRef,
          handle: publisher.handle,
          name: expectedForkName,
          version: VERSION_NUMBER,
          title: forkTitle,
          visibility: 'private',
          parent_version_id: sourceVersionId,
          forked_from: {
            ref: sourceRef,
            version: VERSION_NUMBER,
            package_digest: sourcePackageDigest,
          },
          environment_release_id: sourceEnvReleaseId,
          suite_release_id: sourceSuiteReleaseId,
          public_suite_release_id: sourcePublicSuiteReleaseId,
          digests: {
            environment_digest: sourceEnvDigest,
            suite_digest: sourceSuiteDigest,
            public_suite_digest: sourcePublicSuiteDigest,
          },
        });

        await expect(entryDrawer.getByTestId(TEST_ID.FORK_ERROR)).toHaveCount(0);
        const resultPanel = entryDrawer.getByTestId(TEST_ID.FORK_RESULT);
        await expect(resultPanel).toBeVisible({ timeout: UI_READY });
        await expect(resultPanel).toContainText('Forked copy created');
        await expect(
          forkSection.getByRole('button', { name: 'Forked', exact: true }),
        ).toBeDisabled();
        await expect(resultPanel).toContainText(`${expectedForkRef} · v${VERSION_NUMBER} · private`);
        await expect(resultPanel).toContainText(`Forked from ${sourceRef}@${VERSION_NUMBER}`);
        await expect(resultPanel).toContainText(`Environment digest: ${sourceEnvDigest}`);
        await expect(resultPanel).toContainText(`Suite digest: ${sourceSuiteDigest}`);

        await assertMobileDrawerNoOverflow(page, entryDrawer);
        await captureResponsiveThemes(page, testInfo, 'B10-03-fork-created');
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'return to Organization catalogue via View in Organization catalogue and verify forked notice',
      async () => {
        const viewOrgCatalogueButton = entryDrawer
          .getByTestId(TEST_ID.FORK_RESULT)
          .getByRole('button', { name: 'View in Organization catalogue', exact: true });
        await expect(viewOrgCatalogueButton).toBeVisible({ timeout: UI_READY });
        await viewOrgCatalogueButton.click();

        await expect(entryDrawer).toHaveCount(0, { timeout: UI_READY });
        await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
          timeout: UI_READY,
        });

        const forkedBanner = catalogueDrawer.getByTestId(TEST_ID.FORKED_BANNER);
        await expect(forkedBanner).toBeVisible({ timeout: UI_READY });
        await expect(forkedBanner).toContainText(
          `Forked copy ${forkTitle} (${expectedForkRef}) is ready in your Organization catalogue.`,
        );

        const chipBar = catalogueDrawer.getByLabel('Active filters');
        await expect(chipBar.getByText('Source: Organization', { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(orgCard).toBeVisible({ timeout: UI_READY });
        await expect(orgCard).toContainText(sourceRef);
        await expect(forkedCard).toBeVisible({ timeout: UI_READY });
        await expect(forkedCard).toContainText(forkTitle);
        await expect(forkedCard).toContainText(expectedForkRef);
        await expect(forkedCard).toContainText('Ready to run');
        await expect(forkedCard).toHaveAttribute('data-highlighted', 'true', {
          timeout: UI_READY,
        });
        await expect(
          forkedBanner.getByRole('button', { name: 'Open forked copy', exact: true }),
        ).toBeVisible({ timeout: UI_READY });

        const refreshedCatalogue = await actor.api.get<CataloguePayload>(CATALOGUE_API, {
          source: 'organization',
        });
        const forkedCatalogueEntry = refreshedCatalogue.results.find(
          (item) => item.entry_key === expectedForkEntryKey,
        );
        expect(forkedCatalogueEntry).toMatchObject({
          entry_key: expectedForkEntryKey,
          name: forkTitle,
          source_kind: 'organization',
          hub_ref: expectedForkRef,
          hub_handle: publisher.handle,
          hub_name: expectedForkName,
          hub_version: VERSION_NUMBER,
          can_run: true,
          can_fork: true,
        });

        await captureResponsiveThemes(page, testInfo, 'B10-04-org-catalogue-after-fork');
      },
      { timeout: 2 * UI_READY },
    );

    // Storage lane: assert forked Hub entry, version lineage, digests, and org-owned releases in Postgres.
    expect(forkResponseBody).not.toBeNull();
    const forkResult = forkResponseBody!;

    const forkedRows = await probe.pg<{
      entry_id: string;
      handle: string;
      name: string;
      visibility: string;
      status: string;
      owner_org_id: string | null;
      owner_workspace_id: string | null;
      latest_version_id: string | null;
      version_id: string;
      version: string;
      parent_version_id: string | null;
      certification_status: string;
      certified_at: string | null;
      published_at: string | null;
      environment_digest: string;
      suite_digest: string;
      environment_release_id: string | null;
      suite_release_id: string | null;
      public_suite_release_id: string | null;
      env_release_org_id: string | null;
      suite_release_org_id: string | null;
      public_suite_release_org_id: string | null;
    }>(
      `SELECT e.id::text AS entry_id,
              p.handle,
              e.name,
              e.visibility,
              e.status,
              e.owner_org_id::text AS owner_org_id,
              e.owner_workspace_id::text AS owner_workspace_id,
              e.latest_version_id::text AS latest_version_id,
              v.id::text AS version_id,
              v.version,
              v.parent_version_id::text AS parent_version_id,
              v.certification_status,
              v.certified_at::text AS certified_at,
              v.published_at::text AS published_at,
              v.environment_digest,
              v.suite_digest,
              v.environment_release_id::text AS environment_release_id,
              v.suite_release_id::text AS suite_release_id,
              v.public_suite_release_id::text AS public_suite_release_id,
              er.organization_id::text AS env_release_org_id,
              sr.organization_id::text AS suite_release_org_id,
              psr.organization_id::text AS public_suite_release_org_id
         FROM simulate_env_hub_entry e
         JOIN omega_hub_publisher p ON p.id = e.publisher_id
         JOIN simulate_env_hub_version v ON v.id = e.latest_version_id
         JOIN simulate_harness_environment_release er ON er.id = v.environment_release_id
         JOIN simulate_harness_suite_release sr ON sr.id = v.suite_release_id
         JOIN simulate_harness_suite_release psr ON psr.id = v.public_suite_release_id
        WHERE v.id = $1 AND e.deleted = false AND v.deleted = false`,
      [forkResult.version_id],
    );
    expect(forkedRows).toHaveLength(1);
    expect(forkedRows[0]).toMatchObject({
      entry_id: forkResult.entry_id,
      handle: publisher.handle,
      name: expectedForkName,
      visibility: 'private',
      status: 'listed',
      owner_org_id: actor.organizationId,
      owner_workspace_id: actor.workspaceId,
      latest_version_id: forkResult.version_id,
      version_id: forkResult.version_id,
      version: VERSION_NUMBER,
      parent_version_id: sourceVersionId,
      certification_status: 'certified',
      environment_digest: sourceEnvDigest,
      suite_digest: sourceSuiteDigest,
      environment_release_id: sourceEnvReleaseId,
      suite_release_id: sourceSuiteReleaseId,
      public_suite_release_id: sourcePublicSuiteReleaseId,
      env_release_org_id: actor.organizationId,
      suite_release_org_id: actor.organizationId,
      public_suite_release_org_id: actor.organizationId,
    });
    expect(forkedRows[0]?.certified_at).toBeTruthy();
    expect(forkedRows[0]?.published_at).toBeTruthy();
  },
);
