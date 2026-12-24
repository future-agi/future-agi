import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccEmailAlertViewSet; the body is
// AgentccEmailAlertWriteSerializer. Addresses, not names, so that the
// public-host check needs no DNS. Nothing is sent to them.
const ALERTS = '/agentcc/email-alerts/';
const SAVED_HOST = '1.1.1.1';
const NEW_HOST = '8.8.8.8';
// routes/paths.js gateway.settings; General (no tab) holds EmailAlertsCard.
const SETTINGS_ROUTE = '/dashboard/gateway/settings';
const UI_READY = 60_000;

type EmailAlert = {
  id: string;
  name: string;
  provider_config: { host: string; port: number; username: string; password: string };
};

test('GW-E2E-058: Moving an SMTP email alert to another server asks for the password again', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-058',
    area: 'gateway',
    userGoal: 'A gateway admin can trust that a saved SMTP password only goes to the server it was saved for',
    steps: [
      'seed an SMTP email alert with a username and password through the email alert API',
      'change its host through the API without a password',
      'open Gateway settings, edit the alert and change the SMTP host',
      'enter a password and save',
    ],
    backendChecks: [
      'the API refuses the new host without a password (400) and keeps the saved host',
      'after the save with a password the API returns the new host and a masked password',
    ],
    browserChecks: [
      'the dialog asks for the password again and keeps Update off until one is entered',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const name = `e2e-smtp-move-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await actor.api.post<{ result: EmailAlert }>(ALERTS, {
    name,
    recipients: ['ops@example.com'],
    events: ['error.occurred'],
    provider: 'smtp',
    provider_config: {
      host: SAVED_HOST,
      port: 587,
      username: 'e2e-mailer',
      password: 'e2e-fake-smtp-password',
      from_email: 'alerts@example.com',
      use_tls: true,
    },
    cooldown_minutes: 5,
  });
  const id = created.result.id;
  await testInfo.attach('email-alert-id', { body: id, contentType: 'text/plain' });
  const saved = async () =>
    (await actor.api.get<{ result: EmailAlert }>(`${ALERTS}${id}/`)).result.provider_config;

  const refused = await actor.api
    .patch(`${ALERTS}${id}/`, { provider_config: { host: NEW_HOST } })
    .then(() => null, (error: unknown) => error);
  expect(refused).toBeInstanceOf(ApiError);
  expect((refused as ApiError).status).toBe(400);
  expect((await saved()).host).toBe(SAVED_HOST);

  await page.goto(SETTINGS_ROUTE);
  const panel = page.getByRole('region', { name: 'Email alerts' });
  await panel.getByRole('button', { name: `Edit ${name}` }).click({ timeout: UI_READY });
  const dialog = page.getByRole('dialog');
  const update = dialog.getByRole('button', { name: 'Update' });
  await expect(update).toBeEnabled({ timeout: UI_READY });

  await dialog.getByLabel('SMTP host').fill(NEW_HOST);
  await dialog.getByLabel('SMTP port').focus();
  await expect(dialog.getByText('Enter the password again: the saved one is only sent to the host and port it was saved for.'))
    .toBeVisible({ timeout: UI_READY });
  await expect(update).toBeDisabled();

  await dialog.getByLabel('Password').fill('e2e-second-smtp-password');
  await expect(update).toBeEnabled({ timeout: UI_READY });
  await update.click();
  await expect(dialog).toHaveCount(0, { timeout: UI_READY });

  expect(await saved()).toMatchObject({ host: NEW_HOST, password: '****' });
});
