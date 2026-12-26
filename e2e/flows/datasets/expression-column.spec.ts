import { test, expect } from '../../lib/fixtures';
import { columnId, datasetUrl, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// ExpressionColumnDialog.jsx tests and creates through one route; `dry_run` tells them apart.
const expressionPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_expression_column/`;
const UI_READY = 60_000;

test('DATA-E2E-203: an expression column is tested on three rows and computed for every row', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-203', area: 'datasets',
    userGoal: 'Compute a new dataset column from an existing one, after checking the expression on a few rows',
    steps: ['open a dataset with an integer column and four rows',
      'choose Add column from More actions, then Expression',
      'name the column, type an expression over the integer column and test it',
      'create the column and see its values in the table'],
    backendChecks: ['testing the expression stores no column',
      'the new column is an integer column with the computed value on all four rows',
      'the existing columns and their values are unchanged'],
    browserChecks: ['the test shows the computed values of the first three rows'],
  }),
}, async ({ page, actor }, testInfo) => {
  // 6 UI_READY steps (360 s) + headroom.
  test.setTimeout(420_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize({ width: 1680, height: 950 });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const units = [2, 5, 10, 21];
  const doubled = units.map((value) => String(value * 2));
  const columnName = `doubled-${suffix}`;
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-expression-${suffix}`,
    columns: [{ name: 'item', type: 'text' }, { name: 'units', type: 'integer' }],
    rows: units.map((value, index) => ({ item: `item ${index + 1} ${suffix}`, units: value })),
  });
  try {
    const before = await readDataset(actor, datasetId);
    expect(before.rows.map((row) => row.cells.units)).toEqual(units.map(String));

    await test.step('open Add column › Expression', async () => {
      await page.goto(datasetUrl(datasetId), { waitUntil: 'domcontentloaded' });
      await expect.poll(() => gridColumnText(page, columnId(before, 'units')), { timeout: UI_READY })
        .toEqual(units.map(String).sort());
      await page.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Add column', exact: true }).click();
      await page.getByRole('dialog', { name: 'Add Columns', exact: true })
        .getByRole('button', { name: 'Expression', exact: true }).click();
    });

    const dialog = page.getByRole('dialog', { name: 'Expression column', exact: true });
    await test.step('test the expression on three rows', async () => {
      await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(columnName);
      const expression = dialog.getByTestId('expression-input');
      await expression.fill('units * 2');
      // The first Escape closes the suggestion list; a second one would close the window.
      await expression.press('Escape');
      await dialog.getByRole('button', { name: 'Test on 3 rows', exact: true }).click();
      // Each result line is a "Row N" cell followed by its value.
      await expect(dialog.getByTestId('expression-column-results').locator(':scope > div'))
        .toHaveText(doubled.slice(0, 3).map((value, index) => new RegExp(`^Row ${index + 1}\\s*${value}$`)),
          { timeout: UI_READY });
      const tested = await readDataset(actor, datasetId);
      expect(tested.columns.map((column) => column.name)).toEqual(before.columns.map((column) => column.name));
    });

    await test.step('create the column', async () => {
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === expressionPath(datasetId)
        && r.request().method() === 'POST', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Create column', exact: true }).click();
      expect((await created).status()).toBe(200);
      await expect(page.getByText(`Column “${columnName}” added · 4 cells`, { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    const after = await test.step('API: every row has the computed value and nothing else changed', async () => {
      const stored = await readDataset(actor, datasetId);
      expect(stored.columns.map(({ name, data_type }) => ({ name, data_type }))).toEqual([
        ...before.columns.map(({ name, data_type }) => ({ name, data_type })),
        { name: columnName, data_type: 'integer' },
      ]);
      expect(stored.rows).toEqual(before.rows.map((row, index) => ({
        id: rowIds[index], cells: { ...row.cells, [columnName]: doubled[index] },
      })));
      return stored;
    });

    await test.step('UI: the table shows the new values', () =>
      expect.poll(() => gridColumnText(page, columnId(after, columnName)), { timeout: UI_READY })
        .toEqual([...doubled].sort()));
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
