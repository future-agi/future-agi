import { test, expect } from '../../../lib/fixtures';
import { flowAnnotation } from '../../../lib/flow-meta';
import { walkShot } from '../../../lib/walk-shots';
import { profileTag } from '../../../lib/profile';
import { MCP_MOCK } from '../../../lib/public-network';
import { inspectMcpCatalog } from '../../../lib/mcp-catalog';
import { CONNECTORS, WALK_LAYOUTS, browseFromEmptyConnected, connectorRow, openConnectorMenu, setConnectorLayout } from '../../../lib/connector-walk-ui';

// The connector catalog walked as an organization admin would: find the
// API-key app, refuse a wrong key, connect it with the right one, run its
// read-only tool from the console's own tool runner, then disconnect it.
// Pinned off the code it drives:
// - CONNECTORS: paths.dashboard.gateway.integrations (frontend/src/routes/paths.js).
// - The grid row id is the app id (IntegrationsGrid.jsx getRowId); the sign-in
//   fixture's name contains this app's name, so rows are found by id.
// - The add and remove: POST and DELETE /agentcc/connectors/apps/{app}/add/
//   (frontend/src/utils/axios.js; futureagi/agentcc/urls_connector_catalog.py).
//   A key the upstream refuses is 400 connector_credential_rejected
//   (services/connector_tool_listing.py), shown on the key field as the app not
//   accepting the key (ConnectForm.jsx refusedKey), which keeps the masked key and
//   takes focus.
// - The runner: the connected drawer's "Try a tool" section (components/TryTool.jsx):
//   a form built from the tool's input schema, Run, and a result panel; POST
//   /agentcc/gateways/default/test-mcp-tool/ (hooks/useMCPConfig.js). Its "Open in
//   MCP tools" link reaches the MCP page tab (/dashboard/gateway/mcp?tab=playground,
//   playground/PlaygroundTab.jsx) on the same tool, with the typed arguments and
//   the last run carried in the tab's memory (playground/carriedRun.js; the
//   history entry holds only an id, cleared once read), and a "Back to <app>"
//   link to the drawer.
// - The disconnect confirm: "Disconnect {name}?" (AppDetailDrawer.jsx,
//   components/DisconnectLosses.jsx), then one settled end state in the drawer
//   in RemovalHoldNotice: only confirmed gateway removal plus fresh absence
//   permits Connect again. The drawer reports No connection shown, not a claim
//   that inventory alone proved the gateway stopped access.
// - The mock (lib/public-network.ts MCP_MOCK) answers only its fixed bearer in
//   this selection (stack/mcp-subfeature-selection.mjs connectors-browse), and
//   echo answers `echo ok: {"text":"<marker>"}` (mcp-mock tools.json).
const CATALOG_PATH = '/agentcc/connectors/catalog/';
const CONFIG_PATH = '/agentcc/gateways/default/config/';
const UPDATE_CONFIG = '/agentcc/gateways/default/update-config/';
const TEST_TOOL = '/agentcc/gateways/default/test-mcp-tool/';
const FRESH_SETUP = 'Connecting again starts a fresh setup. You will need to add the key again. Removed tool rules are not restored.';
const UI_READY = 60_000;
const GATEWAY_SYNC = 75_000;
const REJECTED = 'E2E Echo did not accept this API key. Enter a different key to try again.';
// The page's line while the organization's MCP setting is off
// (connectors/mcp-turn-on.js connectorsOffText, with the saved servers a
// turn-on activates when there are any); a connect that turns them on ends
// it in the same render as the drawer's connected state.
const OFF_LINE = /^Connectors are off for this organization\.( Connecting an app turns them on\.)?( Turning connectors on also activates the \d+ servers? already saved\.)?$/;

interface Envelope<T> { result: T }
interface CatalogApp { id: string; name: string; connected: boolean; servers: { server_id: string; connected: boolean }[] }


