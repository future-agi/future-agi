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
        'turn the low-balance email off, set an own level, and go back to the default level',
        'verify /agentcc/managed-credits/auto-reload/trigger/ refuses a trigger request that has no intent_id with HTTP 400',
      ],
      backendChecks: [
        'GET /agentcc/managed-credits/?unexpected=1 returns HTTP 400 invalid_query',
        'GET /agentcc/managed-credits/, /settings/, and /entries/ answer cleanly for the authenticated organization owner',
        'PUT /agentcc/managed-credits/settings/ stores the off, own-level and default choices, a later GET returns them, and off together with a level returns HTTP 400',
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

    await test.step('save and read back the three low-balance email choices', async () => {
      const autoReload = { enabled: false, threshold_usd: null, amount_usd: null };
      const save = (alert: Record<string, unknown>) =>
        actor.api.request('put', SETTINGS_PATH, { data: { ...alert, auto_reload: autoReload } });

      for (const [sent, level, enabled] of [
        [{ low_balance_threshold_usd: null, low_balance_alert_enabled: false }, null, false],
        [{ low_balance_threshold_usd: 7.5 }, 7.5, true],
        [{ low_balance_threshold_usd: null, low_balance_alert_enabled: true }, null, true],
      ] as const) {
        expect((await save(sent)).status).toBe(200);
        const read = await actor.api.request('get', SETTINGS_PATH);
        expect(read.status).toBe(200);
        expect((read.body as { result: unknown }).result).toMatchObject({
          low_balance_threshold_usd: level,
          low_balance_alert_enabled: enabled,
        });
      }

      const both = await save({ low_balance_threshold_usd: 7.5, low_balance_alert_enabled: false });
      expect(both.status).toBe(400);
    });

    await test.step('refuse an auto-reload trigger request without an intent_id', async () => {
      const trigger = await actor.api.request('post', TRIGGER_PATH, {
        data: { organization_id: actor.organizationId },
      });
      expect(trigger.status).toBe(400);
    });
  },
);
