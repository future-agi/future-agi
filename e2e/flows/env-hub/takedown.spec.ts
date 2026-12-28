import { createHash, randomUUID } from 'node:crypto';
import { gzipSync } from 'node:zlib';
import { type Locator, type Page, type TestInfo } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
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

// Pinned from e2e/stack/e2e.env and futureagi/omega_hub/permissions.py.
const E2E_MAINTAINER_ORG_ID = 'e2e00000-0000-4000-8000-000000000001';
const MAINTAINER_APP_LABEL = 'omega_hub';
const MAINTAINER_CODENAME = 'hub_maintainer';
const ADMIN_ROLE = 'admin';
const ADMIN_LEVEL = 8;

// Pinned from frontend/src/layouts/dashboard/config-navigation.jsx and routes/paths.js.
const NAV_ENVIRONMENTS = 'Environments';
const ENVIRONMENTS_PATH = '/dashboard/simulate/environments';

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
const SUBMISSION_ROUTE_PREFIX = '/dashboard/simulate/environments/submissions/';

// Pinned from futureagi/simulate/urls.py, views/env_hub.py, and views/harness_release.py.
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const HUB_ENVIRONMENTS_API_PREFIX = '/simulate/api/hub/environments/';
const PUBLIC_ENVIRONMENTS_API = '/simulate/api/hub/public/environments/';

// Pinned from futureagi/omega_hub/services/blocklist.py and simulate/selectors/env_hub.py.
const MODERATION_CATEGORY = {
  SECURITY_ISSUE: 'security issue',
} as const;

const MODERATION_CATEGORY_LABEL = {
  SECURITY_ISSUE: 'Security issue',
} as const;

const AUDIT_ACTION = {
  ENTRY_REMOVED: 'env_hub.entry.removed',
  BLOCKLIST_ADDED: 'blocklist.added',
} as const;

const AUDIT_TARGET = {
  ENTRY: 'env_hub_entry',
} as const;

// Pinned from frontend/src/sections/simulate/environments/catalogue/CatalogueEntryDrawer.jsx,
// EnvironmentCatalogueView.jsx, hub/ModerateDialog.jsx, and hub/SubmissionStatusPage.jsx.
const TEST_ID = {
  MODERATE_OPEN_BUTTON: 'moderate-open-button',
  MODERATE_DIALOG: 'moderate-dialog',
  MODERATE_PRIVACY_NOTICE: 'moderate-privacy-notice',
  MODERATE_ACTION_SELECT: 'moderate-action-select',
  MODERATE_CATEGORY_SELECT: 'moderate-category-select',
  MODERATE_NOTE_INPUT: 'moderate-note-input',
  MODERATE_CONTINUE_BUTTON: 'moderate-continue-button',
  MODERATE_CONFIRM_SUMMARY: 'moderate-remove-confirm-summary',
  MODERATE_BACK_BUTTON: 'moderate-back-button',
  MODERATE_CONFIRM_REMOVE_BUTTON: 'moderate-confirm-remove-button',
  MODERATE_ERROR: 'moderate-error',
  CATALOGUE_MODERATED_BANNER: 'catalogue-moderated-banner',
  STATUS_PAGE: 'submission-status-page',
  MODERATION_NOTICE: 'submission-moderation-notice',
  MODERATION_CATEGORY: 'submission-moderation-category',
  ENTRY_STATUS_BADGE: 'submission-entry-status-badge',
  RESTORE_BUTTON: 'submission-restore-button',
  QUARANTINE_BUTTON: 'submission-quarantine-button',
  REMOVE_BUTTON: 'submission-remove-button',
} as const;

const VERSION_NUMBER = '1.0.0';

interface SubmissionUploadPayload {
  id: string;
  ref: string;
  handle: string;
  name: string;
  version: string;
  package_digest: string;
  archive_sha256: string;
}

interface CataloguePayload {
  results: Array<{
    entry_key: string;
    name: string;
    source_kind: string;
    hub_ref: string | null;
    can_moderate: boolean;
    can_report: boolean;
  }>;
  features: {
    private_registry: boolean;
    community_hub: boolean;
  };
}

