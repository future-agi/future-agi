import type { Page } from '@playwright/test';
import { test, expect, type ScopeActor } from '../../../lib/scope-actors';
import { declaredMcpFeatures, mcpTabLabels } from '../../../journeys/gateway/_shared/locators/mcp';

// frontend/src/sections/gateway/mcp/MCPManagementSection.jsx and mcp/tabs.js:46-47:
// Resources and Prompts are enabled tabs; each mounts its list (ResourcesTab.jsx,
// PromptsTab.jsx), read through mcp/hooks/useMCPConfig.js useMCPResources and
// useMCPPrompts from utils/axios.js:2739-2741.
const MCP_PATH = '/dashboard/gateway/mcp';
const LIST_READ = /\/agentcc\/gateways\/[^/]+\/mcp-(resources|prompts)\/$/;
const UPDATE_GUARDRAILS = '/agentcc/gateways/default/update-mcp-guardrails/';
// mcp/hooks/useMCPConfigPatch.js sends {mcp: patch}; an owned empty-state fixture.
const UPDATE_CONFIG = '/agentcc/gateways/default/update-config/';
// providers/hooks/useGatewayConfig.js and mcp/hooks/useMCPConfig.js:23-32,81-88.
const CONFIG = '/agentcc/gateways/default/config/';
const STATUS = '/agentcc/gateways/default/mcp-status/';
// mcp/guardrails/notices.js:1-3; storage, NOT runtime enforcement.
const STORED_NOTICE = 'Saved MCP guardrail settings are stored for your organization. They are not active on this gateway.';
// settings/enforcement.js mcp.guardrails: the saved-settings card's note.
const NOT_ENFORCED = 'Not enforced on this gateway';
// GuardrailsTab.jsx: the tile shown while nothing is saved, and its action.
const EMPTY_TITLE = 'No MCP guardrail settings saved';
const ADD_SETTINGS = 'Add guardrail settings';
// mcp/guardrails/StoredSettingsDialog.jsx:19-26,84,151.
const STORED_DIALOG = 'Stored MCP guardrail settings';
const SAVE_STORED = 'Save stored settings';
// e2e/README.md:556-562: one short navigation/edit chain per step.
const UI_READY = 60_000;
const STEP_BUDGET = UI_READY + 15_000;
type Status = { reason?: string; features?: { client_oauth?: boolean; client_installs?: boolean } };
type Stored = { enabled?: boolean; blocked_tools?: string[] };
type Config = { result: { mcp?: { guardrails?: Stored } } };

// The browser's GET of one tab's list (resources or prompts), as it answers.
function listRead(page: Page, slug: string) {
  return page.waitForResponse((r) => {
    const match = LIST_READ.exec(new URL(r.url()).pathname);
    return r.request().method() === 'GET' && match?.[1] === slug;
  }, { timeout: UI_READY });
}

async function assertTabs(page: Page) {
  const tabs = page.getByRole('tablist').filter({ has: page.getByRole('tab', { name: 'Overview', exact: true }) });
  await expect(tabs.getByRole('tab')).toHaveText(mcpTabLabels(declaredMcpFeatures()), { timeout: UI_READY });
  for (const label of ['Resources', 'Prompts', 'Guardrails']) {
    await expect(tabs.getByRole('tab', { name: label, exact: true })).toBeEnabled({ timeout: UI_READY });
  }
}

export async function assertMcpListTabsNavigation(page: Page, owner: ScopeActor) {
  const status = (await owner.api.get<{ result: Status }>(STATUS)).result;
  expect(status.reason, 'MCP is served; deployment-off is not a successful tab check').toBeUndefined();
  expect({ client_oauth: status.features?.client_oauth,
    client_installs: status.features?.client_installs }).toEqual(declaredMcpFeatures());
  // Both deep-link forms and a reload open the tab, and each page load reads
  // the tab's list from the gateway.
  for (const [slug, label] of [['resources', 'Resources'], ['prompts', 'Prompts']]) {
    for (const path of [`${MCP_PATH}?tab=${slug}&from=gw23`, `${MCP_PATH}/${slug}?from=gw23`]) {
      await test.step(`UI: ${label} opens at ${path} and reads its list`, async () => {
        const read = listRead(page, slug);
        await page.goto(path, { waitUntil: 'domcontentloaded' });
        expect((await read).status(), `GET mcp-${slug}`).toBe(200);
        await assertTabs(page);
        await expect(page.getByRole('tab', { name: label, exact: true })).toHaveAttribute('aria-selected', 'true');
        await expect(page).toHaveURL((url) => url.searchParams.get('from') === 'gw23' &&
          (url.pathname === `${MCP_PATH}/${slug}` || url.searchParams.get('tab') === slug));
      }, { timeout: STEP_BUDGET });
    }
    await test.step(`UI: ${label} reload reads its list again`, async () => {
      const read = listRead(page, slug);
      await page.reload({ waitUntil: 'domcontentloaded' });
      expect((await read).status(), `GET mcp-${slug}`).toBe(200);
      await assertTabs(page);
      await expect(page.getByRole('tab', { name: label, exact: true })).toHaveAttribute('aria-selected', 'true');
      await page.getByRole('tab', { name: 'Guardrails', exact: true }).click();
      // The empty tile carries the storage notice; saved settings carry the card's note.
      await expect(page.getByText(STORED_NOTICE, { exact: true }).or(page.getByText(NOT_ENFORCED, { exact: true })))
        .toBeVisible({ timeout: UI_READY });
    }, { timeout: STEP_BUDGET });
  }
}