test('GW-E2E-039: an admin finds an API-key app, is told a wrong key is refused, connects it, runs its tool and disconnects it', {
  tag: ['@flow', profileTag('mcp'), '@mcp-subfeature-connectors-browse'],
  annotation: flowAnnotation({
    id: 'GW-E2E-039',
    area: 'gateway',
    userGoal: 'An organization admin finds an API-key app in the connector catalog, connects it with its key, runs one of its tools from the console and disconnects it',
    steps: [
      'open Gateway Connectors and search for the app by name',
      'open the app and read what it asks for',
      'enter a wrong key and connect',
      'enter the right key and connect',
      'in the connected app\'s drawer open Try a tool, pick the echo tool and run it with a minted marker',
      'open the same tool in MCP tools and come back to the drawer with the Back link',
      'back on Connectors, disconnect the app and confirm',
      'see the drawer settle with the scoped removal receipt; exercise Connected (0) and cold Back across the live layouts',
    ],
    backendChecks: [
      'a wrong key is refused 400 connector_credential_rejected and the catalog lists no server for the app',
      'the right key adds the app (201) and the saved gateway config holds its server at the mock URL with no clear-text key',
      'the tool run answers the minted marker through the gateway',
      'the disconnect answers 200 naming the removed server and revoked credential, and the catalog and config no longer hold it',
    ],
    browserChecks: [
      'Connect is disabled with an empty key and says to enter it; typing enables Connect',
      'the wrong key shows the refusal on the key field, keeps the masked key in it, focuses it and keeps Connect disabled for the same value, even after restoring it',
      'the disconnect explains the vendor key stays valid and the drawer confirms the configuration update with a fresh-setup note under Connect again, with no toast',
      'the Connected view lists the app after a confirmed add, then shows no confirmed connections with preserved facets after disconnect',
      'the drawer\'s runner shows Ran and the marker in its formatted result, and a raw view',
      'at 375 px the row shows View details and opens the full-width drawer with its Back button and key field inside the viewport',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Page load 60 + wrong key 60 + add 60 + gateway sync 75 + runner 60 + remove 60 + layouts 60.
  test.setTimeout(480_000);
  await testInfo.attach('mcp-profile', { body: JSON.stringify(inspectMcpCatalog()), contentType: 'application/json' });
  const appId = MCP_MOCK.appId;
  const appName = MCP_MOCK.appName;
  const marker = `e2e-gw39-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const wrongKey = `e2e-wrong-key-${Date.now().toString(36)}`;
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ appId, marker, organizationId: actor.organizationId }) });

  const catalogApp = async () => {
    const body = await actor.api.get<{ results: CatalogApp[] }>(CATALOG_PATH, { limit: 200 });
    return body.results.find((app) => app.id === appId);
  };
  expect((await catalogApp())?.servers, 'the worker org starts without the app').toEqual([]);

  const grid = page.getByTestId('integrations-grid');
  const row = connectorRow(page, appId);
  const search = page.getByRole('textbox', { name: 'Search apps' });
  const drawer = page.getByRole('dialog', { name: appName, exact: true });
  const keyField = drawer.getByLabel('API key', { exact: true });
  const connectButton = drawer.getByRole('button', { name: /^Connect( and turn on connectors)?$/ });
  const addPath = `/agentcc/connectors/apps/${appId}/add/`;
  let adds = 0;
  let runs = 0;
  page.on('request', (request) => {
    if (request.method() !== 'POST') return;
    const { pathname } = new URL(request.url());
    if (pathname === addPath) adds += 1;
    if (pathname === TEST_TOOL) runs += 1;
  });
  // Start with the real persisted switch off, not a browser-intercepted read.
  await actor.api.post(UPDATE_CONFIG, { mcp: { enabled: false } });
  expect((await actor.api.get<Envelope<{ mcp: { enabled: boolean } }>>(CONFIG_PATH)).result.mcp.enabled).toBe(false);
  await setConnectorLayout(page, WALK_LAYOUTS[0]);

  await test.step('UI: find the app by name and open it', async () => {
    await page.goto(CONNECTORS, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('heading', { level: 1, name: 'Connectors' })).toBeVisible({ timeout: UI_READY });
    await search.fill(appName);
    await expect(row.first()).toBeVisible({ timeout: UI_READY });
    await walkShot(page, testInfo, '039', '01-search');
    await expect(page.getByText(OFF_LINE)).toHaveCount(1, { timeout: UI_READY });
    await row.first().click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await drawer.getByRole('button', { name: /^(Continue with API key|Enter API key)$/, exact: true }).click();
    await expect(keyField).toHaveValue('', { timeout: UI_READY });
    await expect(connectButton).toBeDisabled();
    await expect(drawer.getByText('Enter the API key to connect.', { exact: true })).toBeVisible();
    await drawer.getByText('Key details', { exact: true }).click();
    await expect(keyField).toHaveAttribute('type', 'password');
    // The field says what to paste; how the key is sent is a quieter line under it.
    await expect(keyField).toHaveAttribute('placeholder', `Paste your ${appName} API key`);
    await expect(drawer.getByText('Sent as a bearer token')).toBeVisible({ timeout: UI_READY });
    await walkShot(page, testInfo, '039', '02-detail');
  });

  await test.step('UI and API: a wrong key is refused and nothing is added', async () => {
    await keyField.fill(wrongKey);
    await expect(connectButton).toBeEnabled({ timeout: UI_READY });
    const added = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${appId}/add/`, { timeout: UI_READY });
    await connectButton.click();
    const response = await added;
    expect(response.status()).toBe(400);
    expect((await response.json()).code).toBe('connector_credential_rejected');
    await expect(drawer.getByRole('alert').filter({ hasText: REJECTED })).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByText('HTTP 401')).toHaveCount(0);
    // The error is on the field, which keeps the masked key and takes focus.
    await expect(keyField).toHaveValue(wrongKey, { timeout: UI_READY });
    await expect(keyField).toHaveAttribute('type', 'password');
    await expect(keyField).toHaveAttribute('aria-invalid', 'true');
    await expect(keyField).toBeFocused();
    await expect(connectButton).toBeDisabled({ timeout: UI_READY });
    await keyField.press('Enter');
    await connectButton.scrollIntoViewIfNeeded();
    const bounds = await connectButton.boundingBox();
    if (!bounds) throw new Error('the disabled Connect button has no clickable bounds');
    await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    expect(adds).toBe(1);
    await keyField.fill(`${wrongKey}-edited`);
    await expect(connectButton).toBeEnabled();
    await keyField.fill(wrongKey);
    await expect(keyField).toHaveAttribute('type', 'password');
    await expect(connectButton).toBeDisabled();
    await keyField.press('Enter');
    expect(adds).toBe(1);
    await walkShot(page, testInfo, '039', '03-wrong-key');
    expect((await catalogApp())?.servers).toEqual([]);
  });

  await test.step('UI and API: the right key connects the app', async () => {
    await keyField.fill(MCP_MOCK.bearer);
    await expect(connectButton).toHaveText('Connect and turn on connectors');
    const added = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${appId}/add/`, { timeout: UI_READY });
    await connectButton.click();
    const response = await added;
    expect(response.status()).toBe(201);
    const answer = (await response.json()).result;
    expect(answer.server_id).toBe(appId);
    await expect(drawer.getByText(`${appName} is connected.`, { exact: true })).toBeVisible({ timeout: UI_READY });
    // Read at once, not polled: the line must already be gone when the drawer says connected.
    const offAfter = await page.getByText(OFF_LINE).count();
    await testInfo.attach('connectors-off-line', { contentType: 'application/json',
      body: JSON.stringify({ before: 1, after: offAfter, mcp_enabled: answer.mcp_enabled, mcp_turned_on: answer.mcp_turned_on }) });
    // An admin's add always leaves MCP on: it turns it on exactly when the page said it was off.
    expect(answer.mcp_enabled).toBe(true);
    expect(answer.mcp_turned_on).toBe(true);
    expect(answer.gateway_synced).toBe(true);
    expect(adds, 'one refusal and one successful add').toBe(2);
    expect(offAfter, 'no connectors-off line next to "connected"').toBe(0);
    await expect(connectButton).toHaveCount(0);
    await expect(drawer.getByText(/not live/)).toHaveCount(0);
    await expect(drawer.getByText(/^Sent (as|in)/)).toHaveCount(0);
    await walkShot(page, testInfo, '039', '04-connected');
    const { result } = await actor.api.get<Envelope<any>>(CONFIG_PATH);
    expect(result.mcp.enabled).toBe(true);
    expect(result.mcp.servers[appId].url).toBe(MCP_MOCK.catalogUrl);
    expect(JSON.stringify(result)).not.toContain(MCP_MOCK.bearer);
    await page.goBack();
    await expect(drawer).toBeHidden();
    await page.getByRole('button', { name: 'Connected (1)', exact: true }).click();
    await expect(grid.locator('.ag-row')).toHaveCount(1, { timeout: UI_READY });
    await row.click();
    await expect(drawer).toBeVisible();
  });

  await test.step('UI and API: the drawer runs the app\'s echo tool, and MCP tools links back to it', async () => {
    const tool = `${appId}__echo`;
    await expect.poll(async () => {
      const inv = await actor.api.get<Envelope<any>>('/agentcc/gateways/default/mcp-tools/');
      return JSON.stringify(inv.result).includes(tool);
    }, { timeout: GATEWAY_SYNC, intervals: [2_000] }).toBe(true);
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    const tryTool = drawer.getByRole('region', { name: 'Try a tool' });
    await tryTool.getByRole('button', { name: 'Try a tool', exact: true }).click({ timeout: UI_READY });
    const picker = tryTool.getByRole('combobox', { name: 'Tool' });
    // The runner starts on a tool that needs no approval; this walk runs echo.
    await picker.click({ timeout: UI_READY });
    // Each option carries the tool's access badge after its name ("echo Read").
    const menu = page.getByRole('listbox');
    const echo = menu.getByRole('option', { name: /^echo Read$/i });
    await expect(echo).toBeVisible();
    await echo.click({ timeout: UI_READY });
    await expect(picker).toHaveText(/^echoRead$|^echo Read$/i);
    const run = tryTool.getByRole('button', { name: 'Run', exact: true });
    // Run waits for the required text, and says so.
    await expect(run).toBeDisabled({ timeout: UI_READY });
    await expect(tryTool.getByText('Fill in text to run.')).toBeVisible({ timeout: UI_READY });
    await tryTool.getByLabel(/^text/i).fill(marker);
    await expect(run).toBeEnabled({ timeout: UI_READY });
    const ran = page.waitForResponse((r) => r.request().method() === 'POST'
      && new URL(r.url()).pathname === '/agentcc/gateways/default/test-mcp-tool/', { timeout: UI_READY });
    await run.click();
    const response = await ran;
    expect(response.status()).toBe(200);
    expect(JSON.stringify(await response.json())).toContain(`echo ok: {\\"text\\":\\"${marker}\\"}`);
    const result = tryTool.getByRole('status', { name: 'Result' });
    await expect(result.getByText('Ran', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(result.getByLabel('Formatted result')).toContainText(marker, { timeout: UI_READY });
    await expect(result.getByLabel('Raw result')).toHaveCount(0);
    await expect(result.getByRole('button', { name: 'Copy raw result' })).toHaveCount(0);
    await result.getByRole('button', { name: 'Show raw result' }).click();
    await expect(result.getByLabel('Raw result')).toContainText(marker);
    await expect(result.getByRole('button', { name: 'Copy raw result' })).toBeVisible();
    await expect(tryTool.getByRole('link', { name: 'MCP > Virtual servers' })).toHaveAttribute(
      'href', '/dashboard/gateway/mcp?tab=virtual');
    await walkShot(page, testInfo, '039', '05-tool-run');
    // The MCP tools page opens on the same tool with the typed value and this
    // run's result, and links back to this drawer.
    await tryTool.getByRole('link', { name: 'Open in MCP tools' }).click();
    await expect(page.getByRole('link', { name: `Back to ${appName}` })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('combobox', { name: 'Tool' })).toHaveValue(/^echo$/i, { timeout: UI_READY });
    await expect(page.getByLabel(/^text/i)).toHaveValue(marker);
    await expect(page.getByLabel('Arguments (JSON)')).toHaveCount(0);
    await expect(page.getByText(/^Submitted tool: echo$/i)).toBeVisible();
    await expect(page.getByLabel('Submitted arguments')).toContainText(marker);
    await expect(page.getByLabel('Result part 1')).toContainText(marker);
    expect(runs, 'MCP handoff did not submit the draft').toBe(1);
    expect(new URL(page.url()).search).not.toContain(marker);
    expect(await page.evaluate(() => JSON.stringify(window.history.state))).not.toContain(marker);
    await walkShot(page, testInfo, '039', '05-tool-run-mcp-page');
    await expect(page.getByRole('link', { name: `Back to ${appName}` })).toHaveAttribute('href', new RegExp(`^${CONNECTORS}\\?app=${appId}(?:&|$)`));
    await page.goBack();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
  });

  await test.step('UI and API: disconnect the app', async () => {
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await drawer.getByRole('button', { name: 'Disconnect app', exact: true }).click();
    const confirm = page.getByRole('dialog', { name: `Disconnect ${appName}?` });
    await expect(confirm).toBeVisible({ timeout: UI_READY });
    await expect(confirm.getByText(/^Future AGI removes the stored key\. This does not revoke it at .+ account settings\.$/)).toBeVisible();
    await expect(confirm.getByText(FRESH_SETUP, { exact: true })).toBeVisible();
    await expect(confirm.getByText(/Agents may still have access until the gateway confirms the change\./)).toBeVisible();
    await expect(confirm.getByText(/^Virtual servers may lose this app’s tools\./)).toBeVisible();
    await walkShot(page, testInfo, '039', '06-disconnect-confirm');
    const removed = page.waitForResponse((r) => r.request().method() === 'DELETE'
      && new URL(r.url()).pathname === `/agentcc/connectors/apps/${appId}/add/`, { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Disconnect app', exact: true }).click();
    const response = await removed;
    expect(response.status()).toBe(200);
    const { result } = await response.json();
    expect(result.removed_servers).toEqual([appId]);
    expect(result.revoked_credentials).toHaveLength(1);
    expect(result.gateway_synced).toBe(true);
    expect(Number.isFinite(result.version)).toBe(true);
    const notice = drawer.getByTestId('drawer-notice');
    const said = `The organization's saved setup for ${appName} was removed.`;
    await expect(notice.getByText(said, { exact: true })).toHaveCount(1, { timeout: UI_READY });
    await expect(notice.getByText('The gateway confirmed the configuration update.', { exact: true })).toBeVisible();
    await expect(notice.getByTestId('drawer-disconnect-state')).toHaveText('No connection shown');
    // The legacy removalResult helper's sentence is not the hold receipt.
    await expect(drawer.getByText(`Disconnected. Agents can no longer use ${appName}.`, { exact: true })).toHaveCount(0);
    await expect(drawer.getByText('Not connected', { exact: true })).toHaveCount(0);
    await expect(page.locator('.notistack-SnackbarContainer').getByText(said)).toHaveCount(0);
    const connectAgain = drawer.getByRole('button', { name: 'Connect again', exact: true });
    await expect(connectAgain).toBeVisible();
    await expect(connectAgain.locator('..').getByText(FRESH_SETUP, { exact: true })).toBeVisible();
    await expect(drawer.getByRole('button', { name: /^(Retry disconnect|Set up again|Disconnect app)$/ })).toHaveCount(0);
    await expect(keyField).toHaveCount(0);
    await walkShot(page, testInfo, '039', '06-disconnected');
    expect((await catalogApp())?.servers).toEqual([]);
    const saved = await actor.api.get<Envelope<any>>(CONFIG_PATH);
    expect(saved.result.mcp?.servers?.[appId]).toBeUndefined();
    const rows = await probe.pg<{ active: number }>(
      `SELECT count(*)::int AS active FROM agentcc_mcp_credential
        WHERE organization_id = $1 AND server_id = $2 AND status = 'active'`, [actor.organizationId, appId]);
    expect(rows).toEqual([{ active: 0 }]);
    // Connect again opens the key form again, empty.
    await connectAgain.click();
    await expect(keyField).toHaveValue('', { timeout: UI_READY });
    await expect(connectAgain).toHaveCount(0);
  });

  for (const [layout, extra375] of [...WALK_LAYOUTS.map((layout) => [layout, false] as const), [WALK_LAYOUTS[1], true] as const]) {
    const width = extra375 ? 375 : Number(layout.viewport);
    const tag = `${width}-${layout.theme}`;
    await test.step(`${tag}: check empty Connected, retained facets and the key form`, async () => {
      await setConnectorLayout(page, layout);
      if (extra375) await page.setViewportSize({ width, height: 812 });
      const params = new URLSearchParams({ q: appName, availability: 'available' });
      await page.goto(`${CONNECTORS}?${params}`, { waitUntil: 'domcontentloaded' });
      await expect(row).toBeVisible({ timeout: UI_READY });
      const availability = await openConnectorMenu(page, 'Availability');
      await expect(availability.getByRole('option', { name: 'Available to add', selected: true })).toBeVisible();
      await expect(availability.getByRole('option', { name: 'Not available in this release', exact: true })).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(availability).toBeHidden();
      const auth = await openConnectorMenu(page, 'Auth');
      await auth.getByRole('option', { name: 'API key', exact: true }).press('Enter');
      await expect(auth).toBeHidden();
      const browse = await browseFromEmptyConnected(page);
      await expect(page.getByText('Connectors are on for this organization.', { exact: true })).toBeVisible();
      await browse.click();
      await expect(search).toHaveValue(appName);
      await expect(page.getByRole('combobox', { name: 'Availability' })).toHaveText('Availability: Available to add');
      await expect(page.getByRole('combobox', { name: 'Auth' })).toHaveText('Auth: API key');
      await expect(row).toBeVisible();
      const listAddress = new URL(page.url());
      listAddress.searchParams.set('app', appId);
      await page.goto(listAddress.href, { waitUntil: 'domcontentloaded' });
      await expect(drawer).toBeVisible({ timeout: UI_READY });
      const back = drawer.getByRole('button', { name: 'Back to Connectors', exact: true });
      await drawer.getByRole('button', { name: /^(Continue with API key|Enter API key)$/, exact: true }).click();
      await expect(keyField).toHaveValue('');
      await expect(connectButton).toBeDisabled();
      if (width < 600) {
        await expect.poll(async () => {
          const bounds = await drawer.boundingBox();
          return bounds && { x: Math.round(bounds.x), width: Math.round(bounds.width) };
        }).toEqual({ x: 0, width });
        for (const control of [back, keyField]) {
          await control.scrollIntoViewIfNeeded();
          await expect(control).toBeInViewport({ ratio: 0.99 });
        }
      }
      await walkShot(page, testInfo, '039', `${tag}-key-form`, extra375 ? [] : [layout], { colorScheme: layout.theme });
      await page.goBack();
      await expect(drawer).toBeHidden();
      await expect(search).toBeFocused();
      await expect(search).toHaveValue(appName);
      expect(adds).toBe(2);
      expect(runs).toBe(1);
    });
  }
});
