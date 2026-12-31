import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { columnId, datasetUrl, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// The settings read and write one route (axios.js `updateDataset`).
const settingsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/edit_dataset_behavior/`;
const UI_READY = 60_000;
// Notistack's class for an error toast (components/snackbar/styles.js).
const ERROR_TOAST = '.notistack-MuiContent-error';
// Late reads can still raise a toast after the rows are painted.
const TOAST_WINDOW_MS = 3_000;

type WithToasts = { e2eErrorToasts?: string[] };
interface Settings { result: { id: string; name: string; description: string; tags: string[] } }

// A toast hides itself after a few seconds, so every one that appears is
// recorded from the start of each page load instead of looked for afterwards.
const recordErrorToasts = (page: Page) => page.addInitScript((selector) => {
  const seen: string[] = [];
  (window as unknown as { e2eErrorToasts?: string[] }).e2eErrorToasts = seen;
  new MutationObserver(() => {
    document.querySelectorAll(selector).forEach((toast) => {
      const text = (toast.textContent ?? '').trim();
      if (text && !seen.includes(text)) seen.push(text);
    });
  }).observe(document, { childList: true, subtree: true });
}, ERROR_TOAST);

test('DATA-E2E-202: dataset settings save the name, description and tags', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-202', area: 'datasets',
    userGoal: 'Rename a dataset and change its description and tags from the dataset page',
    steps: ['open a dataset', 'open Dataset settings from the header',
      'change the name and description, remove the old tag and add two new ones', 'save',
      'reload the page and open the settings again'],
    backendChecks: ['the settings endpoint returns exactly the new name, description and tags',
      'the rows and columns of the dataset are unchanged'],
    browserChecks: ['no error toast appears while the dataset opens, before or after the change',
      'the header and the settings window show the saved values after a reload'],
  }),
}, async ({ page, actor }, testInfo) => {
  // 7 UI_READY steps (420 s) + two toast windows + headroom.
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);
  // DatasetHeaderBar.jsx shows the settings as a header button from 1600 px on.
  await page.setViewportSize({ width: 1680, height: 950 });
  await recordErrorToasts(page);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const oldName = `e2e-settings-old-${suffix}`;
  const wanted = {
    name: `e2e-settings-new-${suffix}`,
    description: `Refund questions reviewed by support ${suffix}`,
    tags: ['refunds', 'reviewed'],
  };
  const question = `question ${suffix}`;
  const { datasetId } = await seedDataset(actor, {
    name: oldName, columns: [{ name: 'question', type: 'text' }], rows: [{ question }],
  });
  try {
    await actor.api.put(settingsPath(datasetId), { dataset_name: oldName, description: 'before', tags: ['old-tag'] });
    const before = await readDataset(actor, datasetId);
    const questionId = columnId(before, 'question');

    const heading = page.getByRole('navigation', { name: 'Breadcrumb', exact: true }).getByRole('heading', { level: 1 });
    const expectOpened = async (name: string) => {
      await expect(heading).toHaveText(name, { timeout: UI_READY });
      await expect.poll(() => gridColumnText(page, questionId), { timeout: UI_READY }).toEqual([question]);
      await page.waitForTimeout(TOAST_WINDOW_MS);
      expect(await page.evaluate(() => (window as unknown as WithToasts).e2eErrorToasts)).toEqual([]);
    };
    const dialog = page.getByRole('dialog', { name: 'Dataset settings', exact: true });
    const nameField = dialog.getByRole('textbox', { name: /^Dataset name/ });
    const descriptionField = dialog.getByRole('textbox', { name: 'Description', exact: true });
    const tagsField = dialog.getByRole('combobox', { name: 'Tags', exact: true });

    await test.step('open the dataset without an error toast', async () => {
      await page.goto(datasetUrl(datasetId), { waitUntil: 'domcontentloaded' });
      await expectOpened(oldName);
    });

    await test.step('change the settings and save', async () => {
      await page.getByRole('button', { name: 'Dataset settings', exact: true }).click();
      await expect(nameField).toHaveValue(oldName, { timeout: UI_READY });
      await expect(descriptionField).toHaveValue('before');
      await expect(dialog.getByText('old-tag', { exact: true })).toBeVisible();
      await nameField.fill(wanted.name);
      await descriptionField.fill(wanted.description);
      // Backspace in the empty field removes the last tag; Enter adds the typed one.
      await tagsField.press('Backspace');
      await expect(dialog.getByText('old-tag', { exact: true })).toHaveCount(0);
      for (const tag of wanted.tags) {
        await tagsField.fill(tag);
        await tagsField.press('Enter');
        await expect(dialog.getByText(tag, { exact: true })).toBeVisible();
      }
      const saved = page.waitForResponse((r) => new URL(r.url()).pathname === settingsPath(datasetId)
        && r.request().method() === 'PUT', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Save changes', exact: true }).click();
      expect((await saved).status()).toBe(200);
      await expect(page.getByText('Dataset details saved', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect(heading).toHaveText(wanted.name, { timeout: UI_READY });
    });

    await test.step('API: exactly the new values are stored, and the data is unchanged', async () => {
      expect((await actor.api.get<Settings>(settingsPath(datasetId))).result).toEqual({ id: datasetId, ...wanted });
      const after = await readDataset(actor, datasetId);
      expect(after.rows).toEqual(before.rows);
      expect(after.columns.map((column) => column.id)).toEqual(before.columns.map((column) => column.id));
    });

    await test.step('reload: the header and the settings window show the saved values', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expectOpened(wanted.name);
      await page.getByRole('button', { name: 'Dataset settings', exact: true }).click();
      await expect(nameField).toHaveValue(wanted.name, { timeout: UI_READY });
      await expect(descriptionField).toHaveValue(wanted.description);
      for (const tag of wanted.tags) await expect(dialog.getByText(tag, { exact: true })).toBeVisible();
      await expect(dialog.getByText('old-tag', { exact: true })).toHaveCount(0);
    });
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
