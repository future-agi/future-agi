import { test, expect } from '../../../lib/fixtures';
import { flowAnnotation } from '../../../lib/flow-meta';
import { walkShot } from '../../../lib/walk-shots';
import { ApiError } from '../../../lib/api-client';
import { profileTag } from '../../../lib/profile';
import { CONNECTORS, WALK_LAYOUTS, connectorRow, openConnectorMenu, setConnectorLayout } from '../../../lib/connector-walk-ui';

// A held Microsoft app in the real catalogue, as an organization admin finds it.
// Pinned off the code it drives:
// - The hold: futureagi/agentcc/services/microsoft_connect_gate.py (CODE
//   microsoft_coming_soon, "Microsoft connections are not available in this
//   release."); the catalog lists such an app with status coming_soon and no
//   default provider (services/connector_catalog.py).
// - The page: a held app keeps its row, with a "Not available in this release" chip, the plain
//   reason ("Microsoft sign-in is not open in this deployment yet.",
//   catalog-model.js heldReason), and a link to add a custom MCP server.
//   At 390 px the App cell shows those plus View details (IntegrationsGrid.jsx).
//   The drawer gives the same reason and link, with no Connect, Sign in or key field (AppDetailDrawer.jsx).
// - The add refuses it, as the build's Google and Microsoft apps switch
//   (AGENTCC_MCP_K2_APPS_ENABLED, read here from the console's MCP status,
//   features.k2_apps) decides: while it is off, as the mcp-catalog profile
//   ships, the route gate answers every direct catalog or add link of the app
//   as an unknown app, 404 code not_found, before sign-in is even checked
//   (futureagi/agentcc/mcp_features.py MCPSubfeatureMiddleware and K2_IDS;
//   tests/test_mcp_subfeature_flags.py test_k2_detail_and_add_hidden_before_auth),
//   while the listing keeps the app as unavailable. Every provider the app
//   declares signs in with OAuth, so the gate also hides it while upstream
//   sign-in (features.upstream_oauth) is off (mcp_features.py
//   provider_visible). Only with both on does the add reach the catalog, and
//   the hold refuses it 409 (services/connector_catalog.py add_connector).
// The mcp-catalog profile serves the catalogue the build bundles, no mock;
// every request to a host outside the stack is aborted.
const CATALOG_PATH = '/agentcc/connectors/catalog/';
const MCP_STATUS = '/agentcc/gateways/default/mcp-status/';
const HELD_ID = 'microsoft-teams';
const HELD_TEXT = 'Not available in this release';
const HELD_REASON = 'Microsoft sign-in is not open in this deployment yet.';
const CUSTOM_SERVER_HREF = '/dashboard/gateway/mcp?tab=servers&add=1';
const UI_READY = 60_000;

interface CatalogApp { id: string; name: string; status?: string; default_provider: string | null }


