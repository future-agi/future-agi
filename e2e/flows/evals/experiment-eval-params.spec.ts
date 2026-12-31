import { test, expect } from '../../lib/mock-model-fixtures';
import { uploadFixture } from '../../lib/upload';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

const UPLOAD = '/model-hub/develops/create-dataset-from-local-file/';
const EXPERIMENTS_V2 = '/model-hub/experiments/v2/';
const UI_READY = 60_000;

test('EVAL-E2E-027: experiment wizard and Manage Evals drawer preserve word_count_in_range params and pass rows', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-027',
    area: 'evals',
    userGoal: 'Add word_count_in_range with min_words/max_words params in the experiment wizard and Manage Evals drawer, run the experiment, and verify rows pass',
    steps: [
      'upload a synthetic CSV dataset and open the Experiment creation wizard',
      'configure experiment name and mock-LLM prompt',
      'add word_count_in_range with min_words=1 and max_words=30 in the wizard evaluation step and run the experiment',
      'verify stored UserEvalMetric.config.params and passing row evaluations on the experiment',
      'open Add Evaluations (Manage Evals drawer) on the experiment detail page, add word_count_in_range with min_words=1 and max_words=25, and verify stored params',
    ],
    backendChecks: [
      'POST /model-hub/experiments/v2/ persists UserEvalMetric.config.params as coerced integers {min_words: 1, max_words: 30}',
      'all 3 experiment rows complete with passing word_count_in_range verdicts',
      'Manage Evals drawer persists UserEvalMetric.config.params as coerced integers {min_words: 1, max_words: 25}',
      'the scores of the evaluation added in the drawer are kept in a recorded run of the experiment',
    ],
  }),
}, async ({ page, actor, probe, mockModel }, testInfo) => {
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);

  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `e2e-exp-ds-${suffix}`;
  const expName = `e2e-exp-${suffix}`;
  let wizardEvalName = `wizard-wc-${suffix}`;
  const drawerEvalName = `drawer-wc-${suffix}`;

  // 1. Upload dataset
  await page.goto('/dashboard/develop', { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: /^new dataset$/i }).first().click();
  await page.getByText('Upload a file', { exact: true }).click();
  const uploadDialog = page.getByRole('dialog', { name: 'Upload a file', exact: true });
  await uploadFixture(uploadDialog.locator('input[type="file"]'), 'catalog-regions.csv');
  await uploadDialog.getByPlaceholder('Dataset name', { exact: true }).fill(datasetName);
  const uploaded = page.waitForResponse(
    (r) => new URL(r.url()).pathname === UPLOAD && r.request().method() === 'POST',
    { timeout: UI_READY },
  );
  await uploadDialog.getByRole('button', { name: 'Import 3 rows', exact: true }).click();
  const uploadResp = await uploaded;
  expect(uploadResp.status()).toBe(200);
  const datasetId: string = (await uploadResp.json()).result.dataset_id;

  await expect.poll(async () => (await probe.pg<{ n: string }>(
    'SELECT count(*) AS n FROM model_hub_cell WHERE dataset_id = $1 AND NOT deleted',
    [datasetId]))[0].n, POLL.ASYNC_JOB).toBe('6');
  await expect(page).toHaveURL(new RegExp(`/dashboard/develop/${datasetId}`), { timeout: UI_READY });

  // 1b. Seed a committed v1 Prompt Template backed by mockModel
  await mockModel.assertReady();
  const promptName = `e2e-exp-prompt-${suffix}`;
  const createdPrompt = await actor.api.post<{ result: { root_template: string } }>('/model-hub/prompt-templates/create-draft/', {
    name: promptName,
    is_draft: false,
    prompt_config: [
      {
        messages: [{ role: 'user', content: 'Summarize {{region}} briefly.' }],
        configuration: { model: mockModel.model },
      },
    ],
    variable_names: { region: ['catalog-east'] },
  });
  expect(createdPrompt.result?.root_template).toBeTruthy();

  // 2. Open Experiment creation drawer
  await page.getByRole('button', { name: /^New experiment$/i }).first().click();
  const expNameInput = page.getByRole('textbox', { name: /Experiment name/i });
  await expect(expNameInput).toBeVisible({ timeout: UI_READY });

  // Step 1 (Setup): Name + select seeded Prompt from SourcePicker -> RunTargetPicker
  await expNameInput.fill(expName);
  await expect(page.getByTestId('source-card-prompt')).toBeVisible({ timeout: UI_READY });
  await page.getByTestId('source-card-prompt').click();
  const promptItem = page.getByRole('menuitem').filter({ hasText: promptName }).first();
  await expect(promptItem).toBeVisible({ timeout: UI_READY });
  await promptItem.click();
  await page.getByTestId('wizard-continue').click();

  // Step 2 (Data): Advance to Evaluations
  await page.getByTestId('wizard-continue').click();

  // Step 3 (Evals): add word_count_in_range, then edit to configure min_words=1, max_words=30
  await expect(page.getByRole('button', { name: /^Add evaluation$/i }).first()).toBeVisible({ timeout: UI_READY });
  await page.getByRole('button', { name: /^Add evaluation$/i }).first().click();
  await page.getByPlaceholder('Search evaluations...', { exact: true }).fill('word_count_in_range');
  const wizRow = page.getByRole('row').filter({ has: page.getByText('word_count_in_range', { exact: true }) });
  await wizRow.getByRole('button', { name: 'Add', exact: true }).click();
  const editEvalBtn = page.getByRole('button', { name: 'Edit evaluation' }).last();
  await expect(editEvalBtn).toBeVisible({ timeout: UI_READY });
  await editEvalBtn.click();

  const wizardEvalNameInput = page.getByPlaceholder('e.g. toxicity-check, my-custom-eval', { exact: true });
  await expect(wizardEvalNameInput).toBeVisible({ timeout: UI_READY });
  if (await wizardEvalNameInput.isEnabled()) {
    await wizardEvalNameInput.fill(wizardEvalName);
  } else {
    wizardEvalName = (await wizardEvalNameInput.inputValue()).trim();
    expect(wizardEvalName).toBeTruthy();
  }
  await page.getByLabel('min_words', { exact: true }).fill('1');
  await page.getByLabel('max_words', { exact: true }).fill('30');

  // Map text -> region (DatasetTestMode ColumnTreeSelect Popper)
  const textMapping = page.locator('input[placeholder="Select column"]:visible').first();
  await expect(textMapping).toBeVisible({ timeout: UI_READY });
  await textMapping.click();
  const searchCols = page.getByPlaceholder('Search columns…', { exact: true });
  await expect(searchCols).toBeVisible({ timeout: 15_000 });
  await searchCols.fill('region');
  await page.getByRole('tooltip').filter({ has: searchCols }).getByText('region', { exact: true }).first().click();
  await expect(textMapping).toHaveValue('region', { timeout: 10_000 });
  await page.getByRole('button', { name: 'Update Evaluation', exact: true }).click();

  // Step 4 (Review): Advance to Review and submit Run experiment
  await page.getByTestId('wizard-continue').click();
  const createRespPromise = page.waitForResponse(
    (r) => new URL(r.url()).pathname === EXPERIMENTS_V2 && r.request().method() === 'POST',
    { timeout: UI_READY },
  );
  await page.getByRole('button', { name: /^Run experiment/ }).click();
  const createResp = await createRespPromise;
  expect([200, 201]).toContain(createResp.status());
  const createBody = await createResp.json();
  const experimentId: string | undefined =
    createBody?.result?.experiment_id ||
    createBody?.result?.id ||
    createBody?.experiment_id ||
    createBody?.id ||
    String(createBody?.result || '').match(/experiment_id=([0-9a-f-]+)/i)?.[1];
  expect(experimentId, `Unexpected create response: ${JSON.stringify(createBody)}`).toBeTruthy();

  // PG Check 1: UserEvalMetric.config.params persisted as {min_words: 1, max_words: 30}
  await expect.poll(async () => {
    const metrics = await probe.pg<{ name: string; config: Record<string, any> }>(
      `SELECT name, config FROM model_hub_userevalmetric WHERE name = $1 AND organization_id = $2 AND NOT deleted`,
      [wizardEvalName, actor.organizationId],
    );
    return metrics[0]?.config?.params ?? null;
  }, POLL.ASYNC_JOB).toEqual({ min_words: 1, max_words: 30 });

  // Verify all 3 experiment rows complete with passing word_count_in_range verdicts
  await expect.poll(async () => {
    const cells = await probe.pg<{ status: string; value: string }>(
      `SELECT c.status, c.value FROM model_hub_cell c
       JOIN model_hub_column col ON col.id = c.column_id
       JOIN model_hub_dataset d ON d.id = c.dataset_id
       WHERE col.name LIKE $1 || '%' AND col.name NOT LIKE '%-reason'
         AND d.organization_id = $2 AND NOT c.deleted AND c.status = 'pass' AND c.value = 'Passed'`,
      [wizardEvalName, actor.organizationId],
    );
    return cells.length;
  }, POLL.ASYNC_JOB).toBe(3);

  const wizardReasons = await probe.pg<{ value: string }>(
    `SELECT c.value FROM model_hub_cell c
     JOIN model_hub_column col ON col.id = c.column_id
     JOIN model_hub_dataset d ON d.id = c.dataset_id
     WHERE col.name LIKE $1 || '%-reason'
       AND d.organization_id = $2 AND NOT c.deleted AND c.status = 'pass'`,
    [wizardEvalName, actor.organizationId],
  );
  expect(wizardReasons).toHaveLength(3);
  for (const r of wizardReasons) {
    expect(r.value).toContain('within [1, 30]');
  }

  // Adding an evaluation and scoring it is refused while a run is going: let this run finish first.
  await expect.poll(async () => {
    const rows = await probe.pg<{ status: string }>(
      'SELECT status FROM model_hub_experimentstable WHERE id = $1 AND NOT deleted',
      [experimentId],
    );
    return ['Queued', 'Running'].includes(rows[0]?.status ?? 'Running');
  }, POLL.ASYNC_JOB).toBe(false);

  // 4. Open Experiment Detail page and add a second word_count_in_range via Manage Evals drawer
  await page.goto(`/dashboard/develop/${datasetId}?tab=experiments`, { waitUntil: 'domcontentloaded' });
  await page.getByText(expName, { exact: true }).first().click();
  // The page shows the recorded run: its results action bar folds priority-3 actions
  // (including "Add evaluations") into "More actions" below 1536 px.
  const directAddEvals = page.getByRole('button', { name: /^Add evaluations$/i }).first();
  const moreActions = page.locator('[data-action-bar="results"]').getByRole('button', { name: 'More actions', exact: true });
  await expect(directAddEvals.or(moreActions).first()).toBeVisible({ timeout: UI_READY });
  if (await directAddEvals.isVisible()) {
    await directAddEvals.click();
  } else {
    await moreActions.click();
    await page.getByRole('menuitem', { name: /^Add evaluations$/i }).click();
  }

  // The drawer shows a skeleton until its list loads; the wizard's eval is in it, so Add always appears.
  const headerAdd = page.getByText(/^(?:Evals \(\d+\)|\d+ of \d+ selected)$/).locator('..')
    .getByRole('button', { name: 'Add', exact: true });
  await expect(headerAdd).toBeVisible({ timeout: UI_READY });
  await headerAdd.click();
  await page.getByPlaceholder('Search evaluations...', { exact: true }).fill('word_count_in_range');
  const drawerRow = page.getByRole('row').filter({ has: page.getByText('word_count_in_range', { exact: true }) });
  await drawerRow.getByRole('button', { name: 'Add', exact: true }).click();

  await page.getByPlaceholder('e.g. toxicity-check, my-custom-eval', { exact: true }).fill(drawerEvalName);
  await page.getByLabel('min_words', { exact: true }).fill('1');
  await page.getByLabel('max_words', { exact: true }).fill('25');

  const drawerMapping = page.locator('input[placeholder="Select column"]:visible').first();
  await expect(drawerMapping).toBeVisible({ timeout: UI_READY });
  await drawerMapping.click();
  const drawerSearchCols = page.getByPlaceholder('Search columns…', { exact: true });
  await expect(drawerSearchCols).toBeVisible({ timeout: 15_000 });
  await drawerSearchCols.fill('region');
  await page.getByRole('tooltip').filter({ has: drawerSearchCols }).getByText('region', { exact: true }).first().click();
  await expect(drawerMapping).toHaveValue('region', { timeout: 10_000 });
  await page.getByRole('button', { name: 'Add Evaluation', exact: true }).click();

  // On an experiment, adding an eval confirms first: it joins and scores the stored outputs.
  const addConfirm = page.getByRole('dialog').filter({
    has: page.getByRole('heading', { name: new RegExp(`^Add ${drawerEvalName} and score `) }),
  });
  const addEvalResp = page.waitForResponse(
    (r) => new URL(r.url()).pathname === `/model-hub/experiments/${experimentId}/add-eval/`
      && r.request().method() === 'POST',
    { timeout: UI_READY },
  );
  await addConfirm.getByRole('button', { name: 'Add and score', exact: true }).click();
  expect((await addEvalResp).status()).toBe(200);

  // PG Check 2: Manage Evals drawer persisted {min_words: 1, max_words: 25}
  await expect.poll(async () => {
    const metrics = await probe.pg<{ name: string; config: Record<string, any> }>(
      `SELECT name, config FROM model_hub_userevalmetric WHERE name = $1 AND organization_id = $2 AND NOT deleted`,
      [drawerEvalName, actor.organizationId],
    );
    return metrics[0]?.config?.params ?? null;
  }, POLL.ASYNC_JOB).toEqual({ min_words: 1, max_words: 25 });

  // PG Check 3: its scores are in a recorded run, which is what the page reads.
  await expect.poll(async () => {
    const items = await probe.pg<{ status: string }>(
      `SELECT ref->>'status' AS status
         FROM model_hub_experimentrun run
         JOIN model_hub_experimentrunitem item ON item.run_id = run.id AND NOT item.deleted
         CROSS JOIN LATERAL jsonb_array_elements(item.score_refs) ref
         JOIN model_hub_userevalmetric metric ON metric.id::text = ref->>'metric_id'
        WHERE run.experiment_id = $1 AND NOT run.deleted AND metric.name = $2`,
      [experimentId, drawerEvalName],
    );
    return items.map((item) => item.status);
  }, POLL.ASYNC_JOB).toEqual(['assessed', 'assessed', 'assessed']);
});
