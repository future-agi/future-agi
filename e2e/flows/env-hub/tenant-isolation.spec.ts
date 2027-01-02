import { createHash, randomUUID } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { test, expect } from '../../lib/fixtures';
import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';

// Pinned from futureagi/simulate/urls.py, futureagi/simulate/views/env_hub.py,
// and futureagi/simulate/views/harness_release.py.
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const ENVIRONMENTS_API_PREFIX = '/simulate/api/hub/environments/';
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';

const MODERATION_ACTION = {
  UNLIST: 'unlist',
  YANK: 'yank',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const LICENSE_SPDX = 'Apache-2.0';
const LICENSE_NOTICE = 'Copyright Org A. Licensed under Apache-2.0.';

interface CatalogueItemPayload {
  entry_key: string;
  name: string;
  source_kind: string;
  hub_ref: string | null;
  release: { digest?: string } | null;
}

interface CataloguePayload {
  results: CatalogueItemPayload[];
  features: {
    private_registry: boolean;
    community_hub: boolean;
  };
}

interface SubmissionStatusPayload {
  id: string;
  ref: string;
  certification_status: string;
  features: {
    private_registry: boolean;
    community_hub: boolean;
  };
}

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

const DEFAULT_STACK_PROFILE = 'distributed';
const DEFAULT_STACK_ENV_FILE = 'e2e.env';
const STACK_PROFILE_NAME_PATTERN = /^[a-z0-9-]+$/;
const TRUTHY_SWITCH_VALUES = new Set(['1', 'true', 'yes', 'on']);

function resolveStackEnvFileUrl(): URL {
  const stackProfile = process.env.E2E_STACK?.trim() || DEFAULT_STACK_PROFILE;
  if (stackProfile !== DEFAULT_STACK_PROFILE && STACK_PROFILE_NAME_PATTERN.test(stackProfile)) {
    const profileEnvUrl = new URL(`../../stack/${stackProfile}-e2e.env`, import.meta.url);
    if (existsSync(profileEnvUrl)) {
      return profileEnvUrl;
    }
  }
  return new URL(`../../stack/${DEFAULT_STACK_ENV_FILE}`, import.meta.url);
}

function readStackEnvSwitch(variableName: string, defaultValue: boolean): boolean {
  let rawValue = process.env[variableName]?.trim();
  if (!rawValue) {
    const envFileUrl = resolveStackEnvFileUrl();
    if (existsSync(envFileUrl)) {
      const prefix = `${variableName}=`;
      for (const line of readFileSync(envFileUrl, 'utf8').split(/\r?\n/)) {
        const trimmedLine = line.trim();
        if (!trimmedLine || trimmedLine.startsWith('#')) {
          continue;
        }
        if (trimmedLine.startsWith(prefix)) {
          rawValue = trimmedLine.slice(prefix.length).trim().replace(/^(['"])(.*)\1$/, '$2');
        }
      }
    }
  }
  if (!rawValue) {
    return defaultValue;
  }
  return TRUTHY_SWITCH_VALUES.has(rawValue.toLowerCase());
}

async function ensureOrganizationPublisher(
  probe: StateProbe,
  organizationId: string,
  fallbackHandle: string,
  displayName: string,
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
       $4, 'Private organization publisher for tenant isolation E2E.',
       'https://futureagi.com', '', '', 'community', '', ''
     )`,
    [publisherId, fallbackHandle, organizationId, displayName],
  );
  return { id: publisherId, handle: fallbackHandle };
}

test(
  'HUB-E2E-005: Tenant isolation returns identical 404 for another organization private Hub entry across all R2 endpoints and hides it from catalogue',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-005',
      area: 'env-hub',
      userGoal:
        'Organization B calls every R2 private Environment Hub endpoint against Organization A private resources and receives the exact same 404 status and body as for nonexistent resources, with zero cross-org leakage in the catalogue and Organization A Postgres rows untouched',
      steps: [
        'provision Organization B alongside worker Organization A and seed organization publishers for both',
        'seed Organization A private certified entry/version with org-owned releases, a pending submission, and a quarantined private entry in Postgres',
        'confirm Organization A itself reads its submission status and sees its private entry in the Organization catalogue',
        'call submissions, pull, fork, moderate (unlist and yank), and catalogue endpoints as Organization B against Organization A resources and against random nonexistent targets',
        'verify identical 404 status and response body across every R2 endpoint, empty Organization catalogue for Organization B, and untouched Organization A rows in Postgres',
      ],
      backendChecks: [
        'Organization A receives 200 on its own submission status endpoints and sees its private entry in GET /simulate/api/harness-releases/catalogue/?source=organization with features.private_registry=true',
        'Organization B receives identical 404 status and JSON body for Organization A private resources and random nonexistent targets on GET submissions, POST pull (listed and quarantined), POST fork, and POST moderate (unlist and yank)',
        'GET /simulate/api/harness-releases/catalogue/?source=organization and unfiltered catalogue for Organization B contain zero Organization A private entries or digests',
        'Postgres simulate_env_hub_entry, simulate_env_hub_version, and release rows for Organization A remain listed, certified, unyanked, and scoped to owner_org_id=orgA.id, with zero rows created for Organization B',
      ],
    }),
  },
  async ({ actor: orgA, probe }, testInfo) => {
    test.setTimeout(120_000);

    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`.slice(0, 12);
    const orgBRequestContext = await newBackendRequest({ baseURL: E2E.apiUrl });

    try {
      const orgB = await provisionActor(orgBRequestContext, `b9-orgb-${runSuffix}`);

      const publisherA = await ensureOrganizationPublisher(
        probe,
        orgA.organizationId,
        `e2e-orga-${runSuffix}`,
        'Tenant Alpha Org',
      );
      const publisherB = await ensureOrganizationPublisher(
        probe,
        orgB.organizationId,
        `e2e-orgb-${runSuffix}`,
        'Tenant Beta Org',
      );

      const entryName = `secret-env-${runSuffix}`;
      const entryTitle = `Tenant Alpha Secret World ${runSuffix}`;
      const releaseName = `secret_env_${runSuffix.replace(/-/g, '_')}`;
      const envReleaseId = randomUUID();
      const fullSuiteReleaseId = randomUUID();
      const publicSuiteReleaseId = randomUUID();
      const entryId = randomUUID();
      const certifiedVersionId = randomUUID();
      const envDigest = sha256Digest(`b9-env-${runSuffix}`);
      const fullSuiteDigest = sha256Digest(`b9-suite-${runSuffix}`);
      const publicSuiteDigest = sha256Digest(`b9-pub-suite-${runSuffix}`);
      const packageDigest = sha256Digest(`b9-pkg-${runSuffix}`);
      const archiveSha256 = sha256Digest(`b9-arc-${runSuffix}`);

      const pendingEntryId = randomUUID();
      const pendingVersionId = randomUUID();
      const pendingEntryName = `secret-sub-${runSuffix}`;

      const quarantinedEntryId = randomUUID();
      const quarantinedVersionId = randomUUID();
      const quarantinedEntryName = `secret-quar-${runSuffix}`;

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
          orgA.organizationId,
          orgA.workspaceId,
          envDigest,
          releaseName,
          `harness-releases/${orgA.organizationId}/environment/${envDigest}.tar.gz`,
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
                summary: 'Private environment owned strictly by Tenant Alpha.',
                split_counts: { train: 10, test: 5 },
              },
            },
          }),
          JSON.stringify([
            { name: 'lookup_secret', description: 'Lookup internal record', mutates_state: false },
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
          orgA.organizationId,
          orgA.workspaceId,
          fullSuiteDigest,
          `${releaseName}_base`,
          envReleaseId,
          `harness-releases/${orgA.organizationId}/suite/${fullSuiteDigest}.tar.gz`,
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
          orgA.organizationId,
          orgA.workspaceId,
          publicSuiteDigest,
          `${releaseName}_public`,
          envReleaseId,
          `harness-releases/${orgA.organizationId}/suite/${publicSuiteDigest}.tar.gz`,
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
           $1, NOW(), NOW(), false, $2, $3, 'private',
           $4, $5, $6, 'Private environment owned strictly by Tenant Alpha.', 'listed'
         )`,
        [entryId, publisherA.id, entryName, orgA.organizationId, orgA.workspaceId, entryTitle],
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
           'logistics', '["text","tools"]'::jsonb, 15, '{"train":10,"test":5}'::jsonb,
           'certified', NOW(), 'withheld', '["tests/held/**"]'::jsonb, '{"tasks":[]}'::jsonb,
           $9, $10, $11,
           $12, $13, '', NOW(), ''
         )`,
        [
          certifiedVersionId,
          entryId,
          VERSION_NUMBER,
          VERSION_SEMVER_KEY,
          packageDigest,
          archiveSha256,
          LICENSE_SPDX,
          LICENSE_NOTICE,
          envReleaseId,
          fullSuiteReleaseId,
          publicSuiteReleaseId,
          envDigest,
          fullSuiteDigest,
        ],
      );
      await probe.pg(
        'UPDATE simulate_env_hub_entry SET latest_version_id = $1, updated_at = NOW() WHERE id = $2',
        [certifiedVersionId, entryId],
      );

      // Pending private submission owned by Org A.
      await probe.pg(
        `INSERT INTO simulate_env_hub_entry (
           id, created_at, updated_at, deleted, publisher_id, name, visibility,
           owner_org_id, owner_workspace_id, title, summary, status
         ) VALUES (
           $1, NOW(), NOW(), false, $2, $3, 'private',
           $4, $5, 'Tenant Alpha Pending Submission', 'Pending private submission.', 'listed'
         )`,
        [pendingEntryId, publisherA.id, pendingEntryName, orgA.organizationId, orgA.workspaceId],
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
           'logistics', '["text"]'::jsonb, 5, '{"train":5}'::jsonb,
           'pending', NULL, 'withheld', '[]'::jsonb, '{"tasks":[]}'::jsonb,
           NULL, NULL, NULL,
           '', '', '', NULL, ''
         )`,
        [
          pendingVersionId,
          pendingEntryId,
          VERSION_NUMBER,
          VERSION_SEMVER_KEY,
          sha256Digest(`b9-pending-pkg-${runSuffix}`),
          sha256Digest(`b9-pending-arc-${runSuffix}`),
          LICENSE_SPDX,
          LICENSE_NOTICE,
        ],
      );

      // Quarantined private entry owned by Org A (Org B must still receive 404, never 410).
      await probe.pg(
        `INSERT INTO simulate_env_hub_entry (
           id, created_at, updated_at, deleted, publisher_id, name, visibility,
           owner_org_id, owner_workspace_id, title, summary, status
         ) VALUES (
           $1, NOW(), NOW(), false, $2, $3, 'private',
           $4, $5, 'Tenant Alpha Quarantined Env', 'Quarantined private entry.', 'quarantined'
         )`,
        [
          quarantinedEntryId,
          publisherA.id,
          quarantinedEntryName,
          orgA.organizationId,
          orgA.workspaceId,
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
           'logistics', '["text"]'::jsonb, 5, '{"train":5}'::jsonb,
           'none', NULL, 'withheld', '[]'::jsonb, '{"tasks":[]}'::jsonb,
           NULL, NULL, NULL,
           '', '', '', NULL, ''
         )`,
        [
          quarantinedVersionId,
          quarantinedEntryId,
          VERSION_NUMBER,
          VERSION_SEMVER_KEY,
          sha256Digest(`b9-quar-pkg-${runSuffix}`),
          sha256Digest(`b9-quar-arc-${runSuffix}`),
          LICENSE_SPDX,
          LICENSE_NOTICE,
        ],
      );

      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({
          orgA: {
            organizationId: orgA.organizationId,
            workspaceId: orgA.workspaceId,
            publisher: publisherA,
            entryId,
            certifiedVersionId,
            pendingVersionId,
            quarantinedEntryId,
            envReleaseId,
            fullSuiteReleaseId,
            publicSuiteReleaseId,
          },
          orgB: {
            organizationId: orgB.organizationId,
            workspaceId: orgB.workspaceId,
            publisher: publisherB,
          },
        }),
      });

      // Positive control: Org A itself sees its own submissions and private catalogue entry.
      const orgASubmission = await orgA.api.request<SubmissionStatusPayload>(
        'get',
        `${SUBMISSION_API_PREFIX}${certifiedVersionId}/`,
      );
      expect(orgASubmission.status).toBe(200);
      const expectedCommunityHubEnabled = readStackEnvSwitch('ENV_HUB_PUBLIC_PUBLISH', false);
      expect(orgASubmission.body).toMatchObject({
        id: certifiedVersionId,
        ref: `@${publisherA.handle}/${entryName}`,
        certification_status: 'certified',
        features: { private_registry: true, community_hub: expectedCommunityHubEnabled },
      });

      const orgAPending = await orgA.api.request<SubmissionStatusPayload>(
        'get',
        `${SUBMISSION_API_PREFIX}${pendingVersionId}/`,
      );
      expect(orgAPending.status).toBe(200);
      expect(orgAPending.body.certification_status).toBe('pending');

      const orgACatalogue = await orgA.api.request<CataloguePayload>('get', CATALOGUE_API, {
        params: { source: 'organization' },
      });
      expect(orgACatalogue.status).toBe(200);
      expect(orgACatalogue.body.features.private_registry).toBe(true);
      expect(orgACatalogue.body.results.map((item) => item.hub_ref)).toContain(
        `@${publisherA.handle}/${entryName}`,
      );

      // Isolation checks: Org B vs random nonexistent targets across every R2 endpoint.
      const missingUuid = randomUUID();
      const missingHandle = `nonexistent-${runSuffix}`;
      const missingName = `missing-${runSuffix}`;

      // 1. GET /simulate/api/hub/submissions/{id}/
      const subMissing = await orgB.api.request('get', `${SUBMISSION_API_PREFIX}${missingUuid}/`);
      const subCrossCertified = await orgB.api.request(
        'get',
        `${SUBMISSION_API_PREFIX}${certifiedVersionId}/`,
      );
      const subCrossPending = await orgB.api.request(
        'get',
        `${SUBMISSION_API_PREFIX}${pendingVersionId}/`,
      );
      expect(subMissing.status).toBe(404);
      expect(subCrossCertified.status).toBe(404);
      expect(subCrossPending.status).toBe(404);
      expect(subCrossCertified.body).toEqual(subMissing.body);
      expect(subCrossPending.body).toEqual(subMissing.body);

      // 2. POST /simulate/api/hub/environments/{handle}/{name}/pull/ (listed and quarantined)
      const pullMissing = await orgB.api.request(
        'post',
        `${ENVIRONMENTS_API_PREFIX}${missingHandle}/${missingName}/pull/`,
        { data: {} },
      );
      const pullCrossListed = await orgB.api.request(
        'post',
        `${ENVIRONMENTS_API_PREFIX}${publisherA.handle}/${entryName}/pull/`,
        { data: {} },
      );
      const pullCrossQuarantined = await orgB.api.request(
        'post',
        `${ENVIRONMENTS_API_PREFIX}${publisherA.handle}/${quarantinedEntryName}/pull/`,
        { data: {} },
      );
      expect(pullMissing.status).toBe(404);
      expect(pullCrossListed.status).toBe(404);
      expect(pullCrossQuarantined.status).toBe(404);
      expect(pullCrossListed.body).toEqual(pullMissing.body);
      expect(pullCrossQuarantined.body).toEqual(pullMissing.body);

      // 3. POST /simulate/api/hub/environments/{handle}/{name}/fork/ (with Idempotency-Key)
      const forkMissing = await orgB.api.request(
        'post',
        `${ENVIRONMENTS_API_PREFIX}${missingHandle}/${missingName}/fork/`,
        {
          data: {},
          headers: { 'Idempotency-Key': `b9-fork-missing-${runSuffix}` },
        },
      );
      const forkCross = await orgB.api.request(
        'post',
        `${ENVIRONMENTS_API_PREFIX}${publisherA.handle}/${entryName}/fork/`,
        {
          data: {},
          headers: { 'Idempotency-Key': `b9-fork-cross-${runSuffix}` },
        },
      );
      expect(forkMissing.status).toBe(404);
      expect(forkCross.status).toBe(404);
      expect(forkCross.body).toEqual(forkMissing.body);

      // 4. POST /simulate/api/hub/environments/{handle}/{name}/moderate/ (unlist and yank)
      const moderationPayloads = [
        { action: MODERATION_ACTION.UNLIST, reason: 'cross-org unlist attempt' },
        {
          action: MODERATION_ACTION.YANK,
          version: VERSION_NUMBER,
          reason: 'cross-org yank attempt',
        },
      ];
      for (const payload of moderationPayloads) {
        const modMissing = await orgB.api.request(
          'post',
          `${ENVIRONMENTS_API_PREFIX}${missingHandle}/${missingName}/moderate/`,
          { data: payload },
        );
        const modCross = await orgB.api.request(
          'post',
          `${ENVIRONMENTS_API_PREFIX}${publisherA.handle}/${entryName}/moderate/`,
          { data: payload },
        );
        expect(modMissing.status).toBe(404);
        expect(modCross.status).toBe(404);
        expect(modCross.body).toEqual(modMissing.body);
      }

      // 5. GET /simulate/api/harness-releases/catalogue/?source=organization and unfiltered
      const orgBCatalogueOrg = await orgB.api.request<CataloguePayload>('get', CATALOGUE_API, {
        params: { source: 'organization' },
      });
      expect(orgBCatalogueOrg.status).toBe(200);
      expect(orgBCatalogueOrg.body.features.private_registry).toBe(true);
      expect(orgBCatalogueOrg.body.results).toEqual([]);

      const orgBCatalogueAll = await orgB.api.request<CataloguePayload>('get', CATALOGUE_API);
      expect(orgBCatalogueAll.status).toBe(200);
      expect(orgBCatalogueAll.body.features.private_registry).toBe(true);
      const leakedEntries = orgBCatalogueAll.body.results.filter(
        (item) =>
          item.hub_ref === `@${publisherA.handle}/${entryName}` ||
          item.name === entryTitle ||
          item.release?.digest === envDigest,
      );
      expect(leakedEntries).toEqual([]);

      // Storage lane: Org A rows remain intact with owner_org_id=orgA.id; Org B has zero entries/releases.
      const orgARows = await probe.pg<{
        entry_id: string;
        visibility: string;
        status: string;
        owner_org_id: string | null;
        version_id: string;
        certification_status: string;
        environment_digest: string;
        suite_digest: string;
        yanked_at: string | null;
        env_release_org_id: string | null;
        suite_release_org_id: string | null;
      }>(
        `SELECT e.id::text AS entry_id,
                e.visibility,
                e.status,
                e.owner_org_id::text AS owner_org_id,
                v.id::text AS version_id,
                v.certification_status,
                v.environment_digest,
                v.suite_digest,
                v.yanked_at::text AS yanked_at,
                er.organization_id::text AS env_release_org_id,
                sr.organization_id::text AS suite_release_org_id
           FROM simulate_env_hub_entry e
           JOIN simulate_env_hub_version v ON v.id = e.latest_version_id
           JOIN simulate_harness_environment_release er ON er.id = v.environment_release_id
           JOIN simulate_harness_suite_release sr ON sr.id = v.suite_release_id
          WHERE e.id = $1 AND e.deleted = false AND v.deleted = false`,
        [entryId],
      );
      expect(orgARows).toHaveLength(1);
      expect(orgARows[0]).toMatchObject({
        entry_id: entryId,
        visibility: 'private',
        status: 'listed',
        owner_org_id: orgA.organizationId,
        version_id: certifiedVersionId,
        certification_status: 'certified',
        environment_digest: envDigest,
        suite_digest: fullSuiteDigest,
        yanked_at: null,
        env_release_org_id: orgA.organizationId,
        suite_release_org_id: orgA.organizationId,
      });

      const orgBEntries = await probe.pg<{ total: string }>(
        'SELECT count(*)::text AS total FROM simulate_env_hub_entry WHERE owner_org_id = $1 AND deleted = false',
        [orgB.organizationId],
      );
      expect(orgBEntries[0]?.total).toBe('0');

      const orgBReleases = await probe.pg<{ total: string }>(
        'SELECT count(*)::text AS total FROM simulate_harness_environment_release WHERE organization_id = $1 AND deleted = false',
        [orgB.organizationId],
      );
      expect(orgBReleases[0]?.total).toBe('0');
    } finally {
      await orgBRequestContext.dispose();
    }
  },
);
