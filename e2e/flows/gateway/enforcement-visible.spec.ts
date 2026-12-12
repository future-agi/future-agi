import { mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { request, type Page } from '@playwright/test';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { GatewayAdmin } from '../../lib/gateway-admin';
import { GatewayGridReader, GRID_VIEWPORT } from '../../lib/gateway-grid';
import { inspectMcpCatalog } from '../../lib/mcp-catalog';
import { profileTag } from '../../lib/profile';
import { MCP_MOCK } from '../../lib/public-network';
import { test, expect } from '../../lib/scope-actors';
import { POLL } from '../../lib/state-probe';
import { MockUpstream, syntheticProviderKey } from '../../lib/upstream';

const LOGS_PAGE = '/dashboard/gateway/logs';
const LOGS_API = '/agentcc/request-logs/';
const GATEWAY_API = '/agentcc/gateways/default';
const SCREENSHOTS = fileURLToPath(new URL('../../../docs/gw-enforcement/', import.meta.url));
const PHONE_VIEWPORTS = [{ width: 390, height: 844 }, { width: 360, height: 780 }];
const VIEWPORTS = [GRID_VIEWPORT, ...PHONE_VIEWPORTS];
const PHONE_MAX_WIDTH = 639;
const MODEL = 'gpt-4o-mini';
// GW-E2E-012's mock usage (7 input + 7 output tokens) puts one call at $0.000005.
const ORG_LIMIT = 0.000001;
const DENIED = 'Denied';
const BUDGET = 'Budget exceeded';
// The Category filter option names the whole budget category ("Budget limit",
// gw-error-types-2 G-b, commit f06d9492) so budget_throttled is not called exceeded.
const BUDGET_CATEGORY = 'Budget limit';
const POLICY_REASON = "A gateway policy doesn't allow this tool.";
const UI_READY = POLL.ASYNC_JOB.timeout;

interface Envelope<T> { result: T }
interface LogRow {
  id: string;
  request_id: string;
  agent_run_id: string | null;
  status_code: number;
  is_error: boolean;
  error_category: string | null;
  error_code: string;
  metadata: Record<string, string>;
}
interface RpcMessage {
  error?: unknown;
  result?: {
    tools?: { name: string }[];
    isError?: boolean;
    _meta?: { 'io.futureagi/error'?: { code?: string; metadata?: { rule?: string } } };
  };
}

// SegmentedFilter uses buttons on desktop and a select on phones.
async function selectQuickFilter(page: Page, mobile: boolean, label: string) {
  if (mobile) {
    await page.getByRole('combobox', { name: 'Quick filters', exact: true }).click({ timeout: UI_READY });
    await page.getByRole('option', { name: label, exact: true }).click();
  } else {
    await page.getByRole('group', { name: 'Quick filters', exact: true })
      .getByRole('button', { name: label, exact: true }).click({ timeout: UI_READY });
  }
}

// The fixture provisions isolated actors before the body runs. Leave time for
// gateway config sync, webhook ingestion and the two sets of browser checks.
test.describe.configure({ timeout: 600_000 });

test(
  'GW-E2E-044: Gateway Logs distinguish a denied tool call from a request blocked by the organization budget',
  {
    tag: ['@flow', profileTag('mcp')],
    annotation: flowAnnotation({
      id: 'GW-E2E-044',
      area: 'gateway',
      userGoal: 'An organization owner can tell which stops came from the gateway, why a tool call was denied, and where to find the denial in its run.',
      steps: [
        'seed the fixture MCP server and a virtual server whose access rule denies delete_file, then call that tool once with a synthetic argument and a run ID',
        'set an organization budget to Block, then send one mock-backed chat request to pass the limit and a second to be refused',
        'open Logs, select Errors, and inspect both request drawers',
        'apply the Denied quick filter and the budget Category filter separately',
        'open the denied call’s run timeline and capture the Logs, drawers, filters and timeline at desktop and phone widths',
      ],
      backendChecks: [
        'the MCP call is refused in band with tool_denied by access.rules[0]',
        'the first chat request reaches the mock and the second returns 429 org_budget_exceeded without reaching it',
        'the Logs API returns exactly the successful primer, one denied row with the tool, run ID, typed code and policy layer, and one budget row with the refused request ID and status 429',
      ],
      browserChecks: [
        'the denied row and its run timeline read Denied, and the budget request drawer reads Budget exceeded, not Provider error',
        'the denied request drawer explains the policy refusal without showing the tool argument',
        'the Denied quick filter and budget Category filter each keep only the matching row',
      ],
    }),
  },
  async ({ browser, scopeActors: scopes }, testInfo) => {
    await testInfo.attach('mcp-profile', { contentType: 'application/json', body: JSON.stringify(inspectMcpCatalog()) });
    const { api, organizationId } = scopes.ownerA;
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const scenario = `gw44-${suffix}`;
    const provider = `e2e-${scenario}`;
    const serverId = `e2e-${scenario}`;
    const slug = `e2e-${scenario}-vs`;
    const tool = `${serverId}__delete_file`;
    const runId = `run-${scenario}`;
    const path = `/mcp/v/${slug}`;
    const argumentMarker = `denied-argument-${suffix}`;
    const upstream = new MockUpstream();
    const { result: { key } } = await api.post<Envelope<{ key: string }>>('/agentcc/api-keys/', { name: scenario });

    const caller = await request.newContext({ baseURL: E2E.gatewayUrl });
    try {
      await test.step('MCP: the virtual server refuses a tool by policy', async () => {
        const status = await api.get<Envelope<{ reason?: string }>>(`${GATEWAY_API}/mcp-status/`);
        expect(status.result.reason, 'the Standalone MCP profile serves MCP').toBeUndefined();
        // GW-E2E-025's server and virtual-server seed. This refusal names a
        // real tool and needs no approval, run-guard setup or explorer switch.
        await api.post(`${GATEWAY_API}/update-mcp-server/`, {
          server_id: serverId,
          config: { transport: 'http', url: MCP_MOCK.url, auth: { type: 'bearer', token: MCP_MOCK.bearer } },
        });
        await api.post(`${GATEWAY_API}/update-config/`, { mcp: { enabled: true } });
        await api.post(`${GATEWAY_API}/update-config/`, { mcp: { virtual_servers: { [slug]: {
          title: 'Writes denied',
          members: [serverId],
          naming: 'prefixed',
          tools: { include: [`${serverId}/echo`, `${serverId}/delete_file`], exclude: null },
          access: { default_for_org: true, rules: [{ match: {}, deny: [`${serverId}/delete_file`] }] },
        } } } });

        let session: string | undefined;
        const rpc = async (data: object) => {
          const response = await caller.post(path, {
            headers: {
              Authorization: `Bearer ${key}`,
              Accept: 'application/json, text/event-stream',
              'x-agentcc-agent-id': 'e2e-enforcement',
              'x-agentcc-run-id': runId,
              ...(session ? { 'Mcp-Session-Id': session } : {}),
            },
            data,
          });
          const text = await response.text();
          const sse = response.headers()['content-type']?.includes('text/event-stream');
          const payload = sse
            ? text.split('\n').filter((line) => line.startsWith('data:')).at(-1)?.slice(5).trim()
            : text;
          return {
            status: response.status(),
            session: response.headers()['mcp-session-id'],
            body: payload ? JSON.parse(payload) as RpcMessage : null,
          };
        };
        // Retry readiness errors (including transport or parsing errors) during
        // config propagation, but never retry the one tools/call under test.
        await expect(async () => {
          session = undefined;
          const init = await rpc({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {
            protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'e2e-gw44', version: '1' },
          } });
          expect(init.status, JSON.stringify(init.body)).toBe(200);
          expect(init.body?.error).toBeUndefined();
          session = init.session;
          await rpc({ jsonrpc: '2.0', method: 'notifications/initialized' });
          const list = await rpc({ jsonrpc: '2.0', id: 2, method: 'tools/list' });
          expect(list.status, JSON.stringify(list.body)).toBe(200);
          expect(list.body?.result?.tools?.map(({ name }) => name)).toEqual([`${serverId}__echo`]);
        }).toPass(POLL.GATEWAY_SYNC);

        const call = await rpc({ jsonrpc: '2.0', id: 3, method: 'tools/call', params: {
          name: tool, arguments: { path: `/tmp/${argumentMarker}` },
        } });
        expect(call.status).toBe(200);
        expect(call.body?.error).toBeUndefined();
        expect(call.body?.result).toMatchObject({
          isError: true,
          _meta: { 'io.futureagi/error': { code: 'tool_denied', metadata: { rule: 'access.rules[0]' } } },
        });
      });

      const { servedRequestId, budgetRequestId } = await test.step('Gateway: Block refuses the first request past the organization budget', async () => {
        const admin = await GatewayAdmin.open();
        try {
          await api.post('/agentcc/provider-credentials/', {
            provider_name: provider, credentials: { api_key: syntheticProviderKey([MODEL]) },
            base_url: upstream.baseUrl(scenario), api_format: 'openai',
            models_list: [MODEL], extra_config: { api_path_prefix: '/v1' },
          });
          // Same update-config switch and Set Budget wire body as GW-E2E-012,
          // but a limit one successful mock call can cross on its own.
          await api.post(`${GATEWAY_API}/update-config/`, { budgets: { enabled: true } });
          await api.post(`${GATEWAY_API}/set-budget/`, {
            level: 'org_limit',
            config: { limit: ORG_LIMIT, alert_threshold: 80, on_exceed: 'block', saved_at: new Date().toISOString() },
          });
          await expect.poll(async () => {
            const config = await admin.orgConfig(organizationId);
            return { provider: Object.hasOwn(config?.providers ?? {}, provider), budgets: config?.budgets };
          }, POLL.GATEWAY_SYNC).toMatchObject({ provider: true, budgets: { enabled: true, org_limit: ORG_LIMIT, action: 'block' } });
        } finally {
          await admin.dispose();
        }

        const chat = (message: string) => caller.post('/v1/chat/completions', {
          headers: { Authorization: `Bearer ${key}` },
          data: { model: MODEL, messages: [{ role: 'user', content: message }] },
        });
        const primer = 'Use the mock provider once';
        const served = await chat(primer);
        expect(served.status()).toBe(200);
        const blocked = await chat('This request is over the organization limit');
        expect(blocked.status()).toBe(429);
        expect(await blocked.json()).toMatchObject({ error: { code: 'org_budget_exceeded' } });
        expect((await blocked.json()).error.type).toBe('insufficient_quota');
        expect(blocked.headers()['retry-after'] ?? null).toBeNull();
        expect((await upstream.requests(scenario)).map(({ method, body }) => ({ method, body }))).toEqual([
          { method: 'POST', body: expect.objectContaining({
            messages: [expect.objectContaining({ role: 'user', content: primer })],
          }) },
        ]);
        const servedRequestId = served.headers()['x-agentcc-request-id'];
        const budgetRequestId = blocked.headers()['x-agentcc-request-id'];
        expect(servedRequestId, 'the successful primer has a request ID').toBeTruthy();
        expect(budgetRequestId, 'the budget refusal has a different request ID').toBeTruthy();
        expect(budgetRequestId).not.toBe(servedRequestId);
        return { servedRequestId, budgetRequestId };
      });

      // The Logs list does not have to refetch while the webhook is in flight.
      // Wait on its real endpoint before opening the page, then verify the UI.
      const { denied, budget } = await test.step('Logs API: both refusals and the successful primer are ingested exactly once', async () => {
        const readLogs = () => api.get<{ count: number; results: LogRow[] }>(LOGS_API);
        // Unfiltered: an extra misclassified log row must not be hidden by Errors.
        await expect.poll(async () => {
          const { count, results } = await readLogs();
          return { count, calls: results.map((row) => row.request_id === servedRequestId
            ? 'primer' : row.error_category).sort() };
        }, POLL.ASYNC_JOB).toEqual({ count: 3, calls: ['budget', 'denied', 'primer'] });
        const { count, results } = await readLogs();
        expect(count).toBe(3);
        expect(results.find((row) => row.request_id === servedRequestId)).toMatchObject({
          is_error: false,
          status_code: 200,
        });
        const denied = results.find((row) => row.error_category === 'denied')!;
        const budget = results.find((row) => row.request_id === budgetRequestId)!;
        expect(denied).toMatchObject({
          agent_run_id: runId,
          is_error: true,
          status_code: 0,
          error_code: 'tool_denied',
          metadata: { mcp_tool: tool, denied_by: 'policy' },
        });
        expect(budget).toMatchObject({
          is_error: true,
          status_code: 429,
          error_category: 'budget',
          error_code: 'org_budget_exceeded',
          metadata: { budget_exceeded_level: 'org', budget_action: 'block' },
        });
        return { denied, budget };
      });

      await mkdir(SCREENSHOTS, { recursive: true });
      const context = await scopes.openContext(browser, scopes.ownerA);
      const page = await context.newPage();
      try {
        for (const viewport of VIEWPORTS) {
          await test.step(`Console at ${viewport.width}px: capture enforcement in Logs and Runs`, async () => {
            await page.setViewportSize(viewport);
            await page.goto(LOGS_PAGE, { waitUntil: 'domcontentloaded' });
            const mobile = viewport.width <= PHONE_MAX_WIDTH;
            const rows = mobile
              ? page.getByRole('list', { name: 'Requests', exact: true }).getByRole('listitem')
              : GatewayGridReader.in(page).rows;
            const rowWith = (status: string) => rows.filter({ has: page.getByText(status, { exact: true }) });
            const deniedRow = rowWith(DENIED);
            const budgetRow = rowWith('429');
            const drawer = page.getByRole('dialog');
            const shot = (name: string) => page.screenshot({
              path: resolve(SCREENSHOTS, `${name}-${viewport.width}.png`), fullPage: true, animations: 'disabled',
            });
            const queryParam = (key: string, value: string | null) => expect.poll(
              () => new URL(page.url()).searchParams.get(key), POLL.ASYNC_JOB,
            ).toBe(value);
            const open = async (row: typeof rows, log: LogRow) => {
              // The card status area stops propagation; its title button opens it.
              await (mobile ? row.getByRole('button') : row).click({ timeout: UI_READY });
              await queryParam('log', String(log.id));
            };
            const close = async () => {
              await drawer.getByRole('button', { name: 'Close', exact: true }).click();
              await queryParam('log', null);
              await expect(drawer).toBeHidden({ timeout: UI_READY });
            };
            const expectSettledRows = async (count: number) => {
              await expect(rows).toHaveCount(count, { timeout: UI_READY });
              // The table can retain the previous query's rows during a fetch.
              await expect(page.getByRole('status').filter({ hasText: 'Updating requests…' }))
                .toBeHidden({ timeout: UI_READY });
              await expect(rows).toHaveCount(count);
            };

            // Hide the successful priming request, so both refusals are the
            // only entries in the Logs evidence.
            await selectQuickFilter(page, mobile, 'Errors');
            await queryParam('is_error', 'true');
            await expectSettledRows(2);
            for (const row of [deniedRow, budgetRow]) {
              await expect(row).toBeVisible({ timeout: UI_READY });
              await expect(row).not.toContainText('Provider error');
            }
            await shot('denied-logs');

            if (mobile) {
              // The floating-button clearance must never sit over a card: the
              // refused card is fully on screen and is the topmost element at
              // its centre, so a tap there opens it.
              const target = deniedRow.getByRole('button');
              await target.scrollIntoViewIfNeeded({ timeout: UI_READY });
              await expect(target).toBeInViewport({ ratio: 1 });
              const hit = await target.evaluate((el) => {
                const box = el.getBoundingClientRect();
                const top = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
                return {
                  topmost: top !== null && (top === el || el.contains(top)),
                  inside: box.top >= 0 && box.left >= 0
                    && box.bottom <= window.innerHeight && box.right <= window.innerWidth,
                };
              });
              expect(hit, 'the refused card is fully visible and topmost at its centre').toEqual({ topmost: true, inside: true });
              await page.screenshot({
                path: resolve(SCREENSHOTS, `denied-card-tap-${viewport.width}x${viewport.height}.png`), animations: 'disabled',
              });
            }

            await open(deniedRow, denied);
            await expect(drawer.getByText(DENIED, { exact: true })).toBeVisible({ timeout: UI_READY });
            const reason = drawer.getByRole('region', { name: 'Why this call was denied' });
            await expect(reason.getByText(POLICY_REASON, { exact: true })).toBeVisible({ timeout: UI_READY });
            await expect(reason.getByText('Gateway policy', { exact: true })).toBeVisible();
            await expect(drawer).not.toContainText(argumentMarker);
            await expect(drawer).not.toContainText('Provider error');
            await reason.scrollIntoViewIfNeeded({ timeout: UI_READY });
            await shot('denied-drawer');
            await close();

            await open(budgetRow, budget);
            const budgetReason = drawer.getByText(BUDGET, { exact: true });
            await expect(budgetReason).toBeVisible({ timeout: UI_READY });
            await expect(drawer).not.toContainText('Provider error');
            await budgetReason.scrollIntoViewIfNeeded({ timeout: UI_READY });
            await shot('budget-drawer');
            await close();

            await selectQuickFilter(page, mobile, DENIED);
            await queryParam('error_category', 'denied');
            await expectSettledRows(1);
            await expect(deniedRow).toBeVisible();
            await shot('denied-filter');

            await selectQuickFilter(page, mobile, 'All');
            await queryParam('error_category', null);
            await expectSettledRows(3);
            await page.getByRole('button', { name: 'Filters', exact: true }).click();
            await page.getByRole('combobox', { name: /^Category\b/ }).click();
            await page.getByRole('option', { name: BUDGET_CATEGORY, exact: true }).click();
            await page.getByRole('button', { name: 'Apply', exact: true }).click();
            await queryParam('error_category', 'budget');
            await expect(page.getByRole('button', { name: 'Close filters', exact: true })).toBeHidden({ timeout: UI_READY });
            await expect(page.getByText(`Category: ${BUDGET_CATEGORY}`, { exact: true })).toBeVisible({ timeout: UI_READY });
            await expectSettledRows(1);
            await expect(budgetRow).toBeVisible();
            await shot('budget-logs');

            // The run ID on the MCP request links the projected log into the
            // timeline without needing the separately gated Tool calls tab.
            await page.goto(`/dashboard/gateway/runs/${runId}`, { waitUntil: 'domcontentloaded' });
            const timeline = page.getByRole('list', { name: 'Run timeline', exact: true });
            const call = timeline.getByRole('button', { name: `Open request ${denied.request_id}`, exact: true });
            await expect(call.getByText(DENIED, { exact: true })).toBeVisible({ timeout: UI_READY });
            await expect(timeline.getByRole('listitem')).toHaveCount(1);
            await expect(call).toContainText(tool);
            await call.scrollIntoViewIfNeeded({ timeout: UI_READY });
            await shot('denied-trace');
          });
        }
      } finally {
        await context.close();
      }
    } finally {
      await caller.dispose();
    }
  },
);
