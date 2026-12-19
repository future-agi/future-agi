import { test, expect } from '../../lib/fixtures';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccEmailAlertViewSet; filters from
// agentcc/services/notification_filters.py (TH-15429).
const ALERTS = '/agentcc/email-alerts/';
// routes/paths.js gateway.settings; General (no tab) holds EmailAlertsCard.
const SETTINGS_ROUTE = '/dashboard/gateway/settings';
const UI_READY = 60_000;

type Filters = {
  api_keys?: string[];
  metadata?: Record<string, string[]>;
  status_classes?: string[];
};
type EmailAlert = { id: string; name: string; filters: Filters };

test('GW-E2E-035: A gateway email alert is routed to one application and status class', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-035',
    area: 'gateway',
    userGoal: "A gateway admin sends a team's alert channel only that team's errors",
    steps: [
      'seed an email alert for error events through the email alert API, with no filters',
      'open Gateway settings, edit the alert and add filters: application checkout, status class 5xx',
      'save the alert and open it again',
    ],
    backendChecks: [
      'a new alert has an empty filter, which matches every request',
      'after the save the email alert API returns the filter, application checkout and status class 5xx',
    ],
    browserChecks: [
      'the reopened alert says it is sent only for requests matching application checkout and status 5xx',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(300_000);
  const name = `e2e-routed-alert-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // Pinned from AgentccEmailAlertWriteSerializer. No provider key: nothing is
  // ever sent to a mail provider from this flow.
  const created = await actor.api.post<{ result: EmailAlert }>(ALERTS, {
    name,
    recipients: ['checkout-oncall@example.com'],
    events: ['error.occurred'],
    provider: 'sendgrid',
    provider_config: {},
    cooldown_minutes: 5,
  });
  await testInfo.attach('email-alert-id', { body: created.result.id, contentType: 'text/plain' });
  expect(created.result.filters).toEqual({});

  await page.goto(SETTINGS_ROUTE);
  const panel = page.getByRole('region', { name: 'Email alerts' });
  await expect(panel.getByText(name, { exact: true })).toBeVisible({ timeout: UI_READY });
  await panel.getByRole('button', { name: `Edit ${name}` }).click();

  const dialog = page.getByRole('dialog');
  await dialog.getByRole('button', { name: 'Add filters' }).click();
  const application = dialog.getByLabel('Application');
  await application.fill('checkout');
  await application.press('Enter');
  await dialog.getByRole('checkbox', { name: 'Status class 5xx' }).check();
  await expect(dialog.getByTestId('notification-filters-summary')).toHaveText(
    'Only requests matching: application checkout · Status 5xx',
  );
  await dialog.getByRole('button', { name: 'Update' }).click();
  await expect(dialog).toBeHidden({ timeout: UI_READY });

  await expect.poll(async () => {
    const listed = await actor.api.get<{ result: EmailAlert[] }>(ALERTS);
    return listed.result.find(alert => alert.id === created.result.id)?.filters;
  }, POLL.ASYNC_JOB).toEqual({
    metadata: { application: ['checkout'] },
    status_classes: ['5xx'],
  });

  await panel.getByRole('button', { name: `Edit ${name}` }).click();
  await expect(page.getByRole('dialog').getByTestId('notification-filters-summary')).toHaveText(
    'Only requests matching: application checkout · Status 5xx',
    { timeout: UI_READY },
  );
});
