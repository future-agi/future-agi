import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

interface CapabilityEntry {
  allowed: boolean;
  reason_code: string | null;
  oss_baseline: boolean;
}

interface CapabilitiesResponse {
  deployment_flavor: string;
  display_mode: string;
  license_state: string;
  features: Record<string, CapabilityEntry>;
}

const OSS_BASELINE = [
  'knowledge_base',
  'review_workflow',
  'trace_ingestion',
  'gateway_requests',
];

const ENTERPRISE_LOCKED = [
  'error_feed',
  'optimization',
  'falcon_ai',
  'turing_models',
  'protect',
  'instant_eval',
  'insights',
  'topics',
  'fix_my_agent',
  'audit_logs',
  'scim',
  'project_rbac',
  'custom_roles',
  'data_masking',
  'extended_retention',
  'custom_brand',
  'dedicated_support',
];

test('SET-E2E-009: Community OSS gates Enterprise features like Error Feed while keeping OSS baseline features unlocked', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-009',
    area: 'settings',
    userGoal: 'Verify OSS baseline features stay open and unlicensed Enterprise routes render the canonical upgrade gate cleanly',
    steps: [
      'fetch /api/capabilities/ for the signed-in organization',
      'verify OSS baseline capabilities are allowed',
      'open Error Feed, Chat, and Epochs routes and confirm the upgrade gate renders whenever a capability is denied',
    ],
    backendChecks: [
      'GET /api/capabilities/ reports allowed=true for OSS baseline features',
      'unlicensed self-hosted deployments report allowed=false for all oss_locked Enterprise capabilities',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(180_000);

  const caps = await actor.api.get<CapabilitiesResponse>('/api/capabilities/');
  await testInfo.attach('capabilities-snapshot', {
    contentType: 'application/json',
    body: JSON.stringify({
      deployment_flavor: caps.deployment_flavor,
      display_mode: caps.display_mode,
      license_state: caps.license_state,
    }),
  });

  await test.step('API: OSS baseline capabilities are always allowed', async () => {
    for (const id of OSS_BASELINE) {
      expect(caps.features[id]?.allowed, `${id} should be allowed`).toBe(true);
    }
  });

  if (caps.display_mode === 'oss' || caps.display_mode === 'oss_locked') {
    await test.step('API: Community OSS locks all Enterprise capabilities', async () => {
      for (const id of ENTERPRISE_LOCKED) {
        expect(caps.features[id]?.allowed, `${id} must be locked in OSS`).toBe(false);
      }
    });
  }

  // Pinned from frontend/src/components/oss-upgrade-gate/{oss-upgrade-gate.jsx,constants.js}
  // and capability-gate/__tests__/OssEnterpriseGatingParity.test.jsx:
  // non-guided features (errorFeed, falconAI) render "<name> is not available on this deployment",
  // while guided features (fixMyAgent) render config.title under LICENSE_MISSING and the same
  // unavailable heading under EE_CODE_UNAVAILABLE.
  const routes: Array<[string, string, string, string]> = [
    [
      '/dashboard/error-feed',
      'error_feed',
      'Error Feed is not available on this deployment',
      'Error Feed is not available on this deployment',
    ],
    [
      '/dashboard/falcon-ai',
      'falcon_ai',
      'Chat is not available on this deployment',
      'Chat is not available on this deployment',
    ],
    [
      '/dashboard/simulate/improvements',
      'fix_my_agent',
      'Upgrade to use Epoch',
      'Epoch is not available on this deployment',
    ],
  ];

  for (const [route, featureId, licensedGateHeading, ossImageGateHeading] of routes) {
    await test.step(`UI: ${route} matches /api/capabilities/ (${featureId})`, async () => {
      await page.goto(route, { waitUntil: 'domcontentloaded' });
      const feature = caps.features[featureId];
      const gateHeading =
        feature?.reason_code === 'EE_CODE_UNAVAILABLE'
          ? ossImageGateHeading
          : licensedGateHeading;
      if (feature?.allowed === false) {
        await ui(page.getByText(gateHeading)).toBeVisible();
      } else {
        await expect(page.getByText(licensedGateHeading)).toHaveCount(0);
        await expect(page.getByText(ossImageGateHeading)).toHaveCount(0);
      }
    });
  }
});
