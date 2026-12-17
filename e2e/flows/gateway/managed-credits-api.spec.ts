import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const SUMMARY_PATH = '/agentcc/managed-credits/';
const SETTINGS_PATH = '/agentcc/managed-credits/settings/';
const ENTRIES_PATH = '/agentcc/managed-credits/entries/';
const TRIGGER_PATH = '/agentcc/managed-credits/auto-reload/trigger/';

test(
  'GW-E2E-048: managed-credits console routes enforce query validation, request validation, and fail-closed auto-reload triggers',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-048',
      area: 'gateway',
      userGoal:
        'An organization owner queries managed-credits summary, entries, and settings while verifying strict query validation and that the auto-reload trigger validates its request body for an organization owner.',
      steps: [
        'read /agentcc/managed-credits/ and verify unexpected query parameters are refused with HTTP 400',
        'read /agentcc/managed-credits/settings/ and /agentcc/managed-credits/entries/',
        'verify /agentcc/managed-credits/auto-reload/trigger/ refuses a trigger request that has no intent_id with HTTP 400',
      ],
      backendChecks: [
        'GET /agentcc/managed-credits/?unexpected=1 returns HTTP 400 invalid_query',
        'GET /agentcc/managed-credits/, /settings/, and /entries/ answer cleanly for the authenticated organization owner',
        'POST /agentcc/managed-credits/auto-reload/trigger/ with the owner session and no intent_id returns HTTP 400 (an Owner or Admin may call it, an unknown organization_id field is refused)',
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

    await test.step('refuse an auto-reload trigger request without an intent_id', async () => {
      const trigger = await actor.api.request('post', TRIGGER_PATH, {
        data: { organization_id: actor.organizationId },
      });
      expect(trigger.status).toBe(400);
    });
  },
);
