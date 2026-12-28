import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, rmSync, statSync } from 'node:fs';
import { dirname } from 'node:path';
import {
  type BrowserContext,
  type Locator,
  type Page,
  type TestInfo,
  type Video,
} from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import { exactPath } from '../../lib/url';

// One browser action's first-paint budget (e2e/README.md).

// A certified version carries its certification report, so the status page shows real check
// results instead of "not measured" next to the Certified badge.
const CERTIFIED_REPORT = {
  static_checks: ['S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9', 'S10'].map((id) => ({
    id,
    status: 'passed',
    detail: `${id} passed.`,
  })),
  checks: ['C1', 'C2', 'C3', 'C4', 'C5', 'C6', 'C7', 'C8'].map((id) => ({
    id,
    status: 'passed',
    code: '',
    detail: `${id} passed in isolated sandbox.`,
  })),
  sample: { checked: 10, total: 12 },
};
const UI_READY = 60_000;
const NAV_ATTEMPT_TIMEOUT = 10_000;
const THEME_SETTLE_TIMEOUT = 15_000;

const DESKTOP_VIEWPORT = { width: 1440, height: 900 } as const;
const MOBILE_VIEWPORT = { width: 390, height: 844 } as const;
const COMBINED_VIDEO_FILENAME = 'B15-report-quarantine-restore.webm';
const REPORTER_VIDEO_DIR = 'video-reporter';
const MAINTAINER_VIDEO_DIR = 'video-maintainer';
const CAPTURE_COLOR_SCHEMES = ['light', 'dark'] as const;
const CAPTURE_VIEWPORTS = [
  { label: '1440', size: DESKTOP_VIEWPORT },
  { label: '390', size: MOBILE_VIEWPORT },
] as const;

// Pinned from e2e/lib/page-sign-in.ts, e2e/stack/e2e.env, and futureagi/omega_hub/permissions.py.
const ORG_SETUP_API = '/accounts/team/users/';
const E2E_MAINTAINER_ORG_ID = 'e2e00000-0000-4000-8000-000000000001';
const MAINTAINER_APP_LABEL = 'omega_hub';
const MAINTAINER_CODENAME = 'hub_maintainer';
const ADMIN_ROLE = 'admin';
const ADMIN_LEVEL = 8;

// Pinned from frontend/src/layouts/dashboard/config-navigation.jsx and routes/paths.js.
const NAV_ENVIRONMENTS = 'Environments';
const ENVIRONMENTS_PATH = '/dashboard/simulate/environments';
const TEMPLATES_PATH = '/dashboard/simulate/environments/templates';
const SUBMISSION_ROUTE_PREFIX = '/dashboard/simulate/environments/submissions/';

// Pinned from futureagi/simulate/urls.py, views/env_hub.py, and views/harness_release.py.
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const HUB_ENVIRONMENTS_API_PREFIX = '/simulate/api/hub/environments/';
const PUBLIC_ENVIRONMENTS_API = '/simulate/api/hub/public/environments/';

// Pinned from futureagi/omega_hub/services/blocklist.py and simulate/selectors/env_hub.py.
const MODERATION_CATEGORY = {
  BREAKS_HUB_RULES: 'breaks Hub rules',
} as const;

const MODERATION_CATEGORY_LABEL = {
  BREAKS_HUB_RULES: 'Breaks Hub rules',
} as const;

const AUDIT_ACTION = {
  ENTRY_REPORTED: 'env_hub.entry.reported',
  ENTRY_QUARANTINED: 'env_hub.entry.quarantined',
  ENTRY_RESTORED: 'env_hub.entry.restored',
} as const;

const AUDIT_TARGET = {
  ENTRY: 'env_hub_entry',
} as const;