test('GW-E2E-041: an admin finds a Microsoft app unavailable in this release and cannot connect it', {
  tag: ['@flow', profileTag('mcp-catalog')],
  annotation: flowAnnotation({
    id: 'GW-E2E-041',
    area: 'gateway',
    userGoal: 'An organization admin looking for a Microsoft app sees that it is not available in this release, with the reason, and is offered no way to connect it',
    steps: [
      'open Gateway Connectors and search for Microsoft Teams',
      'read the row\'s status',
      'open the app and read its drawer',
    ],
    backendChecks: [
      'the catalog lists Microsoft Teams as coming_soon with no default provider',
      'adding it through the catalog add is refused (404 not_found while the Google and Microsoft apps switch or upstream sign-in is off, 409 while both are on) and the catalog still lists no server for it',
    ],
    browserChecks: [
      'the row reads Not available in this release, shows the Microsoft reason and links to add a custom MCP server; at 390 px all three remain visible with a separate View details cue',
      'the drawer opens by keyboard and shows Not available in this release, the reason and the same link, with no connection controls; browser Back closes it',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  await page.route((url) => !['localhost', '127.0.0.1'].includes(url.hostname), (route) => route.abort());
  const body = await actor.api.get<{ results: (CatalogApp & { servers: unknown[] })[] }>(CATALOG_PATH,
    { q: 'Microsoft Teams', limit: 200 });
  const held = body.results.find((app) => app.id === HELD_ID);
  expect(held, 'the bundled catalogue lists Microsoft Teams').toBeTruthy();
  expect({ status: held!.status, defaultProvider: held!.default_provider })
    .toEqual({ status: 'coming_soon', defaultProvider: null });
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ appId: HELD_ID, organizationId: actor.organizationId }) });

  const row = connectorRow(page, HELD_ID);
  const drawer = page.getByRole('dialog', { name: held!.name, exact: true });
  const controls = /^(Connect(?: and turn on connectors)?|Connect .+|Sign in to .+|Save key)$/;
  for (const layout of WALK_LAYOUTS) {
    const tag = `${layout.viewport}-${layout.theme}`;
    await test.step(`${tag}: find the held app, open it with Enter and go Back`, async () => {
      await setConnectorLayout(page, layout);
      await page.goto(CONNECTORS, { waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('heading', { level: 1, name: 'Connectors' })).toBeVisible({ timeout: UI_READY });
      await page.getByRole('textbox', { name: 'Search apps' }).fill('Microsoft Teams');
      const menu = await openConnectorMenu(page, 'Availability');
      const heldOption = menu.getByRole('option', { name: HELD_TEXT, exact: true });
      await expect(heldOption).toBeVisible();
      await heldOption.click();
      await expect(row).toHaveCount(1, { timeout: UI_READY });
      const status = row.getByText(HELD_TEXT, { exact: true });
      const reason = row.getByText(HELD_REASON, { exact: layout.viewport === '390' });
      const details = row.getByRole('button', { name: `View details for ${held!.name}`, exact: true });
      const customServer = row.getByRole('link', { name: 'Use a custom MCP server' });
      await expect(status).toBeVisible();
      await expect(reason).toBeVisible();
      await expect(details).toHaveText('View details');
      await expect(customServer).toHaveAttribute('href', CUSTOM_SERVER_HREF);
      await expect(row.getByRole('button', { name: controls })).toHaveCount(0);
      if (layout.viewport === '390') {
        // Intersection checks catch clipping that toBeVisible alone would miss.
        for (const target of [status, reason, details, customServer]) {
          await target.scrollIntoViewIfNeeded();
          await expect(target).toBeInViewport({ ratio: 0.99 });
        }
      }
      await walkShot(page, testInfo, '041', '31-held-row', [layout], { reportName: `${tag}-31-held-row`, colorScheme: layout.theme });
      await details.press('Enter');
      await expect(drawer).toBeVisible({ timeout: UI_READY });
      await expect(page).toHaveURL((url) => url.searchParams.get('app') === HELD_ID);
      await expect(drawer.getByText(HELD_TEXT, { exact: true })).toBeVisible();
      await expect(drawer.getByText(HELD_REASON, { exact: true })).toBeVisible();
      await expect(drawer.getByRole('link', { name: 'Use a custom MCP server' })).toHaveAttribute('href', CUSTOM_SERVER_HREF);
      await expect(drawer.getByRole('button', { name: controls })).toHaveCount(0);
      await expect(drawer.getByRole('button', { name: 'Back to Connectors', exact: true })).toBeVisible();
      await expect(drawer.locator('input[type="password"]')).toHaveCount(0);
      await walkShot(page, testInfo, '041', '32-held-drawer', [layout], { reportName: `${tag}-32-held-drawer`, colorScheme: layout.theme });
      await page.goBack();
      await expect(drawer).toBeHidden();
      await expect(row).toBeInViewport();
    });
  }

  await test.step('API: the add is refused and nothing is added', async () => {
    const status = await actor.api.get<{ result: { features?: { k2_apps?: unknown; upstream_oauth?: unknown } } }>(
      MCP_STATUS);
    const k2Apps = status.result.features?.k2_apps;
    const upstreamOAuth = status.result.features?.upstream_oauth;
    expect(typeof k2Apps, 'the console\'s MCP status says whether Google and Microsoft apps are on').toBe('boolean');
    expect(typeof upstreamOAuth, 'the console\'s MCP status says whether upstream sign-in is on').toBe('boolean');
    await testInfo.attach('k2-apps', { contentType: 'application/json', body: JSON.stringify({ k2Apps, upstreamOAuth }) });
    const reachable = k2Apps === true && upstreamOAuth === true;
    const refused = await actor.api.post(`/agentcc/connectors/apps/${HELD_ID}/add/`, {})
      .then(() => null, (err: unknown) => err);
    expect(refused).toBeInstanceOf(ApiError);
    expect((refused as ApiError).status, 'a switch off: hidden as an unknown app; both on: the hold refuses it')
      .toBe(reachable ? 409 : 404);
    if (!reachable) {
      expect(((refused as ApiError).body as { code?: unknown } | null)?.code).toBe('not_found');
    }
    const after = await actor.api.get<{ results: (CatalogApp & { servers: unknown[] })[] }>(CATALOG_PATH,
      { q: 'Microsoft Teams', limit: 200 });
    expect(after.results.find((app) => app.id === HELD_ID)?.servers).toEqual([]);
  });
});
