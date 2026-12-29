import { randomUUID } from 'node:crypto';
import { request, type Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// Routes, pinned from futureagi/model_hub/urls.py. Bodies are CreateEmptyDatasetRequestSerializer's,
// DatasetAddColumnsRequestSerializer's and DatasetAddRowsRequestSerializer's
// (model_hub/serializers/contracts.py), as flows/simulate/evidence-import-from-dataset.spec.ts sends them.
const CREATE_DATASET = '/model-hub/develops/create-empty-dataset/';
const addColumns = (dataset: string) => `/model-hub/develops/${dataset}/add_columns/`;
const addRows = (dataset: string) => `/model-hub/develops/${dataset}/add_rows/`;
// futureagi/model_hub/urls.py; the body is EvalTemplateCreateV2RequestSerializer's, as
// flows/tasks/task-eval-cleared-mapping.spec.ts sends it.
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
// frontend/src/sections/tasks/datasetSourceApi.js EVAL_TASK_DATASET_SOURCE_URL.
const CREATE_TASK = '/tracer/eval-task/dataset-source/';

// Copy, pinned from frontend/src/sections/develop-detail/DataTab/datasetEvalTaskAction.js.
const RUN_MENU = 'Run eval task';
const NEW_TASK = 'New eval task for this dataset';
// frontend/src/sections/tasks/components/DatasetScoringProgress.jsx, its test id and row count.
const PROGRESS = 'dataset-scoring-progress';
const ROWS_SCORED = '0 / 2 rows scored';

// The dataset's one column.
const COLUMN = 'question';

type TaskRow = { id: string; status: string; filters: Record<string, unknown> };

/** The saved task as a dataset task: every dataset part is there, and nothing of a trace task is. */
async function expectDatasetTask(page: Page, task: { name: string; datasetId: string; datasetName: string }): Promise<void> {
  const { name: taskName, datasetId, datasetName } = task;
  // The parts that show come first, so the page has painted before anything is asserted missing.
  await expect(page.getByRole('heading', { name: taskName, exact: true })).toBeVisible({ timeout: UI_READY });
  const progress = page.getByTestId(PROGRESS);
  await expect(progress).toBeVisible({ timeout: UI_READY });
  await expect(progress.getByText(ROWS_SCORED)).toBeVisible({ timeout: UI_READY });
  await expect(progress.getByRole('link', { name: datasetName, exact: true }))
    .toHaveAttribute('href', `/dashboard/develop/${datasetId}`);
  // TaskHeader.jsx: the dataset chip sits in the header, outside the progress panel.
  await expect(page.locator('.MuiChip-root').filter({ hasText: datasetName }).first()).toBeVisible();
  // Settings are shown, not edited: the name is locked and evaluations cannot be added, edited or removed.
  await expect(page.getByRole('textbox', { name: /^Task name/ })).toBeDisabled();
  for (const name of ['Add evaluation', 'Edit evaluation', 'Remove evaluation']) {
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0);
  }

  // TaskConfigPanel.jsx: the project field and the "Run evaluations on" tabs belong to trace tasks.
  await expect(page.getByLabel(/^Project/)).toHaveCount(0);
  await expect(page.getByText('Run evaluations on', { exact: true })).toHaveCount(0);
  for (const name of ['Spans', 'Traces', 'Sessions']) {
    await expect(page.getByRole('tab', { name, exact: true })).toHaveCount(0);
  }
  // The dataset's stored keys used to be drawn as filters.
  await expect(page.getByText(/source_type|dataset_id|dataset_name|dataset_progress/)).toHaveCount(0);
  // TaskDetailPage.jsx: each of these would save or run the task as a trace task.
  for (const name of ['Save', 'Test on this row', 'Re-run', 'Actions', 'Pause', 'Resume']) {
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0);
  }
}