// Pinned from frontend/src/sections/simulate/environments/catalogue/CatalogueEntryDrawer.jsx,
// EnvironmentCatalogueView.jsx, hub/ReportDialog.jsx, hub/ModerateDialog.jsx, and SubmissionStatusPage.jsx.
const TEST_ID = {
  REPORT_OPEN_BUTTON: 'report-open-button',
  REPORT_DIALOG: 'report-dialog',
  REPORT_CATEGORY_SELECT: 'report-category-select',
  REPORT_NOTE_INPUT: 'report-note-input',
  REPORT_SUBMIT_BUTTON: 'report-submit-button',
  REPORT_SUCCESS: 'report-success',
  REPORT_DONE_BUTTON: 'report-done-button',
  MODERATE_OPEN_BUTTON: 'moderate-open-button',
  MODERATE_DIALOG: 'moderate-dialog',
  MODERATE_CATEGORY_SELECT: 'moderate-category-select',
  MODERATE_NOTE_INPUT: 'moderate-note-input',
  MODERATE_SUBMIT_BUTTON: 'moderate-submit-button',
  CATALOGUE_MODERATED_BANNER: 'catalogue-moderated-banner',
  STATUS_PAGE: 'submission-status-page',
  MODERATION_NOTICE: 'submission-moderation-notice',
  MODERATION_CATEGORY: 'submission-moderation-category',
  ENTRY_STATUS_BADGE: 'submission-entry-status-badge',
  RESTORE_BUTTON: 'submission-restore-button',
  QUARANTINE_BUTTON: 'submission-quarantine-button',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const PACKAGE_LICENSE_SPDX = 'Apache-2.0';
const PACKAGE_LICENSE_NOTICE = 'Copyright Community Moderation Labs. Licensed under Apache-2.0.';

interface ModerationResponsePayload {
  action: string;
  ref: string;
  status: string;
  category?: string;
}

interface PublicGonePayload {
  status: string;
  category: string;
  ref: string;
  notice: {
    title: string;
    summary: string;
    preview: { tasks: unknown[] };
  };
}

interface PublicDetailPayload {
  entry: {
    ref: string;
    status: string;
    tier: string;
    title: string;
  };
}

interface PublicListPayload {
  entries: Array<{ ref: string }>;
}

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

function isNonEmptyFile(filePath: string | null): filePath is string {
  return Boolean(filePath && existsSync(filePath) && statSync(filePath).size > 0);
}

async function closeContextAndCaptureVideo(
  context: BrowserContext,
  video: Video | null,
): Promise<string | null> {
  await context.close();
  return video ? await video.path() : null;
}

function finalizeRecordedVideos(
  videoPaths: Array<string | null>,
  combinedVideoPath: string,
  tempVideoDirs: string[],
): void {
  const existingVideoPaths = videoPaths.filter(isNonEmptyFile);
  const cleanupTempDirs = (): void => {
    for (const directory of tempVideoDirs) {
      rmSync(directory, { recursive: true, force: true });
    }
  };

  if (existingVideoPaths.length === 0) {
    cleanupTempDirs();
    return;
  }

  mkdirSync(dirname(combinedVideoPath), { recursive: true });

  if (existingVideoPaths.length === 1) {
    copyFileSync(existingVideoPaths[0], combinedVideoPath);
    cleanupTempDirs();
    return;
  }

  const [reporterVideoPath, maintainerVideoPath] = existingVideoPaths;
  const { width, height } = DESKTOP_VIEWPORT;
  const normalizeStream =
    `fps=25,scale=${width}:${height}:force_original_aspect_ratio=decrease,` +
    `pad=${width}:${height}:(ow-iw)/2:(oh-ih)/2,setsar=1`;
  const filterComplex =
    `[0:v]${normalizeStream}[v0];` +
    `[1:v]${normalizeStream}[v1];` +
    `[v0][v1]concat=n=2:v=1:a=0[v]`;

  const ffmpegResult = spawnSync(
    'ffmpeg',
    [
      '-y',
      '-loglevel',
      'error',
      '-i',
      reporterVideoPath,
      '-i',
      maintainerVideoPath,
      '-filter_complex',
      filterComplex,
      '-map',
      '[v]',
      '-c:v',
      'libvpx',
      '-b:v',
      '2M',
      combinedVideoPath,
    ],
    { encoding: 'utf8' },
  );

  if (ffmpegResult.error) {
    if ((ffmpegResult.error as NodeJS.ErrnoException).code === 'ENOENT') {
      console.warn(
        'ffmpeg is not available on PATH; keeping separate reporter and maintainer videos.',
      );
      return;
    }
    throw new Error(`ffmpeg failed to combine B15 videos: ${ffmpegResult.error.message}`);
  }

  if (ffmpegResult.status !== 0) {
    rmSync(combinedVideoPath, { force: true });
    const detail =
      ffmpegResult.stderr?.trim() ||
      (ffmpegResult.signal
        ? `terminated by signal ${ffmpegResult.signal}`
        : `exit status ${String(ffmpegResult.status)}`);
    throw new Error(`ffmpeg failed to combine B15 videos: ${detail}`);
  }

  if (!isNonEmptyFile(combinedVideoPath)) {
    rmSync(combinedVideoPath, { force: true });
    throw new Error(`ffmpeg exited 0 but produced no video at ${combinedVideoPath}`);
  }

  cleanupTempDirs();
}

async function ensureNoMaintainerAccess(probe: StateProbe, userEmail: string): Promise<string> {
  const [userRow] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM accounts_user WHERE email = $1',
    [userEmail],
  );
  expect(userRow).toBeDefined();

  await probe.pg(
    `DELETE FROM accounts_user_user_permissions
      WHERE user_id = $1
        AND permission_id IN (
          SELECT p.id
            FROM auth_permission p
            JOIN django_content_type ct ON ct.id = p.content_type_id
           WHERE ct.app_label = $2 AND p.codename = $3
        )`,
    [userRow.id, MAINTAINER_APP_LABEL, MAINTAINER_CODENAME],
  );
  return userRow.id;
}

async function grantMaintainerAccess(
  probe: StateProbe,
  userEmail: string,
): Promise<{ userId: string; permissionId: number }> {
  await probe.pg(
    `INSERT INTO accounts_organization (
       id, created_at, name, display_name, is_new, ws_enabled, region,
       require_2fa, require_2fa_grace_period_days, waitlist_gated
     ) VALUES (
       $1, NOW(), 'E2E Hub Maintainers', 'E2E Hub Maintainers', false, true, 'us',
       false, 7, false
     )
     ON CONFLICT (id) DO NOTHING`,
    [E2E_MAINTAINER_ORG_ID],
  );

  const [userRow] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM accounts_user WHERE email = $1',
    [userEmail],
  );
  expect(userRow).toBeDefined();

  await probe.pg(
    `INSERT INTO accounts_organization_membership (
       id, created_at, updated_at, deleted, user_id, organization_id,
       role, level, joined_at, is_active
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, $4, $5, NOW(), true
     )`,
    [randomUUID(), userRow.id, E2E_MAINTAINER_ORG_ID, ADMIN_ROLE, ADMIN_LEVEL],
  );

  const [permissionRow] = await probe.pg<{ id: number }>(
    `SELECT p.id
       FROM auth_permission p
       JOIN django_content_type ct ON ct.id = p.content_type_id
      WHERE ct.app_label = $1 AND p.codename = $2`,
    [MAINTAINER_APP_LABEL, MAINTAINER_CODENAME],
  );
  expect(permissionRow).toBeDefined();

  await probe.pg(
    'INSERT INTO accounts_user_user_permissions (user_id, permission_id) VALUES ($1, $2)',
    [userRow.id, permissionRow.id],
  );

  return { userId: userRow.id, permissionId: permissionRow.id };
}

