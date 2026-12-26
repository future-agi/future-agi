import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// AgentccGatewayViewSet: the config the console reads for the notice.
const CONFIG = '/agentcc/gateways/default/config/';
const SAVE_MODE = '/usage/v2/retention/update/';
const WEBHOOKS = '/agentcc/webhooks/';
const WEBHOOKS_ROUTE = '/dashboard/gateway/webhooks';
const UI_READY = 60_000;
// settings/GatewayLogStorage.jsx: what the setting shows for the mode off.
const OFF = 'Off: do not store request logs';

type Config = { result: { gateway_log_storage_mode: string } };

test('GW-E2E-086: A gateway admin who stores no request logs reads on the Webhooks page that most webhooks are not sent', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-086',
    area: 'gateway',
    userGoal: 'A gateway admin who turned request log storage off learns on the Webhooks page that most webhooks stay silent, and where to change it',
    steps: [
      'create a webhook and turn log storage off for the organization through the API',
      'open Webhooks and read the notice above the list',
      'follow its link, which opens the organization config editor in Gateway settings on Security',
      'turn log storage on through the API and open Webhooks again',
    ],
    backendChecks: [
      'the gateway config reports the mode off before the page is opened, and a stored mode after it is turned on',
    ],
    browserChecks: [
      'while storage is off the notice says which webhooks are not sent, next to the webhook that reads Active',
      'the link opens the organization config editor on Security, where the log storage mode reads Off',
      'with storage on the page lists the webhook without the notice',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const mode = async () => (await actor.api.get<Config>(CONFIG)).result.gateway_log_storage_mode;
  const setMode = (value: string) => actor.api.post(SAVE_MODE, { gateway_log_storage_mode: value });
  const before = await mode();
  const name = `e2e-silent-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const webhook = (await actor.api.post<{ result: { id: string } }>(WEBHOOKS, {
    name,
    url: 'https://1.1.1.1:9/hook',
    events: ['error.occurred'],
  })).result;

  const openPage = async () => {
    const configRead = page.waitForResponse(
      res => new URL(res.url()).pathname.endsWith('/config/') && res.request().method() === 'GET' && res.ok(),
      { timeout: UI_READY },
    );
    await page.goto(WEBHOOKS_ROUTE);
    await configRead;
    await expect(page.getByText(name, { exact: true })).toBeVisible({ timeout: UI_READY });
  };
  const notice = page.getByTestId('webhooks-log-storage-off');

  try {
    await setMode('off');
    expect(await mode()).toBe('off');
    await openPage();
    await expect(notice).toContainText('requests, errors, guardrails and budgets send no webhooks');
    await notice.getByRole('link', { name: 'Gateway settings' }).click();
    await expect(page).toHaveURL(/\/dashboard\/gateway\/settings\?(.*&)?tab=org-config(&|$)/, { timeout: UI_READY });
    // settings/OrgConfigSection.jsx: the link names a section, so the editor opens on that section's
    // tab as soon as the organization config is loaded. It is a modal dialog: the page behind it,
    // with its own tab "Org config", has no roles from then on.
    const editor = page.getByRole('dialog', { name: 'Edit organization config' });
    await expect(editor.getByRole('tab', { name: 'Security', exact: true })).toHaveAttribute('aria-selected', 'true', {
      timeout: UI_READY,
    });
    await expect(editor.getByRole('combobox', { name: 'Log storage mode' })).toHaveText(OFF, { timeout: UI_READY });

    await setMode('raw_050');
    expect(await mode()).toBe('raw_050');
    await openPage();
    await expect(notice).toHaveCount(0);
  } finally {
    // The organization is shared by every spec in the worker.
    if ((await mode()) !== before) await setMode(before);
    await actor.api.delete(`${WEBHOOKS}${webhook.id}/`);
  }
});
