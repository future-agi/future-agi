import { request, type Locator, type Page } from '@playwright/test';
import { newBackendRequest } from '../../lib/backend-request';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { authInitScript } from '../../lib/auth';
import { provisionActor } from '../../lib/provisioning';

// agentcc/urls.py: provider credentials, org configs, API keys and request logs.
const CREDENTIALS = '/agentcc/provider-credentials/';
const CONFIGS = '/agentcc/org-configs/';
const KEYS = '/agentcc/api-keys/';
const REQUEST_LOGS = '/agentcc/request-logs/';
// The endpoint the gateway posts its request logs to, and its secret (GatewayWebhookView).
const LOGS_WEBHOOK = '/agentcc/webhook/logs/';
const WEBHOOK_SECRET = process.env.AGENTCC_WEBHOOK_SECRET || 'e2e-agentcc-webhook-secret';
// paths.dashboard.gateway.logs.
const LOGS_ROUTE = '/dashboard/gateway/logs';
// The stack's generated gateway admin token (bin/e2e), as in GW-E2E-004.
const ADMIN_TOKEN = E2E.gatewayAdminToken;
// agentcc-gateway/internal/middleware/requestid.go; stored as agentcc_request_log.request_id.
const REQUEST_ID_HEADER = 'x-agentcc-request-id';
// The gateway posts each request log to the backend webhook; the poll absorbs its flush interval.
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;
// frontend/src/sections/gateway/utils/formatters.js EMPTY / NO_PRICE / COST_PENDING and logs/logCost.js NO_CHARGE.
const EMPTY_COST = '\u2014';
const NO_PRICE = 'No price found';
const COST_PENDING = 'Cost not known yet';
const NO_CHARGE = 'No charge computed';
// Catalogue-priced control, served by the managed mock like every org-listed model.
const PRICED_MODEL = 'gpt-4o-mini';

type Envelope<T> = { result: T };
type CreatedKey = { id: string; key: string; gateway_key_id: string; name: string };
type LogRow = { id: string; request_id: string; model: string; cost: string | number | null; metadata: Record<string, string | boolean> | null };
type StoredLog = { request_id: string; status_code: number; cost: string; cost_source: string | null; cost_pending: boolean | null };
type GatewayConfigs = { data: Record<string, {
  providers?: Record<string, { models?: string[] }>;
  cost_tracking?: { enabled: boolean; custom_pricing?: Record<string, { input_per_mtok: number; output_per_mtok: number }> };
}> };

// The priced control's expected Cost text, as the product formats it.
// frontend/src/sections/gateway/utils/costNoise.js cleanCost: a number drops float
// noise at 12 significant digits; the API's decimal strings pass through unchanged.
function cleanCost(value: string | number): string {
  if (typeof value !== 'number') return value;
  if (value === 0) return '0';
  const rounded = Number(value.toPrecision(12));
  return Math.abs(rounded) < 1e-6 ? rounded.toFixed(12).replace(/\.?0+$/, '') : String(rounded);
}
// frontend/src/sections/common/format/money.js formatExactMoney: every decimal digit
// of the amount, padded up to a minimum number of fraction digits, never rounded.
function exactMoney(value: string, minimumFractionDigits: number, grouping: boolean): string {
  const match = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:e([+-]?\d+))?$/i.exec(value.trim());
  if (!match) throw new Error(`not a decimal amount: ${value}`);
  const whole = match[2] ?? '0';
  const digits = whole + (match[3] ?? match[4] ?? '');
  const point = whole.length + Number(match[5] ?? 0);
  const [integer, tail] = point <= 0 ? ['0', '0'.repeat(-point) + digits]
    : point >= digits.length ? [digits + '0'.repeat(point - digits.length), '']
      : [digits.slice(0, point), digits.slice(point)];
  const sign = match[1] === '-' && /[1-9]/.test(digits) ? '-' : '';
  const shownWhole = integer.replace(/^0+(?=\d)/, '');
  const fraction = tail.replace(/0+$/, '').padEnd(minimumFractionDigits, '0');
  const grouped = grouping ? shownWhole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') : shownWhole;
  return `${sign}$${grouped}${fraction ? `.${fraction}` : ''}`;
}
// formatters.js formatCostCell (the Requests table cell): grouped, at least 2 decimals.
const costCellText = (value: string | number) => exactMoney(cleanCost(value), 2, true);
// formatters.js formatCost -> utils/format-usd-cost.js formatUsdCost (the drawer):
// ungrouped, padded to 2 decimals, 4 below $0.01 and none below $0.0001.
function drawerCostText(value: string | number) {
  const amount = cleanCost(value);
  const abs = Math.abs(Number(amount));
  const minimum = abs === 0 ? 2 : abs < 0.0001 ? 0 : abs < 0.01 ? 4 : 2;
  return exactMoney(amount, minimum, false);
}

