import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';
import {
  AGENT_ID,
  ENV_A,
  ENV_B,
  SOURCE_RUN_ID,
  SOURCE_RUN_NUMBER,
  agentRow,
  environmentRow,
  epoch,
  epochList,
  launchOptions,
  type Env,
  type Ids,
} from './epochs-page.payload';

// The isolated E2E stack has no builder and no simulation runner, so it cannot hold
// an epoch, a second environment or a finished run. Stub only those reads here, as
// SIM-E2E-008, 040 and 041 do: the epoch list, the environments and agents lists the
// page's menus read (the epoch list's own `environments` fills the Environment menu), the epoch's own read and the run's launch options. The stubs live
// in epochs-page.payload.ts, which the frontend suite parses with the generated
// contract (epochsPageStubs.test.ts), so they cannot drift from the API. The
// capabilities answer is the stack's own, and the flow asserts it grants Epoch: a
// self-hosted stack allows it (fix_my_agent is not oss_locked: tfc/capabilities/service.py).
// The navbar, the Epochs page, its grouping and filter, the drawer and the launch
// dialog are the product's own.
// Known limit: this proves the page's requests and the rows it draws from the reads,
// not the server's search, environment filter or environment_counts. That is
// futureagi/simulate/tests/test_agent_fix_api.py.

// Browser-side waits: one navigation's first paint or one filter's read, not a stage.
// The local stack slows several-fold beside other workers.
const UI_READY = 60_000;

const EPOCHS_PATH = '/dashboard/simulate/improvements';
const detailPath = (env: Env, id: string) => `/dashboard/simulate/environments/${env.id}/improvements/${id}`;

type Json = Record<string, unknown>;
type Asked = { environmentId: string | null; state: string | null; search: string | null };

const endsWith = (suffix: string) => (url: URL) => url.pathname.endsWith(suffix);

const mintIds = (): Ids => ({ epoch: randomUUID(), candidate: randomUUID() });

async function stubApi(page: Page, epochs: Json[]) {
  const asked: Asked[] = [];
  const optionsFor: string[] = [];
  const launched: unknown[] = [];

  // The list, narrowed by the environment the request names, newest first: the stub
  // keeps only that environment's epochs, so a wrong request shows wrong rows.
  await page.route(endsWith('/simulate/api/agent-fix-runs/'), (route) => {
    if (route.request().method() !== 'GET') {
      // A launch from this page would start a real epoch; none may be sent.
      launched.push(route.request().postDataJSON());
      return route.abort();
    }
    const params = new URL(route.request().url()).searchParams;
    const environmentId = params.get('environment_id');
    asked.push({ environmentId, state: params.get('state'), search: params.get('search') });
    return route.fulfill({ json: epochList(epochs.filter((e) => !environmentId || e.environment_id === environmentId), [ENV_A, ENV_B]) });
  });
  for (const e of epochs) {
    await page.route(endsWith(`/simulate/api/agent-fix-runs/${e.id}/`), (route) => route.fulfill({ json: e }));
  }
  await page.route(endsWith('/simulate/api/agent-fix-runs/launch-options/'), (route) => {
    optionsFor.push(new URL(route.request().url()).searchParams.get('source_run_id') ?? '');
    return route.fulfill({ json: launchOptions() });
  });
  // With the agent's id, its one environment and that environment's newest run, which
  // New epoch starts from; without, both.
  await page.route(endsWith('/simulate/api/harness-environments/'), (route) => {
    const forAgent = new URL(route.request().url()).searchParams.get('agent_definition_id');
    const run = { id: SOURCE_RUN_ID, number: SOURCE_RUN_NUMBER };
    const results = forAgent === AGENT_ID ? [environmentRow(ENV_A, run)] : [environmentRow(ENV_A, run), environmentRow(ENV_B, null)];
    return route.fulfill({ json: { count: results.length, next: null, previous: null, results } });
  });
  await page.route(endsWith('/simulate/agent-definitions/'), (route) =>
    route.fulfill({ json: { count: 1, next: null, previous: null, results: [agentRow(ENV_A)] } }),
  );
  return { asked, optionsFor, launched };
}