export async function assertStoredMcpGuardrailEdits(page: Page, owner: ScopeActor, marker: string) {
  // GuardrailsTab.jsx:53,102-122: missing settings are reachable and can be added.
  await test.step('UI: Guardrails is reachable without stored settings', async () => {
    const before = (await owner.api.get<Config>(CONFIG)).result.mcp?.guardrails;
    expect(before).toBeUndefined();
    await page.goto(`${MCP_PATH}?tab=guardrails&from=gw23`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('tab', { name: 'Guardrails', exact: true })).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(page.getByText(STORED_NOTICE, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(EMPTY_TITLE, { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: ADD_SETTINGS, exact: true })).toBeEnabled();
  }, { timeout: STEP_BUDGET });
  await test.step('UI + API: Guardrails also stays reachable with an empty stored object', async () => {
    // Use update-config's merge patch, not update-mcp-guardrails: the latter
    // rejects {} (futureagi/agentcc/views/gateway.py:1946-1948).
    await owner.api.post(UPDATE_CONFIG, { mcp: { guardrails: {} } });
    expect((await owner.api.get<Config>(CONFIG)).result.mcp?.guardrails).toEqual({});
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('tab', { name: 'Guardrails', exact: true })).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(page.getByRole('tab', { name: 'Guardrails', exact: true })).toBeEnabled();
    await expect(page.getByText(EMPTY_TITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: ADD_SETTINGS, exact: true })).toBeEnabled();
  }, { timeout: STEP_BUDGET });
  await test.step('UI + API: add disabled stored settings, not an enforcement claim', async () => {
    await page.getByRole('button', { name: ADD_SETTINGS, exact: true }).click();
    const dialog = page.getByRole('dialog', { name: STORED_DIALOG, exact: true });
    // Touch only the stored flag and a uniquely minted non-tool marker.
    await dialog.getByLabel('Enabled in stored settings', { exact: true }).check();
    await dialog.getByLabel('Enabled in stored settings', { exact: true }).uncheck();
    await dialog.getByRole('textbox', { name: 'Blocked tools', exact: true }).fill(marker);
    const saved = page.waitForResponse((r) => r.request().method() === 'POST' &&
      new URL(r.url()).pathname === UPDATE_GUARDRAILS, { timeout: UI_READY });
    await dialog.getByRole('button', { name: SAVE_STORED, exact: true }).click();
    const response = await saved;
    expect(response.status()).toBe(200);
    // useUpdateMCPGuardrails posts {config, base}, not the org config patch envelope;
    // base is the stored settings the dialog opened on: the {} seeded above.
    expect(response.request().postDataJSON()).toEqual({ config: { enabled: false, blocked_tools: [marker] }, base: {} });
    await expect(dialog).toBeHidden({ timeout: UI_READY });
    expect((await owner.api.get<Config>(CONFIG)).result.mcp?.guardrails)
      .toEqual({ enabled: false, blocked_tools: [marker] });
  }, { timeout: STEP_BUDGET });
  await test.step('UI + API: disabled stored settings survive a path link and remain editable', async () => {
    await page.goto(`${MCP_PATH}/guardrails?from=gw23`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('tab', { name: 'Guardrails', exact: true })).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(page).toHaveURL((url) => url.pathname === `${MCP_PATH}/guardrails` && url.searchParams.get('from') === 'gw23');
    await expect(page.getByText(NOT_ENFORCED, { exact: true })).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Edit stored settings', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: STORED_DIALOG, exact: true });
    await expect(dialog.getByLabel('Enabled in stored settings', { exact: true })).not.toBeChecked();
    await expect(dialog.getByRole('textbox', { name: 'Blocked tools', exact: true })).toHaveValue(marker);
    await dialog.getByRole('textbox', { name: 'Blocked tools', exact: true }).fill(`${marker}-edited`);
    const saved = page.waitForResponse((r) => r.request().method() === 'POST' &&
      new URL(r.url()).pathname === UPDATE_GUARDRAILS, { timeout: UI_READY });
    await dialog.getByRole('button', { name: SAVE_STORED, exact: true }).click();
    const response = await saved;
    expect(response.status()).toBe(200);
    // Made on the settings the previous step saved.
    expect(response.request().postDataJSON()).toEqual({
      config: { enabled: false, blocked_tools: [`${marker}-edited`] },
      base: { enabled: false, blocked_tools: [marker] },
    });
    await expect(dialog).toBeHidden({ timeout: UI_READY });
    expect((await owner.api.get<Config>(CONFIG)).result.mcp?.guardrails)
      .toEqual({ enabled: false, blocked_tools: [`${marker}-edited`] });
  }, { timeout: STEP_BUDGET });
}