interface ModerationResponsePayload {
  action: string;
  ref: string;
  status: string;
  category?: string;
  blocked_digests?: string[];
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

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

function packTarGz(files: Record<string, string | Buffer>): Buffer {
  const blocks: Buffer[] = [];
  for (const filePath of Object.keys(files).sort()) {
    const content = Buffer.isBuffer(files[filePath])
      ? files[filePath]
      : Buffer.from(files[filePath], 'utf8');
    const header = Buffer.alloc(512, 0);
    header.write(filePath, 0, 100, 'utf8');
    header.write('0000644\0', 100, 8, 'ascii');
    header.write('0000000\0', 108, 8, 'ascii');
    header.write('0000000\0', 116, 8, 'ascii');
    header.write(`${content.length.toString(8).padStart(11, '0')}\0`, 124, 12, 'ascii');
    header.write('00000000000\0', 136, 12, 'ascii');
    header.write('        ', 148, 8, 'ascii');
    header.write('0', 156, 1, 'ascii');
    header.write('ustar\0', 257, 6, 'ascii');
    header.write('00', 263, 2, 'ascii');

    let checksum = 0;
    for (let index = 0; index < 512; index += 1) {
      checksum += header[index];
    }
    header.write(`${checksum.toString(8).padStart(6, '0')}\0 `, 148, 8, 'ascii');

    blocks.push(header);
    if (content.length > 0) {
      blocks.push(content);
      const remainder = content.length % 512;
      if (remainder !== 0) {
        blocks.push(Buffer.alloc(512 - remainder, 0));
      }
    }
  }
  blocks.push(Buffer.alloc(1024, 0));
  return gzipSync(Buffer.concat(blocks));
}

function buildCommunityReleasePairArchive(params: {
  handle: string;
  entryName: string;
  title: string;
  summary: string;
  releaseName: string;
  envDigest: string;
}): Buffer {
  const manifestToml = [
    'schema = "futureagi.env-package.v1"',
    'api = "1"',
    `name = "@${params.handle}/${params.entryName}"`,
    `version = "${VERSION_NUMBER}"`,
    'kind = "release_pair"',
    `title = ${JSON.stringify(params.title)}`,
    `summary = ${JSON.stringify(params.summary)}`,
    'domain = "logistics"',
    'modalities = ["text", "tools"]',
    'withheld = ["suite/held/**"]',
    'answer_exposure = "withheld"',
    '',
    '[license]',
    'package = "Apache-2.0"',
    'holder = "Community Takedown Test Labs"',
    'source_url = "https://example.org/takedown-env"',
    'notice = "Copyright Community Takedown Test Labs. Licensed under Apache-2.0."',
    '',
    '[splits]',
    'train = 10',
    'test = 4',
    '',
    '[release]',
    'root = "."',
    '',
  ].join('\n');

  const environmentJson = JSON.stringify({
    schema_version: 'futureagi.environment-release.v1',
    digest: params.envDigest,
    name: params.releaseName,
    handlers: {
      dispatch_order: { mode: 'environment' },
    },
    source: null,
    files: [],
  });

  return packTarGz({
    'alk-env.toml': manifestToml,
    'environment.json': environmentJson,
    'suite/held/tasks.json': '{"tasks":[]}\n',
  });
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

  // journey: read-only layout assertion verifying the 390 px takedown screen has no horizontal overflow
  const metrics = await target.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

test(
  'HUB-E2E-008: Maintainer permanently removes a community entry with confirmation, returns 410 without leaking the private note, blocks all digests, and refuses re-upload',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-008',
      area: 'env-hub',
      userGoal:
        'A Hub maintainer opens a listed community environment in the Catalogue, permanently removes it with a public category and private note through the two-step confirmation dialog, verifies the public API returns 410 with the category and never the private note, verifies re-uploading the same archive bytes is refused at S10, and verifies AuditEvent and BlockedDigest rows in Postgres',
      steps: [
        'provision a community author org with a community publisher, upload a real public package archive via POST /simulate/api/hub/submissions/, and certify/approve it into listed state with org-owned releases',
        'grant maintainer permissions to the signed-in actor and confirm the entry returns 200 on the anonymous public API before takedown',
        'sign in through the sign-in page, navigate via Environments -> Catalogue -> Source = Community, and open the community entry drawer',
        'open Moderate, select Remove permanently and Security issue, confirm note-required validation, enter a private note, advance to the confirmation dialog, and confirm permanent removal',
        'verify the catalogue banner and removal from Community listings, then open the submission status page and verify the permanent removal notice shows only the public category and never the private note',
        'verify anonymous public API (detail, tasks, replays) and signed-in pull/fork answer 410 with category and zero private note leaks, and verify re-uploading the exact same archive bytes to POST /simulate/api/hub/submissions/ is refused with 422 package_blocked',
        'verify simulate_env_hub_entry.status=removed, omega_hub_audit_event rows, and omega_hub_blocked_digest rows for package digest, archive sha256, and environment/full-suite/public-suite release digests in Postgres',
      ],
      browserChecks: [
        'Source = Community lists the published community entry and its drawer exposes the Moderate button for the maintainer',
        'ModerateDialog enforces a required private note for Remove permanently, displays the privacy helper notice, advances to Confirm permanent removal naming the ref and public category, and removes the entry on confirmation',
        'Catalogue displays catalogue-moderated-banner naming the removed ref and category and removes the entry card from Source = Community',
        'SubmissionStatusPage shows submission-moderation-notice (Removed) and Category: security issue without any action buttons or private note text, with zero 390 px horizontal overflow',
      ],
      backendChecks: [
        'POST /simulate/api/hub/environments/{handle}/{name}/moderate/ returns 200 with status=removed, category=security issue, blocked_digests covering all digests, and no private note',
        'anonymous public API (detail, tasks, replays) and authenticated pull/fork return 410 Gone with status=removed, category=security issue, emptied notice content, and zero private note leaks',
        're-uploading the identical archive bytes to POST /simulate/api/hub/submissions/ (public and private) fails with 422 package_blocked at static check S10',
        'Postgres omega_hub_blocked_digest contains active rows (lifted_at IS NULL) for package_digest + archive_sha256, environment_digest, full suite_digest, and public_suite_digest; omega_hub_audit_event contains env_hub.entry.removed and blocklist.added rows',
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
      const author = await provisionActor(authorRequestContext, `b13-author-${runSuffix}`);
      const publisherId = randomUUID();
      const publisherHandle = `e2e-rem-${runSuffix}`;
      await probe.pg(
        `INSERT INTO omega_hub_publisher (
           id, created_at, updated_at, deleted, handle, kind, owner_user_id, organization_id,
           display_name, bio, website, github_login, avatar_key, tier,
           verification_note, suspended_reason
         ) VALUES (
           $1, NOW(), NOW(), false, $2, 'organization', NULL, $3,
           'Community Takedown Labs', 'Community publisher for B13 takedown E2E.',
           'https://example.org/takedown-labs', '', '', 'community', '', ''
         )`,
        [publisherId, publisherHandle, author.organizationId],
      );

      maintainerGrant = await grantMaintainerAccess(probe, actor.email);

      const entryName = `takedown-${runSuffix}`;
      const entryTitle = `Community Takedown Env ${runSuffix}`;
      const entrySummary = 'Listed community environment to verify permanent removal and blocklisting.';
      const releaseName = `takedown_${runSuffix.replace(/-/g, '_')}`;
      const envReleaseId = randomUUID();
      const fullSuiteReleaseId = randomUUID();
      const publicSuiteReleaseId = randomUUID();
      const envDigest = sha256Digest(`b13-env-${runSuffix}`);
      const fullSuiteDigest = sha256Digest(`b13-suite-${runSuffix}`);
      const publicSuiteDigest = sha256Digest(`b13-pub-suite-${runSuffix}`);
      const expectedEntryKey = `hub:${publisherHandle}/${entryName}`;
      const privateNoteCanary = `PRIVATE_B13_TAKEDOWN_NOTE_${runSuffix}`;

      // 1. Upload a real public package archive via POST /simulate/api/hub/submissions/.
      const archiveBytes = buildCommunityReleasePairArchive({
        handle: publisherHandle,
        entryName,
        title: entryTitle,
        summary: entrySummary,
        releaseName,
        envDigest,
      });

      const authorUploadHeaders = {
        Authorization: `Bearer ${author.tokens.access}`,
        'X-Organization-Id': author.organizationId,
        'X-Workspace-Id': author.workspaceId,
      };
      const initialUpload = await authorRequestContext.post(SUBMISSION_API_PREFIX, {
        headers: authorUploadHeaders,
        multipart: {
          visibility: 'public',
          file: {
            name: `${entryName}.tar.gz`,
            mimeType: 'application/gzip',
            buffer: archiveBytes,
          },
        },
      });
      expect(initialUpload.status()).toBe(202);
      const uploaded = (await initialUpload.json()) as SubmissionUploadPayload;
      const versionId = uploaded.id;
      const packageDigest = uploaded.package_digest;
      const archiveSha256 = uploaded.archive_sha256;
      const archiveSha256Hex = archiveSha256.replace(/^sha256:/, '');

      const [versionLookup] = await probe.pg<{ entry_id: string }>(
        'SELECT entry_id::text AS entry_id FROM simulate_env_hub_version WHERE id = $1',
        [versionId],
      );
      expect(versionLookup).toBeDefined();
      const entryId = versionLookup.entry_id;

      // Seed author-owned sealed releases and advance the submitted version to certified + approved + published.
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
                split_counts: { train: 10, test: 4 },
              },
            },
          }),
          JSON.stringify([
            { name: 'dispatch_order', description: 'Dispatch a customer order', mutates_state: true },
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
        `UPDATE simulate_env_hub_version
            SET certification_status = 'certified',
                certification_report = $8::jsonb,
                certified_at = NOW(),
                review_status = 'approved',
                reviewed_by_id = $1,
                reviewed_at = NOW(),
                published_at = NOW(),
                environment_release_id = $2,
                suite_release_id = $3,
                public_suite_release_id = $4,
                environment_digest = $5,
                suite_digest = $6,
                updated_at = NOW()
          WHERE id = $7`,
        [
          maintainerGrant.userId,
          envReleaseId,
          fullSuiteReleaseId,
          publicSuiteReleaseId,
          envDigest,
          fullSuiteDigest,
          versionId,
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
          maintainerUserId: maintainerGrant.userId,
          authorOrganizationId: author.organizationId,
          publisher: { id: publisherId, handle: publisherHandle },
          entryId,
          versionId,
          ref: `@${publisherHandle}/${entryName}`,
          packageDigest,
          archiveSha256,
          envDigest,
          fullSuiteDigest,
          publicSuiteDigest,
        }),
      });

      // Pre-takedown check: listed community entry is live on the anonymous public API.
      const preRemovalPublic = await anonClient.get(
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/`,
      );
      expect(preRemovalPublic.status()).toBe(200);

      await test.step(
        'sign in through the sign-in page as the maintainer',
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
      const communityCard = catalogueDrawer.locator(`li[data-entry-key="${expectedEntryKey}"]`);
      const entryDrawer = page
        .locator('.MuiDrawer-paper')
        .filter({ has: page.locator('[data-catalogue-surface="entry-drawer"]') });

      await test.step(
        'open Environment Catalogue, filter Source = Community, and open the community entry drawer',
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

          const communityFilterPromise = page.waitForResponse(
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

          const communityFilterResponse = await communityFilterPromise;
          expect(communityFilterResponse.status()).toBe(200);
          const catalogueBody = (await communityFilterResponse.json()) as CataloguePayload;
          expect(catalogueBody.features).toMatchObject({
            private_registry: true,
            community_hub: true,
          });
          const apiEntry = catalogueBody.results.find(
            (item) => item.entry_key === expectedEntryKey,
          );
          expect(apiEntry).toMatchObject({
            entry_key: expectedEntryKey,
            name: entryTitle,
            source_kind: 'community',
            hub_ref: `@${publisherHandle}/${entryName}`,
            can_moderate: true,
            can_report: true,
          });

          await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
            timeout: UI_READY,
          });
          await expect(communityCard).toBeVisible({ timeout: UI_READY });
          await communityCard.getByRole('button', { name: `Open ${entryTitle}` }).click();

          await expect(entryDrawer).toBeVisible({ timeout: UI_READY });
          await expect(entryDrawer.getByTestId(TEST_ID.MODERATE_OPEN_BUTTON)).toBeVisible({
            timeout: UI_READY,
          });
          await captureResponsiveThemes(page, testInfo, 'B13-01-community-drawer-before-remove');
        },
        { timeout: 2 * UI_READY },
      );

      await test.step(
        'remove the community entry through ModerateDialog with category, private note, and confirmation step',
        async () => {
          await entryDrawer.getByTestId(TEST_ID.MODERATE_OPEN_BUTTON).click();

          const moderateDialog = page.getByTestId(TEST_ID.MODERATE_DIALOG);
          await expect(moderateDialog).toBeVisible({ timeout: UI_READY });
          await expect(moderateDialog.getByTestId(TEST_ID.MODERATE_PRIVACY_NOTICE)).toContainText(
            'The category is shown publicly on notices; the note is private and never shown publicly.',
          );

          await moderateDialog.getByTestId(TEST_ID.MODERATE_ACTION_SELECT).click();
          await page.getByRole('option', { name: 'Remove permanently', exact: true }).click();

          await moderateDialog.getByTestId(TEST_ID.MODERATE_CATEGORY_SELECT).click();
          await page
            .getByRole('option', { name: MODERATION_CATEGORY_LABEL.SECURITY_ISSUE, exact: true })
            .click();

          // Empty private note must fail validation before advancing to the confirmation step.
          await moderateDialog.getByTestId(TEST_ID.MODERATE_CONTINUE_BUTTON).click();
          await expect(
            moderateDialog.getByText(
              'A private moderation note is required to remove an entry.',
              { exact: true },
            ),
          ).toBeVisible({ timeout: UI_READY });

          await moderateDialog.getByTestId(TEST_ID.MODERATE_NOTE_INPUT).fill(privateNoteCanary);
          await captureResponsiveThemes(page, testInfo, 'B13-02-remove-form');

          await moderateDialog.getByTestId(TEST_ID.MODERATE_CONTINUE_BUTTON).click();

          const confirmSummary = moderateDialog.getByTestId(TEST_ID.MODERATE_CONFIRM_SUMMARY);
          await expect(confirmSummary).toBeVisible({ timeout: UI_READY });
          await expect(confirmSummary).toContainText(
            `Permanently remove @${publisherHandle}/${entryName}?`,
          );
          await expect(confirmSummary).toContainText(
            `Public notice category: ${MODERATION_CATEGORY.SECURITY_ISSUE}`,
          );
          await expect(
            moderateDialog.getByTestId(TEST_ID.MODERATE_BACK_BUTTON),
          ).toBeVisible({ timeout: UI_READY });
          await expect(
            moderateDialog.getByTestId(TEST_ID.MODERATE_CONFIRM_REMOVE_BUTTON),
          ).toBeEnabled({ timeout: UI_READY });
          await captureResponsiveThemes(page, testInfo, 'B13-03-remove-confirm');

          const expectedModeratePath = `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/moderate/`;
          const removeResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'POST' &&
              new URL(response.url()).pathname.endsWith(expectedModeratePath),
            { timeout: UI_READY },
          );

          await moderateDialog.getByTestId(TEST_ID.MODERATE_CONFIRM_REMOVE_BUTTON).click();

          const removeResponse = await removeResponsePromise;
          expect(removeResponse.status()).toBe(200);
          const removeRawText = await removeResponse.text();
          expect(removeRawText).not.toContain(privateNoteCanary);

          const removeBody = JSON.parse(removeRawText) as ModerationResponsePayload;
          expect(removeBody).toMatchObject({
            action: 'remove',
            ref: `@${publisherHandle}/${entryName}`,
            status: 'removed',
            category: MODERATION_CATEGORY.SECURITY_ISSUE,
          });
          expect(removeBody.blocked_digests).toEqual(
            expect.arrayContaining([
              packageDigest,
              archiveSha256,
              envDigest,
              fullSuiteDigest,
              publicSuiteDigest,
            ]),
          );

          await expect(moderateDialog).toHaveCount(0, { timeout: UI_READY });
          await expect(entryDrawer).toHaveCount(0, { timeout: UI_READY });
          await expect(catalogueDrawer.getByLabel('Updating catalogue')).toBeHidden({
            timeout: UI_READY,
          });

          const moderatedBanner = catalogueDrawer.getByTestId(TEST_ID.CATALOGUE_MODERATED_BANNER);
          await expect(moderatedBanner).toBeVisible({ timeout: UI_READY });
          await expect(moderatedBanner).toContainText(
            `@${publisherHandle}/${entryName} was removed (${MODERATION_CATEGORY.SECURITY_ISSUE}).`,
          );
          await expect(communityCard).toHaveCount(0, { timeout: UI_READY });

          await captureResponsiveThemes(page, testInfo, 'B13-04-catalogue-after-remove');
        },
        { timeout: 2 * UI_READY },
      );

      await test.step(
        'verify removed notice on submission status page without leaking private note',
        async () => {
          const statusResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(`${SUBMISSION_API_PREFIX}${versionId}/`),
            { timeout: UI_READY },
          );

          // journey: opens the removed community submission status URL for maintainer audit check
          await page.goto(`${SUBMISSION_ROUTE_PREFIX}${versionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const statusResponse = await statusResponsePromise;
          expect(statusResponse.status()).toBe(200);

          const statusPage = page.getByTestId(TEST_ID.STATUS_PAGE);
          await expect(statusPage).toBeVisible({ timeout: UI_READY });
          await expect(statusPage.getByTestId(TEST_ID.MODERATION_NOTICE)).toContainText(
            'This environment has been removed',
            { timeout: UI_READY },
          );
          await expect(statusPage.getByTestId(TEST_ID.MODERATION_CATEGORY)).toHaveText(
            `Category: ${MODERATION_CATEGORY.SECURITY_ISSUE}`,
            { timeout: UI_READY },
          );
          await expect(statusPage.getByTestId(TEST_ID.ENTRY_STATUS_BADGE)).toHaveText('Removed', {
            timeout: UI_READY,
          });
          await expect(statusPage.getByTestId('submission-header-moderation-status')).toHaveText(
            'Removed',
          );
          await expect(statusPage.getByTestId('submission-certification-status')).toHaveAttribute(
            'data-status-role',
            'neutral',
          );
          await expect(statusPage).not.toContainText(privateNoteCanary);
          await expect(statusPage.getByTestId(TEST_ID.RESTORE_BUTTON)).toHaveCount(0);
          await expect(statusPage.getByTestId(TEST_ID.QUARANTINE_BUTTON)).toHaveCount(0);
          await expect(statusPage.getByTestId(TEST_ID.REMOVE_BUTTON)).toHaveCount(0);

          await assertNoMobileHorizontalOverflow(page, statusPage);
          await captureResponsiveThemes(page, testInfo, 'B13-05-submission-removed-notice');
        },
        { timeout: 2 * UI_READY },
      );

      // API lane: 410 Gone with category and never private note across public and pull/fork routes.
      const publicPaths = [
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/`,
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/tasks/`,
        `${PUBLIC_ENVIRONMENTS_API}${publisherHandle}/${entryName}/replays/`,
      ];
      for (const path of publicPaths) {
        const goneResponse = await anonClient.get(path);
        expect(goneResponse.status()).toBe(410);
        const goneText = await goneResponse.text();
        expect(goneText).not.toContain(privateNoteCanary);
        expect(goneText).not.toContain(entryTitle);
        const goneBody = JSON.parse(goneText) as PublicGonePayload;
        expect(goneBody).toMatchObject({
          status: 'removed',
          category: MODERATION_CATEGORY.SECURITY_ISSUE,
          ref: `@${publisherHandle}/${entryName}`,
          notice: {
            title: '',
            summary: '',
            preview: { tasks: [] },
          },
        });
      }

      const publicListAfter = await anonClient.get(PUBLIC_ENVIRONMENTS_API);
      expect(publicListAfter.status()).toBe(200);
      const publicListAfterText = await publicListAfter.text();
      expect(publicListAfterText).not.toContain(entryName);
      expect(publicListAfterText).not.toContain(privateNoteCanary);

      const pullGone = await actor.api.request<{ status: string; category: string }>(
        'post',
        `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/pull/`,
        { data: {} },
      );
      expect(pullGone.status).toBe(410);
      expect(pullGone.body).toMatchObject({
        status: 'removed',
        category: MODERATION_CATEGORY.SECURITY_ISSUE,
      });
      expect(JSON.stringify(pullGone.body)).not.toContain(privateNoteCanary);

      const forkGone = await actor.api.request<{ status: string; category: string }>(
        'post',
        `${HUB_ENVIRONMENTS_API_PREFIX}${publisherHandle}/${entryName}/fork/`,
        {
          data: {},
          headers: { 'Idempotency-Key': `b13-fork-removed-${runSuffix}` },
        },
      );
      expect(forkGone.status).toBe(410);
      expect(forkGone.body).toMatchObject({
        status: 'removed',
        category: MODERATION_CATEGORY.SECURITY_ISSUE,
      });
      expect(JSON.stringify(forkGone.body)).not.toContain(privateNoteCanary);

      // Re-uploading the exact same archive bytes must be refused at S10 (public and private).
      for (const visibility of ['public', 'private'] as const) {
        const reupload = await authorRequestContext.post(SUBMISSION_API_PREFIX, {
          headers: authorUploadHeaders,
          multipart: {
            visibility,
            file: {
              name: `${entryName}.tar.gz`,
              mimeType: 'application/gzip',
              buffer: archiveBytes,
            },
          },
        });
        expect(reupload.status()).toBe(422);
        const reuploadText = await reupload.text();
        expect(reuploadText).not.toContain(privateNoteCanary);
        const reuploadBody = JSON.parse(reuploadText) as { code?: string; check?: string };
        expect(reuploadBody).toMatchObject({
          code: 'package_blocked',
          check: 'S10',
        });
      }

      // Storage lane: assert entry status, AuditEvent, and all BlockedDigest rows in Postgres.
      const [entryDbRow] = await probe.pg<{ status: string }>(
        'SELECT status FROM simulate_env_hub_entry WHERE id = $1 AND deleted = false',
        [entryId],
      );
      expect(entryDbRow).toEqual({ status: 'removed' });

      const auditEvents = await probe.pg<{
        action: string;
        target_type: string;
        target_id: string;
        actor_id: string | null;
        data: { ref?: string; category?: string; blocked_digests?: string[] };
      }>(
        `SELECT action, target_type, target_id, actor_id::text AS actor_id, data
           FROM omega_hub_audit_event
          WHERE target_type = $1 AND target_id = $2
          ORDER BY at ASC, id ASC`,
        [AUDIT_TARGET.ENTRY, entryId],
      );
      expect(auditEvents).toContainEqual(
        expect.objectContaining({
          action: AUDIT_ACTION.ENTRY_REMOVED,
          target_type: AUDIT_TARGET.ENTRY,
          target_id: entryId,
          actor_id: maintainerGrant.userId,
          data: expect.objectContaining({
            ref: `@${publisherHandle}/${entryName}`,
            category: MODERATION_CATEGORY.SECURITY_ISSUE,
            blocked_digests: expect.arrayContaining([
              packageDigest,
              archiveSha256,
              envDigest,
              fullSuiteDigest,
              publicSuiteDigest,
            ]),
          }),
        }),
      );

      const blockedRows = await probe.pg<{
        digest: string | null;
        bundle_sha256: string | null;
        category: string;
        note: string;
        added_by_id: string | null;
        lifted_at: string | null;
      }>(
        `SELECT digest,
                bundle_sha256,
                category,
                note,
                added_by_id::text AS added_by_id,
                lifted_at::text AS lifted_at
           FROM omega_hub_blocked_digest
          WHERE lifted_at IS NULL
            AND (
              digest IN ($1, $2, $3, $4)
              OR bundle_sha256 = $5
            )`,
        [packageDigest, envDigest, fullSuiteDigest, publicSuiteDigest, archiveSha256Hex],
      );

      expect(blockedRows).toContainEqual({
        digest: packageDigest,
        bundle_sha256: archiveSha256Hex,
        category: MODERATION_CATEGORY.SECURITY_ISSUE,
        note: privateNoteCanary,
        added_by_id: maintainerGrant.userId,
        lifted_at: null,
      });
      for (const releaseDigest of [envDigest, fullSuiteDigest, publicSuiteDigest]) {
        expect(blockedRows).toContainEqual({
          digest: releaseDigest,
          bundle_sha256: null,
          category: MODERATION_CATEGORY.SECURITY_ISSUE,
          note: privateNoteCanary,
          added_by_id: maintainerGrant.userId,
          lifted_at: null,
        });
      }

      const blocklistAuditCount = await probe.pg<{ total: string }>(
        `SELECT count(*)::text AS total
           FROM omega_hub_audit_event
          WHERE action = $1
            AND actor_id = $2
            AND (
              data->>'digest' IN ($3, $4, $5, $6)
              OR data->>'bundleSha256' = $7
            )`,
        [
          AUDIT_ACTION.BLOCKLIST_ADDED,
          maintainerGrant.userId,
          packageDigest,
          envDigest,
          fullSuiteDigest,
          publicSuiteDigest,
          archiveSha256Hex,
        ],
      );
      expect(Number(blocklistAuditCount[0]?.total)).toBeGreaterThanOrEqual(4);
    } finally {
      if (maintainerGrant) {
        await revokeMaintainerAccess(probe, maintainerGrant.userId, maintainerGrant.permissionId);
      }
      await anonClient.dispose();
      await authorRequestContext.dispose();
    }
  },
);
