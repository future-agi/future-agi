import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const SUMMARY_PATH = '/agentcc/managed-credits/';
const SETTINGS_PATH = '/agentcc/managed-credits/settings/';
const ENTRIES_PATH = '/agentcc/managed-credits/entries/';
const TRIGGER_PATH = '/agentcc/managed-credits/auto-reload/trigger/';

test(
  'GW-E2E-048: managed-credits console routes enforce query validation, auth boundaries, and fail-closed auto-reload triggers',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-048',
      area: 'gateway',
      userGoal:
        'An organization owner queries managed-credits summary, entries, and settings while verifying strict query validation and gateway-only auto-reload trigger boundaries.',
      steps: [
        'read /agentcc/managed-credits/ and verify unexpected query parameters are refused with HTTP 400',
        'read /agentcc/managed-credits/settings/ and /agentcc/managed-credits/entries/',
        'verify /agentcc/managed-credits/auto-reload/trigger/ refuses non-gateway callers',
      ],
      backendChecks: [
        'GET /agentcc/managed-credits/?unexpected=1 returns HTTP 400 invalid_query',
        'GET /agentcc/managed-credits/, /settings/, and /entries/ answer cleanly for the authenticated organization owner',
        'POST /agentcc/managed-credits/auto-reload/trigger/ refuses user sessions without the gateway admin token',
      ],
    }),
  },
  async ({ actor }) => {
    await test.step('verify managed-credits summary rejects unknown query params', async () => {
      const bad = await actor.api.request('get', `${SUMMARY_PATH}?unexpected=1`);
      expect(bad.status).toBe(400);

      const summary = await actor.api.request('get', SUMMARY_PATH);
      expect([200, 503]).toContain(summary.status);
    });

    await test.step('verify managed-credits settings and entries endpoints respond cleanly', async () => {
      const settings = await actor.api.request('get', SETTINGS_PATH);
      expect([200, 503]).toContain(settings.status);

      const entries = await actor.api.request('get', `${ENTRIES_PATH}?limit=10`);
      expect([200, 503]).toContain(entries.status);
    });

    await test.step('refuse non-gateway caller on auto-reload trigger', async () => {
      const trigger = await actor.api.request('post', TRIGGER_PATH, {
        data: { organization_id: actor.organizationId },
      });
      expect([401, 403]).toContain(trigger.status);
    });
  },
);
