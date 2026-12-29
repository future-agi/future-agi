import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { authInitScript } from '../../lib/auth';
import { provisionActor } from '../../lib/provisioning';

// routes/paths.js gateway.monitoring; AlertsSection's Channels tab.
const CHANNELS_ROUTE = '/dashboard/gateway/monitoring/channels';
// agentcc/urls.py: AgentccOrgConfigViewSet and AgentccGatewayViewSet actions.
const CONFIGS = '/agentcc/org-configs/';
const UPDATE_CHANNEL = '/agentcc/gateways/default/update-alert-channel/';
const TEST_CHANNEL = '/agentcc/gateways/default/test-alert-channel/';
// The stack's generated gateway admin token (bin/e2e), as in GW-E2E-002.
const ADMIN_TOKEN = E2E.gatewayAdminToken;
const UI_READY = 60_000;

type Channel = { name: string; type: string };
type Rule = { name: string; channels: string[] };
type Alerting = { channels: Channel[]; rules: Rule[] };
type Envelope = { result: { id: string; alerting: Alerting } };
type GatewayConfigs = { data: Record<string, { alerting?: Alerting }> };
type TestResult = { result: { delivered: boolean; status_code: number; refused: boolean; error: string } };

test('GW-E2E-034: a gateway admin edits a notification channel in place and sends it a test notification', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-034',
    area: 'gateway',
    userGoal: 'A gateway admin can change a notification channel without deleting it and re-linking its rules, and can check that it delivers',
    steps: [
      'seed an organization config with a log channel and a rule that notifies it',
      "open Gateway Monitoring > Channels and choose Edit in the channel's Actions menu",
      'rename the channel and save',
      "choose Send test in the renamed channel's Actions menu",
      'ask for a test of a channel that does not exist through the API',
    ],
    backendChecks: [
      'the active organization config holds the renamed channel and the rule notifies it by its new name',
      'the gateway receives the renamed channel and the rule that names it',
      'the gateway delivers the sample alert through the saved channel and reports it delivered',
      'a test of an unknown channel is refused with the channel name and sends nothing',
    ],
    browserChecks: [
      'the edit dialog says how many rules notify the channel',
      'the Channels tab lists the channel under its new name after the save',
      'the test result says the notification was sent and the gateway wrote it to its log',
    ],
  }),
}, async ({ browser }, testInfo) => {
  test.setTimeout(300_000);
  // An organization of this test's own, so its alerting config is not shared.
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `gw-channel-${testInfo.workerIndex}`);
  const context = await browser.newContext({ baseURL: E2E.appUrl });
  await context.addInitScript(authInitScript, {
    access: actor.tokens.access,
    refresh: actor.tokens.refresh,
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  const page = await context.newPage();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const original = `e2e-log-${suffix}`;
  const renamed = `e2e-oncall-${suffix}`;
  const rule = `e2e-rule-${suffix}`;
  // A log channel delivers inside the gateway, so the flow reaches no outside
  // address. Bodies pinned from AgentccOrgConfigWriteSerializer.
  const seed = await actor.api.post<Envelope>(CONFIGS, {
    alerting: {
      enabled: true,
      channels: [{ name: original, type: 'log' }],
      rules: [{ name: rule, metric: 'error_count', condition: '>=', threshold: 1000, window: '5m', channels: [original] }],
    },
    change_description: original,
  });
  await testInfo.attach('seeded-ids', {
    body: JSON.stringify({ organization: actor.organizationId, config: seed.result.id, original, renamed, rule }),
    contentType: 'application/json',
  });
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  const pushedAlerting = async () => {
    const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
    expect(res.status()).toBe(200);
    return ((await res.json()) as GatewayConfigs).data[actor.organizationId]?.alerting;
  };
  try {
    await expect.poll(async () => (await pushedAlerting())?.channels.map(c => c.name), POLL.ASYNC_JOB).toEqual([original]);

    // AlertsSection.jsx CardActions: each row has one menu button, named after the
    // channel, and the menu holds Edit, Send test and Delete.
    const actions = (channel: string) => page.getByRole('button', { name: `Actions for ${channel}`, exact: true });
    const choose = async (channel: string, action: string) => {
      await actions(channel).click({ timeout: UI_READY });
      await page.getByRole('menu').getByRole('menuitem', { name: action, exact: true }).click();
    };

    await page.goto(CHANNELS_ROUTE);
    await choose(original, 'Edit');
    const dialog = page.getByRole('dialog', { name: `Edit channel ${original}`, exact: true });
    await expect(dialog.getByText('1 rule notifies this channel.', { exact: false })).toBeVisible();
    const name = dialog.getByLabel(/Channel name/);
    await name.fill(renamed);
    const saved = page.waitForResponse(res => res.url().endsWith(UPDATE_CHANNEL) && res.request().method() === 'POST', { timeout: UI_READY });
    await dialog.getByRole('button', { name: 'Save changes' }).click();
    expect((await saved).status()).toBe(200);
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(actions(renamed)).toBeVisible({ timeout: UI_READY });
    await expect(actions(original)).toHaveCount(0);

    const active = await actor.api.get<Envelope>(`${CONFIGS}active/`);
    expect(active.result.alerting.channels.map(c => c.name)).toEqual([renamed]);
    expect(active.result.alerting.rules.find(r => r.name === rule)?.channels).toEqual([renamed]);
    await expect.poll(async () => {
      const pushed = await pushedAlerting();
      return { channels: pushed?.channels.map(c => c.name), notifies: pushed?.rules.find(r => r.name === rule)?.channels };
    }, POLL.ASYNC_JOB).toEqual({ channels: [renamed], notifies: [renamed] });

    const tested = page.waitForResponse(res => res.url().endsWith(TEST_CHANNEL) && res.request().method() === 'POST', { timeout: UI_READY });
    await choose(renamed, 'Send test');
    const testResponse = await tested;
    expect(testResponse.status()).toBe(200);
    const body = (await testResponse.json()) as TestResult;
    expect(body.result).toMatchObject({ delivered: true, status_code: 0, refused: false });
    await expect(page.getByTestId('gateway-channel-test-result')).toContainText(
      `Test notification sent to "${renamed}". The gateway wrote it to its log.`,
    );

    const missing = await actor.api.request<{ result: string }>('post', TEST_CHANNEL, { data: { name: original } });
    expect(missing.status, JSON.stringify(missing.body)).toBe(400);
    expect(JSON.stringify(missing.body)).toContain(`no channel named '${original}'`);
  } finally {
    await gateway.dispose();
    await context.close();
    await accounts.dispose();
  }
});
