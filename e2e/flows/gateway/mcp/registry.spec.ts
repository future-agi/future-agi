import type { Page } from '@playwright/test';
import { ApiError } from '../../../lib/api-client';
import { flowAnnotation } from '../../../lib/flow-meta';
import { GRID_VIEWPORT } from '../../../lib/gateway-grid';
import { profileTag } from '../../../lib/profile';
import { test, expect } from '../../../lib/scope-actors';

// Page and tab: frontend/src/sections/gateway/mcp/MCPManagementSection.jsx and tabs.js.
const MCP_PATH = '/dashboard/gateway/mcp';
// futureagi/agentcc/urls_mcp_registry.py; used by mcp/registry/useMCPRegistry.js.
const REGISTRY_API = '/agentcc/mcp-registry/';
// e2e/README.md, Writing a flow: time for one browser load or response.
const UI_READY = 60_000;
const UI_STEP = UI_READY + 15_000;
// Synchronous, actor-scoped reads through lib/api-client.ts (no CDC or gateway sync).
const API_STEP = 30_000;
// Scope actor provisioning (120s) + 5 UI steps (375s) + 3 API reads (90s) + 15s headroom.
const FLOW_TIMEOUT = 600_000;

// Fields asserted from futureagi/agentcc/serializers/mcp_registry.py. The
// list is paginated directly; create, detail, update and delete wrap result.
interface RegistryEntry {
  id: number;
  name: string;
  version: string;
  remote_url: string;
  review_status: string;
  source: string;
  mirror: boolean;
  editable: boolean;
}
interface RegistryList { results: RegistryEntry[] }
interface RegistryResult<T> { status: boolean; result: T }

function registryResponse(page: Page, method: 'GET' | 'POST' | 'PATCH' | 'DELETE', path = REGISTRY_API) {
  return page.waitForResponse(response =>
    response.request().method() === method && new URL(response.url()).pathname === path,
  { timeout: UI_READY });
}

function registryTable(page: Page) {
  // RegistryTable.jsx: use the desktop table and anchor the row by its Server cell.
  return page.getByRole('table', { name: 'Registry entries', exact: true });
}

function registryRow(page: Page, name: string) {
  return registryTable(page).getByRole('row').filter({
    has: page.getByRole('cell', { name, exact: true }),
  });
}