test('GW-E2E-023: request logs tell an unpriced request apart from a free one, a priced one and one whose cost is not known yet', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-023',
    area: 'gateway',
    userGoal: 'Someone reading the gateway Request Logs can tell a request whose model has no price apart from a request that really cost $0, from a priced one and from a stopped stream whose cost is not known yet, in the table and in the request drawer',
    steps: [
      'provision an organization of the test\'s own, an org provider on the managed mock listing an unpriced, a zero-priced and gpt-4o-mini model, an org config pricing only the zero model at 0, and an org API key',
      'wait for the gateway to hold the pushed org config',
      'send one real chat completion per model with the org key',
      'deliver the log of a stopped stream on credits whose cost is not known yet, as the gateway posts it (this stack has no provider on credits)',
      'open Request Logs and read the Cost cell of each of the four rows',
      'hover the Unpriced chip and read its tooltip',
      'open each request\'s drawer and read its Cost, and the note of the stopped stream',
    ],
    backendChecks: [
      'the gateway answers all three completions with HTTP 200, a request id and the requested model',
      'PG agentcc_request_log holds exactly the four request ids: unpriced cost 0 with cost_source unpriced, free cost 0 with cost_source org_custom, gpt-4o-mini cost above 0 with cost_source catalogue, all status 200, and the stopped stream cost 0 with cost_source unpriced and cost_pending true',
      'the request-logs list and detail endpoints return the same four request IDs, costs and cost sources as the stored rows',
      'the table shows Unpriced with the explanatory tooltip only for the unpriced row, $0.00 for the free row, the formatted API cost for gpt-4o-mini and Cost not known yet for the stopped stream',
      'each request drawer shows the same Cost as its table row, and the drawer of the stopped stream says that the cost is not in the log yet, not that a price is missing',
    ],
  }),
}, async ({ browser, probe }, testInfo) => {
  // Provision 30 s + config push 60 + completions 10 + log flush 60 + six UI_READY stages 360
  // = 520 s; the rest is headroom so a slow stage fails on its own budget.
  test.setTimeout(600_000);
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `gw-unpriced-${testInfo.workerIndex}`);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const unpricedModel = `e2e-gw23-unpriced-${suffix}`;
  const freeModel = `e2e-gw23-free-${suffix}`;
  const waitingModel = `e2e-gw23-waiting-${suffix}`;
  const models = [unpricedModel, freeModel, PRICED_MODEL];
  const logged = [...models, waitingModel];

  // Bodies pinned from GW-E2E-004/007 and the credential, org-config and key serializers.
  // No base_url: the org provider layers onto gateway.e2e.yaml's `openai` entry (mock-llm).
  const credential = await actor.api.post<Envelope<{ id: string }>>(CREDENTIALS, {
    provider_name: 'openai',
    credentials: { api_key: 'synthetic-local-only' },
    api_format: 'openai',
    models_list: models,
  });
  const config = await actor.api.post<Envelope<{ id: string }>>(CONFIGS, {
    cost_tracking: { enabled: true, custom_pricing: { [freeModel]: { input_per_mtok: 0, output_per_mtok: 0 } } },
    change_description: `e2e-gw23-${suffix}`,
  });
  const key = (await actor.api.post<Envelope<CreatedKey>>(KEYS, { name: `e2e-gw23-key-${suffix}` })).result;

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  const context = await browser.newContext({ baseURL: E2E.appUrl, viewport: { width: 1440, height: 900 } });
  await context.addInitScript(authInitScript, {
    access: actor.tokens.access,
    refresh: actor.tokens.refresh,
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  const page = await context.newPage();
  page.setDefaultTimeout(UI_READY);
  try {
    await test.step('the gateway holds the pushed org config', async () => {
      await expect.poll(async () => {
        const res = await gateway.get('/-/orgs/configs', { headers: { Authorization: `Bearer ${ADMIN_TOKEN}` } });
        expect(res.status()).toBe(200);
        const org = (await res.json() as GatewayConfigs).data[actor.organizationId];
        return {
          models: [...(org?.providers?.openai?.models ?? [])].sort(),
          enabled: org?.cost_tracking?.enabled,
          free: org?.cost_tracking?.custom_pricing?.[freeModel],
        };
      }, POLL.ASYNC_JOB).toEqual({ models: [...models].sort(), enabled: true, free: { input_per_mtok: 0, output_per_mtok: 0 } });
    });

    const requestIds: Record<string, string> = {};
    await test.step('backend check 1: three real completions through the org key', async () => {
      for (const model of models) {
        const res = await gateway.post('/v1/chat/completions', {
          headers: { Authorization: `Bearer ${key.key}` },
          data: { model: `openai/${model}`, messages: [{ role: 'user', content: `e2e-gw23 ${suffix} ${model}` }] },
        });
        expect(res.status(), await res.text()).toBe(200);
        const id = res.headers()[REQUEST_ID_HEADER];
        expect(id, `${REQUEST_ID_HEADER} for ${model}`).toBeTruthy();
        expect(Object.values(requestIds)).not.toContain(id);
        expect((await res.json()).model).toBe(model);
        requestIds[model] = id;
      }
      await testInfo.attach('seeded-ids', { contentType: 'application/json', body: JSON.stringify({
        organizationId: actor.organizationId, credentialId: credential.result.id, configId: config.result.id,
        keyId: key.id, gatewayKeyId: key.gateway_key_id, models, requestIds,
      }) });
    });

    await test.step('the gateway posts the log of a stopped stream before its cost is known', async () => {
      const id = `e2e-gw23-waiting-${suffix}`;
      const webhook = await newBackendRequest();
      try {
        const res = await webhook.post(`${E2E.apiUrl}${LOGS_WEBHOOK}`, {
          headers: { 'X-Webhook-Secret': WEBHOOK_SECRET },
          // agentcc-gateway/internal/plugins/logging/flusher.go, an entry with CostPending.
          data: { logs: [{
            request_id: id, timestamp: new Date().toISOString(), auth_key_id: key.gateway_key_id,
            model: waitingModel, resolved_model: waitingModel, provider: 'openrouter',
            status_code: 499, error_code: 'client_cancelled', error_message: 'client cancelled request',
            is_stream: true, is_error: false, latency_ms: 217,
            prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, cost: 0, cost_source: 'unpriced', cost_pending: true,
            metadata: { org_id: actor.organizationId, billing_mode: 'managed', cost_source: 'unpriced' },
          }] },
        });
        expect(res.status(), await res.text()).toBe(200);
      } finally {
        await webhook.dispose();
      }
      requestIds[waitingModel] = id;
    });

    let storedById: Record<string, StoredLog> = {};
    await test.step('backend check 2: stored cost and cost source per request', async () => {
      const ids = logged.map(m => requestIds[m]);
      await expect.poll(async () => {
        const rows = await probe.pg<StoredLog>(
          `SELECT request_id, status_code, cost::text AS cost, metadata->>'cost_source' AS cost_source,
                  metadata->'cost_pending' AS cost_pending
           FROM agentcc_request_log WHERE organization_id = $1 AND deleted = false AND request_id = ANY($2::text[])`,
          [actor.organizationId, ids]);
        storedById = Object.fromEntries(rows.map(r => [r.request_id, r]));
        return Object.fromEntries(rows.map(r => [r.request_id, {
          status: r.status_code, cost: Number(r.cost) > 0 ? 'positive' : Number(r.cost), source: r.cost_source,
          ...(r.cost_pending == null ? {} : { waits: r.cost_pending }),
        }]));
      }, { ...LOG_VISIBLE, message: 'stored request logs' }).toEqual({
        [requestIds[unpricedModel]]: { status: 200, cost: 0, source: 'unpriced' },
        [requestIds[freeModel]]: { status: 200, cost: 0, source: 'org_custom' },
        [requestIds[PRICED_MODEL]]: { status: 200, cost: 'positive', source: 'catalogue' },
        [requestIds[waitingModel]]: { status: 499, cost: 0, source: 'unpriced', waits: true },
      });
    });

    const apiRows: Record<string, LogRow> = {};
    await test.step('backend check 3: list and detail endpoints return the same four rows', async () => {
      const list = await actor.api.get<{ count: number; results: LogRow[] }>(REQUEST_LOGS, { page_size: 50 });
      expect(list.results.map(r => r.request_id).sort()).toEqual(logged.map(m => requestIds[m]).sort());
      for (const model of logged) {
        const row = list.results.find(r => r.request_id === requestIds[model])!;
        const detail = (await actor.api.get<Envelope<LogRow>>(`${REQUEST_LOGS}${row.id}/`)).result;
        const stored = storedById[requestIds[model]];
        for (const apiRow of [row, detail]) {
          expect(apiRow.request_id).toBe(stored.request_id);
          expect(apiRow.cost).not.toBeNull();
          expect(Number(apiRow.cost)).toBe(Number(stored.cost));
          expect(apiRow.metadata?.cost_source ?? null).toBe(stored.cost_source);
          expect(apiRow.metadata?.cost_pending ?? null).toBe(stored.cost_pending);
        }
        apiRows[model] = row;
      }
      expect(Number(apiRows[unpricedModel].cost)).toBe(0);
      expect(apiRows[unpricedModel].metadata?.cost_source).toBe('unpriced');
      expect(Number(apiRows[freeModel].cost)).toBe(0);
      expect(apiRows[freeModel].metadata?.cost_source).toBe('org_custom');
      expect(Number(apiRows[PRICED_MODEL].cost)).toBeGreaterThan(0);
    });
    // The list API's own value for the priced row, the same value the table and drawer receive.
    const pricedCost = () => apiRows[PRICED_MODEL].cost as string | number;

    const row = (model: string) => page.locator('.ag-center-cols-container .ag-row')
      .filter({ has: page.locator('[col-id="builtin:model"]').filter({ hasText: apiRows[model].model }) });
    const costCell = (model: string) => row(model).locator('[col-id="builtin:cost"]');

    await test.step('backend check 4: table Cost cells', async () => {
      // Ignore useOldestRequestTime's limit=1 query so we capture the table's list response.
      const listed = page.waitForResponse(r => {
        const url = new URL(r.url());
        return url.pathname === REQUEST_LOGS && r.request().method() === 'GET'
          && r.ok() && url.searchParams.get('limit') !== '1';
      }, { timeout: UI_READY });
      await page.goto(LOGS_ROUTE, { waitUntil: 'domcontentloaded' });
      const shown = await (await listed).json() as { results: LogRow[] };
      expect(shown.results.map(r => r.request_id).sort()).toEqual(logged.map(m => requestIds[m]).sort());
      await expect(page.locator('.ag-center-cols-container .ag-row')).toHaveCount(4);
      const headers = (await page.locator('.ag-header-cell .ag-header-cell-text').allInnerTexts()).map(t => t.trim());
      expect(headers).toContain('Cost');
      expect(costCellText(pricedCost())).not.toBe('$0.00');
      await expect(costCell(unpricedModel)).toHaveText(EMPTY_COST);
      await expect(costCell(unpricedModel).locator(`[title="${NO_PRICE}"]`)).toHaveCount(1);
      // Zero-rate org custom pricing is stored with cost_source org_custom (plugins/cost/finalize.go);
      // logCost.js reads a zero cost with a cost source as a computed charge: $0.00, not NO_CHARGE or NO_PRICE.
      await expect(costCell(freeModel)).toHaveText('$0.00');
      await expect(costCell(freeModel).locator(`[title="${NO_CHARGE}"]`)).toHaveCount(0);
      await expect(costCell(freeModel).locator(`[title="${NO_PRICE}"]`)).toHaveCount(0);
      await expect(costCell(PRICED_MODEL)).toHaveText(costCellText(pricedCost()));
      await expect(costCell(waitingModel)).toHaveText(EMPTY_COST);
      await expect(costCell(waitingModel).locator(`[title="${COST_PENDING}"]`)).toHaveCount(1);
      const costCells = page.locator('.ag-center-cols-container [col-id="builtin:cost"]');
      await expect(costCells.locator(`[title="${NO_PRICE}"]`)).toHaveCount(1);
      await expect(costCells.locator(`[title="${COST_PENDING}"]`)).toHaveCount(1);
    }, { timeout: UI_READY });

    await test.step('the unpriced row carries the missing-price title', async () => {
      await expect(costCell(unpricedModel).locator(`[title="${NO_PRICE}"]`)).toBeVisible();
      await testInfo.attach('unpriced-tooltip', { contentType: 'image/png', body: await page.screenshot() });
    }, { timeout: UI_READY });

    // The drawer's Cost figure (RequestDetailDrawer.jsx "Summary" group, a MetricStrip: one
    // <div> per figure holding its label, value and note). The Billing section's own "Cost"
    // row (RequestRoutingDetails.jsx DetailRow) is outside that group.
    const drawerCost = (p: Page): Locator => p.locator('.MuiDrawer-paper')
      .getByRole('group', { name: 'Summary', exact: true }).locator('dl > div')
      .filter({ has: p.getByText('Cost', { exact: true }) });
    const openDrawer = async (model: string) => {
      const detail = page.waitForResponse(r => new URL(r.url()).pathname === `${REQUEST_LOGS}${apiRows[model].id}/` &&
        r.ok(), { timeout: UI_READY });
      await row(model).locator('[col-id="builtin:model"]').click();
      await detail;
      await expect(page.locator('.MuiDrawer-paper')).toBeVisible();
    };
    const closeDrawer = async () => {
      await page.keyboard.press('Escape');
      await expect(page.locator('.MuiDrawer-paper')).toHaveCount(0);
    };

    await test.step('backend check 5: drawer Cost for the unpriced request', async () => {
      await openDrawer(unpricedModel);
      const cost = drawerCost(page);
      await expect(cost).toContainText(EMPTY_COST);
      await expect(cost.getByText(NO_PRICE, { exact: true })).toBeVisible();
      await testInfo.attach('unpriced-drawer', { contentType: 'image/png', body: await page.screenshot() });
      await closeDrawer();
    }, { timeout: UI_READY });

    await test.step('backend check 5: drawer Cost for the free request', async () => {
      await openDrawer(freeModel);
      const cost = drawerCost(page);
      await expect(cost).toHaveText('Cost$0.00');
      await expect(cost.getByText(NO_CHARGE, { exact: true })).toHaveCount(0);
      await expect(cost.getByText(NO_PRICE, { exact: true })).toHaveCount(0);
      await closeDrawer();
    }, { timeout: UI_READY });

    await test.step('backend check 5: drawer Cost for the priced request', async () => {
      await openDrawer(PRICED_MODEL);
      await expect(drawerCost(page)).toHaveText(`Cost${drawerCostText(pricedCost())}`);
      await closeDrawer();
    }, { timeout: UI_READY });
    await test.step('backend check 5: drawer Cost and note for the stopped stream', async () => {
      await openDrawer(waitingModel);
      const drawer = page.locator('.MuiDrawer-paper');
      const cost = drawerCost(page);
      await expect(cost).toContainText(EMPTY_COST);
      await expect(cost.getByText(COST_PENDING, { exact: true })).toBeVisible();
      await expect(drawer.getByText('the cost is not in this log yet')).toBeVisible();
      await expect(drawer.getByText('No price was found for this model')).toHaveCount(0);
      await testInfo.attach('waiting-drawer', { contentType: 'image/png', body: await page.screenshot() });
      await closeDrawer();
    }, { timeout: UI_READY });
  } finally {
    await context.close();
    await gateway.dispose();
    await accounts.dispose();
  }
});
