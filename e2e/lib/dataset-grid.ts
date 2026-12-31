import { expect, type Page } from '@playwright/test';
import type { TestActor } from './provisioning';
import type { StateProbe } from './state-probe';

// Row selection on the dataset page, for the flows that act on "select all":
// what the grid shows, what the action confirms and what the server keeps must
// be the same rows.

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
// APP_CONSTANTS.AG_GRID_SELECTION_COLUMN.
const SELECTION_COLUMN = 'ag-Grid-SelectionColumn';
// DevelopDataSelectionActive.jsx shows every action in the bar itself from
// 1700 px on; below that some are under More.
export const WIDE_VIEWPORT = { width: 1760, height: 950 };

const deleteRowPath = (datasetId: string) => `/model-hub/develops/${datasetId}/delete_row/`;

/** Ids of the rows the grid shows, sorted. A pinned column repeats its row. */
export const gridRowIds = async (page: Page): Promise<string[]> => [...new Set(
  (await page.locator('.ag-row[row-id]').evaluateAll(
    (rows) => rows.map((row) => row.getAttribute('row-id'))))
    .filter((id): id is string => Boolean(id)))].sort();

export const expectGridRows = (page: Page, rowIds: string[]) =>
  expect.poll(() => gridRowIds(page), { timeout: UI_READY }).toEqual([...rowIds].sort());

export async function openDatasetData(page: Page, datasetId: string, query: Record<string, string> = {}) {
  const search = new URLSearchParams({ tab: 'data', ...query });
  await page.goto(`/dashboard/develop/${datasetId}?${search}`, { waitUntil: 'domcontentloaded' });
}

export const selectionBar = (page: Page) =>
  page.getByRole('region', { name: 'Selected rows actions', exact: true });

/** Ticks one row's own checkbox. */
export async function selectGridRow(page: Page, rowId: string) {
  // AG Grid redraws the cell as it selects the row; the selected row is the assertion.
  await page.locator(`.ag-row[row-id="${rowId}"] .ag-checkbox-input`).first().click({ force: true });
  await expect(page.locator(`.ag-row.ag-row-selected[row-id="${rowId}"]`).first())
    .toBeVisible({ timeout: UI_READY });
}

/** The rows the server still has, from Postgres, sorted. */
export const liveRowIds = async (probe: StateProbe, datasetId: string): Promise<string[]> =>
  (await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM model_hub_row WHERE dataset_id = $1 AND NOT deleted', [datasetId]))
    .map((row) => row.id).sort();

/**
 * Select all → Delete → confirm, in a view that shows exactly `shown`. The bar
 * and the confirm must both name that many rows before anything is deleted.
 */
export async function deleteEveryShownRow(page: Page, datasetId: string, shown: string[]) {
  await expectGridRows(page, shown);
  const rows = `${shown.length} row${shown.length === 1 ? '' : 's'}`;
  await page.locator(`.ag-header-cell[col-id="${SELECTION_COLUMN}"] input[type="checkbox"]`)
    .first().click({ force: true });
  const bar = selectionBar(page);
  await expect(bar).toContainText(new RegExp(`(^|\\D)${shown.length} (matching rows )?selected`), { timeout: UI_READY });
  await bar.getByRole('button', { name: 'Delete', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: /^Delete rows?/i });
  await expect(dialog).toContainText(rows, { timeout: UI_READY });
  const deleted = page.waitForResponse((r) => new URL(r.url()).pathname === deleteRowPath(datasetId)
    && r.request().method() === 'DELETE', { timeout: UI_READY });
  await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
  expect((await deleted).status()).toBe(200);
  await expect(dialog).toBeHidden({ timeout: UI_READY });
}

// model_hub/system_evals/function/word_count_in_range.yaml: a built-in
// evaluator computed by code, so its verdicts are exact without a model.
export const WORD_COUNT_EVALUATOR = 'word_count_in_range';

export async function builtInEvaluatorId(probe: StateProbe, name: string): Promise<string> {
  const rows = await probe.pg<{ id: string }>(
    `SELECT id::text AS id FROM model_hub_evaltemplate
      WHERE name = $1 AND owner = 'system' AND deleted = false`, [name]);
  expect(rows, `one built-in evaluator called ${name}`).toHaveLength(1);
  return rows[0].id;
}

/** Adds the word count evaluator to a dataset and scores every row (UserEvalMutationRequestSerializer). */
export async function scoreWordCount(actor: TestActor, probe: StateProbe, spec: {
  datasetId: string; name: string; columnId: string; minWords: number; maxWords: number;
}): Promise<void> {
  await actor.api.post(`/model-hub/develops/${spec.datasetId}/add_user_eval/`, {
    name: spec.name,
    template_id: await builtInEvaluatorId(probe, WORD_COUNT_EVALUATOR),
    config: {
      mapping: { text: spec.columnId },
      params: { min_words: spec.minWords, max_words: spec.maxWords },
    },
    run: true,
  });
}
