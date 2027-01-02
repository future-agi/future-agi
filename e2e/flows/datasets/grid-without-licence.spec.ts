import { test, expect as baseExpect, signInThroughPage } from '../../lib/page-sign-in';
import { uploadFixture } from '../../lib/upload';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// The e2e images are built without VITE_AG_GRID_LICENSE_KEY, like a default self-hosted install,
// so frontend/src/utils/ag-grid-setup.js registers AG Grid Community only.
//
// AG Grid Enterprise's licence manager adds an .ag-watermark element to every grid it runs in
// (ag-grid-enterprise 35 AgWatermark), logs the licence banner, and shows "For Trial Use Only" on
// any host but exactly "localhost" or "127.0.0.1" (LicenseManager.isLocalhost). So the flow runs
// on app.localhost: Chromium resolves *.localhost to this machine and the API keeps its localhost
// address, but for AG Grid it is a customer's non-local origin.
const nonLocalOrigin = (url: string): string => {
  const origin = new URL(url);
  if (origin.hostname === 'localhost') origin.hostname = 'app.localhost';
  return origin.origin;
};
test.use({ baseURL: nonLocalOrigin(E2E.appUrl) });

// UploadFileModal.jsx / CreateDatasetFromLocalFileRequestSerializer, as DATA-E2E-002 pins it.
const UPLOAD = '/model-hub/develops/create-dataset-from-local-file/';
// frontend/src/layouts/dashboard/config-navigation.jsx:139-140: the sidebar's Dataset item.
const NAV_DATASET = 'Dataset';
// Browser first-paint budget, per e2e/README.md "Writing a flow".
const UI_READY = 60_000;
const expect = baseExpect.configure({ timeout: UI_READY });
// The licence banner lines and grid errors a keyless Enterprise build logs
// (ag-grid-enterprise 35 LicenseManager; ag-grid-community 35 error #200).
const AG_GRID_MESSAGE = /AG Grid|ag-grid\.com|License Key|For Trial Use Only/i;
// The watermark shows about 1 s after a grid is built and is gone by about 5 s
// (the ticket's 250 ms sampling); watch the whole window.
const WATERMARK_WINDOW_MS = 6_000;
const WATERMARK_SAMPLE_MS = 250;

test('DATA-E2E-007: a dataset grid on a keyless install shows no AG Grid trial watermark or licence messages', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-007', area: 'datasets',
    userGoal: 'A self-hosted customer without an AG Grid licence opens a dataset and works in its table without a trial watermark or licence errors',
    steps: ['sign in through the sign-in page',
      'click Dataset in the sidebar, then New dataset and Upload a file',
      'upload the synthetic catalog-regions.csv as a new dataset',
      'watch the dataset table load and fill with the uploaded rows',
      'open the region column\'s menu and see the dataset column actions'],
    backendChecks: ['the uploaded cells are stored and the table shows exactly the stored region values'],
    browserChecks: ['served from a non-localhost origin (app.localhost), no .ag-watermark element exists while the table loads or after',
      'the browser console logs no AG Grid licence banner, AG Grid error or AG Grid warning'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in + 5 UI_READY steps (300 s) + ASYNC_JOB (60 s) + the watermark window + 40 s headroom.
  test.setTimeout(420_000);
  page.setDefaultTimeout(UI_READY);
  const gridMessages: { type: string; text: string }[] = [];
  page.on('console', (message) => {
    if (['error', 'warning'].includes(message.type()) && AG_GRID_MESSAGE.test(message.text())) {
      gridMessages.push({ type: message.type(), text: message.text().slice(0, 300) });
    }
  });
  const datasetName = `e2e-data6-${testInfo.workerIndex}-${Date.now().toString(36)}`;

  await signInThroughPage(page, actor);
  await page.getByRole('navigation').getByRole('link', { name: NAV_DATASET, exact: true }).click();
  // The datasets page's labels, as DATA-E2E-002 pins them: the "New dataset" button (DevelopView.jsx),
  // the "Upload a file" option (importOptions.js), and the upload dialog's "Dataset name" field and Import button.
  await page.getByRole('button', { name: 'New dataset', exact: true }).click();
  await page.getByRole('button', {
    name: 'Upload a file CSV, JSON or JSONL, up to 25 MB CSV format (opens in a new tab)', exact: true,
  }).click();
  const uploadDialog = page.getByRole('dialog', { name: 'Upload a file', exact: true });
  await uploadFixture(uploadDialog.locator('input[type="file"]'), 'catalog-regions.csv');
  await uploadDialog.getByPlaceholder('Dataset name', { exact: true }).fill(datasetName);
  const uploaded = page.waitForResponse(r => new URL(r.url()).pathname === UPLOAD
    && r.request().method() === 'POST', { timeout: UI_READY });
  await uploadDialog.getByRole('button', { name: 'Import 3 rows', exact: true }).click();
  const uploadResponse = await uploaded;
  expect(uploadResponse.status()).toBe(200);
  const datasetId: string = (await uploadResponse.json()).result.dataset_id;
  await expect(page).toHaveURL(new RegExp(`/dashboard/develop/${datasetId}`));

  // Sample from the moment the grid page opens, through the window in which a keyless
  // Enterprise grid shows its watermark.
  const watermarkSamples: number[] = [];
  const started = Date.now();
  while (Date.now() - started < WATERMARK_WINDOW_MS) {
    watermarkSamples.push(await page.locator('.ag-watermark').count());
    await page.waitForTimeout(WATERMARK_SAMPLE_MS);
  }

  await test.step('backend check 1: the table shows exactly the stored region values', async () => {
    await expect.poll(async () => (await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM model_hub_cell WHERE dataset_id = $1 AND NOT deleted',
      [datasetId]))[0].n, POLL.ASYNC_JOB).toBe('6');
    const columns = await probe.pg<{ id: string; name: string }>(
      'SELECT id, name FROM model_hub_column WHERE dataset_id = $1 AND NOT deleted ORDER BY name', [datasetId]);
    const regionId = columns.find(c => c.name === 'region')!.id;
    const cells = await probe.pg<{ row_id: string; value: string }>(
      'SELECT row_id, value FROM model_hub_cell WHERE dataset_id = $1 AND column_id = $2 AND NOT deleted',
      [datasetId, regionId]);
    await testInfo.attach('stored-region-cells', { contentType: 'application/json',
      body: JSON.stringify({ datasetId, columns, cells }) });
    const regionCells = page.locator(`.ag-row[row-id] [col-id="${regionId}"]`);
    await expect(regionCells).toHaveCount(cells.length);
    await expect.poll(async () => (await regionCells.allTextContents()).map(t => t.trim()).sort())
      .toEqual(cells.map(c => c.value).sort());

    // The column menu still offers the dataset's column actions without AG Grid Enterprise.
    // The header also holds the role/stats line (a second button), so name the menu button.
    await page.locator(`.ag-header-cell[col-id="${regionId}"]`)
      .getByRole('button', { name: 'region column menu', exact: true }).click();
    await expect(page.getByRole('menuitem', { name: 'Edit Column Name', exact: true })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Delete Column', exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
  });

  await test.step('browser check: no watermark element and no AG Grid console messages', async () => {
    watermarkSamples.push(await page.locator('.ag-watermark').count());
    await testInfo.attach('ag-grid-observations', { contentType: 'application/json',
      body: JSON.stringify({ watermarkSamples, gridMessages }) });
    expect(watermarkSamples.filter(n => n > 0)).toEqual([]);
    expect(gridMessages).toEqual([]);
  });
});
