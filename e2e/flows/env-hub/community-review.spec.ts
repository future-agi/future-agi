import { createHash, randomUUID } from 'node:crypto';
import { type Locator, type Page, type TestInfo } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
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

// Pinned from e2e/stack/e2e.env and futureagi/omega_hub/permissions.py.
const E2E_MAINTAINER_ORG_ID = 'e2e00000-0000-4000-8000-000000000001';
const MAINTAINER_APP_LABEL = 'omega_hub';
const MAINTAINER_CODENAME = 'hub_maintainer';
const ADMIN_ROLE = 'admin';
const ADMIN_LEVEL = 8;

// Pinned from frontend/src/routes/paths.js, futureagi/simulate/urls.py, and views/env_hub.py.
const SUBMISSION_ROUTE_PREFIX = '/dashboard/simulate/environments/submissions/';
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const PUBLIC_ENVIRONMENTS_API = '/simulate/api/hub/public/environments/';

// Pinned from futureagi/simulate/serializers/env_hub.py and selectors/env_hub.py.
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

const REVIEW_STATUS = {
  PENDING: 'pending',
  APPROVED: 'approved',
  REJECTED: 'rejected',
} as const;

const REVIEW_DECISION = {
  APPROVE: 'approve',
  REJECT: 'reject',
} as const;

const AUDIT_ACTION = {
  SUBMISSION_APPROVED: 'env_hub.submission.approved',
  SUBMISSION_REJECTED: 'env_hub.submission.rejected',
} as const;

const AUDIT_TARGET = {
  VERSION: 'env_hub_version',
} as const;

const STATUS_ROLE = {
  NEUTRAL: 'neutral',
  SUCCESS: 'success',
} as const;

// Pinned from frontend/src/sections/simulate/environments/hub/SubmissionStatusPage.jsx and ReviewPanel.jsx.
const TEST_ID = {
  STATUS_PAGE: 'submission-status-page',
  CERTIFICATION_STATUS: 'submission-certification-status',
  SAMPLE_SIZE: 'submission-sample-size',
  LICENCES_SECTION: 'submission-licences-section',
  LICENSE_SPDX: 'submission-license-spdx',
  LICENSE_NOTICE: 'submission-license-notice',
  ANSWER_EXPOSURE: 'submission-answer-exposure',
  DATA_LICENSES: 'submission-data-licenses',
  REVIEW_PANEL: 'maintainer-review-panel',
  REVIEW_STATUS_BADGE: 'review-status-badge',
  REVIEW_REVIEWED_AT: 'review-reviewed-at',
  REVIEW_RECORDED_NOTE: 'review-recorded-note',
  REVIEW_SUCCESS: 'review-action-success',
  REVIEW_ERROR: 'review-action-error',
  REVIEW_NOTE_INPUT: 'review-note-input',
  REVIEW_APPROVE_BUTTON: 'review-approve-button',
  REVIEW_REJECT_BUTTON: 'review-reject-button',
  MODERATION_SECTION: 'submission-moderation-section',
  ENTRY_STATUS_BADGE: 'submission-entry-status-badge',
  MODERATION_NOT_PUBLIC_NOTE: 'submission-moderation-not-public-note',
  RESTORE_BUTTON: 'submission-restore-button',
  QUARANTINE_BUTTON: 'submission-quarantine-button',
  REMOVE_BUTTON: 'submission-remove-button',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const PACKAGE_LICENSE_SPDX = 'Apache-2.0';
const PACKAGE_LICENSE_NOTICE = 'Copyright Community Logistics Labs. Licensed under Apache-2.0.';
const DATA_LICENSE_HOLDER = 'Open Logistics Dataset';
const DATA_LICENSE_SPDX = 'CC-BY-4.0';
const DATA_LICENSE_URL = 'https://example.org/open-logistics-dataset';
const DATA_LICENSE_ATTRIBUTION = 'Synthetic dispatch routes licensed under CC-BY-4.0.';

interface SubmissionStatusPayload {
  id: string;
  ref: string;
  review_status: string;
  can_review: boolean;
  can_moderate: boolean;
  features: {
    private_registry: boolean;
    community_hub: boolean;
  };
}

interface ReviewResponsePayload {
  id: string;
  ref: string;
  version: string;
  decision: string;
  review_status: string;
  reviewed_at: string | null;
  review_note: string;
  published_at: string | null;
  entry_status: string;
}

interface PublicListPayload {
  entries: Array<{
    ref: string;
    tier: string;
    status: string;
  }>;
}

interface PublicDetailPayload {
  entry: {
    ref: string;
    tier: string;
    status: string;
    version: string;
    title: string;
  };
}

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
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

  const existingMembership = await probe.pg<{ id: string }>(
    `SELECT id::text AS id
       FROM accounts_organization_membership
      WHERE user_id = $1 AND organization_id = $2 AND deleted = false`,
    [userRow.id, E2E_MAINTAINER_ORG_ID],
  );
  if (existingMembership.length === 0) {
    await probe.pg(
      `INSERT INTO accounts_organization_membership (
         id, created_at, updated_at, deleted, user_id, organization_id,
         role, level, joined_at, is_active
       ) VALUES (
         $1, NOW(), NOW(), false, $2, $3, $4, $5, NOW(), true
       )`,
      [randomUUID(), userRow.id, E2E_MAINTAINER_ORG_ID, ADMIN_ROLE, ADMIN_LEVEL],
    );
  } else {
    await probe.pg(
      `UPDATE accounts_organization_membership
          SET role = $1, level = $2, is_active = true, updated_at = NOW()
        WHERE id = $3`,
      [ADMIN_ROLE, ADMIN_LEVEL, existingMembership[0].id],
    );
  }

  const [permissionRow] = await probe.pg<{ id: number }>(
    `SELECT p.id
       FROM auth_permission p
       JOIN django_content_type ct ON ct.id = p.content_type_id
      WHERE ct.app_label = $1 AND p.codename = $2`,
    [MAINTAINER_APP_LABEL, MAINTAINER_CODENAME],
  );
  expect(permissionRow).toBeDefined();

  const existingGrant = await probe.pg<{ id: number }>(
    'SELECT id FROM accounts_user_user_permissions WHERE user_id = $1 AND permission_id = $2',
    [userRow.id, permissionRow.id],
  );
  if (existingGrant.length === 0) {
    await probe.pg(
      'INSERT INTO accounts_user_user_permissions (user_id, permission_id) VALUES ($1, $2)',
      [userRow.id, permissionRow.id],
    );
  }

  return { userId: userRow.id, permissionId: permissionRow.id };
}