async function captureResponsiveThemes(
  page: Page,
  testInfo: TestInfo,
  stepPrefix: string,
  focusTarget?: Locator,
): Promise<void> {
  for (const colorScheme of CAPTURE_COLOR_SCHEMES) {
    await page.emulateMedia({ colorScheme });
    await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme, {
      timeout: THEME_SETTLE_TIMEOUT,
    });
    for (const viewport of CAPTURE_VIEWPORTS) {
      await page.setViewportSize(viewport.size);
      if (focusTarget) {
        await focusTarget.scrollIntoViewIfNeeded();
      }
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

async function assertNoMobileHorizontalOverflow(
  page: Page,
  target: Locator,
): Promise<void> {
  await page.setViewportSize(MOBILE_VIEWPORT);
  await expect(target).toBeVisible({ timeout: UI_READY });

  // journey: read-only layout assertion verifying the 390 px moderation screen has no horizontal overflow
  const metrics = await target.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

async function openCommunityCatalogueDrawer(page: Page): Promise<Locator> {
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
    await inlineBrowseButton.click();
  }

  const catalogueDrawer = page
    .locator('.MuiDrawer-paper')
    .filter({ has: page.locator('[data-catalogue-surface="drawer"]') });
  await expect(catalogueDrawer).toBeVisible({ timeout: UI_READY });

  const filterPromise = page.waitForResponse(
    (response) => {
      const url = new URL(response.url());
      return (
        response.request().method() === 'GET' &&
        url.pathname.endsWith(CATALOGUE_API) &&
        url.searchParams.get('source') === 'community'
      );
    },
    { timeout: UI_READY },
  );
  await catalogueDrawer.getByRole('combobox', { name: 'Source' }).click();
  await page.getByRole('option', { name: /^Community\b/ }).click();
  const filterResponse = await filterPromise;
  expect(filterResponse.status()).toBe(200);
  await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
    timeout: UI_READY,
  });
  return catalogueDrawer;
}

