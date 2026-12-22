import { createHash, randomUUID } from 'node:crypto';
import type { Locator, Page, TestInfo } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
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

// Pinned from frontend/src/routes/paths.js and frontend/src/api/env-hub/submissions.js.
const SUBMISSION_ROUTE_PREFIX = '/dashboard/simulate/environments/submissions/';
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const UNMEASURED_LABEL = 'not measured';

// Pinned from futureagi/simulate/serializers/env_hub.py.
const STATIC_CHECK_IDS = [
  'S1',
  'S2',
  'S3',
  'S4',
  'S5',
  'S6',
  'S7',
  'S8',
  'S9',
  'S10',
] as const;
const CERTIFICATION_CHECK_IDS = [
  'C1',
  'C2',
  'C3',
  'C4',
  'C5',
  'C6',
  'C7',
  'C8',
] as const;

const CERTIFICATION_STATUS = {
  PENDING: 'pending',
  CERTIFIED: 'certified',
  REJECTED: 'rejected',
} as const;

const CHECK_STATUS = {
  WAITING: 'waiting',
  PASSED: 'passed',
  FAILED: 'failed',
  NOT_CHECKED: 'not_checked',
} as const;

// Pinned from frontend/src/sections/simulate/environments/hub/SubmissionStatusPage.jsx and CheckList.jsx.
const TEST_ID = {
  STATUS_PAGE: 'submission-status-page',
  CERTIFICATION_STATUS: 'submission-certification-status',
  SAMPLE_SIZE: 'submission-sample-size',
  FAILURE_BANNER: 'submission-failure-banner',
  FAILURE_REASON: 'submission-failure-reason',
  FAILURE_FIX: 'submission-failure-fix',
  STATIC_CHECKS: 'static-checks-section',
  CERTIFICATION_CHECKS: 'certification-checks-section',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const LICENSE_SPDX = 'Apache-2.0';
const LICENSE_NOTICE = 'Copyright E2E Organization. Licensed under Apache-2.0.';

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

async function ensureOrganizationPublisher(
  probe: StateProbe,
  organizationId: string,
  fallbackHandle: string,
): Promise<{ id: string; handle: string }> {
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
       'E2E Private Registry Org', 'Organization publisher for E2E submission status verification.',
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
  statusPage: Locator,
): Promise<void> {
  await page.setViewportSize(MOBILE_VIEWPORT);
  await expect(statusPage).toBeVisible({ timeout: UI_READY });

  // journey: read-only layout assertion verifying the 390 px submission status page has no horizontal overflow
  const metrics = await statusPage.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

test(
  'HUB-E2E-004: Submission status page polls S1-S10 and C1-C8 from waiting to Certified and displays rejected submission reason, fix, plain text, and zero releases',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-004',
      area: 'env-hub',
      userGoal:
        'A publisher admin opens a private submission status link, watches S1-S10 and C1-C8 transition via live polling from waiting to passed and Certified with org-owned releases and digests, and inspects a rejected submission with failure reason, fix hint, plain-text rendering, unmeasured labels, and zero release rows',
      steps: [
        'seed an organization publisher, a pending private EnvHubEntry/EnvHubVersion, and a rejected private EnvHubEntry/EnvHubVersion (with HTML-like plain text and zero releases) in Postgres',
        'sign in through the sign-in page',
        'open the pending submission status URL and verify S1-S10 and C1-C8 render in Waiting state with "not measured" sample size (never 0)',
        'register org-owned environment and suite releases and advance the pending version to Certified with C1-C8 passed and measured sample size while the page is open',
        'verify live polling transitions the screen to Certified with passed checks, measured sample size, and both digests visible, and verify backing Postgres rows',
        'open the rejected submission status URL and verify Rejected status, failure banner reason and fix, failed C2 detail, "not measured" for unmeasured checks, plain-text rendering, and zero Postgres release rows',
      ],
      browserChecks: [
        'pending submission renders S1-S10 and C1-C8 in Waiting state with "not measured" (never 0) and Checking status indicator',
        'live polling transitions the pending submission to Certified with S1-S6/S8-S10 passed, private S7 not_checked, C1-C8 passed, "24 of 30 tasks checked", and both environment and suite digests rendered',
        'rejected submission renders Rejected status, failure banner reason and fix, failed C2 reason and fix, "not measured" (never 0) for unmeasured fields, literal plain-text HTML-like strings with zero injected script/img elements, and no horizontal overflow at 390 px',
      ],
      backendChecks: [
        'Postgres simulate_env_hub_version holds the certified submission with certification_status=certified, certified_at, published_at, environment_digest, and suite_digest populated',
        'Postgres simulate_harness_environment_release and simulate_harness_suite_release hold org-owned releases with organization_id equal to actor.organizationId (never NULL)',
        'Postgres simulate_env_hub_version holds the rejected submission with certification_status=rejected, NULL release FKs, empty digests, and zero created release rows for the rejected package',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 12);
    const publisher = await ensureOrganizationPublisher(
      probe,
      actor.organizationId,
      `e2e-sub-${runSuffix}`,
    );

    const certifiedEntryId = randomUUID();
    const certifiedVersionId = randomUUID();
    const certifiedEntryName = `sub-cert-${runSuffix}`;
    const certifiedTitle = `Private Dispatch Env ${runSuffix}`;
    const certifiedReleaseName = `sub_cert_${runSuffix.replace(/-/g, '_')}`;
    const certifiedPackageDigest = sha256Digest(`b8-cert-pkg-${runSuffix}`);
    const certifiedArchiveSha256 = sha256Digest(`b8-cert-arc-${runSuffix}`);
    const certifiedEnvDigest = sha256Digest(`b8-cert-env-${runSuffix}`);
    const certifiedSuiteDigest = sha256Digest(`b8-cert-suite-${runSuffix}`);
    const certifiedPublicSuiteDigest = sha256Digest(`b8-cert-pub-suite-${runSuffix}`);
    const certifiedEnvReleaseId = randomUUID();
    const certifiedSuiteReleaseId = randomUUID();
    const certifiedPublicSuiteReleaseId = randomUUID();

    const rejectedEntryId = randomUUID();
    const rejectedVersionId = randomUUID();
    const rejectedEntryName = `sub-rej-${runSuffix}`;
    const rejectedReleaseName = `sub_rej_${runSuffix.replace(/-/g, '_')}`;
    const rejectedPackageDigest = sha256Digest(`b8-rej-pkg-${runSuffix}`);
    const rejectedArchiveSha256 = sha256Digest(`b8-rej-arc-${runSuffix}`);
    const plainTextXssTitle = `<script>window.__b8TitleXss=1</script>Rejected Env ${runSuffix}`;
    const plainTextXssSummary = `Unverified task prompt <img src="x" onerror="window.__b8SummaryXss=1" /> ${runSuffix}`;
    const rejectedReason = `Reference solver failed on 2 tasks: <img src="x" onerror="window.__b8ReasonXss=1" /> (${runSuffix})`;
    const rejectedFix = `Fix the reference solver <script>window.__b8FixXss=1</script> so three consecutive runs pass.`;

    // Seed pending private submission (no certification_report yet -> S1-S10 and C1-C8 all waiting).
    await probe.pg(
      `INSERT INTO simulate_env_hub_entry (
         id, created_at, updated_at, deleted, publisher_id, name, visibility,
         owner_org_id, owner_workspace_id, title, summary, status
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'private',
         $4, $5, $6, 'Private logistics dispatch environment awaiting certification.', 'listed'
       )`,
      [
        certifiedEntryId,
        publisher.id,
        certifiedEntryName,
        actor.organizationId,
        actor.workspaceId,
        certifiedTitle,
      ],
    );
    await probe.pg(
      `INSERT INTO simulate_env_hub_version (
         id, created_at, updated_at, deleted, entry_id, version, semver_key,
         package_digest, archive_sha256, packaging_kind, runtime_kind,
         license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
         domain, modalities, task_count, split_counts,
         certification_status, certification_report, certified_at,
         answer_exposure, withheld_globs, preview,
         environment_release_id, suite_release_id, public_suite_release_id,
         environment_digest, suite_digest, object_key, published_at, yanked_reason
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, $4,
         $5, $6, 'python_wheel', 'env_package_world',
         $7, $8, '[]'::jsonb, true, false,
         'logistics', '["text","tools"]'::jsonb, 30, '{"train":24,"test":6}'::jsonb,
         $9, NULL, NULL,
         'withheld', '["tests/held/**"]'::jsonb, '{"tasks":[]}'::jsonb,
         NULL, NULL, NULL,
         '', '', '', NULL, ''
       )`,
      [
        certifiedVersionId,
        certifiedEntryId,
        VERSION_NUMBER,
        VERSION_SEMVER_KEY,
        certifiedPackageDigest,
        certifiedArchiveSha256,
        LICENSE_SPDX,
        LICENSE_NOTICE,
        CERTIFICATION_STATUS.PENDING,
      ],
    );

    // Seed rejected private submission with zero releases, unmeasured top-level sample, and plain-text payload.
    const rejectedStaticChecks = [
      ...STATIC_CHECK_IDS.filter((id) => id !== 'S7').map((id) => ({
        id,
        status: CHECK_STATUS.PASSED,
        detail: `${id} verified for private archive.`,
      })),
      {
        id: 'S7',
        status: 'skipped',
        detail: 'Skipped for private organization submission.',
      },
    ];
    const rejectedReport = {
      static_checks: rejectedStaticChecks,
      checks: [
        { id: 'C1', status: CHECK_STATUS.PASSED, code: '', detail: 'Tool schemas valid.' },
        {
          id: 'C2',
          status: CHECK_STATUS.FAILED,
          code: 'reference_fails',
          detail: rejectedReason,
          reason: rejectedReason,
          fix: rejectedFix,
          checked: 10,
          total: 25,
        },
        { id: 'C3', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
        { id: 'C4', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
        { id: 'C5', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
        { id: 'C6', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
        { id: 'C7', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
        { id: 'C8', status: CHECK_STATUS.NOT_CHECKED, code: '', detail: '' },
      ],
      sample: { checked: null, total: null },
      failure: {
        code: 'reference_fails',
        reason: rejectedReason,
        fix: rejectedFix,
      },
    };

    await probe.pg(
      `INSERT INTO simulate_env_hub_entry (
         id, created_at, updated_at, deleted, publisher_id, name, visibility,
         owner_org_id, owner_workspace_id, title, summary, status
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, 'private',
         $4, $5, $6, $7, 'listed'
       )`,
      [
        rejectedEntryId,
        publisher.id,
        rejectedEntryName,
        actor.organizationId,
        actor.workspaceId,
        plainTextXssTitle,
        plainTextXssSummary,
      ],
    );
    await probe.pg(
      `INSERT INTO simulate_env_hub_version (
         id, created_at, updated_at, deleted, entry_id, version, semver_key,
         package_digest, archive_sha256, packaging_kind, runtime_kind,
         license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
         domain, modalities, task_count, split_counts,
         certification_status, certification_report, certified_at,
         answer_exposure, withheld_globs, preview,
         environment_release_id, suite_release_id, public_suite_release_id,
         environment_digest, suite_digest, object_key, published_at, yanked_reason
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, $4,
         $5, $6, 'python_wheel', 'env_package_world',
         $7, $8, '[]'::jsonb, true, false,
         'logistics', '["text","tools"]'::jsonb, 25, '{"train":20,"test":5}'::jsonb,
         $9, $10::jsonb, NULL,
         'withheld', '["tests/held/**"]'::jsonb, '{"tasks":[]}'::jsonb,
         NULL, NULL, NULL,
         '', '', '', NULL, ''
       )`,
      [
        rejectedVersionId,
        rejectedEntryId,
        VERSION_NUMBER,
        VERSION_SEMVER_KEY,
        rejectedPackageDigest,
        rejectedArchiveSha256,
        LICENSE_SPDX,
        LICENSE_NOTICE,
        CERTIFICATION_STATUS.REJECTED,
        JSON.stringify(rejectedReport),
      ],
    );

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        publisher,
        certified: {
          entryId: certifiedEntryId,
          versionId: certifiedVersionId,
          ref: `@${publisher.handle}/${certifiedEntryName}`,
          environmentReleaseId: certifiedEnvReleaseId,
          suiteReleaseId: certifiedSuiteReleaseId,
          publicSuiteReleaseId: certifiedPublicSuiteReleaseId,
          environmentDigest: certifiedEnvDigest,
          suiteDigest: certifiedSuiteDigest,
        },
        rejected: {
          entryId: rejectedEntryId,
          versionId: rejectedVersionId,
          ref: `@${publisher.handle}/${rejectedEntryName}`,
        },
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

    const statusPage = page.getByTestId(TEST_ID.STATUS_PAGE);
    const certStatusBadge = page.getByTestId(TEST_ID.CERTIFICATION_STATUS);
    const sampleSizeMetric = page.getByTestId(TEST_ID.SAMPLE_SIZE);
    const certChecksSection = page.getByTestId(TEST_ID.CERTIFICATION_CHECKS);

    await test.step(
      'open pending submission status page and verify S1-S10 and C1-C8 render in Waiting state',
      async () => {
        const initialResponsePromise = page.waitForResponse(
          (response) =>
            response.request().method() === 'GET' &&
            new URL(response.url()).pathname.endsWith(
              `${SUBMISSION_API_PREFIX}${certifiedVersionId}/`,
            ),
          { timeout: UI_READY },
        );

        // journey: opens the submission status URL printed by alk env push for the customer
        await page.goto(`${SUBMISSION_ROUTE_PREFIX}${certifiedVersionId}`, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });

        const initialResponse = await initialResponsePromise;
        expect(initialResponse.status()).toBe(200);

        await expect(statusPage).toBeVisible({ timeout: UI_READY });
        await expect(statusPage.getByText(certifiedTitle, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(certStatusBadge).toHaveText('Waiting', { timeout: UI_READY });
        await expect(page.getByText('Checking status…')).toBeVisible({ timeout: UI_READY });
        await expect(sampleSizeMetric).toContainText(UNMEASURED_LABEL, { timeout: UI_READY });
        await expect(sampleSizeMetric).not.toContainText(/\b0\b/);

        for (const checkId of [...STATIC_CHECK_IDS, ...CERTIFICATION_CHECK_IDS]) {
          const checkRow = statusPage.locator(`[data-check-id="${checkId}"]`);
          await expect(checkRow).toBeVisible({ timeout: UI_READY });
          await expect(checkRow).toHaveAttribute('data-check-status', CHECK_STATUS.WAITING);
          await expect(checkRow.getByTestId(`check-sample-${checkId}`)).toHaveText(
            UNMEASURED_LABEL,
          );
        }

        await assertNoMobileHorizontalOverflow(page, statusPage);
        await captureResponsiveThemes(page, testInfo, 'B8-01-submission-waiting');
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'advance submission in Postgres to Certified with org-owned releases and verify live polling transition',
      async () => {
        const envManifest = {
          schema_version: 'futureagi.harness.environment_release.v1',
          name: certifiedReleaseName,
          digest: certifiedEnvDigest,
          source: 'env_package',
          world_runtime: 'env_package_world',
          metadata: {
            version: VERSION_NUMBER,
            catalogue: {
              title: certifiedTitle,
              summary: 'Private logistics dispatch environment certified for RL.',
              split_counts: { train: 24, test: 6 },
            },
          },
        };
        const envTools = [
          {
            name: 'assign_route',
            description: 'Assign a delivery route to an available courier.',
            mutates_state: true,
          },
        ];
        const envPolicy = { rules: [] };

        await probe.pg(
          `INSERT INTO simulate_harness_environment_release (
             id, created_at, updated_at, deleted, organization_id, workspace_id,
             digest, name, object_key, manifest, tools, policy, visibility
           ) VALUES (
             $1, NOW(), NOW(), false, $2, $3,
             $4, $5, $6, $7::jsonb, $8::jsonb, $9::jsonb, 'private'
           )`,
          [
            certifiedEnvReleaseId,
            actor.organizationId,
            actor.workspaceId,
            certifiedEnvDigest,
            certifiedReleaseName,
            `harness-releases/${actor.organizationId}/environment/${certifiedEnvDigest}.tar.gz`,
            JSON.stringify(envManifest),
            JSON.stringify(envTools),
            JSON.stringify(envPolicy),
          ],
        );

        const fullSuiteManifest = {
          schema_version: 'futureagi.harness.suite_release.v1',
          name: `${certifiedReleaseName}_base`,
          digest: certifiedSuiteDigest,
          source: 'env_package',
          environment: { digest: certifiedEnvDigest },
          scenarios: [
            { key: 'train-001', path: 'scenarios/train-001', origin: 'base', split: 'train' },
            { key: 'test-001', path: 'scenarios/test-001', origin: 'base', split: 'test' },
          ],
        };
        await probe.pg(
          `INSERT INTO simulate_harness_suite_release (
             id, created_at, updated_at, deleted, organization_id, workspace_id,
             digest, name, environment_id, object_key, manifest, personas, splits
           ) VALUES (
             $1, NOW(), NOW(), false, $2, $3,
             $4, $5, $6, $7, $8::jsonb, '[]'::jsonb, '{"train-001":"train","test-001":"test"}'::jsonb
           )`,
          [
            certifiedSuiteReleaseId,
            actor.organizationId,
            actor.workspaceId,
            certifiedSuiteDigest,
            `${certifiedReleaseName}_base`,
            certifiedEnvReleaseId,
            `harness-releases/${actor.organizationId}/suite/${certifiedSuiteDigest}.tar.gz`,
            JSON.stringify(fullSuiteManifest),
          ],
        );

        const publicSuiteManifest = {
          schema_version: 'futureagi.harness.suite_release.v1',
          name: `${certifiedReleaseName}_public`,
          digest: certifiedPublicSuiteDigest,
          source: 'env_package',
          environment: { digest: certifiedEnvDigest },
          scenarios: [
            { key: 'train-001', path: 'scenarios/train-001', origin: 'base', split: 'train' },
          ],
        };
        await probe.pg(
          `INSERT INTO simulate_harness_suite_release (
             id, created_at, updated_at, deleted, organization_id, workspace_id,
             digest, name, environment_id, object_key, manifest, personas, splits
           ) VALUES (
             $1, NOW(), NOW(), false, $2, $3,
             $4, $5, $6, $7, $8::jsonb, '[]'::jsonb, '{"train-001":"train"}'::jsonb
           )`,
          [
            certifiedPublicSuiteReleaseId,
            actor.organizationId,
            actor.workspaceId,
            certifiedPublicSuiteDigest,
            `${certifiedReleaseName}_public`,
            certifiedEnvReleaseId,
            `harness-releases/${actor.organizationId}/suite/${certifiedPublicSuiteDigest}.tar.gz`,
            JSON.stringify(publicSuiteManifest),
          ],
        );

        const certifiedReport = {
          static_checks: [
            ...STATIC_CHECK_IDS.filter((id) => id !== 'S7').map((id) => ({
              id,
              status: CHECK_STATUS.PASSED,
              detail: `${id} passed.`,
            })),
            {
              id: 'S7',
              status: 'skipped',
              detail: 'Skipped for private organization submission.',
            },
          ],
          checks: CERTIFICATION_CHECK_IDS.map((id) => ({
            id,
            status: CHECK_STATUS.PASSED,
            code: '',
            detail: `${id} passed in isolated sandbox.`,
          })),
          sample: { checked: 24, total: 30 },
        };

        await probe.pg(
          `UPDATE simulate_env_hub_version
              SET certification_status = $1,
                  certification_report = $2::jsonb,
                  certified_at = NOW(),
                  published_at = NOW(),
                  environment_release_id = $3,
                  suite_release_id = $4,
                  public_suite_release_id = $5,
                  environment_digest = $6,
                  suite_digest = $7,
                  updated_at = NOW()
            WHERE id = $8`,
          [
            CERTIFICATION_STATUS.CERTIFIED,
            JSON.stringify(certifiedReport),
            certifiedEnvReleaseId,
            certifiedSuiteReleaseId,
            certifiedPublicSuiteReleaseId,
            certifiedEnvDigest,
            certifiedSuiteDigest,
            certifiedVersionId,
          ],
        );
        await probe.pg(
          'UPDATE simulate_env_hub_entry SET latest_version_id = $1, updated_at = NOW() WHERE id = $2',
          [certifiedVersionId, certifiedEntryId],
        );

        // Wait for the page's real 3 s React Query polling to observe Certified without reload.
        await expect(certStatusBadge).toHaveText('Certified', { timeout: UI_READY });
        await expect(page.getByText('Checking status…')).toBeHidden({ timeout: UI_READY });
        await expect(sampleSizeMetric).toContainText('24 of 30 tasks checked', {
          timeout: UI_READY,
        });

        for (const checkId of STATIC_CHECK_IDS) {
          const expectedStatus =
            checkId === 'S7' ? CHECK_STATUS.NOT_CHECKED : CHECK_STATUS.PASSED;
          await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
            'data-check-status',
            expectedStatus,
            { timeout: UI_READY },
          );
        }
        for (const checkId of CERTIFICATION_CHECK_IDS) {
          await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
            'data-check-status',
            CHECK_STATUS.PASSED,
            { timeout: UI_READY },
          );
        }
        await expect(statusPage.getByTestId('check-sample-C2')).toHaveText(
          '24 of 30 tasks checked',
          { timeout: UI_READY },
        );
        await expect(statusPage.getByText(certifiedEnvDigest, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(statusPage.getByText(certifiedSuiteDigest, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });

        await captureResponsiveThemes(page, testInfo, 'B8-02-submission-certified');
        await captureResponsiveThemes(
          page,
          testInfo,
          'B8-03-submission-certified-checks',
          certChecksSection,
        );
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'open rejected submission status page and verify reason, fix, unmeasured labels, and plain-text rendering',
      async () => {
        const rejectedResponsePromise = page.waitForResponse(
          (response) =>
            response.request().method() === 'GET' &&
            new URL(response.url()).pathname.endsWith(
              `${SUBMISSION_API_PREFIX}${rejectedVersionId}/`,
            ),
          { timeout: UI_READY },
        );

        // journey: opens the rejected submission status URL printed by alk env push for the customer
        await page.goto(`${SUBMISSION_ROUTE_PREFIX}${rejectedVersionId}`, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });

        const rejectedResponse = await rejectedResponsePromise;
        expect(rejectedResponse.status()).toBe(200);

        await expect(statusPage).toBeVisible({ timeout: UI_READY });
        await expect(certStatusBadge).toHaveText('Rejected', { timeout: UI_READY });
        await expect(page.getByText('Checking status…')).toBeHidden({ timeout: UI_READY });

        const failureBanner = statusPage.getByTestId(TEST_ID.FAILURE_BANNER);
        await expect(failureBanner).toBeVisible({ timeout: UI_READY });
        await expect(failureBanner.getByTestId(TEST_ID.FAILURE_REASON)).toContainText(
          rejectedReason,
          { timeout: UI_READY },
        );
        await expect(failureBanner.getByTestId(TEST_ID.FAILURE_FIX)).toContainText(
          rejectedFix,
          { timeout: UI_READY },
        );

        // Plain-text rendering: literal HTML-like strings appear as text, never injected elements.
        await expect(statusPage.getByText(plainTextXssTitle, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(statusPage.getByText(plainTextXssSummary, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(statusPage.locator('script')).toHaveCount(0);
        await expect(statusPage.locator('img')).toHaveCount(0);

        // Unmeasured top-level sample and unmeasured checks read "not measured", never 0.
        await expect(sampleSizeMetric).toContainText(UNMEASURED_LABEL, { timeout: UI_READY });
        await expect(sampleSizeMetric).not.toContainText(/\b0\b/);

        const failedC2Row = statusPage.locator('[data-check-id="C2"]');
        await expect(failedC2Row).toHaveAttribute('data-check-status', CHECK_STATUS.FAILED);
        await expect(failedC2Row.getByTestId('check-reason-C2')).toHaveText(rejectedReason);
        await expect(failedC2Row.getByTestId('check-fix-C2')).toHaveText(rejectedFix);
        await expect(failedC2Row.getByTestId('check-sample-C2')).toHaveText(
          '10 of 25 tasks checked',
        );

        for (const unmeasuredId of ['C3', 'C4', 'C5', 'C6', 'C7', 'C8'] as const) {
          const checkRow = statusPage.locator(`[data-check-id="${unmeasuredId}"]`);
          await expect(checkRow).toHaveAttribute(
            'data-check-status',
            CHECK_STATUS.NOT_CHECKED,
          );
          await expect(checkRow.getByTestId(`check-sample-${unmeasuredId}`)).toHaveText(
            UNMEASURED_LABEL,
          );
        }

        await assertNoMobileHorizontalOverflow(page, statusPage);
        await captureResponsiveThemes(page, testInfo, 'B8-04-submission-rejected');
        await captureResponsiveThemes(
          page,
          testInfo,
          'B8-05-submission-rejected-checks',
          failedC2Row,
        );
      },
      { timeout: 2 * UI_READY },
    );

    // Storage lane: assert certified row has both digests & org-owned releases (never NULL org).
    const certifiedRows = await probe.pg<{
      version_id: string;
      entry_id: string;
      owner_org_id: string | null;
      latest_version_id: string | null;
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
      `SELECT v.id::text AS version_id,
              e.id::text AS entry_id,
              e.owner_org_id::text AS owner_org_id,
              e.latest_version_id::text AS latest_version_id,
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
         FROM simulate_env_hub_version v
         JOIN simulate_env_hub_entry e ON e.id = v.entry_id
         JOIN simulate_harness_environment_release er ON er.id = v.environment_release_id
         JOIN simulate_harness_suite_release sr ON sr.id = v.suite_release_id
         JOIN simulate_harness_suite_release psr ON psr.id = v.public_suite_release_id
        WHERE v.id = $1 AND v.deleted = false AND e.deleted = false`,
      [certifiedVersionId],
    );
    expect(certifiedRows).toHaveLength(1);
    expect(certifiedRows[0]).toMatchObject({
      version_id: certifiedVersionId,
      entry_id: certifiedEntryId,
      owner_org_id: actor.organizationId,
      latest_version_id: certifiedVersionId,
      certification_status: CERTIFICATION_STATUS.CERTIFIED,
      environment_digest: certifiedEnvDigest,
      suite_digest: certifiedSuiteDigest,
      environment_release_id: certifiedEnvReleaseId,
      suite_release_id: certifiedSuiteReleaseId,
      public_suite_release_id: certifiedPublicSuiteReleaseId,
      env_release_org_id: actor.organizationId,
      suite_release_org_id: actor.organizationId,
      public_suite_release_org_id: actor.organizationId,
    });
    expect(certifiedRows[0]?.certified_at).toBeTruthy();
    expect(certifiedRows[0]?.published_at).toBeTruthy();

    // Storage lane: assert rejected row has zero release FKs, empty digests, and zero created releases.
    const rejectedRows = await probe.pg<{
      version_id: string;
      entry_id: string;
      owner_org_id: string | null;
      latest_version_id: string | null;
      certification_status: string;
      certified_at: string | null;
      published_at: string | null;
      environment_digest: string;
      suite_digest: string;
      environment_release_id: string | null;
      suite_release_id: string | null;
      public_suite_release_id: string | null;
    }>(
      `SELECT v.id::text AS version_id,
              e.id::text AS entry_id,
              e.owner_org_id::text AS owner_org_id,
              e.latest_version_id::text AS latest_version_id,
              v.certification_status,
              v.certified_at::text AS certified_at,
              v.published_at::text AS published_at,
              v.environment_digest,
              v.suite_digest,
              v.environment_release_id::text AS environment_release_id,
              v.suite_release_id::text AS suite_release_id,
              v.public_suite_release_id::text AS public_suite_release_id
         FROM simulate_env_hub_version v
         JOIN simulate_env_hub_entry e ON e.id = v.entry_id
        WHERE v.id = $1 AND v.deleted = false AND e.deleted = false`,
      [rejectedVersionId],
    );
    expect(rejectedRows).toHaveLength(1);
    expect(rejectedRows[0]).toMatchObject({
      version_id: rejectedVersionId,
      entry_id: rejectedEntryId,
      owner_org_id: actor.organizationId,
      latest_version_id: null,
      certification_status: CERTIFICATION_STATUS.REJECTED,
      certified_at: null,
      published_at: null,
      environment_digest: '',
      suite_digest: '',
      environment_release_id: null,
      suite_release_id: null,
      public_suite_release_id: null,
    });

    const rejectedEnvReleases = await probe.pg<{ total: string }>(
      `SELECT count(*)::text AS total
         FROM simulate_harness_environment_release
        WHERE organization_id = $1 AND name = $2 AND deleted = false`,
      [actor.organizationId, rejectedReleaseName],
    );
    expect(rejectedEnvReleases[0]?.total).toBe('0');

    const rejectedSuiteReleases = await probe.pg<{ total: string }>(
      `SELECT count(*)::text AS total
         FROM simulate_harness_suite_release
        WHERE organization_id = $1 AND name LIKE $2 AND deleted = false`,
      [actor.organizationId, `${rejectedReleaseName}%`],
    );
    expect(rejectedSuiteReleases[0]?.total).toBe('0');
  },
);
