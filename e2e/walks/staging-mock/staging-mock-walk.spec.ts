import { createHash, X509Certificate } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { request } from '@playwright/test';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';

// The walk of the two staging mock connectors as an organization admin would do
// it, one test per app, every step shot at 1440 px (light) and 390 px. Run by
// e2e/walks/staging-mock/README.md on a Standalone stack with the walk overlay:
// the mock sits behind a TLS proxy that maps only /_mock-connectors/* and the two
// path-inserted well-known documents to the staging service, as staging's ingress
// does. This is a walk, not a catalogue flow: it is outside the main config's
// testMatch and carries no @flow tag.
//
// Shots go to WALK_SHOTS_DIR (default docs/ux/staging-mock-walk). Each step also
// appends its PASS or FAIL line to <shots>/steps.jsonl, so WALK.md is written from
// what happened, not from what was meant to.
const PAGE_PATH = '/dashboard/gateway/integrations';
const CATALOG_PATH = '/agentcc/connectors/catalog/';
const MOCK_HOST = 'mcp.e2e-public.test';
const MOCK_ADDRESS = '11.88.0.13';
const BASE_PATH = '/_mock-connectors';
const KEY_APP = { id: 'staging-mock-key', name: 'Mock key app (staging)' };
const OAUTH_APP = { id: 'staging-mock-oauth', name: 'Mock sign-in app (staging)' };
// The mock's fixed synthetic bearer (mcpmock.StagingKeyToken).
const TEST_KEY = 'e2e-mcp-upstream-bearer-not-a-secret';
const UI_READY = 60_000;
const GATEWAY_SYNC = 75_000;

const shotsDir = process.env.WALK_SHOTS_DIR
  ?? fileURLToPath(new URL('../../../docs/ux/staging-mock-walk', import.meta.url));
mkdirSync(shotsDir, { recursive: true });

const caPath = fileURLToPath(new URL('../../.mcp/ca.pem', import.meta.url));
const mockSpki = existsSync(caPath)
  ? createHash('sha256').update(new X509Certificate(readFileSync(caPath)).publicKey
    .export({ type: 'spki', format: 'der' })).digest('base64')
  : '';
test.use({
  colorScheme: 'light',
  viewport: { width: 1440, height: 900 },
  launchOptions: { args: [
    `--host-resolver-rules=MAP ${MOCK_HOST} ${MOCK_ADDRESS}`,
    ...(mockSpki ? [`--ignore-certificate-errors-spki-list=${mockSpki}`] : []),
  ] },
});

interface CatalogApp { id: string; name: string; servers: { server_id: string; connected: boolean }[] }