async function expectEntry(page: Page, name: string, version: string, url: string) {
  const row = registryRow(page, name);
  await expect(row).toHaveCount(1, { timeout: UI_READY });
  await expect(row.getByRole('cell', { name: version, exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(row.getByRole('cell', { name: 'Your organization', exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(row.getByText('Approved', { exact: true })).toBeVisible({ timeout: UI_READY });
  // The URL cell also displays the transport, so match the URL's own text.
  await expect(row.getByText(url, { exact: true })).toBeVisible({ timeout: UI_READY });
}

async function openRegistry(page: Page) {
  await page.goto(MCP_PATH, { waitUntil: 'domcontentloaded', timeout: UI_READY });
  const [response] = await Promise.all([
    registryResponse(page, 'GET'),
    page.getByRole('tab', { name: 'Registry', exact: true }).click({ timeout: UI_READY }),
  ]);
  expect(response.status(), 'the browser can read the registry list').toBe(200);
  return response;
}

function entryActions(page: Page, name: string) {
  // RegistryEntryActions.jsx: the menu is portaled; only its trigger is in the row.
  return registryRow(page, name).getByRole('button', { name: `Actions for ${name}`, exact: true });
}

// The fixture provisions actors before the test body can set its timeout.
test.describe.configure({ timeout: FLOW_TIMEOUT });

test(
  'GW-E2E-043: an owner adds, edits and removes an MCP registry entry and a member reads it',
  {
    tag: ['@flow', profileTag('mcp')],
    annotation: flowAnnotation({
      id: 'GW-E2E-043',
      area: 'gateway',
      userGoal: 'An organization Owner manages a server entry in Gateway > MCP > Registry; a Member in that organization reads it without editing it',
      steps: [
        'as Owner, open Gateway > MCP > Registry and choose Add entry',
        'enter a unique server name, version and remote URL, save, and read the approved row',
        'as a Member of the same organization, read the row and see Add entry, Edit and Remove disabled',
        'as Owner, open the row menu and edit the version and remote URL',
        'remove the entry through its row menu, confirm, and see the row disappear',
      ],
      backendChecks: [
        'browser POST /agentcc/mcp-registry/ returns 201; the Owner detail GET has the same ID and saved approved entry',
        'the Member browser GET /agentcc/mcp-registry/ lists that same entry with editable=false',
        'browser PATCH /agentcc/mcp-registry/{id}/ returns 200; a fresh Owner detail GET retains the ID and returns the new version and remote URL',
        'browser DELETE /agentcc/mcp-registry/{id}/ returns 200, the browser list refresh omits the ID, and the Owner detail GET now returns 404',
      ],
    }),
  },
  async ({ browser, scopeActors: scopes }, testInfo) => {
    test.setTimeout(FLOW_TIMEOUT);
    const { ownerA: owner, member } = scopes;
    const slug = `e2e-gw43-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `test.e2e/${slug}`;
    const initialVersion = '1.0.0';
    const updatedVersion = '1.1.0';
    // The registry stores this metadata only. Never connect to either URL.
    const initialUrl = `https://${slug}.invalid/initial`;
    const updatedUrl = `https://${slug}.invalid/updated`;
    const initialFields = { name, version: initialVersion, remote_url: initialUrl, review_status: 'approved' };
    const orgEntry = { ...initialFields, source: 'org', mirror: false };
    await testInfo.attach('registry-seed', {
      contentType: 'application/json',
      body: JSON.stringify({ organizationId: owner.organizationId, name, initialVersion, updatedVersion, initialUrl, updatedUrl }),
    });

    const ownerContext = await scopes.openContext(browser, owner, { options: { viewport: GRID_VIEWPORT } });
    const ownerPage = await ownerContext.newPage();
    const addDialog = ownerPage.getByRole('dialog', { name: 'Add registry entry', exact: true });

    await test.step('UI: the Owner opens the Registry and its Add entry dialog', async () => {
      await openRegistry(ownerPage);
      // RegistryTab.jsx can replace the loading toolbar with an empty state.
      await expect(registryTable(ownerPage).or(ownerPage.getByText('No registry entries yet', { exact: true })))
        .toBeVisible({ timeout: UI_READY });
      await ownerPage.getByRole('button', { name: 'Add entry', exact: true }).click({ timeout: UI_READY });
      await expect(addDialog).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_STEP });

    const entryId = await test.step('UI/API: add the approved entry and read the saved row', async () => {
      await addDialog.getByRole('textbox', { name: 'Name', exact: true }).fill(name);
      await addDialog.getByRole('textbox', { name: 'Version', exact: true }).fill(initialVersion);
      await addDialog.getByRole('textbox', { name: 'Remote URL', exact: true }).fill(initialUrl);
      const [created] = await Promise.all([
        registryResponse(ownerPage, 'POST'),
        addDialog.getByRole('button', { name: 'Add entry', exact: true }).click({ timeout: UI_READY }),
      ]);
      expect(created.status(), 'Add entry creates a registry entry').toBe(201);
      const body: RegistryResult<RegistryEntry> = await created.json();
      const id = body.result.id;
      expect(Number.isSafeInteger(id) && id > 0, 'the response identifies the new entry').toBe(true);
      await testInfo.attach('registry-entry', {
        contentType: 'application/json',
        body: JSON.stringify({ organizationId: owner.organizationId, entryId: id, name }),
      });
      // registryEntry.js createBody sends all six fields, including the form defaults.
      expect(created.request().postDataJSON()).toEqual({
        ...initialFields, description: '', transport: 'streamable-http',
      });
      expect(body).toMatchObject({ status: true, result: { ...orgEntry, id, editable: true } });
      await expect(addDialog).toBeHidden({ timeout: UI_READY });
      await expectEntry(ownerPage, name, initialVersion, initialUrl);
      return id;
    }, { timeout: UI_STEP });

    const detailPath = `${REGISTRY_API}${entryId}/`;
    const original = { ...orgEntry, id: entryId, editable: true };
    await test.step('API: the Owner detail endpoint reads the created entry', async () => {
      const detail = await owner.api.get<RegistryResult<RegistryEntry>>(detailPath);
      expect(detail).toMatchObject({ status: true, result: original });
    }, { timeout: API_STEP });

    await test.step('UI/API: a Member reads the same approved entry with all writes disabled', async () => {
      const context = await scopes.openContext(browser, member, { options: { viewport: GRID_VIEWPORT } });
      const page = await context.newPage();
      const response = await openRegistry(page);
      const list: RegistryList = await response.json();
      expect(list.results.filter(entry => entry.id === entryId)).toEqual([
        expect.objectContaining({ ...original, editable: false }),
      ]);
      await expectEntry(page, name, initialVersion, initialUrl);
      await expect(page.getByRole('button', { name: 'Add entry', exact: true })).toBeDisabled({ timeout: UI_READY });
      // GatewayAdminNotice (the page frame, above every MCP tab) says why once, with
      // who to ask; the Registry tab repeats no reason line of its own, and the
      // disabled controls keep "Owner or Admin only" for assistive tech.
      const notice = page.locator('p').filter({
        hasText: /^Only an Owner or Admin can make changes here\. Ask an Owner or Admin of this organization\.$/,
      });
      await expect(notice).toHaveCount(1, { timeout: UI_READY });
      await expect(notice).toBeVisible({ timeout: UI_READY });
      await entryActions(page, name).click({ timeout: UI_READY });
      const menu = page.getByRole('menu');
      await expect(menu.getByText('Only an Owner or Admin can edit or remove entries.', { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      // RegistryEntryActions.jsx: an approved entry offers Use this server, disabled
      // for a Member.
      for (const action of ['Use this server', 'Edit', 'Remove']) {
        await expect(menu.getByRole('menuitem', { name: action, exact: true })).toBeDisabled({ timeout: UI_READY });
      }
    }, { timeout: UI_STEP });

    // registryEntry.js changedFields sends only the fields changed by this edit.
    const changes = { version: updatedVersion, remote_url: updatedUrl };
    const updated = { ...original, ...changes };
    await test.step('UI/API: the Owner edits the same entry and reads the updated row', async () => {
      await entryActions(ownerPage, name).click({ timeout: UI_READY });
      await ownerPage.getByRole('menuitem', { name: 'Edit', exact: true }).click({ timeout: UI_READY });
      const dialog = ownerPage.getByRole('dialog', { name: `Edit ${name}`, exact: true });
      await dialog.getByRole('textbox', { name: 'Version', exact: true }).fill(updatedVersion);
      await dialog.getByRole('textbox', { name: 'Remote URL', exact: true }).fill(updatedUrl);
      const [saved] = await Promise.all([
        registryResponse(ownerPage, 'PATCH', detailPath),
        dialog.getByRole('button', { name: 'Save changes', exact: true }).click({ timeout: UI_READY }),
      ]);
      expect(saved.status(), 'Save changes updates the existing entry').toBe(200);
      expect(saved.request().postDataJSON()).toEqual(changes);
      expect(await saved.json()).toMatchObject({ status: true, result: updated });
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expectEntry(ownerPage, name, updatedVersion, updatedUrl);
    }, { timeout: UI_STEP });

    await test.step('API: a fresh Owner detail read shows the updated entry under the original ID', async () => {
      const detail = await owner.api.get<RegistryResult<RegistryEntry>>(detailPath);
      expect(detail).toMatchObject({ status: true, result: updated });
    }, { timeout: API_STEP });

    await test.step('UI/API: the Owner confirms removal and the refreshed registry drops the entry', async () => {
      await entryActions(ownerPage, name).click({ timeout: UI_READY });
      await ownerPage.getByRole('menuitem', { name: 'Remove', exact: true }).click({ timeout: UI_READY });
      const dialog = ownerPage.getByRole('dialog', { name: 'Remove registry entry?', exact: true });
      // useMCPRegistry.js invalidates the list after a successful mutation.
      const deletion = registryResponse(ownerPage, 'DELETE', detailPath);
      const refresh = deletion.then(() => registryResponse(ownerPage, 'GET'));
      const [deleted, refreshed] = await Promise.all([
        deletion, refresh,
        dialog.getByRole('button', { name: 'Remove entry', exact: true }).click({ timeout: UI_READY }),
      ]);
      expect(deleted.status(), 'Remove entry deletes the saved entry').toBe(200);
      expect(await deleted.json()).toEqual({ status: true, result: { deleted: true, id: entryId } });
      expect(refreshed.status(), 'the browser refreshes the registry after removal').toBe(200);
      const list: RegistryList = await refreshed.json();
      expect(list.results.filter(entry => entry.id === entryId)).toEqual([]);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect(registryRow(ownerPage, name)).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: UI_STEP });

    await test.step('API: the removed entry is no longer readable by the Owner', async () => {
      await expect(owner.api.get(detailPath)).rejects.toMatchObject({
        constructor: ApiError, status: 404, path: detailPath,
      });
    }, { timeout: API_STEP });
    // scopeActors disposes both authenticated contexts and its API clients.
  },
);