async function revokeMaintainerAccess(
  probe: StateProbe,
  userId: string,
  permissionId: number,
): Promise<void> {
  await probe.pg(
    'DELETE FROM accounts_user_user_permissions WHERE user_id = $1 AND permission_id = $2',
    [userId, permissionId],
  );
  await probe.pg(
    `DELETE FROM accounts_organization_membership
      WHERE user_id = $1 AND organization_id = $2`,
    [userId, E2E_MAINTAINER_ORG_ID],
  );
}

async function seedCommunitySubmission(
  probe: StateProbe,
  params: {
    publisherId: string;
    authorOrgId: string;
    authorWorkspaceId: string;
    entryName: string;
    title: string;
    summary: string;
    releaseBaseName: string;
    labelPrefix: string;
  },
): Promise<{
  entryId: string;
  versionId: string;
  envDigest: string;
  suiteDigest: string;
}> {
  const envReleaseId = randomUUID();
  const fullSuiteReleaseId = randomUUID();
  const publicSuiteReleaseId = randomUUID();
  const entryId = randomUUID();
  const versionId = randomUUID();

  const envDigest = sha256Digest(`${params.labelPrefix}-env`);
  const suiteDigest = sha256Digest(`${params.labelPrefix}-suite`);
  const publicSuiteDigest = sha256Digest(`${params.labelPrefix}-pub-suite`);
  const packageDigest = sha256Digest(`${params.labelPrefix}-pkg`);
  const archiveSha256 = sha256Digest(`${params.labelPrefix}-arc`);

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
      params.authorOrgId,
      params.authorWorkspaceId,
      envDigest,
      params.releaseBaseName,
      `harness-releases/${params.authorOrgId}/environment/${envDigest}.tar.gz`,
      JSON.stringify({
        schema_version: 'futureagi.harness.environment_release.v1',
        name: params.releaseBaseName,
        digest: envDigest,
        source: 'env_package',
        world_runtime: 'env_package_world',
        metadata: {
          version: VERSION_NUMBER,
          catalogue: {
            title: params.title,
            summary: params.summary,
            split_counts: { train: 12, test: 3 },
          },
        },
      }),
      JSON.stringify([
        { name: 'dispatch_truck', description: 'Assign a freight truck', mutates_state: true },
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
      params.authorOrgId,
      params.authorWorkspaceId,
      suiteDigest,
      `${params.releaseBaseName}_base`,
      envReleaseId,
      `harness-releases/${params.authorOrgId}/suite/${suiteDigest}.tar.gz`,
      JSON.stringify({
        schema_version: 'futureagi.harness.suite_release.v1',
        name: `${params.releaseBaseName}_base`,
        digest: suiteDigest,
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
      params.authorOrgId,
      params.authorWorkspaceId,
      publicSuiteDigest,
      `${params.releaseBaseName}_public`,
      envReleaseId,
      `harness-releases/${params.authorOrgId}/suite/${publicSuiteDigest}.tar.gz`,
      JSON.stringify({
        schema_version: 'futureagi.harness.suite_release.v1',
        name: `${params.releaseBaseName}_public`,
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
    [entryId, params.publisherId, params.entryName, params.title, params.summary],
  );

  const certifiedReport = {
    static_checks: STATIC_CHECK_IDS.map((checkId) => ({
      id: checkId,
      status: 'passed',
      detail: `${checkId} passed for community submission.`,
    })),
    checks: CERTIFICATION_CHECK_IDS.map((checkId) => ({
      id: checkId,
      status: 'passed',
      code: '',
      detail: `${checkId} passed in isolated sandbox.`,
    })),
    sample: { checked: 12, total: 15 },
  };

  const dataLicenses = [
    {
      scope: 'data',
      spdx: DATA_LICENSE_SPDX,
      holder: DATA_LICENSE_HOLDER,
      source_url: DATA_LICENSE_URL,
      attribution: DATA_LICENSE_ATTRIBUTION,
    },
  ];

  const preview = {
    tasks: [
      {
        id: `${params.entryName}-train-001`,
        title: 'Assign freight shipment',
        split: 'train',
        instruction: 'Route shipment #42 to the nearest open distribution hub.',
        category: 'logistics',
        modalities: ['text', 'tools'],
        tools: ['dispatch_truck'],
      },
    ],
  };

  await probe.pg(
    `INSERT INTO simulate_env_hub_version (
       id, created_at, updated_at, deleted, entry_id, version, semver_key,
       package_digest, archive_sha256, packaging_kind, runtime_kind,
       license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
       domain, modalities, task_count, split_counts,
       certification_status, certification_report, certified_at,
       review_status, review_note,
       answer_exposure, withheld_globs, preview,
       environment_release_id, suite_release_id, public_suite_release_id,
       environment_digest, suite_digest, object_key, published_at, yanked_reason
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, $4,
       $5, $6, 'python_wheel', 'env_package_world',
       $7, $8, $9::jsonb, true, false,
       'logistics', '["text","tools"]'::jsonb, 15, '{"train":12,"test":3}'::jsonb,
       'certified', $10::jsonb, NOW(),
       $11, '',
       'withheld', '["tests/held/**"]'::jsonb, $12::jsonb,
       $13, $14, $15,
       $16, $17, '', NULL, ''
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
      JSON.stringify(dataLicenses),
      JSON.stringify(certifiedReport),
      REVIEW_STATUS.PENDING,
      JSON.stringify(preview),
      envReleaseId,
      fullSuiteReleaseId,
      publicSuiteReleaseId,
      envDigest,
      suiteDigest,
    ],
  );

  return { entryId, versionId, envDigest, suiteDigest };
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

  // journey: read-only layout assertion verifying the 390 px community review page has no horizontal overflow
  const metrics = await statusPage.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

test(
  'HUB-E2E-007: Maintainer reviews certified community submissions, approving one into the public catalog and rejecting another with a private note',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-007',
      area: 'env-hub',
      userGoal:
        'A Hub maintainer opens two certified community submissions on /dashboard/simulate/environments/submissions/:id, inspects checks S1-S10, C1-C8, and licences, approves one so it publishes to the public API without leaking the review note, and rejects the other with a required note so it remains hidden from the public API with review columns and AuditEvent rows persisted',
      steps: [
        'provision a community author organization with a community publisher, grant maintainer permissions to the signed-in actor, and seed two certified pending-review community submissions in Postgres',
        'verify both pending submissions return 404 on the anonymous public API before review',
        'sign in through the sign-in page as the maintainer',
        'open the first submission status URL, inspect S1-S10, C1-C8, licences, and attribution, enter a private approval note, and approve it via Maintainer review',
        'open the second submission status URL, verify empty rejection note validation, enter a private rejection note, and reject it via Maintainer review',
        'verify the approved entry appears in the anonymous public API without leaking the review note while the rejected entry stays 404',
        'verify simulate_env_hub_version review columns, published_at, latest_version_id, and omega_hub_audit_event rows in Postgres',
      ],
      browserChecks: [
        'pending community submission renders Certified badge, passed S1-S10 and C1-C8 checks, Licences & attribution details, Maintainer review panel with Pending review badge, and Entry moderation in neutral Not public state with zero moderation buttons',
        'approving transitions ReviewPanel to Approved with success alert, recorded note, timestamp, hides Approve/Reject buttons, and transitions Entry moderation to Listed (success) with Quarantine and Remove buttons',
        'rejecting without a note blocks submission with inline validation; rejecting with a note transitions ReviewPanel to Rejected with recorded note, hides decision buttons, and keeps Entry moderation in neutral Not public state with rejected note and zero moderation buttons',
        'page layout has zero horizontal overflow at 390 px in light and dark themes',
      ],
      backendChecks: [
        'anonymous public API returns 200 for the approved community entry (tier=community, status=listed) and 404 for the rejected submission, with neither review note canary anywhere in public responses',
        'Postgres simulate_env_hub_version stores review_status=approved, reviewed_by_id, reviewed_at, review_note, and published_at for the approved submission (with simulate_env_hub_entry.latest_version_id updated) and review_status=rejected with published_at=NULL for the rejected submission',
        'Postgres omega_hub_audit_event holds env_hub.submission.approved and env_hub.submission.rejected rows targeting both env_hub_version ids with actor_id and decision metadata',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 10);
    const authorRequestContext = await newBackendRequest({ baseURL: E2E.apiUrl });
    const anonClient = await newBackendRequest({ baseURL: E2E.apiUrl });
    let maintainerGrant: { userId: string; permissionId: number } | null = null;

    try {
      const author = await provisionActor(authorRequestContext, `b12-author-${runSuffix}`);
      const publisherId = randomUUID();
      const publisherHandle = `e2e-rev-${runSuffix}`;
      await probe.pg(
        `INSERT INTO omega_hub_publisher (
           id, created_at, updated_at, deleted, handle, kind, owner_user_id, organization_id,
           display_name, bio, website, github_login, avatar_key, tier,
           verification_note, suspended_reason
         ) VALUES (
           $1, NOW(), NOW(), false, $2, 'organization', NULL, $3,
           'Community Logistics Labs', 'Community publisher for B12 review E2E.',
           'https://example.org/community-labs', '', '', 'community', '', ''
         )`,
        [publisherId, publisherHandle, author.organizationId],
      );

      maintainerGrant = await grantMaintainerAccess(probe, actor.email);

      const approveName = `rev-ok-${runSuffix}`;
      const approveTitle = `Community Freight Hub ${runSuffix}`;
      const rejectName = `rev-no-${runSuffix}`;
      const rejectTitle = `Community Warehouse Beta ${runSuffix}`;
      const approvalNoteCanary = `PRIVATE_B12_APPROVAL_NOTE_${runSuffix}`;
      const rejectionNoteCanary = `PRIVATE_B12_REJECTION_NOTE_${runSuffix}`;

      const approvedSub = await seedCommunitySubmission(probe, {
        publisherId,
        authorOrgId: author.organizationId,
        authorWorkspaceId: author.workspaceId,
        entryName: approveName,
        title: approveTitle,
        summary: 'Certified community logistics routing environment awaiting maintainer approval.',
        releaseBaseName: `rev_ok_${runSuffix.replace(/-/g, '_')}`,
        labelPrefix: `b12-approve-${runSuffix}`,
      });

      const rejectedSub = await seedCommunitySubmission(probe, {
        publisherId,
        authorOrgId: author.organizationId,
        authorWorkspaceId: author.workspaceId,
        entryName: rejectName,
        title: rejectTitle,
        summary: 'Certified community warehouse environment to be rejected during maintainer review.',
        releaseBaseName: `rev_no_${runSuffix.replace(/-/g, '_')}`,
        labelPrefix: `b12-reject-${runSuffix}`,
      });

      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({
          maintainerUserId: maintainerGrant.userId,
          authorOrganizationId: author.organizationId,
          publisher: { id: publisherId, handle: publisherHandle },
          approvedSubmission: { ...approvedSub, ref: `@${publisherHandle}/${approveName}` },
          rejectedSubmission: { ...rejectedSub, ref: `@${publisherHandle}/${rejectName}` },
        }),
      });

      // Pre-review API lane: pending community submissions must be 404 on the public API.
      const preApprovePublic = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${approveName}/`,
      );
      const preRejectPublic = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${rejectName}/`,
      );
      expect(preApprovePublic.status()).toBe(404);
      expect(preRejectPublic.status()).toBe(404);

      await test.step(
        'sign in through the sign-in page as the maintainer',
        async () => {
          await signInThroughPage(page, actor, { timeout: UI_READY });
          await expect(page).toHaveURL(/\/dashboard\/get-started/, { timeout: UI_READY });
        },
        { timeout: 2 * UI_READY },
      );

      const statusPage = page.getByTestId(TEST_ID.STATUS_PAGE);
      const reviewPanel = page.getByTestId(TEST_ID.REVIEW_PANEL);
      const moderationSection = page.getByTestId(TEST_ID.MODERATION_SECTION);

      await test.step(
        'open first certified community submission, inspect checks and licences, and approve it',
        async () => {
          const getSubmissionPromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${approvedSub.versionId}/`,
              ),
            { timeout: UI_READY },
          );

          // journey: opens the community submission status URL handed to the maintainer for review
          await page.goto(`${SUBMISSION_ROUTE_PREFIX}${approvedSub.versionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const getSubmissionResponse = await getSubmissionPromise;
          expect(getSubmissionResponse.status()).toBe(200);
          const statusBody = (await getSubmissionResponse.json()) as SubmissionStatusPayload;
          expect(statusBody).toMatchObject({
            id: approvedSub.versionId,
            ref: `@${publisherHandle}/${approveName}`,
            review_status: REVIEW_STATUS.PENDING,
            can_review: true,
            can_moderate: true,
            features: { private_registry: true, community_hub: true },
          });

          await expect(statusPage).toBeVisible({ timeout: UI_READY });
          await expect(statusPage.getByText(approveTitle, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(page.getByTestId(TEST_ID.CERTIFICATION_STATUS)).toHaveText('Certified', {
            timeout: UI_READY,
          });
          await expect(page.getByTestId(TEST_ID.SAMPLE_SIZE)).toContainText(
            '12 of 15 tasks checked',
            { timeout: UI_READY },
          );

          for (const checkId of [...STATIC_CHECK_IDS, ...CERTIFICATION_CHECK_IDS]) {
            await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
              'data-check-status',
              'passed',
              { timeout: UI_READY },
            );
          }

          const licencesSection = page.getByTestId(TEST_ID.LICENCES_SECTION);
          await expect(licencesSection).toBeVisible({ timeout: UI_READY });
          await expect(licencesSection.getByTestId(TEST_ID.LICENSE_SPDX)).toHaveText(
            PACKAGE_LICENSE_SPDX,
          );
          await expect(licencesSection.getByTestId(TEST_ID.LICENSE_NOTICE)).toHaveText(
            PACKAGE_LICENSE_NOTICE,
          );
          await expect(licencesSection.getByTestId(TEST_ID.ANSWER_EXPOSURE)).toHaveText(
            'Held-out answers are only on the platform',
          );
          await expect(licencesSection.getByTestId(TEST_ID.DATA_LICENSES)).toContainText(
            `${DATA_LICENSE_HOLDER} · ${DATA_LICENSE_SPDX}`,
          );
          await expect(licencesSection.getByTestId(TEST_ID.DATA_LICENSES)).toContainText(
            DATA_LICENSE_URL,
          );

          await expect(reviewPanel).toBeVisible({ timeout: UI_READY });
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_STATUS_BADGE)).toHaveText(
            'Pending review',
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_APPROVE_BUTTON)).toBeEnabled({
            timeout: UI_READY,
          });
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_REJECT_BUTTON)).toBeEnabled({
            timeout: UI_READY,
          });

          await expect(moderationSection).toBeVisible({ timeout: UI_READY });
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText(
            'Not public',
            { timeout: UI_READY },
          );
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveAttribute(
            'data-status-role',
            STATUS_ROLE.NEUTRAL,
            { timeout: UI_READY },
          );
          await expect(
            moderationSection.getByTestId(TEST_ID.MODERATION_NOT_PUBLIC_NOTE),
          ).toContainText('This submission is not publicly listed yet.', { timeout: UI_READY });
          await expect(moderationSection.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.RESTORE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.REMOVE_BUTTON)).toHaveCount(0);

          await assertNoMobileHorizontalOverflow(page, statusPage);
          await captureResponsiveThemes(page, testInfo, 'B12-01-pending-submission');
          await captureResponsiveThemes(page, testInfo, 'B12-02-review-panel-ready', reviewPanel);

          await reviewPanel.getByTestId(TEST_ID.REVIEW_NOTE_INPUT).fill(approvalNoteCanary);

          const approveResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${approvedSub.versionId}/review/`,
              ),
            { timeout: UI_READY },
          );
          await reviewPanel.getByTestId(TEST_ID.REVIEW_APPROVE_BUTTON).click();

          const approveResponse = await approveResponsePromise;
          expect(approveResponse.status()).toBe(200);
          const approveBody = (await approveResponse.json()) as ReviewResponsePayload;
          expect(approveBody).toMatchObject({
            id: approvedSub.versionId,
            ref: `@${publisherHandle}/${approveName}`,
            version: VERSION_NUMBER,
            decision: REVIEW_DECISION.APPROVE,
            review_status: REVIEW_STATUS.APPROVED,
            review_note: approvalNoteCanary,
            entry_status: 'listed',
          });
          expect(approveBody.reviewed_at).toBeTruthy();
          expect(approveBody.published_at).toBeTruthy();

          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_ERROR)).toHaveCount(0);
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_STATUS_BADGE)).toHaveText(
            'Approved',
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_SUCCESS)).toContainText(
            `Approved @${publisherHandle}/${approveName} v${VERSION_NUMBER} for public listing.`,
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_RECORDED_NOTE)).toHaveText(
            approvalNoteCanary,
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_REVIEWED_AT)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_APPROVE_BUTTON)).toHaveCount(0);
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_REJECT_BUTTON)).toHaveCount(0);

          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText(
            'Listed',
            { timeout: UI_READY },
          );
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveAttribute(
            'data-status-role',
            STATUS_ROLE.SUCCESS,
            { timeout: UI_READY },
          );
          await expect(
            moderationSection.getByTestId(TEST_ID.MODERATION_NOT_PUBLIC_NOTE),
          ).toHaveCount(0, { timeout: UI_READY });
          await expect(moderationSection.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(moderationSection.getByTestId(TEST_ID.REMOVE_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(moderationSection.getByTestId(TEST_ID.RESTORE_BUTTON)).toHaveCount(0);

          await captureResponsiveThemes(page, testInfo, 'B12-03-submission-approved', reviewPanel);
        },
        { timeout: 2 * UI_READY },
      );

      await test.step(
        'open second certified community submission and reject it with a required note',
        async () => {
          const getRejectSubPromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${rejectedSub.versionId}/`,
              ),
            { timeout: UI_READY },
          );

          // journey: opens the second community submission status URL handed to the maintainer for review
          await page.goto(`${SUBMISSION_ROUTE_PREFIX}${rejectedSub.versionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const getRejectSubResponse = await getRejectSubPromise;
          expect(getRejectSubResponse.status()).toBe(200);

          await expect(statusPage.getByText(rejectTitle, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(reviewPanel).toBeVisible({ timeout: UI_READY });
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_STATUS_BADGE)).toHaveText(
            'Pending review',
            { timeout: UI_READY },
          );
          await expect(moderationSection).toBeVisible({ timeout: UI_READY });
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText(
            'Not public',
            { timeout: UI_READY },
          );
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveAttribute(
            'data-status-role',
            STATUS_ROLE.NEUTRAL,
            { timeout: UI_READY },
          );
          await expect(
            moderationSection.getByTestId(TEST_ID.MODERATION_NOT_PUBLIC_NOTE),
          ).toContainText('This submission is not publicly listed yet.', { timeout: UI_READY });
          await expect(moderationSection.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.RESTORE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.REMOVE_BUTTON)).toHaveCount(0);

          // Rejecting with an empty note must fail client-side validation before posting.
          await reviewPanel.getByTestId(TEST_ID.REVIEW_REJECT_BUTTON).click();
          await expect(
            reviewPanel.getByText('A review note is required when rejecting a submission.', {
              exact: true,
            }),
          ).toBeVisible({ timeout: UI_READY });

          await reviewPanel.getByTestId(TEST_ID.REVIEW_NOTE_INPUT).fill(rejectionNoteCanary);

          const rejectResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${rejectedSub.versionId}/review/`,
              ),
            { timeout: UI_READY },
          );
          await reviewPanel.getByTestId(TEST_ID.REVIEW_REJECT_BUTTON).click();

          const rejectResponse = await rejectResponsePromise;
          expect(rejectResponse.status()).toBe(200);
          const rejectBody = (await rejectResponse.json()) as ReviewResponsePayload;
          expect(rejectBody).toMatchObject({
            id: rejectedSub.versionId,
            ref: `@${publisherHandle}/${rejectName}`,
            version: VERSION_NUMBER,
            decision: REVIEW_DECISION.REJECT,
            review_status: REVIEW_STATUS.REJECTED,
            review_note: rejectionNoteCanary,
            published_at: null,
          });
          expect(rejectBody.reviewed_at).toBeTruthy();

          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_ERROR)).toHaveCount(0);
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_STATUS_BADGE)).toHaveText(
            'Rejected',
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_SUCCESS)).toContainText(
            `Rejected @${publisherHandle}/${rejectName} v${VERSION_NUMBER}.`,
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_RECORDED_NOTE)).toHaveText(
            rejectionNoteCanary,
            { timeout: UI_READY },
          );
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_REVIEWED_AT)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_APPROVE_BUTTON)).toHaveCount(0);
          await expect(reviewPanel.getByTestId(TEST_ID.REVIEW_REJECT_BUTTON)).toHaveCount(0);

          await expect(
            moderationSection.getByTestId(TEST_ID.MODERATION_NOT_PUBLIC_NOTE),
          ).toHaveText('This submission was rejected and is not publicly listed.', {
            timeout: UI_READY,
          });
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText(
            'Not public',
            { timeout: UI_READY },
          );
          await expect(moderationSection.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveAttribute(
            'data-status-role',
            STATUS_ROLE.NEUTRAL,
            { timeout: UI_READY },
          );
          await expect(moderationSection.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.RESTORE_BUTTON)).toHaveCount(0);
          await expect(moderationSection.getByTestId(TEST_ID.REMOVE_BUTTON)).toHaveCount(0);

          await assertNoMobileHorizontalOverflow(page, statusPage);
          await captureResponsiveThemes(page, testInfo, 'B12-04-submission-rejected', reviewPanel);
        },
        { timeout: 2 * UI_READY },
      );

      // API lane: approved entry is publicly visible without private notes; rejected entry stays 404.
      const approvedPublicDetail = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${approveName}/`,
      );
      expect(approvedPublicDetail.status()).toBe(200);
      const approvedDetailText = await approvedPublicDetail.text();
      expect(approvedDetailText).not.toContain(approvalNoteCanary);
      expect(approvedDetailText).not.toContain(rejectionNoteCanary);
      const approvedDetailBody = JSON.parse(approvedDetailText) as PublicDetailPayload;
      expect(approvedDetailBody.entry).toMatchObject({
        ref: `@${publisherHandle}/${approveName}`,
        tier: 'community',
        status: 'listed',
        version: VERSION_NUMBER,
        title: approveTitle,
      });

      const publicListResponse = await anonClient.get(PUBLIC_ENVIRONMENTS_API, {
        params: { source: 'community' },
      });
      expect(publicListResponse.status()).toBe(200);
      const publicListText = await publicListResponse.text();
      expect(publicListText).not.toContain(approvalNoteCanary);
      expect(publicListText).not.toContain(rejectionNoteCanary);
      expect(publicListText).not.toContain(rejectName);
      const publicListBody = JSON.parse(publicListText) as PublicListPayload;
      expect(publicListBody.entries.map((item) => item.ref)).toContain(
        `@${publisherHandle}/${approveName}`,
      );
      expect(publicListBody.entries.map((item) => item.ref)).not.toContain(
        `@${publisherHandle}/${rejectName}`,
      );

      const rejectedPublicDetail = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${rejectName}/`,
      );
      expect(rejectedPublicDetail.status()).toBe(404);
      expect(await rejectedPublicDetail.text()).not.toContain(rejectionNoteCanary);

      // Storage lane: assert review columns, published_at, latest_version_id, and AuditEvent rows.
      const versionRows = await probe.pg<{
        version_id: string;
        entry_id: string;
        latest_version_id: string | null;
        review_status: string;
        reviewed_by_id: string | null;
        reviewed_at: string | null;
        review_note: string;
        published_at: string | null;
      }>(
        `SELECT v.id::text AS version_id,
                e.id::text AS entry_id,
                e.latest_version_id::text AS latest_version_id,
                v.review_status,
                v.reviewed_by_id::text AS reviewed_by_id,
                v.reviewed_at::text AS reviewed_at,
                v.review_note,
                v.published_at::text AS published_at
           FROM simulate_env_hub_version v
           JOIN simulate_env_hub_entry e ON e.id = v.entry_id
          WHERE v.id IN ($1, $2) AND v.deleted = false AND e.deleted = false`,
        [approvedSub.versionId, rejectedSub.versionId],
      );
      const approvedDbRow = versionRows.find((row) => row.version_id === approvedSub.versionId);
      const rejectedDbRow = versionRows.find((row) => row.version_id === rejectedSub.versionId);

      expect(approvedDbRow).toMatchObject({
        version_id: approvedSub.versionId,
        entry_id: approvedSub.entryId,
        latest_version_id: approvedSub.versionId,
        review_status: REVIEW_STATUS.APPROVED,
        reviewed_by_id: maintainerGrant.userId,
        review_note: approvalNoteCanary,
      });
      expect(approvedDbRow?.reviewed_at).toBeTruthy();
      expect(approvedDbRow?.published_at).toBeTruthy();

      expect(rejectedDbRow).toMatchObject({
        version_id: rejectedSub.versionId,
        entry_id: rejectedSub.entryId,
        latest_version_id: null,
        review_status: REVIEW_STATUS.REJECTED,
        reviewed_by_id: maintainerGrant.userId,
        review_note: rejectionNoteCanary,
        published_at: null,
      });
      expect(rejectedDbRow?.reviewed_at).toBeTruthy();

      const auditRows = await probe.pg<{
        action: string;
        target_type: string;
        target_id: string;
        actor_id: string | null;
        publisher_id: string | null;
        data: { ref?: string; decision?: string; note?: string };
      }>(
        `SELECT action,
                target_type,
                target_id,
                actor_id::text AS actor_id,
                publisher_id::text AS publisher_id,
                data
           FROM omega_hub_audit_event
          WHERE target_type = $1 AND target_id IN ($2, $3)
          ORDER BY at ASC, id ASC`,
        [AUDIT_TARGET.VERSION, approvedSub.versionId, rejectedSub.versionId],
      );
      expect(auditRows).toContainEqual(
        expect.objectContaining({
          action: AUDIT_ACTION.SUBMISSION_APPROVED,
          target_type: AUDIT_TARGET.VERSION,
          target_id: approvedSub.versionId,
          actor_id: maintainerGrant.userId,
          publisher_id: publisherId,
          data: expect.objectContaining({
            ref: `@${publisherHandle}/${approveName}@${VERSION_NUMBER}`,
            decision: REVIEW_DECISION.APPROVE,
            note: approvalNoteCanary,
          }),
        }),
      );
      expect(auditRows).toContainEqual(
        expect.objectContaining({
          action: AUDIT_ACTION.SUBMISSION_REJECTED,
          target_type: AUDIT_TARGET.VERSION,
          target_id: rejectedSub.versionId,
          actor_id: maintainerGrant.userId,
          publisher_id: publisherId,
          data: expect.objectContaining({
            ref: `@${publisherHandle}/${rejectName}@${VERSION_NUMBER}`,
            decision: REVIEW_DECISION.REJECT,
            note: rejectionNoteCanary,
          }),
        }),
      );
    } finally {
      if (maintainerGrant) {
        await revokeMaintainerAccess(probe, maintainerGrant.userId, maintainerGrant.permissionId);
      }
      await anonClient.dispose();
      await authorRequestContext.dispose();
    }
  },
);