/** Shoots the page at 1440 light, then 390. */
async function shot(page: Page, name: string) {
  for (const [label, width, height] of [['1440-light', 1440, 900], ['390', 390, 844]] as const) {
    await page.setViewportSize({ width, height });
    await page.waitForTimeout(500);
    await page.screenshot({ path: `${shotsDir}/${name}-${label}.png`, fullPage: true });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
}

/** Keeps a callback page on screen for the two shots (it returns to the console
 * after 3 s by a meta refresh); the page's own "Return to Integrations" link is
 * then used, which is the same address. */
async function holdCallback(page: Page) {
  await page.route('**/agentcc/mcp/connect/callback/**', async (route) => {
    const res = await route.fetch();
    const body = (await res.text()).replace(/<meta http-equiv="refresh"[^>]*>/i, '');
    await route.fulfill({ response: res, body });
  });
}

let stepNo = 0;
async function step(name: string, fn: () => Promise<void>) {
  stepNo += 1;
  const id = String(stepNo).padStart(2, '0');
  try {
    await test.step(name, fn);
    writeFileSync(`${shotsDir}/steps.jsonl`, `${JSON.stringify({ id, name, result: 'PASS' })}\n`, { flag: 'a' });
  } catch (error) {
    const message = String((error as Error).message ?? error).split('\n').slice(0, 6).join(' | ').slice(0, 900);
    writeFileSync(`${shotsDir}/steps.jsonl`, `${JSON.stringify({ id, name, result: 'FAIL', message })}\n`, { flag: 'a' });
    throw error;
  }
}

test.describe.configure({ mode: 'serial' });

test.beforeAll(() => {
  expect(mockSpki, 'gen-cert.sh wrote e2e/.mcp/ca.pem').not.toBe('');
});

test('the mock key app: find, wrong key, test key, run echo, disconnect', async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(540_000);
  const marker = `staging-mock-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const wrongKey = `wrong-key-${Date.now().toString(36)}`;
  const catalogApp = async () => {
    const body = await actor.api.get<{ results: CatalogApp[] }>(CATALOG_PATH, { limit: 200 });
    return body.results.find((app) => app.id === KEY_APP.id);
  };
  const grid = page.getByTestId('integrations-grid');
  const row = grid.locator(`.ag-row[row-id="${KEY_APP.id}"]`);
  const drawer = page.getByRole('dialog', { name: KEY_APP.name, exact: true });
  const keyField = drawer.getByLabel('API key', { exact: true });
  const connectButton = drawer.getByRole('button', { name: /^Connect( and turn on MCP)?$/ });

  await step('find both mock apps in Integrations', async () => {
    await page.goto(PAGE_PATH, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('heading', { level: 1, name: 'Connectors' })).toBeVisible({ timeout: UI_READY });
    await page.getByRole('textbox', { name: 'Search apps' }).fill('Mock');
    await expect(row).toHaveCount(1, { timeout: UI_READY });
    await expect(grid.locator(`.ag-row[row-id="${OAUTH_APP.id}"]`)).toHaveCount(1, { timeout: UI_READY });
    await expect(grid.locator('.ag-row')).toHaveCount(2);
    await shot(page, '01-find-both');
  });

  await step('open the key app and read what it asks for', async () => {
    await row.click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(keyField).toHaveValue('', { timeout: UI_READY });
    await expect(keyField).toHaveAttribute('type', 'password');
    await shot(page, '02-key-detail');
  });

  await step('a wrong key is refused with a specific message and nothing is added', async () => {
    await keyField.fill(wrongKey);
    const added = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${KEY_APP.id}/add/`, { timeout: UI_READY });
    await connectButton.click();
    const response = await added;
    expect(response.status()).toBe(400);
    expect((await response.json()).code).toBe('connector_credential_rejected');
    await expect(drawer.getByRole('alert').filter({ hasText: `${KEY_APP.name} did not accept this API key.` }))
      .toBeVisible({ timeout: UI_READY });
    await expect(keyField).toHaveAttribute('aria-invalid', 'true');
    await shot(page, '03-wrong-key');
    expect((await catalogApp())?.servers).toEqual([]);
  });

  await step('the test key connects the app', async () => {
    await keyField.fill(TEST_KEY);
    const added = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${KEY_APP.id}/add/`, { timeout: UI_READY });
    await connectButton.click();
    const response = await added;
    expect(response.status()).toBe(201);
    await expect(drawer.getByText(`Connected to ${KEY_APP.name}.`, { exact: true })).toBeVisible({ timeout: UI_READY });
    await shot(page, '04-key-connected');
    const { result } = await actor.api.get<{ result: any }>('/agentcc/gateways/default/config/');
    expect(result.mcp.servers[KEY_APP.id].url).toMatch(new RegExp(`^https://${MOCK_HOST}:8443${BASE_PATH}/mcp-key$`));
    // The key is the app's description text too, so look for it as a stored
    // value: a string that is the key itself or a bearer header made of it.
    const strings: string[] = [];
    const collect = (v: unknown): void => {
      if (typeof v === 'string') strings.push(v);
      else if (v && typeof v === 'object') Object.values(v).forEach(collect);
    };
    collect(result);
    expect(strings.filter((v) => v === TEST_KEY || v.includes(`Bearer ${TEST_KEY}`)), 'no stored value is the key').toEqual([]);
  });

  await step('run echo from the drawer and see the answer', async () => {
    const tool = `${KEY_APP.id}__echo`;
    await expect.poll(async () => {
      const inv = await actor.api.get<{ result: unknown }>('/agentcc/gateways/default/mcp-tools/');
      return JSON.stringify(inv.result).includes(tool);
    }, { timeout: GATEWAY_SYNC, intervals: [2_000] }).toBe(true);
    await page.goto(`${PAGE_PATH}?app=${KEY_APP.id}`, { waitUntil: 'domcontentloaded' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    const tryTool = drawer.getByRole('region', { name: 'Try a tool' });
    await tryTool.getByRole('button', { name: 'Try a tool', exact: true }).click({ timeout: UI_READY });
    await tryTool.getByRole('combobox', { name: 'Tool' }).click({ timeout: UI_READY });
    await page.getByRole('option', { name: /^echo$/i }).click({ timeout: UI_READY });
    const run = tryTool.getByRole('button', { name: 'Run', exact: true });
    await expect(run).toBeEnabled({ timeout: UI_READY });
    await tryTool.getByLabel(/^text/i).fill(marker);
    const ran = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === '/agentcc/gateways/default/test-mcp-tool/', { timeout: UI_READY });
    await run.click();
    const response = await ran;
    expect(response.status()).toBe(200);
    expect(JSON.stringify(await response.json())).toContain(`echo ok: {\\"text\\":\\"${marker}\\"}`);
    await expect(tryTool.getByRole('status', { name: 'Result' }).getByLabel('Formatted result')).toContainText(marker, { timeout: UI_READY });
    await shot(page, '05-key-echo');
  });

  await step('disconnect the key app', async () => {
    await drawer.getByRole('button', { name: 'Disconnect', exact: true }).click();
    const confirm = page.getByRole('dialog', { name: `Disconnect ${KEY_APP.name}?` });
    await expect(confirm).toBeVisible({ timeout: UI_READY });
    await shot(page, '06-key-disconnect-confirm');
    const removed = page.waitForResponse((r) => r.request().method() === 'DELETE'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${KEY_APP.id}/add/`, { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Disconnect', exact: true }).click();
    expect((await removed).status()).toBe(200);
    await expect(drawer.getByText(`${KEY_APP.name} is not connected.`)).toBeVisible({ timeout: UI_READY });
    await shot(page, '07-key-disconnected');
    expect((await catalogApp())?.servers).toEqual([]);
    const rows = await probe.pg<{ active: number }>(
      `SELECT count(*)::int AS active FROM agentcc_mcp_credential
        WHERE organization_id = $1 AND server_id = $2 AND status = 'active'`, [actor.organizationId, KEY_APP.id]);
    expect(rows).toEqual([{ active: 0 }]);
  });
});

test('the mock sign-in app: register, decline once, approve, use its tool, disconnect', async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(540_000);
  const marker = `staging-mock-oauth-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const catalogApp = async () => {
    const body = await actor.api.get<{ results: CatalogApp[] }>(CATALOG_PATH, { limit: 200 });
    return body.results.find((app) => app.id === OAUTH_APP.id);
  };
  const activeOAuthRows = async () => probe.pg<{ scope: string; kind: string }>(
    `SELECT scope, kind FROM agentcc_mcp_credential
      WHERE organization_id = $1 AND server_id = $2 AND status = 'active' ORDER BY scope`,
    [actor.organizationId, OAUTH_APP.id]);
  const grid = page.getByTestId('integrations-grid');
  const row = grid.locator(`.ag-row[row-id="${OAUTH_APP.id}"]`);
  const drawer = page.getByRole('dialog', { name: OAUTH_APP.name, exact: true });
  const signIn = drawer.getByRole('button', { name: `Sign in to ${OAUTH_APP.name}`, exact: true }).first();
  const consent = (url: URL) => url.host === `${MOCK_HOST}:8443` && url.pathname === `${BASE_PATH}/authorize`;
  await holdCallback(page);

  await step('open the sign-in app', async () => {
    await page.goto(PAGE_PATH, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('heading', { level: 1, name: 'Connectors' })).toBeVisible({ timeout: UI_READY });
    await page.getByRole('textbox', { name: 'Search apps' }).fill('Mock sign-in');
    await expect(row).toHaveCount(1, { timeout: UI_READY });
    await row.click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByText('Configure OAuth', { exact: true })).toBeVisible({ timeout: UI_READY });
    await shot(page, '08-oauth-detail');
  });

  await step('register by dynamic client registration and confirm what it names', async () => {
    await drawer.getByRole('radio', { name: 'Dynamic registration (DCR)' }).check();
    const saved = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${OAUTH_APP.id}/oauth/`, { timeout: UI_READY });
    await drawer.getByRole('button', { name: /^Save (OAuth app|and turn on MCP)$/ }).click();
    const confirm = page.getByRole('dialog', { name: /^Register Future AGI with / });
    await expect(confirm).toBeVisible({ timeout: UI_READY });
    await expect(confirm.getByText(new RegExp(`at ${MOCK_HOST}\\. Continue\\?$`))).toBeVisible();
    await shot(page, '09-oauth-confirm-registration');
    await confirm.getByRole('button', { name: 'Confirm', exact: true }).click();
    const response = await saved;
    expect(response.status()).toBe(201);
    await expect(drawer.getByText('OAuth app configured. Dynamic client registration is available.'))
      .toBeVisible({ timeout: UI_READY });
    await expect(signIn).toBeEnabled({ timeout: GATEWAY_SYNC });
    await shot(page, '10-oauth-configured');
  });

  await step('decline once on the mock consent page, under the public path', async () => {
    await signIn.click();
    await page.waitForURL(consent, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Approve', exact: true })).toBeVisible();
    await shot(page, '11-oauth-consent');
    // The form posts back under the public path, not to the host root.
    expect(await page.locator('form').getAttribute('action')).toBe(`${BASE_PATH}/authorize`);
    await page.getByRole('button', { name: 'Deny', exact: true }).click();
    await page.waitForURL((url) => url.pathname === '/agentcc/mcp/connect/callback/', { timeout: UI_READY });
    await expect(page.getByText(`You declined access to ${OAUTH_APP.name}; nothing was connected.`, { exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await shot(page, '12-oauth-declined');
    expect(await activeOAuthRows()).toEqual([]);
    expect((await catalogApp())?.servers.map((s) => s.connected)).toEqual([false]);
  });

  await step('return, sign in again and approve', async () => {
    await page.getByRole('link', { name: 'Return to Integrations' }).click();
    await page.waitForURL((url) => url.pathname === PAGE_PATH && url.searchParams.get('app') === OAUTH_APP.id,
      { timeout: UI_READY });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await shot(page, '13-oauth-returned');
    await signIn.click();
    await page.waitForURL(consent, { timeout: UI_READY });
    await page.getByRole('button', { name: 'Approve', exact: true }).click();
    await page.waitForURL((url) => url.pathname === '/agentcc/mcp/connect/callback/', { timeout: UI_READY });
    await expect(page.getByText(`${OAUTH_APP.name} is connected.`, { exact: true })).toBeVisible({ timeout: UI_READY });
    await shot(page, '14-oauth-connected-callback');
    expect(await activeOAuthRows()).toEqual([{ scope: 'user', kind: 'oauth' }]);
    await page.getByRole('link', { name: 'Return to Integrations' }).click();
    await page.waitForURL((url) => url.pathname === PAGE_PATH && url.searchParams.get('app') === OAUTH_APP.id,
      { timeout: UI_READY });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByText('Connected', { exact: true }).first()).toBeVisible({ timeout: UI_READY });
    await shot(page, '15-oauth-connected-drawer');
  });

  await step('use its tool through the gateway with the signed-in person\'s own key', async () => {
    const tool = `${OAUTH_APP.id}__echo`;
    const made = await actor.api.post<{ result: { key: string; id: string } }>(
      '/agentcc/api-keys/', { name: `staging-mock-walk-${marker}` });
    await actor.api.post(`/agentcc/mcp/keys/${made.result.id}/personal/`, { personal: true });
    const req = await request.newContext();
    try {
      const rpc = async (session: string | undefined, message: object) => {
        const res = await req.post(`${E2E.gatewayUrl}/mcp/v/${OAUTH_APP.id}`, {
          headers: {
            Authorization: `Bearer ${made.result.key}`,
            'Content-Type': 'application/json',
            Accept: 'application/json, text/event-stream',
            ...(session ? { 'Mcp-Session-Id': session } : {}),
          },
          data: message,
        });
        const text = await res.text();
        const sse = (res.headers()['content-type'] ?? '').includes('text/event-stream');
        const payload = sse
          ? text.split('\n').filter((line) => line.startsWith('data:')).map((line) => line.slice(5).trim()).pop() ?? ''
          : text;
        return { status: res.status(), session: res.headers()['mcp-session-id'], body: payload ? JSON.parse(payload) : null };
      };
      let session: string | undefined;
      let seen = '';
      await expect.poll(async () => {
        const init = await rpc(undefined, { jsonrpc: '2.0', id: 1, method: 'initialize',
          params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'staging-mock-walk', version: '1' } } });
        if (init.status !== 200) { seen = `initialize ${init.status}`; return false; }
        await rpc(init.session, { jsonrpc: '2.0', method: 'notifications/initialized' });
        session = init.session;
        const probeCall = await rpc(session, { jsonrpc: '2.0', id: 2, method: 'tools/call',
          params: { name: tool, arguments: { text: marker } } });
        seen = JSON.stringify(probeCall.body).slice(0, 400);
        return !JSON.stringify(probeCall.body).includes('Unknown tool');
      }, { timeout: GATEWAY_SYNC, intervals: [3_000], message: () => `last answer: ${seen}` }).toBe(true);
      const call = await rpc(session, { jsonrpc: '2.0', id: 3, method: 'tools/call',
        params: { name: tool, arguments: { text: marker } } });
      expect(call.status, JSON.stringify(call.body)).toBe(200);
      expect(JSON.stringify(call.body)).toContain(`echo ok: {\\"text\\":\\"${marker}\\"}`);
      testInfo.annotations.push({ type: 'tool-answer', description: JSON.stringify(call.body).slice(0, 300) });
    } finally {
      await req.dispose();
    }
    // What the console shows for the connected app after a tool call.
    await page.goto(`${PAGE_PATH}?app=${OAUTH_APP.id}`, { waitUntil: 'domcontentloaded' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await shot(page, '16-oauth-after-tool-call');
  });

  await step('disconnect the sign-in app', async () => {
    await drawer.getByRole('button', { name: 'Disconnect', exact: true }).first().click();
    const confirm = page.getByRole('dialog', { name: `Disconnect ${OAUTH_APP.name}?` });
    await expect(confirm).toBeVisible({ timeout: UI_READY });
    await shot(page, '17-oauth-disconnect-confirm');
    const removed = page.waitForResponse((r) => r.request().method() === 'DELETE'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${OAUTH_APP.id}/add/`, { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Disconnect', exact: true }).click();
    expect((await removed).status()).toBe(200);
    await expect(drawer.getByText(`${OAUTH_APP.name} is not connected.`)).toBeVisible({ timeout: UI_READY });
    await shot(page, '18-oauth-disconnected');
    expect(await activeOAuthRows()).toEqual([]);
    expect((await catalogApp())?.servers).toEqual([]);
  });
});