test('SIM-E2E-050: a developer finds every Epoch of the workspace on one page, narrows it to an environment, opens one and starts a new one', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-050', area: 'simulate',
    userGoal: 'A developer opens Epochs from the Simulate menu, sees the epochs of every environment under their environment, narrows them to one environment, opens one, and starts a new one from New epoch without leaving the page: the Run Epoch setup appears under the agent they pick',
    steps: ['read the Simulate menu\'s Epochs item', 'open it', 'read the groups and rows', 'choose Booking Assistant, All environments, then Customer Support Line',
            'open the newest epoch', 'return through the menu', 'press New epoch', 'choose the agent', 'press Run Epoch'],
    browserChecks: [
      'the browser receives HTTP 200 from the capabilities endpoint with fix_my_agent allowed',
      'the Simulate menu has an Epochs item that opens /dashboard/simulate/improvements',
      'the list is asked with no environment, and the page shows exactly two group headers, "Customer Support Line · 2 epochs" and "Booking Assistant · 3 epochs"',
      'the five rows follow their groups, not the order the list sent them in',
      'the Environment menu offers All environments, Customer Support Line and Booking Assistant',
      'choosing Booking Assistant asks for that environment and shows exactly its three rows under one header',
      'choosing All environments asks for none and shows the five rows again',
      'choosing Customer Support Line shows exactly its two rows under one header',
      'the newest epoch\'s row opens its page in its own environment, where the environment crumb names Customer Support Line',
      'the epoch page\'s Epochs crumb returns to the Epochs page with the Customer Support Line filter still applied: its two rows only',
      'the Epochs menu item returns to the page with the five rows',
      'New epoch opens a drawer whose Run Epoch is disabled until an agent is chosen',
      'choosing the agent reads the launch options of its environment\'s newest run and shows the Run Epoch setup in the same drawer, with Run Epoch enabled',
      'Run Epoch sends one launch for that run from the same drawer; the test stops it before it reaches the server',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // 12 browser waits, each its own UI_READY: 12 × 60s = 720s, plus 60s headroom (780s)
  // so a slow run fails on the wait that ran out.
  test.setTimeout(780_000);
  // Epoch numbers the page names its rows by, minted so no other row matches. The list
  // sends them newest first, with the two environments interleaved.
  const base = 100_000 + (Date.now() % 800_000);
  const ids = { a1: mintIds(), b1: mintIds(), b2: mintIds(), a2: mintIds(), b3: mintIds() };
  const a1 = epoch(ids.a1, base + 5, ENV_A, '2026-11-28T10:00:00Z');
  const b1 = epoch(ids.b1, base + 4, ENV_B, '2026-11-27T10:00:00Z');
  const b2 = epoch(ids.b2, base + 3, ENV_B, '2026-11-26T10:00:00Z');
  const a2 = epoch(ids.a2, base + 2, ENV_A, '2026-11-25T10:00:00Z');
  const b3 = epoch(ids.b3, base + 1, ENV_B, '2026-11-24T10:00:00Z');
  const name = (e: Json) => `Epoch ${e.number}`;
  await testInfo.attach('seeded', {
    body: JSON.stringify({ organizationId: actor.organizationId, envs: [ENV_A.id, ENV_B.id], epochs: [a1, b1, b2, a2, b3].map((e) => e.id) }),
    contentType: 'application/json',
  });

  const menu = page.locator('nav a[href^="/dashboard/simulate/"]');
  const epochsItem = page.locator(`nav a[href="${EPOCHS_PATH}"]`);
  const table = page.getByRole('table', { name: 'Epochs' });
  const rows = table.getByRole('link', { name: /^Epoch \d+$/ });
  const headers = table.locator('[data-testid^="epoch-group-"]');
  const header = (env: Env, n: number) => new RegExp(`^${env.name}\\s*· ${n} epochs$`);
  const environment = page.getByRole('combobox', { name: 'Environment' });

  await test.step('ui: check 1, the Simulate menu has Epochs, and the stack grants it', async () => {
    const [capabilities] = await Promise.all([
      page.waitForResponse(
        (res) => res.request().method() === 'GET' && new URL(res.url()).pathname.endsWith('/api/capabilities/'),
        { timeout: UI_READY },
      ),
      page.goto('/dashboard/simulate/environments'),
    ]);
    expect(capabilities.status()).toBe(200);
    expect((await capabilities.json()).features?.fix_my_agent?.allowed, 'backend fix_my_agent grant').toBe(true);
    await expect(epochsItem).toHaveText('Epochs', { timeout: UI_READY });
    await expect(menu.filter({ hasText: 'Epochs' })).toHaveCount(1);
  }, { timeout: UI_READY });

  const seen = await stubApi(page, [a1, b1, b2, a2, b3]);
  const asked = () => seen.asked.map((a) => a.environmentId);
  // Only the click: a choice already listed once is served from the page's cache, so no
  // request may follow it. Each step asserts the rows; the requests seen are checked in
  // check 6, once every filter has been used.
  const filterTo = async (label: string) => {
    await environment.click();
    await page.getByRole('option', { name: label, exact: true }).click();
  };

  await test.step('ui: check 2, the menu item opens the Epochs page', async () => {
    await epochsItem.click();
    await expect(page).toHaveURL(exactPath(EPOCHS_PATH), { timeout: UI_READY });
    await expect(page.getByText('Every epoch across your environments.', { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 3, every epoch sits under its environment', async () => {
    await expect(headers).toHaveText([header(ENV_A, 2), header(ENV_B, 3)], { timeout: UI_READY });
    // Grouped, not as the list sent them (a1, b1, b2, a2, b3).
    await expect(rows).toHaveText([name(a1), name(a2), name(b1), name(b2), name(b3)], { timeout: UI_READY });
    expect(asked()).toContain(null);
  }, { timeout: UI_READY });

  await test.step('ui: check 4, choosing an environment narrows the list to it', async () => {
    await environment.click();
    await expect(page.getByRole('option')).toHaveText(['All environments', ENV_A.name, ENV_B.name], { timeout: UI_READY });
    await page.keyboard.press('Escape');
    await filterTo(ENV_B.name);
    await expect(headers).toHaveText([header(ENV_B, 3)], { timeout: UI_READY });
    await expect(rows).toHaveText([name(b1), name(b2), name(b3)], { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 5, All environments lists every epoch again', async () => {
    await filterTo('All environments');
    await expect(headers).toHaveText([header(ENV_A, 2), header(ENV_B, 3)], { timeout: UI_READY });
    await expect(rows).toHaveText([name(a1), name(a2), name(b1), name(b2), name(b3)], { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 6, the other environment narrows it to its own', async () => {
    await filterTo(ENV_A.name);
    await expect(headers).toHaveText([header(ENV_A, 2)], { timeout: UI_READY });
    await expect(rows).toHaveText([name(a1), name(a2)], { timeout: UI_READY });
    await expect.poll(() => new Set(asked()), { timeout: UI_READY }).toEqual(new Set([null, ENV_B.id, ENV_A.id]));
    // No status and no search was sent: only the environment narrowed the list.
    expect(seen.asked.every((a) => a.state === null && a.search === null)).toBe(true);
  }, { timeout: UI_READY });

  await test.step('ui: check 7, a row opens its epoch in its environment', async () => {
    await table.getByRole('link', { name: name(a1), exact: true }).click();
    await expect(page).toHaveURL(exactPath(detailPath(ENV_A, ids.a1.epoch)), { timeout: UI_READY });
    await expect(page.getByTestId('epoch-environment-crumb')).toHaveText(ENV_A.name, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 7b, the Epochs crumb returns to the page with the environment filter still applied', async () => {
    const crumb = page.getByTestId('epoch-epochs-crumb');
    await expect(crumb).toHaveText('Epochs', { timeout: UI_READY });
    await expect(crumb).toHaveAttribute('href', `${EPOCHS_PATH}?environment=${ENV_A.id}`, { timeout: UI_READY });
    await crumb.click();
    await expect(page).toHaveURL(exactPath(`${EPOCHS_PATH}?environment=${ENV_A.id}`), { timeout: UI_READY });
    await expect(environment).toHaveText(ENV_A.name, { timeout: UI_READY });
    await expect(headers).toHaveText([header(ENV_A, 2)], { timeout: UI_READY });
    await expect(rows).toHaveText([name(a1), name(a2)], { timeout: UI_READY });
    // Open the epoch again: the next check returns through the menu from its page.
    await table.getByRole('link', { name: name(a1), exact: true }).click();
    await expect(page).toHaveURL(exactPath(detailPath(ENV_A, ids.a1.epoch)), { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 8, the menu item returns to the page with every epoch', async () => {
    await epochsItem.click();
    await expect(page).toHaveURL(exactPath(EPOCHS_PATH), { timeout: UI_READY });
    await expect(rows).toHaveText([name(a1), name(a2), name(b1), name(b2), name(b3)], { timeout: UI_READY });
  }, { timeout: UI_READY });

  // The New epoch drawer, before and after an agent is picked: its title stays.
  const drawer = page.getByRole('dialog').filter({ has: page.getByText('New epoch', { exact: true }) });
  const runEpoch = drawer.getByRole('button', { name: 'Run Epoch', exact: true });
  await test.step('ui: check 9, New epoch holds Run Epoch until an agent is chosen', async () => {
    await page.getByRole('button', { name: 'New epoch', exact: true }).click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(runEpoch).toBeDisabled({ timeout: UI_READY });
    expect(seen.optionsFor).toEqual([]);
  }, { timeout: UI_READY });

  await test.step('ui: check 10, choosing the agent sets the epoch up in the same drawer', async () => {
    await drawer.getByRole('combobox', { name: 'Agent' }).click();
    await page.getByRole('option').filter({ hasText: ENV_A.agent }).click();
    await expect(runEpoch).toBeEnabled({ timeout: UI_READY });
    // The Run Epoch setup, under the agent field: its Runs in row and its cases.
    await expect(
      drawer.getByText(`${ENV_A.name} · from Run ${SOURCE_RUN_NUMBER}`, { exact: true }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('button', { name: 'Choose cases' })).toBeVisible({ timeout: UI_READY });
    expect(new Set(seen.optionsFor)).toEqual(new Set([SOURCE_RUN_ID]));
  }, { timeout: UI_READY });

  await test.step('ui: check 11, Run Epoch starts it from the drawer, from that run', async () => {
    await runEpoch.click();
    await expect.poll(() => seen.launched.length, { timeout: UI_READY }).toBe(1);
    expect(seen.launched[0]).toMatchObject({ source_run_id: SOURCE_RUN_ID });
    // No second drawer: the setup was this one.
    await expect(page.getByRole('dialog').filter({ hasText: `Run Epoch on ${ENV_A.agent}` })).toHaveCount(0);
  }, { timeout: UI_READY });
});
