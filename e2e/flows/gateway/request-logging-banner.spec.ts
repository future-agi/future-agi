import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;

interface GatewayItem {
  id: string;
  status?: string;
}

interface GatewayConfigResult {
  gateway_log_storage_mode?: string;
  logging?: {
    request_logging?: boolean;
    storage_mode?: string;
  };
}

test(
  'GW-E2E-055: gateway config reports effective logging mode and Overview renders logging status banner cleanly',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-055',
      area: 'gateway',
      userGoal:
        'A user opening AI Gateway Overview sees accurate request-logging status derived from the backend gateway config endpoint without false-positive banners',
      steps: [
        'list gateways via GET /agentcc/gateways/ for the isolated organization',
        'read GET /agentcc/gateways/{id}/config/ and confirm logging.storage_mode and gateway_log_storage_mode are present',
        'open /dashboard/gateway and confirm Overview matches the reported logging mode (logging-off banner when off, hidden when on with no missing-log mismatch)',
      ],
      backendChecks: [
        'GET /agentcc/gateways/ returns 200 with at least one gateway entry',
        'GET /agentcc/gateways/{id}/config/ returns 200 with gateway_log_storage_mode and logging.request_logging / logging.storage_mode',
      ],
    }),
  },
  async ({ page, actor }) => {
    test.setTimeout(180_000);

    const listRes = await actor.api.request<{
      result?: GatewayItem[] | { results?: GatewayItem[] };
      results?: GatewayItem[];
    }>('get', '/agentcc/gateways/');
    expect(listRes.status).toBe(200);
    const gateways = Array.isArray(listRes.body.result)
      ? listRes.body.result
      : Array.isArray(listRes.body.result?.results)
        ? listRes.body.result.results
        : Array.isArray(listRes.body.results)
          ? listRes.body.results
          : [];
    expect(gateways.length).toBeGreaterThan(0);

    const gatewayId = gateways[0].id;
    const configRes = await actor.api.request<{
      result?: GatewayConfigResult;
    }>('get', `/agentcc/gateways/${gatewayId}/config/`);
    expect(configRes.status).toBe(200);
    const config = configRes.body.result ?? {};
    expect(typeof config.gateway_log_storage_mode).toBe('string');
    expect(config.logging).toBeTruthy();

    const isOff =
      config.gateway_log_storage_mode === 'off' ||
      config.logging?.storage_mode === 'off' ||
      config.logging?.request_logging === false;

    const configRead = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith(
          `/agentcc/gateways/${gatewayId}/config/`,
        ) && response.request().method() === 'GET',
      { timeout: UI_READY },
    );

    await page.goto('/dashboard/gateway', { waitUntil: 'domcontentloaded' });
    expect((await configRead).status()).toBe(200);

    await expect(
      page.getByRole('heading', { level: 1, name: 'Overview' }),
    ).toBeVisible({ timeout: UI_READY });

    if (isOff) {
      await expect(page.getByTestId('request-logging-off-banner')).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByTestId('logs-not-arriving-banner')).toHaveCount(0);
    } else {
      await expect(page.getByTestId('request-logging-off-banner')).toHaveCount(
        0,
      );
    }
  },
);
