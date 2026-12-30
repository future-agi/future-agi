import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// AgentccGatewayViewSet: the config the console and the gateway both use.
const CONFIG = '/agentcc/gateways/default/config/';
// The setting's own save. A mode saved here stands above one in the organization
// config, so only this can put it back.
const SAVE_MODE = '/usage/v2/retention/update/';
const LOGS_ROUTE = '/dashboard/gateway/logs';
const UI_READY = 60_000;

type Config = { result: { gateway_log_storage_mode: string } };

test('GW-E2E-084: A gateway admin who reads that request logging is off finds the setting showing Off and turns storage on', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-084',
    area: 'gateway',
    userGoal: 'A gateway admin who reads that request logging is off finds the setting showing Off and turns storage on there',
    steps: [
      'turn log storage off for the organization through the API',
      'open Logs, where the "Request logging is off" notice stands',
      'turn log storage on through the API, as another admin would',
      'follow the link in the notice and choose Off in the log storage setting',
      'choose "Raw gateway logs" there',
      'open Logs again',
    ],
    backendChecks: [
      'the gateway config reports the mode off before and after Off is chosen, and a stored mode after the second choice',
    ],
    browserChecks: [
      'the notice leads to the log storage setting, which shows the mode the other admin applied, not the one the page read before',
      'the setting shows Off after it is chosen',
      'the setting shows "Raw gateway logs" after the save, and the notice is gone from Logs',
    ],
  }),
}, async ({ page, actor }) => {
  test.setTimeout(240_000);
  const mode = async () => (await actor.api.get<Config>(CONFIG)).result.gateway_log_storage_mode;
  const setMode = (value: string) => actor.api.post(SAVE_MODE, { gateway_log_storage_mode: value });
  const before = await mode();

  try {
    await setMode('off');
    expect(await mode()).toBe('off');

    await page.goto(LOGS_ROUTE);
    const notice = page.getByTestId('request-logging-off-banner');
    await expect(notice).toBeVisible({ timeout: UI_READY });
    await setMode('raw_050');
    await notice.getByRole('link').click();
    await page.getByTestId('gateway-logging').getByRole('link', { name: 'Log storage settings' }).click();

    const setting = page.getByRole('combobox', { name: 'Log storage mode' });
    await expect(setting).toContainText('Raw gateway logs', { timeout: UI_READY });
    await setting.click();
    await page.getByRole('option', { name: 'Off: do not store request logs' }).click();
    await expect.poll(mode, { timeout: UI_READY }).toBe('off');
    await expect(setting).toBeEnabled({ timeout: UI_READY });
    await expect(setting).toHaveText('Off: do not store request logs', { timeout: UI_READY });
    await setting.click();
    await page.getByRole('option', { name: /Raw gateway logs/ }).click();
    await page.getByRole('button', { name: 'Store logs' }).click();
    await expect(setting).toContainText('Raw gateway logs', { timeout: UI_READY });
    await expect.poll(mode, { timeout: UI_READY }).toBe('raw_050');

    const configRead = page.waitForResponse(
      res => new URL(res.url()).pathname.endsWith('/config/') && res.request().method() === 'GET' && res.ok(),
      { timeout: UI_READY },
    );
    await page.goto(LOGS_ROUTE);
    await configRead;
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible({ timeout: UI_READY });
    await expect(notice).toHaveCount(0);
  } finally {
    // The organization is shared by every spec in the worker.
    if ((await mode()) !== before) await setMode(before);
  }
});
