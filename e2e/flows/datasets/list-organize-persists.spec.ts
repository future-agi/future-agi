import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { authInitScript } from '../../lib/auth';
import { WIDE_VIEWPORT } from '../../lib/dataset-grid';
import { deleteDataset, seedDataset } from '../../lib/dataset-seed';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const LIST_PAGE = '/dashboard/develop';
// agent_playground: the agents that Organize › Agents offers.
const GRAPHS = '/agent-playground/graphs/';
const UI_READY = 60_000;

const star = (page: Page, name: string) => page.getByRole('button', { name: `Star ${name}`, exact: true });

/** Searches the list and waits until it shows exactly these datasets of the flow. */
async function search(page: Page, text: string, shown: string[], hidden: string[] = []) {
  await page.getByPlaceholder(/^Search/).first().fill(text);
  for (const name of shown) await expect(star(page, name)).toBeVisible({ timeout: UI_READY });
  for (const name of hidden) await expect(star(page, name)).toHaveCount(0, { timeout: UI_READY });
}

async function rowAction(page: Page, name: string, action: string) {
  await page.getByRole('button', { name: `${name} actions`, exact: true }).click();
  await page.getByRole('menuitem', { name: action, exact: true }).click();
}

const metadataDialog = (page: Page, name: string) => page.getByRole('dialog').filter({ hasText: `Metadata of ${name}` });
const agentsDialog = (page: Page, name: string) => page.getByRole('dialog').filter({ hasText: `Agents of ${name}` });

test('DATA-E2E-212: a star, metadata, an agent and a shared list view are there in another browser', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-212', area: 'datasets',
    userGoal: 'Organize the dataset list on one computer and find it organized the same way on another',
    steps: ['star one of two datasets in the list',
      'give it a metadata key and attach an agent to it from its row menu',
      'search for it and save the search as a list view shared with the workspace',
      'sign in in a second browser that has none of the first one\'s storage',
      'open the shared view from the View menu and read the star, the metadata and the agent'],
    backendChecks: ['the metadata key is stored on the starred dataset and not on the other one'],
    browserChecks: ['in the second browser the shared view is listed and shows only the dataset it was saved for',
      'the starred dataset is starred there and the other one is not',
      'the metadata window shows the saved key and value, and the agents window shows the agent ticked'],
  }),
}, async ({ page, browser, actor, probe }, testInfo) => {
  // 14 UI_READY steps, most of them seconds (600 s) + headroom.
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const mine = `e2e-organize-mine-${suffix}`;
  const plain = `e2e-organize-plain-${suffix}`;
  const agent = `e2e-organize-agent-${suffix}`;
  const viewName = `view-${suffix}`;
  const owner = `team-${suffix}`;
  const seed = (name: string) => seedDataset(actor, {
    name, columns: [{ name: 'question', type: 'text' }], rows: [{ question: `question ${suffix}` }],
  });
  const first = await seed(mine);
  const second = await seed(plain);
  await actor.api.post(GRAPHS, { name: agent });
  const metadataOf = async (datasetId: string) => (await probe.pg<{ metadata: Record<string, unknown> | null }>(
    'SELECT metadata FROM model_hub_dataset WHERE id = $1', [datasetId]))[0].metadata ?? {};
  const otherBrowser = await browser.newContext({ baseURL: E2E.appUrl, viewport: WIDE_VIEWPORT });
  try {
    await test.step('star one dataset', async () => {
      await page.goto(LIST_PAGE, { waitUntil: 'domcontentloaded' });
      await search(page, suffix, [mine, plain]);
      await star(page, mine).click();
      await expect(star(page, mine)).toHaveAttribute('aria-pressed', 'true', { timeout: UI_READY });
      await expect(star(page, plain)).toHaveAttribute('aria-pressed', 'false');
    });

    await test.step('give it a metadata key', async () => {
      await rowAction(page, mine, 'Metadata…');
      const dialog = metadataDialog(page, mine);
      await dialog.getByRole('textbox', { name: 'Key 1', exact: true }).fill('owner');
      await dialog.getByRole('textbox', { name: 'Value 1', exact: true }).fill(owner);
      await dialog.getByRole('button', { name: 'Save metadata', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      expect(await metadataOf(first.datasetId)).toMatchObject({ owner });
      expect(await metadataOf(second.datasetId)).not.toHaveProperty('owner');
    });

    await test.step('attach an agent', async () => {
      await rowAction(page, mine, 'Agents…');
      const dialog = agentsDialog(page, mine);
      await dialog.getByRole('checkbox', { name: new RegExp(`^${agent}`) }).check();
      await dialog.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    await test.step('save the search as a view for the workspace', async () => {
      await search(page, mine, [mine], [plain]);
      await page.getByRole('button', { name: 'View options', exact: true }).click();
      await page.getByRole('button', { name: 'Save as…', exact: true }).click();
      const dialog = page.getByRole('dialog').filter({ hasText: 'Save this view' });
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(viewName);
      await dialog.getByRole('checkbox', { name: 'Share with everyone in this workspace', exact: true }).check();
      await dialog.getByRole('button', { name: 'Save view', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    // The same person in a browser that has only a sign-in: everything else must come from the server.
    await otherBrowser.addInitScript(authInitScript, { access: actor.tokens.access, refresh: actor.tokens.refresh,
      organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    const other = await otherBrowser.newPage();
    other.setDefaultTimeout(UI_READY);

    await test.step('second browser: the shared view shows the one dataset', async () => {
      await other.goto(LIST_PAGE, { waitUntil: 'domcontentloaded' });
      await other.getByRole('button', { name: 'View options', exact: true }).click();
      await other.getByRole('button', { name: new RegExp(`^${viewName}\\s*Shared · `) }).click();
      await expect(star(other, mine)).toBeVisible({ timeout: UI_READY });
      await expect(star(other, plain)).toHaveCount(0, { timeout: UI_READY });
      await expect(other.getByPlaceholder(/^Search/).first()).toHaveValue(mine, { timeout: UI_READY });
    });

    await test.step('second browser: star, metadata and agent are there', async () => {
      await search(other, suffix, [mine, plain]);
      await expect(star(other, mine)).toHaveAttribute('aria-pressed', 'true', { timeout: UI_READY });
      await expect(star(other, plain)).toHaveAttribute('aria-pressed', 'false');
      await rowAction(other, mine, 'Metadata…');
      const metadata = metadataDialog(other, mine);
      await expect(metadata.getByRole('textbox', { name: 'Key 1', exact: true })).toHaveValue('owner', { timeout: UI_READY });
      await expect(metadata.getByRole('textbox', { name: 'Value 1', exact: true })).toHaveValue(owner);
      await metadata.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(metadata).toBeHidden({ timeout: UI_READY });
      await rowAction(other, mine, 'Agents…');
      await expect(agentsDialog(other, mine).getByRole('checkbox', { name: new RegExp(`^${agent}`) }))
        .toBeChecked({ timeout: UI_READY });
    });
  } finally {
    await otherBrowser.close();
    await deleteDataset(actor, first.datasetId);
    await deleteDataset(actor, second.datasetId);
  }
});
