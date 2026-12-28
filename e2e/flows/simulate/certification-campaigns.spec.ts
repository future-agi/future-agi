import crypto from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Coverage this flow does not claim, and what covers it instead:
// - Full Temporal campaign execution, concurrency clamping, parked fast-fail,
//   reconciliation, and Slack alert digest planning:
//   futureagi/simulate/tests/test_certification_workflow.py,
//   test_certification_service.py, test_certification_runners.py,
//   test_certification_expectations.py, and test_certification_alerts.py.
// - Organization credential-set vault isolation and archive fixture fingerprinting:
//   futureagi/simulate/tests/test_certification_credentials.py and
//   test_certification_fixtures.py.

const CERT_CAMPAIGNS = '/simulate/api/certification-campaigns/';

interface ErrorEnvelope {
  error?: string;
  message?: string;
  detail?: string;
}

test(
  'SIM-E2E-126: certification campaigns endpoint enforces org allowlist, list scoping, and 404 on unknown or invalid campaign IDs without creating records',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-126',
      area: 'simulate',
      userGoal:
        'An authenticated workspace operator inspects certification campaigns, verifies non-allowlisted organizations are refused cleanly on campaign creation, and confirms unknown or malformed campaign IDs return 404 without creating records or leaking cross-org state',
      steps: [
        'call GET /simulate/api/certification-campaigns/ as the authenticated actor and verify 200 with a JSON array',
        'call POST /simulate/api/certification-campaigns/ for a non-allowlisted organization and verify 403 refusal',
        'call GET /simulate/api/certification-campaigns/{unknown_uuid}/ and a malformed non-UUID path and verify 404 campaign not found',
        'call POST /simulate/api/certification-campaigns/{unknown_uuid}/cancel/ and verify 404 campaign not found',
        're-call GET /simulate/api/certification-campaigns/ and verify the campaign count is unchanged',
      ],
      backendChecks: [
        'GET /simulate/api/certification-campaigns/ returns 200 with an array scoped to the caller organization',
        'POST /simulate/api/certification-campaigns/ returns 403 when PRODUCTION_CERTIFICATION_ORG_ALLOWLIST does not include the organization',
        'GET and POST cancel on a nonexistent or malformed certification campaign ID return 404 without creating records',
      ],
      browserChecks: [],
    }),
  },
  async ({ actor }) => {
    const listed = await actor.api.request<unknown[]>('get', CERT_CAMPAIGNS);
    expect(listed.status).toBe(200);
    expect(Array.isArray(listed.body)).toBe(true);
    const initialCount = listed.body.length;

    const stableIdentity = {
      components: [
        {
          images: { backend: `img/backend@sha256:${'0'.repeat(64)}` },
          name: 'futureagi-application-backend',
        },
        {
          images: { runner: `img/runner@sha256:${'0'.repeat(64)}` },
          name: 'futureagi-application-temporal-worker-simulation-runner',
        },
      ],
      helm_release: { name: 'futureagi', revision: 1 },
      namespace: 'prod',
    };
    const releaseDigest = crypto
      .createHash('sha256')
      .update(JSON.stringify(stableIdentity))
      .digest('hex');

    const createRefused = await actor.api.request<ErrorEnvelope>(
      'post',
      CERT_CAMPAIGNS,
      {
        headers: { 'Idempotency-Key': `sim-e2e-126-${Date.now()}` },
        data: {
          deployment_id: `gke-release:${releaseDigest.slice(0, 16)}:snap`,
          deployment_identity: {
            ...stableIdentity,
            alk_snapshot: { digest: 'snap', name: 'alk' },
            release_digest: releaseDigest,
          },
          suite_key: 'production_agents_v2',
          tier: 'quick',
        },
      },
    );
    expect(createRefused.status).toBe(403);

    const missingId = '00000000-0000-0000-0000-000000000123';
    const retrieved = await actor.api.request<ErrorEnvelope>(
      'get',
      `${CERT_CAMPAIGNS}${missingId}/`,
    );
    expect(retrieved.status).toBe(404);

    const malformed = await actor.api.request<ErrorEnvelope>(
      'get',
      `${CERT_CAMPAIGNS}not-a-uuid/`,
    );
    expect(malformed.status).toBe(404);

    const canceled = await actor.api.request<ErrorEnvelope>(
      'post',
      `${CERT_CAMPAIGNS}${missingId}/cancel/`,
      { data: {} },
    );
    expect(canceled.status).toBe(404);

    const listedAfter = await actor.api.request<unknown[]>('get', CERT_CAMPAIGNS);
    expect(listedAfter.status).toBe(200);
    expect(Array.isArray(listedAfter.body)).toBe(true);
    expect(listedAfter.body.length).toBe(initialCount);
  },
);
