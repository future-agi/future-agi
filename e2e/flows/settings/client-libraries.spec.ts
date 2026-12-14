import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.keys.generateSecretKey and endpoints.accounts.clients.
const CREATE_KEY = '/accounts/key/generate_secret_key/';
const USER_INFO = '/accounts/user-info/';
const CLIENTS_API = '/accounts/clients/';
// frontend/src/routes/paths.js paths.dashboard.settings.developer.
const PAGE = '/dashboard/settings/developer';
// e2e/README.md: first-paint budget for browser waits.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

const TEST_VERSION = '0.9.1';
const TEST_UA = `futureagi-python-handwritten/${TEST_VERSION} (e2e-extra-text-never-stored)`;

type CreatedKey = {
  key_id: string;
  key_name: string;
  api_key: string;
  secret_key: string;
};
type CreatedEnvelope = { status: boolean; result: CreatedKey };

type ClientRow = {
  id: string;
  name: string;
  package: string;
  version: string;
  status: string;
  last_seen_at: string;
};
type ClientsResponse = {
  window_days: number;
  clients: ClientRow[];
  notice: unknown;
  registry: Array<{ id: string; status: string }>;
};

test('SET-E2E-006: keyed API traffic appears in Settings Developer Client libraries without a banner when nothing is deprecated', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-006',
    area: 'settings',
    userGoal: 'Send an API-key request with a Future AGI client User-Agent and see the detected client library, version, and Current status on Settings → Developer with no deprecation banner.',
    steps: [
      'create a workspace API key through the public key generation API',
      'send a keyed GET request carrying User-Agent futureagi-python-handwritten/0.9.1 with trailing extra text',
      'verify Postgres accounts_clientusage stores only the allowlisted client id and parsed version',
      'verify GET /accounts/clients/ returns Python SDK modules 0.9.1 as current with null notice',
      'open Settings → Developer and verify the Client libraries row, Current status, CLI footer, and absence of a deprecation banner',
    ],
    backendChecks: [
      'accounts_clientusage persists client_id=python-handwritten and version=0.9.1 for the actor workspace without storing trailing User-Agent text',
      'GET /accounts/clients/ returns Python SDK modules 0.9.1 with status current, window_days 30, and notice null',
    ],
  }),
}, async ({ page, actor, probe, request }, testInfo) => {
  test.setTimeout(240_000);

  const keyName = `e2e-client-lib-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = (await actor.api.post<CreatedEnvelope>(CREATE_KEY, {
    key_name: keyName,
  })).result;

  await testInfo.attach('seeded-client-usage-context', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      keyId: created.key_id,
      keyName: created.key_name,
      expectedClientId: 'python-handwritten',
      expectedVersion: TEST_VERSION,
    }),
  });

  await test.step('API: keyed GET with allowlisted User-Agent succeeds', async () => {
    const response = await request.get(`${E2E.apiUrl}${USER_INFO}`, {
      headers: {
        'X-Api-Key': created.api_key,
        'X-Secret-Key': created.secret_key,
        'User-Agent': TEST_UA,
      },
    });
    expect(response.status()).toBe(200);
  });

  await test.step('storage: accounts_clientusage stores only allowlisted id and parsed version', async () => {
    const rows = await probe.pg<{ client_id: string; version: string }>(
      `SELECT client_id, version FROM accounts_clientusage
       WHERE workspace_id = $1 AND client_id = $2
       ORDER BY last_seen_at DESC`,
      [actor.workspaceId, 'python-handwritten'],
    );
    expect(rows).toEqual([
      { client_id: 'python-handwritten', version: TEST_VERSION },
    ]);
  });

  await test.step('API: GET /accounts/clients/ returns Python SDK modules as current with no notice', async () => {
    const payload = await actor.api.get<ClientsResponse>(CLIENTS_API);
    expect(payload.window_days).toBe(30);
    expect(payload.notice).toBeNull();
    const row = payload.clients.find(item => item.id === 'python-handwritten');
    expect(row).toMatchObject({
      id: 'python-handwritten',
      name: 'Python SDK modules',
      package: 'futureagi',
      version: TEST_VERSION,
      status: 'current',
    });
  });

  await test.step('UI: Settings → Developer shows Client libraries row and no deprecation banner', async () => {
    await page.goto(PAGE, { waitUntil: 'domcontentloaded' });
    await ui(page.getByRole('heading', { name: 'Developer', exact: true })).toBeVisible();
    await ui(page.getByText('Client libraries', { exact: true })).toBeVisible();

    const table = page.getByRole('table', { name: 'Client libraries' });
    await ui(table).toBeVisible();
    const row = table.locator('tbody tr', { hasText: 'Python SDK modules' });
    await ui(row).toBeVisible();
    await ui(row.getByText('futureagi', { exact: true })).toBeVisible();
    await ui(row.getByText(TEST_VERSION, { exact: true })).toBeVisible();
    await ui(row.getByText('Current', { exact: true })).toBeVisible();
    await ui(row.locator('td').last()).toContainText(/just now|second|minute|ago/i);

    await expect(page.locator('[data-notice-tone]')).toHaveCount(0);
    await expect(page.getByText(/fixes stop/i)).toHaveCount(0);
    await ui(page.getByText('fagi doctor --clients', { exact: true })).toBeVisible();
  });
});