test(
  'HUB-E2E-009: Signed-in user reports a community entry, maintainer quarantines it to 410 notice, and maintainer restores it back to public listing',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-009',
      area: 'env-hub',
      userGoal:
        'A signed-in non-maintainer user reports a listed community entry via ReportDialog; a Hub maintainer quarantines it so the public API and pull/fork return 410 with the public category and never private notes while the submission status page displays the quarantined notice; then the maintainer restores it so the entry returns to both the public API and Community catalogue with AuditEvent rows recorded at every transition',
      steps: [
        'seed a listed certified community entry under a separate community author organization and provision a separate Hub maintainer user',
        'sign in through the sign-in page as the non-maintainer user, open Environments -> Catalogue -> Source = Community, open the entry drawer (verifying Report is visible and Moderate is absent), and submit a report via ReportDialog',
        'verify reporting leaves entry status listed, writes env_hub.entry.reported AuditEvent, and never leaks the private report note',
        'sign in through the sign-in page in a fresh browser context as the maintainer, open the community entry drawer, and quarantine it via ModerateDialog with category Breaks Hub rules and a private note',
        'verify quarantine removes the card from Community catalogue, answers 410 with category and zero private note leaks on public API and pull/fork, writes env_hub.entry.quarantined AuditEvent, and creates zero BlockedDigest rows',
        'open the quarantined submission status page as the maintainer, verify the quarantined notice and category, and restore the entry via ModerateDialog',
        'return to the catalogue via Back to catalogue, filter Source = Community, verify the entry is listed again in the UI and public API, and verify all three AuditEvent rows and final DB state in Postgres',
      ],
      browserChecks: [
        'non-maintainer entry drawer shows Report environment and hides Moderate; ReportDialog records the report and displays Report submitted',
        'maintainer entry drawer shows Moderate; quarantining closes the drawer, shows catalogue-moderated-banner naming the ref and category, and removes the card from Source = Community',
        'SubmissionStatusPage displays submission-moderation-notice (Quarantined), Category: breaks Hub rules, and Restore button without leaking private notes',
        'restoring clears the quarantine banner, transitions entry status badge to Listed, and restores the card under Source = Community on Back to catalogue with zero 390 px overflow',
      ],
      backendChecks: [
        'after report: simulate_env_hub_entry.status stays listed, public API stays 200 without note leaks, and omega_hub_audit_event records env_hub.entry.reported with reporter actor_id and category',
        'after quarantine: simulate_env_hub_entry.status is quarantined, anonymous public API (detail, tasks, replays) and signed-in pull/fork return 410 with category breaks Hub rules and zero private note leaks, omega_hub_audit_event records env_hub.entry.quarantined, and zero omega_hub_blocked_digest rows exist',
        'after restore: simulate_env_hub_entry.status returns to listed with latest_version_id set, anonymous public API returns 200 and lists the entry again, and omega_hub_audit_event records env_hub.entry.restored with previous_status=quarantined',
      ],
    }),
  },
  async ({ browser, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    const recordVideo = process.env.E2E_RECORD_VIDEO === '1';
    const reporterVideoDir = recordVideo ? testInfo.outputPath(REPORTER_VIDEO_DIR) : null;
    const maintainerVideoDir = recordVideo ? testInfo.outputPath(MAINTAINER_VIDEO_DIR) : null;
    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 10);
    const auxApiContext = await newBackendRequest({ baseURL: E2E.apiUrl });
    const anonClient = await newBackendRequest({ baseURL: E2E.apiUrl });
    let reporterContext: BrowserContext | null = null;
    let reporterVideo: Video | null = null;
    let reporterVideoPath: string | null = null;
    let maintainerContext: BrowserContext | null = null;
    let maintainerVideo: Video | null = null;
    let maintainerVideoPath: string | null = null;

    try {
      const reporterUserId = await ensureNoMaintainerAccess(probe, actor.email);

      const author = await provisionActor(auxApiContext, `b15-author-${runSuffix}`);
      const maintainer = await provisionActor(auxApiContext, `b15-maint-${runSuffix}`);
      await maintainer.api.post(ORG_SETUP_API, {
        org_name: `e2e-b15-maint-org-${runSuffix}`,
      });
      const maintainerGrant = await grantMaintainerAccess(probe, maintainer.email);

      const publisherId = randomUUID();
      const publisherHandle = `e2e-qur-${runSuffix}`;
      await probe.pg(
        `INSERT INTO omega_hub_publisher (
           id, created_at, updated_at, deleted, handle, kind, owner_user_id, organization_id,
           display_name, bio, website, github_login, avatar_key, tier,
           verification_note, suspended_reason
         ) VALUES (
           $1, NOW(), NOW(), false, $2, 'organization', NULL, $3,
           'Community Moderation Labs', 'Community publisher for B15 moderation E2E.',
           'https://example.org/moderation-labs', '', '', 'community', '', ''
         )`,
        [publisherId, publisherHandle, author.organizationId],
      );

      const entryName = `quar-env-${runSuffix}`;
      const entryTitle = `Community Routing Bench ${runSuffix}`;
      const entrySummary = 'Listed community routing environment for report, quarantine, and restore E2E.';
      const releaseName = `quar_env_${runSuffix.replace(/-/g, '_')}`;
      const expectedEntryKey = `hub:${publisherHandle}/${entryName}`;
      const expectedRef = `@${publisherHandle}/${entryName}`;

      const envReleaseId = randomUUID();
      const fullSuiteReleaseId = randomUUID();
      const publicSuiteReleaseId = randomUUID();
      const entryId = randomUUID();
      const versionId = randomUUID();
      const envDigest = sha256Digest(`b15-env-${runSuffix}`);
      const fullSuiteDigest = sha256Digest(`b15-suite-${runSuffix}`);
      const publicSuiteDigest = sha256Digest(`b15-pub-suite-${runSuffix}`);
      const packageDigest = sha256Digest(`b15-pkg-${runSuffix}`);
      const archiveSha256 = sha256Digest(`b15-arc-${runSuffix}`);
      const archiveSha256Hex = archiveSha256.replace(/^sha256:/, '');

      const reportNoteCanary = `PRIVATE_B15_REPORT_NOTE_${runSuffix}`;
      const quarantineNoteCanary = `PRIVATE_B15_QUARANTINE_NOTE_${runSuffix}`;
      const restoreNoteCanary = `PRIVATE_B15_RESTORE_NOTE_${runSuffix}`;

      await probe.pg(
        `INSERT INTO simulate_harness_environment_release (
           id, created_at, updated_at, deleted, organization_id, workspace_id,
           digest, name, object_key, manifest, tools, policy, visibility
         ) VALUES (
           $1, NOW(), NOW(), false, $2, $3,
           $4, $5, $6, $7::jsonb, $8::jsonb, '{"rules":[]}'::jsonb, 'private'
         )`,
        [
          envReleaseId,
          author.organizationId,
          author.workspaceId,
          envDigest,
          releaseName,
          `harness-releases/${author.organizationId}/environment/${envDigest}.tar.gz`,
          JSON.stringify({
            schema_version: 'futureagi.harness.environment_release.v1',
            name: releaseName,
            digest: envDigest,
            source: 'env_package',
            world_runtime: 'env_package_world',
            metadata: {
              version: VERSION_NUMBER,
              catalogue: {
                title: entryTitle,
                summary: entrySummary,
                split_counts: { train: 8, test: 4 },
              },
            },
          }),
          JSON.stringify([
            { name: 'route_parcel', description: 'Route a parcel to a depot', mutates_state: true },
          ]),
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
          fullSuiteReleaseId,
          author.organizationId,
          author.workspaceId,
          fullSuiteDigest,
          `${releaseName}_base`,
          envReleaseId,
          `harness-releases/${author.organizationId}/suite/${fullSuiteDigest}.tar.gz`,
          JSON.stringify({
            schema_version: 'futureagi.harness.suite_release.v1',
            name: `${releaseName}_base`,
            digest: fullSuiteDigest,
            source: 'env_package',
            environment: { digest: envDigest },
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
          publicSuiteReleaseId,
          author.organizationId,
          author.workspaceId,
          publicSuiteDigest,
          `${releaseName}_public`,
          envReleaseId,
          `harness-releases/${author.organizationId}/suite/${publicSuiteDigest}.tar.gz`,
          JSON.stringify({
            schema_version: 'futureagi.harness.suite_release.v1',
            name: `${releaseName}_public`,
            digest: publicSuiteDigest,
            source: 'env_package',
            environment: { digest: envDigest },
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
           $1, NOW(), NOW(), false, $2, $3, 'public',
           NULL, NULL, $4, $5, 'listed'
         )`,
        [entryId, publisherId, entryName, entryTitle, entrySummary],
      );

      await probe.pg(
        `INSERT INTO simulate_env_hub_version (
           id, created_at, updated_at, deleted, entry_id, version, semver_key,
           package_digest, archive_sha256, packaging_kind, runtime_kind,
           license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
           domain, modalities, task_count, split_counts,
           certification_status, certified_at, review_status, reviewed_by_id, reviewed_at,
           review_note, answer_exposure, withheld_globs, preview,
           environment_release_id, suite_release_id, public_suite_release_id,
           environment_digest, suite_digest, object_key, published_at, yanked_reason,
           certification_report
         ) VALUES (
           $1, NOW(), NOW(), false, $2, $3, $4,
           $5, $6, 'python_wheel', 'env_package_world',
           $7, $8, '[]'::jsonb, true, false,
           'logistics', '["text","tools"]'::jsonb, 12, '{"train":8,"test":4}'::jsonb,
           'certified', NOW(), 'approved', $9, NOW(),
           '', 'withheld', '["tests/held/**"]'::jsonb, $10::jsonb,
           $11, $12, $13,
           $14, $15, '', NOW(), '',
           $16::jsonb
         )`,
        [
          versionId,
          entryId,
          VERSION_NUMBER,
          VERSION_SEMVER_KEY,
          packageDigest,
          archiveSha256,
          PACKAGE_LICENSE_SPDX,
          PACKAGE_LICENSE_NOTICE,
          maintainerGrant.userId,
          JSON.stringify({
            tasks: [
              {
                id: `${entryName}-train-001`,
                title: 'Route priority parcel',
                split: 'train',
                instruction: 'Route priority parcel #7 to depot B.',
                category: 'logistics',
                modalities: ['text', 'tools'],
                tools: ['route_parcel'],
              },
            ],
          }),
          envReleaseId,
          fullSuiteReleaseId,
          publicSuiteReleaseId,
          envDigest,
          fullSuiteDigest,
          JSON.stringify(CERTIFIED_REPORT),
        ],
      );
      await probe.pg(
        'UPDATE simulate_env_hub_entry SET latest_version_id = $1, updated_at = NOW() WHERE id = $2',
        [versionId, entryId],
      );

      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({
          reporterUserId,
          maintainerUserId: maintainerGrant.userId,
          authorOrganizationId: author.organizationId,
          publisher: { id: publisherId, handle: publisherHandle },
          entryId,
          versionId,
          ref: expectedRef,
        }),
      });

      // Phase 1: Signed-in non-maintainer user reports the community entry via ReportDialog.
      reporterContext = await browser.newContext({
        baseURL: E2E.appUrl,
        viewport: DESKTOP_VIEWPORT,
        ...(reporterVideoDir
          ? { recordVideo: { dir: reporterVideoDir, size: DESKTOP_VIEWPORT } }
          : {}),
      });
      const reporterPage = await reporterContext.newPage();
      reporterVideo = reporterPage.video();
      await reporterPage.setViewportSize(DESKTOP_VIEWPORT);
      await reporterPage.emulateMedia({ colorScheme: 'light' });

      await test.step(
        'sign in through the sign-in page as a regular user and report the community entry',
        async () => {
          await signInThroughPage(reporterPage, actor, { timeout: UI_READY });
          await expect(reporterPage).toHaveURL(/\/dashboard\/get-started/, { timeout: UI_READY });

          const catalogueDrawer = await openCommunityCatalogueDrawer(reporterPage);
          const communityCard = catalogueDrawer.locator(`li[data-entry-key="${expectedEntryKey}"]`);
          await expect(communityCard).toBeVisible({ timeout: UI_READY });
          await communityCard.getByRole('button', { name: `Open ${entryTitle}` }).click();

          const entryDrawer = reporterPage
            .locator('.MuiDrawer-paper')
            .filter({ has: reporterPage.locator('[data-catalogue-surface="entry-drawer"]') });
          await expect(entryDrawer).toBeVisible({ timeout: UI_READY });
          await expect(entryDrawer.getByTestId(TEST_ID.REPORT_OPEN_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(entryDrawer.getByTestId(TEST_ID.MODERATE_OPEN_BUTTON)).toHaveCount(0);

          await entryDrawer.getByTestId(TEST_ID.REPORT_OPEN_BUTTON).click();
          const reportDialog = reporterPage.getByTestId(TEST_ID.REPORT_DIALOG);
          await expect(reportDialog).toBeVisible({ timeout: UI_READY });

          await reportDialog.getByTestId(TEST_ID.REPORT_CATEGORY_SELECT).click();
          await reporterPage
            .getByRole('option', {
              name: MODERATION_CATEGORY_LABEL.BREAKS_HUB_RULES,
              exact: true,
            })
            .click();
          await reportDialog.getByTestId(TEST_ID.REPORT_NOTE_INPUT).fill(reportNoteCanary);
          await captureResponsiveThemes(reporterPage, testInfo, 'B15-01-report-dialog');

          const expectedModeratePath = `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/moderate/`;
          const reportResponsePromise = reporterPage.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(expectedModeratePath),
            { timeout: UI_READY },
          );
          await reportDialog.getByTestId(TEST_ID.REPORT_SUBMIT_BUTTON).click();

          const reportResponse = await reportResponsePromise;
          expect(reportResponse.status()).toBe(200);
          const reportRawText = await reportResponse.text();
          expect(reportRawText).not.toContain(reportNoteCanary);
          const reportBody = JSON.parse(reportRawText) as ModerationResponsePayload;
          expect(reportBody).toMatchObject({
            action: 'report',
            ref: expectedRef,
            status: 'listed',
            category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          });

          await expect(reportDialog.getByTestId(TEST_ID.REPORT_SUCCESS)).toContainText(
            `Your report for ${expectedRef} has been recorded for Hub maintainers to review.`,
            { timeout: UI_READY },
          );
          await captureResponsiveThemes(reporterPage, testInfo, 'B15-02-report-submitted');

          await reportDialog.getByTestId(TEST_ID.REPORT_DONE_BUTTON).click();
          await expect(reportDialog).toHaveCount(0, { timeout: UI_READY });
        },
        { timeout: 2 * UI_READY },
      );

      const completedReporterContext = reporterContext;
      reporterContext = null;
      reporterVideoPath = await closeContextAndCaptureVideo(
        completedReporterContext,
        reporterVideo,
      );

      // Verify state after report: still listed, AuditEvent recorded, public API stays 200.
      const [statusAfterReport] = await probe.pg<{ status: string }>(
        'SELECT status FROM simulate_env_hub_entry WHERE id = $1 AND deleted = false',
        [entryId],
      );
      expect(statusAfterReport).toEqual({ status: 'listed' });

      const publicAfterReport = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/`,
      );
      expect(publicAfterReport.status()).toBe(200);
      expect(await publicAfterReport.text()).not.toContain(reportNoteCanary);

      const reportAudits = await probe.pg<{
        action: string;
        actor_id: string | null;
        data: { category?: string; reason?: string };
      }>(
        `SELECT action, actor_id::text AS actor_id, data
           FROM omega_hub_audit_event
          WHERE target_type = $1 AND target_id = $2 AND action = $3`,
        [AUDIT_TARGET.ENTRY, entryId, AUDIT_ACTION.ENTRY_REPORTED],
      );
      expect(reportAudits).toHaveLength(1);
      expect(reportAudits[0]).toMatchObject({
        action: AUDIT_ACTION.ENTRY_REPORTED,
        actor_id: reporterUserId,
        data: {
          category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          reason: reportNoteCanary,
        },
      });

      // Phase 2: Maintainer signs in through a fresh clean browser context and quarantines the entry.
      maintainerContext = await browser.newContext({
        baseURL: E2E.appUrl,
        viewport: DESKTOP_VIEWPORT,
        ...(maintainerVideoDir
          ? { recordVideo: { dir: maintainerVideoDir, size: DESKTOP_VIEWPORT } }
          : {}),
      });
      const maintainerPage = await maintainerContext.newPage();
      maintainerVideo = maintainerPage.video();
      await maintainerPage.setViewportSize(DESKTOP_VIEWPORT);
      await maintainerPage.emulateMedia({ colorScheme: 'light' });

      await test.step(
        'sign in as the maintainer and quarantine the reported community entry',
        async () => {
          await signInThroughPage(maintainerPage, maintainer, { timeout: UI_READY });
          await expect(maintainerPage).toHaveURL(/\/dashboard\/get-started/, {
            timeout: UI_READY,
          });

          const catalogueDrawer = await openCommunityCatalogueDrawer(maintainerPage);
          const communityCard = catalogueDrawer.locator(`li[data-entry-key="${expectedEntryKey}"]`);
          await expect(communityCard).toBeVisible({ timeout: UI_READY });
          await communityCard.getByRole('button', { name: `Open ${entryTitle}` }).click();

          const entryDrawer = maintainerPage
            .locator('.MuiDrawer-paper')
            .filter({ has: maintainerPage.locator('[data-catalogue-surface="entry-drawer"]') });
          await expect(entryDrawer).toBeVisible({ timeout: UI_READY });
          await expect(entryDrawer.getByTestId(TEST_ID.MODERATE_OPEN_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });

          await entryDrawer.getByTestId(TEST_ID.MODERATE_OPEN_BUTTON).click();
          const moderateDialog = maintainerPage.getByTestId(TEST_ID.MODERATE_DIALOG);
          await expect(moderateDialog).toBeVisible({ timeout: UI_READY });

          await moderateDialog.getByTestId(TEST_ID.MODERATE_CATEGORY_SELECT).click();
          await maintainerPage
            .getByRole('option', {
              name: MODERATION_CATEGORY_LABEL.BREAKS_HUB_RULES,
              exact: true,
            })
            .click();
          await moderateDialog
            .getByTestId(TEST_ID.MODERATE_NOTE_INPUT)
            .fill(quarantineNoteCanary);
          await captureResponsiveThemes(maintainerPage, testInfo, 'B15-03-quarantine-dialog');

          const expectedModeratePath = `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/moderate/`;
          const quarantineResponsePromise = maintainerPage.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(expectedModeratePath),
            { timeout: UI_READY },
          );
          await moderateDialog.getByTestId(TEST_ID.MODERATE_SUBMIT_BUTTON).click();

          const quarantineResponse = await quarantineResponsePromise;
          expect(quarantineResponse.status()).toBe(200);
          const quarantineRawText = await quarantineResponse.text();
          expect(quarantineRawText).not.toContain(quarantineNoteCanary);
          const quarantineBody = JSON.parse(quarantineRawText) as ModerationResponsePayload;
          expect(quarantineBody).toMatchObject({
            action: 'quarantine',
            ref: expectedRef,
            status: 'quarantined',
            category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          });

          await expect(moderateDialog).toHaveCount(0, { timeout: UI_READY });
          await expect(entryDrawer).toHaveCount(0, { timeout: UI_READY });
          await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
            timeout: UI_READY,
          });

          const moderatedBanner = catalogueDrawer.getByTestId(TEST_ID.CATALOGUE_MODERATED_BANNER);
          await expect(moderatedBanner).toBeVisible({ timeout: UI_READY });
          await expect(moderatedBanner).toContainText(
            `${expectedRef} was quarantined (${MODERATION_CATEGORY.BREAKS_HUB_RULES}).`,
          );
          await expect(communityCard).toHaveCount(0, { timeout: UI_READY });
          await captureResponsiveThemes(
            maintainerPage,
            testInfo,
            'B15-04-catalogue-after-quarantine',
          );
        },
        { timeout: 2 * UI_READY },
      );

      // Verify state while quarantined: DB, AuditEvent, 0 BlockedDigest rows, 410 on public API and pull/fork.
      const [statusAfterQuarantine] = await probe.pg<{ status: string }>(
        'SELECT status FROM simulate_env_hub_entry WHERE id = $1 AND deleted = false',
        [entryId],
      );
      expect(statusAfterQuarantine).toEqual({ status: 'quarantined' });

      const blockedDuringQuarantine = await probe.pg<{ total: string }>(
        `SELECT count(*)::text AS total
           FROM omega_hub_blocked_digest
          WHERE lifted_at IS NULL
            AND (digest IN ($1, $2, $3, $4) OR bundle_sha256 = $5)`,
        [packageDigest, envDigest, fullSuiteDigest, publicSuiteDigest, archiveSha256Hex],
      );
      expect(blockedDuringQuarantine[0]?.total).toBe('0');

      for (const path of [
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/`,
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/tasks/`,
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/replays/`,
      ]) {
        const goneResponse = await anonClient.get(path);
        expect(goneResponse.status()).toBe(410);
        const goneText = await goneResponse.text();
        expect(goneText).not.toContain(reportNoteCanary);
        expect(goneText).not.toContain(quarantineNoteCanary);
        const goneBody = JSON.parse(goneText) as PublicGonePayload;
        expect(goneBody).toMatchObject({
          status: 'quarantined',
          category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          ref: expectedRef,
          notice: {
            title: '',
            summary: '',
            preview: { tasks: [] },
          },
        });
      }

      const publicListQuarantined = await anonClient.get(PUBLIC_ENVIRONMENTS_API);
      expect(publicListQuarantined.status()).toBe(200);
      expect(await publicListQuarantined.text()).not.toContain(entryName);

      const pull410 = await actor.api.request<{ status: string; category: string }>(
        'post',
        `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/pull/`,
        { data: {} },
      );
      expect(pull410.status).toBe(410);
      expect(pull410.body).toMatchObject({
        status: 'quarantined',
        category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
      });
      expect(JSON.stringify(pull410.body)).not.toContain(quarantineNoteCanary);

      const fork410 = await actor.api.request<{ status: string; category: string }>(
        'post',
        `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/fork/`,
        {
          data: {},
          headers: { 'Idempotency-Key': `b15-fork-quarantined-${runSuffix}` },
        },
      );
      expect(fork410.status).toBe(410);
      expect(fork410.body).toMatchObject({
        status: 'quarantined',
        category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
      });
      expect(JSON.stringify(fork410.body)).not.toContain(quarantineNoteCanary);

      // Phase 3: Maintainer inspects quarantined notice on submission page, restores it, and verifies re-listing.
      await test.step(
        'inspect quarantined status on submission page, restore the entry, and verify it reappears in Community catalogue',
        async () => {
          const getSubPromise = maintainerPage.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(`${SUBMISSION_API_PREFIX}${versionId}/`),
            { timeout: UI_READY },
          );

          // journey: opens the quarantined community submission status URL for maintainer review and restore
          await maintainerPage.goto(`${SUBMISSION_ROUTE_PREFIX}${versionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const getSubResponse = await getSubPromise;
          expect(getSubResponse.status()).toBe(200);

          const statusPage = maintainerPage.getByTestId(TEST_ID.STATUS_PAGE);
          await expect(statusPage).toBeVisible({ timeout: UI_READY });
          await expect(statusPage.getByTestId(TEST_ID.MODERATION_NOTICE)).toContainText(
            'This environment is quarantined',
            { timeout: UI_READY },
          );
          await expect(statusPage.getByTestId(TEST_ID.MODERATION_CATEGORY)).toHaveText(
            `Category: ${MODERATION_CATEGORY.BREAKS_HUB_RULES}`,
            { timeout: UI_READY },
          );
          await expect(statusPage.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText(
            'Quarantined',
            { timeout: UI_READY },
          );
          await expect(statusPage.getByTestId('submission-header-moderation-status')).toHaveText(
            'Quarantined',
          );
          await expect(statusPage.getByTestId('submission-certification-status')).toHaveAttribute(
            'data-status-role',
            'neutral',
          );
          await expect(statusPage).not.toContainText(reportNoteCanary);
          await expect(statusPage).not.toContainText(quarantineNoteCanary);

          await assertNoMobileHorizontalOverflow(maintainerPage, statusPage);
          await captureResponsiveThemes(maintainerPage, testInfo, 'B15-05-submission-quarantined');

          await statusPage.getByTestId(TEST_ID.RESTORE_BUTTON).click();
          const moderateDialog = maintainerPage.getByTestId(TEST_ID.MODERATE_DIALOG);
          await expect(moderateDialog).toBeVisible({ timeout: UI_READY });
          await moderateDialog.getByTestId(TEST_ID.MODERATE_NOTE_INPUT).fill(restoreNoteCanary);

          const expectedModeratePath = `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/moderate/`;
          const restoreResponsePromise = maintainerPage.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(expectedModeratePath),
            { timeout: UI_READY },
          );
          await moderateDialog.getByTestId(TEST_ID.MODERATE_SUBMIT_BUTTON).click();

          const restoreResponse = await restoreResponsePromise;
          expect(restoreResponse.status()).toBe(200);
          const restoreRawText = await restoreResponse.text();
          expect(restoreRawText).not.toContain(restoreNoteCanary);
          const restoreBody = JSON.parse(restoreRawText) as ModerationResponsePayload;
          expect(restoreBody).toMatchObject({
            action: 'restore',
            ref: expectedRef,
            status: 'listed',
          });

          await expect(moderateDialog).toHaveCount(0, { timeout: UI_READY });
          await expect(statusPage.getByTestId(TEST_ID.MODERATION_NOTICE)).toHaveCount(0, {
            timeout: UI_READY,
          });
          await expect(statusPage.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText('Listed', {
            timeout: UI_READY,
          });
          await expect(statusPage.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });
          await captureResponsiveThemes(maintainerPage, testInfo, 'B15-06-submission-restored');

          // Navigate back to the full-page catalogue via the page back button and verify re-listing.
          await maintainerPage.getByRole('button', { name: 'Back to catalogue', exact: true }).click();
          await expect(maintainerPage).toHaveURL(exactPath(TEMPLATES_PATH), { timeout: UI_READY });

          const catalogueSurface = maintainerPage.locator('[data-catalogue-surface="page"]');
          await expect(catalogueSurface).toBeVisible({ timeout: UI_READY });

          const restoredFilterPromise = maintainerPage.waitForResponse(
            (response) => {
              const url = new URL(response.url());
              return (
                response.request().method() === 'GET' &&
                url.pathname.endsWith(CATALOGUE_API) &&
                url.searchParams.get('source') === 'community'
              );
            },
            { timeout: UI_READY },
          );
          await catalogueSurface.getByRole('combobox', { name: 'Source' }).click();
          await maintainerPage.getByRole('option', { name: /^Community\b/ }).click();
          const restoredFilterResponse = await restoredFilterPromise;
          expect(restoredFilterResponse.status()).toBe(200);
          await expect(catalogueSurface.getByLabel('Updating catalogue')).toBeHidden({
            timeout: UI_READY,
          });

          const restoredCard = catalogueSurface.locator(`li[data-entry-key="${expectedEntryKey}"]`);
          await expect(restoredCard).toBeVisible({ timeout: UI_READY });
          await expect(restoredCard).toContainText(entryTitle);
          await captureResponsiveThemes(maintainerPage, testInfo, 'B15-07-catalogue-restored');
        },
        { timeout: 2 * UI_READY },
      );

      // Final API and storage lane assertions after restore.
      const publicDetailRestored = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/`,
      );
      expect(publicDetailRestored.status()).toBe(200);
      const restoredDetailText = await publicDetailRestored.text();
      expect(restoredDetailText).not.toContain(reportNoteCanary);
      expect(restoredDetailText).not.toContain(quarantineNoteCanary);
      expect(restoredDetailText).not.toContain(restoreNoteCanary);
      const restoredDetailBody = JSON.parse(restoredDetailText) as PublicDetailPayload;
      expect(restoredDetailBody.entry).toMatchObject({
        ref: expectedRef,
        status: 'listed',
        tier: 'community',
        title: entryTitle,
      });

      const publicListRestored = await anonClient.get(PUBLIC_ENVIRONMENTS_API, {
        params: { source: 'community' },
      });
      expect(publicListRestored.status()).toBe(200);
      const publicListRestoredBody = (await publicListRestored.json()) as PublicListPayload;
      expect(publicListRestoredBody.entries.map((item) => item.ref)).toContain(expectedRef);

      const [entryRestoredDb] = await probe.pg<{
        status: string;
        latest_version_id: string | null;
      }>(
        `SELECT status, latest_version_id::text AS latest_version_id
           FROM simulate_env_hub_entry
          WHERE id = $1 AND deleted = false`,
        [entryId],
      );
      expect(entryRestoredDb).toEqual({
        status: 'listed',
        latest_version_id: versionId,
      });

      const allAudits = await probe.pg<{
        action: string;
        target_type: string;
        target_id: string;
        actor_id: string | null;
        data: Record<string, unknown>;
      }>(
        `SELECT action, target_type, target_id, actor_id::text AS actor_id, data
           FROM omega_hub_audit_event
          WHERE target_type = $1 AND target_id = $2
          ORDER BY at ASC, id ASC`,
        [AUDIT_TARGET.ENTRY, entryId],
      );
      expect(allAudits.map((row) => row.action)).toEqual([
        AUDIT_ACTION.ENTRY_REPORTED,
        AUDIT_ACTION.ENTRY_QUARANTINED,
        AUDIT_ACTION.ENTRY_RESTORED,
      ]);
      expect(allAudits[0]).toMatchObject({
        action: AUDIT_ACTION.ENTRY_REPORTED,
        actor_id: reporterUserId,
        data: expect.objectContaining({
          ref: expectedRef,
          category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          reason: reportNoteCanary,
        }),
      });
      expect(allAudits[1]).toMatchObject({
        action: AUDIT_ACTION.ENTRY_QUARANTINED,
        actor_id: maintainerGrant.userId,
        data: expect.objectContaining({
          ref: expectedRef,
          category: MODERATION_CATEGORY.BREAKS_HUB_RULES,
          note: quarantineNoteCanary,
        }),
      });
      expect(allAudits[2]).toMatchObject({
        action: AUDIT_ACTION.ENTRY_RESTORED,
        actor_id: maintainerGrant.userId,
        data: expect.objectContaining({
          ref: expectedRef,
          previous_status: 'quarantined',
          note: restoreNoteCanary,
        }),
      });
    } finally {
      try {
        if (reporterContext) {
          const activeReporterContext = reporterContext;
          reporterContext = null;
          reporterVideoPath = await closeContextAndCaptureVideo(
            activeReporterContext,
            reporterVideo,
          );
        }
      } finally {
        try {
          if (maintainerContext) {
            const activeMaintainerContext = maintainerContext;
            maintainerContext = null;
            maintainerVideoPath = await closeContextAndCaptureVideo(
              activeMaintainerContext,
              maintainerVideo,
            );
          }
        } finally {
          await anonClient.dispose();
          await auxApiContext.dispose();
        }
      }
      if (recordVideo && reporterVideoDir && maintainerVideoDir) {
        finalizeRecordedVideos(
          [reporterVideoPath, maintainerVideoPath],
          testInfo.outputPath(COMBINED_VIDEO_FILENAME),
          [reporterVideoDir, maintainerVideoDir],
        );
      }
    }
  },
);
