import { test, expect } from '../../lib/fixtures';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccEmailAlertViewSet.list.
const ALERTS = '/agentcc/email-alerts/';
// routes/paths.js gateway.settings; General (no tab) holds EmailAlertsCard.
const SETTINGS_ROUTE = '/dashboard/gateway/settings';
const UI_READY = 60_000;

type EmailAlert = {
  id: string;
  name: string;
  is_active: boolean;
  last_triggered_at: string | null;
  last_error: string | null;
  last_error_at: string | null;
  delivery_worker_available: boolean | null;
};

test('GW-E2E-028: Email alerts say whether a Temporal worker is there to send event emails', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-028',
    area: 'gateway',
    userGoal: 'A gateway admin can trust that an email alert will be sent on events, or sees why not',
    steps: [
      'seed an active email alert for error events through the email alert API',
      'list the email alerts',
      'open Gateway settings and find the alert under Email alerts',
    ],
    backendChecks: [
      'the list reports delivery_worker_available true, read from the pollers of the default task queue on the stack Temporal server',
      'a new alert has no last delivery error and has never been sent',
    ],
    browserChecks: [
      'the Email alerts panel lists the alert as never sent and shows no missing-worker warning',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(300_000);
  const name = `e2e-email-alert-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // Pinned from AgentccEmailAlertWriteSerializer. No provider key: nothing is
  // ever sent to a mail provider from this flow.
  const created = await actor.api.post<{ result: EmailAlert }>(ALERTS, {
    name,
    recipients: ['ops@example.com'],
    events: ['error.occurred'],
    provider: 'sendgrid',
    provider_config: {},
    cooldown_minutes: 5,
  });
  await testInfo.attach('email-alert-id', { body: created.result.id, contentType: 'text/plain' });
  expect(created.result.last_error).toBeNull();
  expect(created.result.last_error_at).toBeNull();

  // The stack's worker polls every queue; the answer is cached for 30 s, so
  // a worker still starting up is waited out rather than failed on.
  await expect.poll(async () => {
    const listed = await actor.api.get<{ result: EmailAlert[] }>(ALERTS);
    const row = listed.result.find(alert => alert.id === created.result.id);
    expect(row).toBeDefined();
    expect(row!.last_error).toBeNull();
    expect(row!.last_triggered_at).toBeNull();
    return row!.delivery_worker_available;
  }, { ...POLL.ASYNC_JOB, timeout: 120_000 }).toBe(true);

  await page.goto(SETTINGS_ROUTE);
  const panel = page.getByRole('region', { name: 'Email alerts' });
  await expect(panel.getByText(name, { exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(panel.getByText('Never sent').first()).toBeVisible();
  await expect(page.getByTestId('gateway-email-alerts-no-worker')).toHaveCount(0);
});
