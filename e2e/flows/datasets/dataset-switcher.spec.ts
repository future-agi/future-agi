import { test, expect as baseExpect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/urls.py and ManualDatasetCreateRequestSerializer.
const CREATE = '/model-hub/develops/create-dataset-manually/';
// useDevelopDatasetList: the picker reads the names endpoint, not the paged list.
const NAMES = '/model-hub/develops/get-datasets-names/';
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's Dataset item.
const NAV_DATASET = 'Dataset';
const UI_READY = 60_000;
const expect = baseExpect.configure({ timeout: UI_READY });

type Created = { result: { dataset_id: string } };
type Named = { dataset_id: string; name: string; row_count: number };

test('DATA-E2E-048: the dataset switcher finds and opens only this workspace\'s datasets', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-048', area: 'datasets',
    userGoal: 'Move from one dataset to another in the header without going back to the list, and never see a dataset of another workspace',
    steps: [
      'API seed two datasets in the default workspace and one in a second workspace',
      'sign in, click Dataset in the sidebar and open the first dataset from the list',
      'open Switch dataset, search for the second one and pick it',
      'see the second dataset with its rows, and again after a reload',
      'open Switch dataset, search for the other workspace\'s dataset and see "No datasets found"',
    ],
    backendChecks: [
      'the names request answers exactly the searched dataset with its stored row count',
      'the names request for the other workspace\'s dataset answers none, while Postgres still holds it',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seeding 60s, sign-in 60s and six UI_READY waits.
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);
  const prefix = `e2e-switch-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seed = async (label: string, rows: number, workspaceId = actor.workspaceId) => {
    const name = `${prefix}-${label}`;
    const api = actor.api.withAuth(actor.tokens, actor.organizationId, workspaceId);
    const created = await api.post<Created>(CREATE, { dataset_name: name, number_of_rows: rows, number_of_columns: 1 });
    return { id: created.result.dataset_id, name, rows };
  };
  const other = await actor.api.post<{ result: { workspace: { id: string } } }>('/accounts/workspaces/', { name: `${prefix}-ws` });
  const source = await seed('source', 1);
  const target = await seed('target', 2);
  const foreign = await seed('elsewhere', 3, other.result.workspace.id);
  await testInfo.attach('datasets', { contentType: 'application/json', body: JSON.stringify({ source, target, foreign }) });

  await signInThroughPage(page, actor);
  await page.getByRole('navigation').getByRole('link', { name: NAV_DATASET, exact: true }).click();
  await page.getByText(source.name, { exact: true }).click();
  const heading = page.getByRole('heading', { level: 1 });
  await expect(heading).toHaveText(source.name);

  const search = async (text: string): Promise<Named[]> => {
    const answered = page.waitForResponse(r => {
      const url = new URL(r.url());
      return url.pathname === NAMES && url.searchParams.get('search_text') === text;
    }, { timeout: UI_READY });
    await page.getByPlaceholder('Search datasets', { exact: true }).fill(text);
    const response = await answered;
    expect(response.status()).toBe(200);
    return (await response.json()).result.datasets;
  };
  const switcher = page.getByRole('button', { name: 'Switch dataset', exact: true });

  await test.step('backend check 1: the picker lists exactly the searched dataset', async () => {
    await switcher.click();
    const found = await search(target.name);
    expect(found.map(({ dataset_id, name, row_count }) => ({ dataset_id, name, row_count })))
      .toEqual([{ dataset_id: target.id, name: target.name, row_count: target.rows }]);
    await expect(page.getByRole('menuitem')).toHaveText([target.name]);
  });

  await page.getByRole('menuitem', { name: target.name, exact: true }).click();
  const rows = page.locator('.ag-center-cols-container .ag-row[row-id]');
  await expect(page).toHaveURL(new RegExp(`/dashboard/develop/${target.id}`));
  await expect(heading).toHaveText(target.name);
  await expect(rows).toHaveCount(target.rows);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(heading).toHaveText(target.name);
  await expect(rows).toHaveCount(target.rows);

  await test.step('backend check 2: another workspace\'s dataset is not offered', async () => {
    await switcher.click();
    expect(await search(foreign.name)).toEqual([]);
    await expect(page.getByText('No datasets found', { exact: true })).toBeVisible();
    await expect(page.getByRole('menuitem')).toHaveCount(0);
    expect(await probe.pg('SELECT name, workspace_id FROM model_hub_dataset WHERE id = $1 AND NOT deleted', [foreign.id]))
      .toEqual([{ name: foreign.name, workspace_id: other.result.workspace.id }]);
  });
});