test('TASK-E2E-003: an evaluation task created from a dataset opens from the task list as a dataset task', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'TASK-E2E-003',
    area: 'tasks',
    userGoal:
      'A person creates an evaluation task from a dataset, opens it later from the task list, and sees the dataset it scores and how far it has got, without the project, span and filter settings of a trace task.',
    steps: [
      'seed an observe project with one trace, a dataset with two rows, and an evaluation that reads the whole record',
      'sign in through the page, open the dataset from the sidebar, and choose Run eval task, New eval task for this dataset',
      'name the task, add the evaluation and create it, which returns to the dataset',
      'open Tasks from the sidebar and open the task by its name',
      'see the dataset and its scoring progress, with the settings locked and no trace settings or actions',
      'reload the page and see the same',
    ],
    backendChecks: [
      "the browser's POST /tracer/eval-task/dataset-source/ names the seeded dataset and answers 200",
      'Postgres tracer_eval_task holds one task of that name, whose filters name the seeded dataset as its source',
      'after the task is opened and reloaded its stored filters are unchanged',
    ],
    browserChecks: [
      'the task page shows the dataset, 0 of 2 rows scored and a locked name and evaluation',
      'the task page shows no project, no Spans, Traces or Sessions choice, no dataset keys as filters, and no Save, Test, Re-run, Actions, Pause or Resume',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Span visibility, then the browser steps; most follow something already on screen.
  test.setTimeout(240_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-task-dataset-${suffix}`;
  const datasetName = `e2e-task3-data-${suffix}`;
  const taskName = `e2e-task3-${suffix}`;
  const evalName = `e2e-task3-eval-${suffix}`;

  const datasetId = await test.step('seed a trace, a dataset with two rows and an evaluation', async () => {
    // A dataset task is stored under a project of the workspace
    // (tracer/views/eval_task_dataset_source.py), and the first trace creates one.
    const req = await request.newContext();
    try {
      const trace = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        resourceAttributes: { project_type: 'observe' },
      });
      await expect.poll(async () => Number((await probe.pg<{ n: string }>(
        'SELECT count(*) AS n FROM tracer_project WHERE organization_id = $1 AND name = $2 AND deleted = false',
        [actor.organizationId, projectName]))[0].n), POLL.SPAN_VISIBLE).toBe(1);
      const created = await actor.api.post<{ result: { dataset_id: string } }>(CREATE_DATASET, {
        new_dataset_name: datasetName, row: 0,
      });
      const id = created.result.dataset_id;
      await actor.api.post(addColumns(id), { new_columns_data: [{ name: COLUMN, data_type: 'text' }] });
      await actor.api.post(addRows(id), { rows: ['a', 'b'].map((one) => ({
        id: randomUUID(), cells: [{ column_name: COLUMN, value: `e2e question ${suffix} ${one}` }],
      })) });
      await actor.api.post(TEMPLATES_CREATE, {
        name: evalName, eval_type: 'agent', mode: 'quick', output_type: 'pass_fail', pass_threshold: 0.5,
        model: 'gpt-4o', instructions: `Answer Pass when {{${COLUMN}}} is a question.`,
        // EvalPickerConfigFull.jsx: an evaluation that reads the whole record needs no sample trace row
        // before it can be added. Any other kind stays disabled in a dataset task, which has none.
        data_injection: { span_context: true }, check_internet: false, error_localizer_enabled: false,
      });
      await testInfo.attach('seeded.json', { contentType: 'application/json',
        body: JSON.stringify({ organizationId: actor.organizationId, projectName, traceId: trace.traceId,
          datasetId: id, datasetName, taskName }) });
      return id;
    } finally {
      await req.dispose();
    }
  });

  const storedTasks = () => probe.pg<TaskRow>(
    'SELECT t.id::text, t.status, t.filters FROM tracer_eval_task t JOIN tracer_project p ON p.id = t.project_id '
      + 'WHERE p.organization_id = $1 AND t.name = $2 AND t.deleted = false',
    [actor.organizationId, taskName]);

  await test.step('open the dataset from the sidebar and create the task', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
    await page.getByRole('navigation').getByRole('link', { name: 'Dataset', exact: true })
      .click({ timeout: UI_READY });
    await page.getByText(datasetName, { exact: true }).first().click({ timeout: UI_READY });
    await page.getByRole('button', { name: RUN_MENU, exact: true }).click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: NEW_TASK }).click({ timeout: UI_READY });
    await page.getByRole('textbox', { name: /^Task name/ }).fill(taskName, { timeout: UI_READY });
    // The task list leaves out a task with no evaluation (tracer/views/eval_task.py _has_active_eval).
    await page.getByRole('button', { name: 'Add evaluation', exact: true }).click({ timeout: UI_READY });
    await page.getByPlaceholder('Search evaluations...').fill(evalName, { timeout: UI_READY });
    await page.getByRole('row').filter({ hasText: evalName })
      .getByRole('button', { name: 'Add', exact: true }).click({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Add Evaluation', exact: true }).click({ timeout: UI_READY });
    const created = page.waitForResponse(
      res => new URL(res.url()).pathname === CREATE_TASK && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await page.getByRole('button', { name: 'Create task', exact: true }).click({ timeout: UI_READY });
    const response = await created;
    expect(response.status(), await response.text()).toBe(200);
    expect(response.request().postDataJSON()).toMatchObject({ name: taskName, dataset_id: datasetId });
    // TaskCreatePage.jsx goes back to the page the task was started from.
    await expect(page).toHaveURL(new RegExp(`/dashboard/develop/${datasetId}`), { timeout: UI_READY });
  });

  const before = await test.step('the task is stored with the dataset as its source', async () => {
    const rows = await storedTasks();
    expect(rows).toHaveLength(1);
    expect(rows[0].filters).toMatchObject({
      source_type: 'dataset', dataset_id: datasetId, dataset_name: datasetName,
    });
    return rows;
  });

  await test.step('open the task from the task list', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Tasks', exact: true })
      .click({ timeout: UI_READY });
    await page.getByRole('row').filter({ hasText: taskName }).getByText(taskName, { exact: true })
      .click({ timeout: UI_READY });
    await expect(page).toHaveURL(new RegExp(`/dashboard/tasks/${before[0].id}`), { timeout: UI_READY });
    await expectDatasetTask(page, { name: taskName, datasetId, datasetName });
  });

  await test.step('reload: still a dataset task, and its source is unchanged', async () => {
    await page.reload({ waitUntil: 'domcontentloaded', timeout: UI_READY });
    await expectDatasetTask(page, { name: taskName, datasetId, datasetName });
    const after = await storedTasks();
    expect(after.map((row) => ({ id: row.id, filters: row.filters })))
      .toEqual(before.map((row) => ({ id: row.id, filters: row.filters })));
  });
});
