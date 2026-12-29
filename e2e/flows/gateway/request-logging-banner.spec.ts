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

interface OverviewKpisResult {
  total_requests?: { value?: number } | number;
}

interface ApiKeyItem {
  id?: string;
  lastUsedAt?: string | null;
  last_used_at?: string | null;
}

function metricValue(metric: { value?: number } | number | undefined): number {
  const raw = typeof metric === 'object' && metric !== null ? metric.value : metric;
  const num = Number(raw);
  return Number.isFinite(num) && num >= 0 ? num : 0;
}

test(
  'GW-E2E-055: gateway config reports effective logging mode and Overview renders logging-off banner and request counter cleanly',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-055',
      area: 'gateway',
      userGoal:
        'A user opening AI Gateway Overview sees accurate request-logging-off banner state and gateway request counter derived from backend gateway config and counters',
      steps: [
        'list gateways via GET /agentcc/gateways/ for the isolated organization',
        'read GET /agentcc/gateways/{id}/config/, successful request log count, analytics overview, and API keys to establish ground-truth logging and request-counter state',
        'open /dashboard/gateway and confirm Overview matches the reported logging-off banner, and its Requests figure or key-activity note matches the counters',
      ],
      backendChecks: [
        'GET /agentcc/gateways/ returns 200 with at least one gateway entry',
        'GET /agentcc/gateways/{id}/config/ returns 200 with gateway_log_storage_mode and logging.request_logging / logging.storage_mode',
        'GET /agentcc/request-logs/?limit=1&min_status_code=200&max_status_code=299&is_error=false returns 200 with a numeric count',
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

    const logsRes = await actor.api.request<{
      count?: number;
      result?: { count?: number };
    }>(
      'get',
      '/agentcc/request-logs/?limit=1&min_status_code=200&max_status_code=299&is_error=false',
    );
    expect(logsRes.status).toBe(200);
    const successfulLogCount = Number(
      logsRes.body.count ?? logsRes.body.result?.count ?? 0,
    );
    expect(Number.isSafeInteger(successfulLogCount) && successfulLogCount >= 0).toBe(
      true,
    );

    const end = new Date();
    const start = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    const overviewRes = await actor.api.request<{
      result?: OverviewKpisResult;
    }>(
      'get',
      `/agentcc/analytics/overview/?start=${encodeURIComponent(start.toISOString())}&end=${encodeURIComponent(end.toISOString())}`,
    );
    expect(overviewRes.status).toBe(200);
    const totalRequests = metricValue(overviewRes.body.result?.total_requests);

    const keysRes = await actor.api.request<{
      result?: ApiKeyItem[] | { results?: ApiKeyItem[]; keys?: ApiKeyItem[] };
      results?: ApiKeyItem[];
    }>('get', '/agentcc/api-keys/');
    const keys =
      keysRes.status === 200
        ? Array.isArray(keysRes.body.result)
          ? keysRes.body.result
          : Array.isArray(keysRes.body.result?.keys)
            ? keysRes.body.result.keys
            : Array.isArray(keysRes.body.result?.results)
              ? keysRes.body.result.results
              : Array.isArray(keysRes.body.results)
                ? keysRes.body.results
                : []
        : [];
    const hasKeyActivity = keys.some((k) => Boolean(k?.lastUsedAt || k?.last_used_at));

    const configRead = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith(
          `/agentcc/gateways/${gatewayId}/config/`,
        ) && response.request().method() === 'GET',
      { timeout: UI_READY },
    );
    const logsRead = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith('/agentcc/request-logs/') &&
        response.request().method() === 'GET',
      { timeout: UI_READY },
    );
    const overviewRead = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith(
          '/agentcc/analytics/overview/',
        ) && response.request().method() === 'GET',
      { timeout: UI_READY },
    );

    await page.goto('/dashboard/gateway', { waitUntil: 'domcontentloaded' });
    expect((await configRead).status()).toBe(200);
    expect((await logsRead).status()).toBe(200);
    const shownOverview = await overviewRead;
    expect(shownOverview.status()).toBe(200);
    const shownRequests = metricValue(
      ((await shownOverview.json()) as { result?: OverviewKpisResult }).result
        ?.total_requests,
    );
    expect(shownRequests).toBeGreaterThanOrEqual(totalRequests);

    await expect(
      page.getByRole('heading', { level: 1, name: 'Overview' }),
    ).toBeVisible({ timeout: UI_READY });

    if (isOff) {
      await expect(page.getByTestId('request-logging-off-banner')).toBeVisible({
        timeout: UI_READY,
      });
    } else {
      await expect(page.getByTestId('request-logging-off-banner')).toHaveCount(
        0,
      );
    }

    // The Requests figure (GatewayOverviewPage.jsx Kpis) carries the count, and
    // the header beside it says "API key activity detected" only when nothing
    // was counted.
    await expect(
      page
        .getByTestId('overview-kpis')
        .locator('dl > div')
        .filter({ has: page.getByText('Requests', { exact: true }) }),
    ).toHaveText(`Requests${shownRequests.toLocaleString('en-US')}`, {
      timeout: UI_READY,
    });
    const effectiveCount = Math.max(successfulLogCount, shownRequests);
    const counter = page.getByTestId('gateway-request-counter');
    if (effectiveCount > 0) {
      await expect(counter).toHaveCount(0);
    } else if (hasKeyActivity) {
      await expect(counter).toBeVisible({ timeout: UI_READY });
      await expect(counter).toContainText(/API key activity detected/i);
    } else {
      await expect(counter).toHaveCount(0);
    }
  },
);
