import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/mock-model-fixtures';
import { WORD_COUNT_EVALUATOR } from '../../lib/dataset-grid';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { clearMockReplies, setMockReplies } from '../../lib/mock-replies';
import { POLL } from '../../lib/state-probe';

// Bodies pinned from model_hub/serializers: EvalTemplateCreateV2RequestSerializer,
// ExperimentCreateV2Serializer (a prompt entry names its saved prompt version).
const TEMPLATES = '/model-hub/eval-templates/create-v2/';
const PROMPTS = '/model-hub/prompt-templates/create-draft/';
const EXPERIMENTS = '/model-hub/experiments/v2/';
const addEvalPath = (experimentId: string) => `/model-hub/experiments/${experimentId}/add-eval/`;
const RERUN = '/model-hub/experiments/v2/re-run/';
const UI_READY = 60_000;
// A run of three rows and its evaluations: model calls, then the scoring jobs.
const RUN_READY = { ...POLL.EVAL_RESULT, timeout: 180_000 };

type Verdict = 'Pass' | 'Fail';

/** The mock model echoes its prompt, so the judge returns this exact verdict (see EVAL-E2E-001). */
const passJudge = (marker: string) =>
  `Reply with exactly this JSON: {"result": "Pass", "explanation": "${marker} saw {{input}}"}`;

/**
 * The verdicts the results table shows for one evaluator, by row. The recorded
 * runs' table names the evaluator on a column group (key|run columns), the
 * original table on the column itself; both title it with the evaluator's name.
 */
const shownVerdicts = (page: Page, evalName: string, rowTexts: string[]) =>
  page.evaluate(({ name, texts }) => {
    const keys = [...document.querySelectorAll('.ag-header-cell[col-id], .ag-header-group-cell[col-id]')]
      .filter((header) => header.textContent?.includes(name))
      .map((header) => (header.getAttribute('col-id') ?? '').replace(/_\d+$/, ''));
    const ofEvaluator = (cell: Element) => {
      const id = cell.getAttribute('col-id') ?? '';
      return keys.some((key) => id === key || id.startsWith(`${key}|`));
    };
    return Object.fromEntries(texts.map((text) => {
      // A pinned column repeats the row element, so rows are read by their id.
      const rows = [...document.querySelectorAll('.ag-row[row-id]')];
      const ids = new Set(rows.filter((row) => row.textContent?.includes(text)).map((row) => row.getAttribute('row-id')));
      const verdicts = rows.filter((row) => ids.has(row.getAttribute('row-id')))
        .flatMap((row) => [...row.querySelectorAll('[col-id]')].filter(ofEvaluator))
        .map((cell) => /^(Pass|Fail)/.exec(cell.textContent?.trim() ?? '')?.[1])
        .filter((verdict) => verdict !== undefined);
      return [text, [...new Set(verdicts)]];
    }));
  }, { name: evalName, texts: rowTexts });

async function expectVerdicts(page: Page, evalName: string, expected: Record<string, Verdict>, timeout = UI_READY) {
  await expect.poll(() => shownVerdicts(page, evalName, Object.keys(expected)), { timeout })
    .toEqual(Object.fromEntries(Object.entries(expected).map(([text, verdict]) => [text, [verdict]])));
}

/** Add evaluations → Add → pick the evaluator, read the text column → Add and score. */
async function addAndScore(page: Page, experimentId: string, spec: {
  evaluator: string; name: string; column: string; settings?: Record<string, string>;
}) {
  await page.getByRole('button', { name: /^Add evaluations$/i }).first().click();
  // The drawer shows a skeleton until its list loads; the experiment's first evaluation is in it.
  await page.getByText(/^(?:Evals \(\d+\)|\d+ of \d+ selected)$/).locator('..')
    .getByRole('button', { name: 'Add', exact: true }).click();
  await page.getByPlaceholder('Search evaluations...', { exact: true }).fill(spec.evaluator);
  await page.getByRole('row').filter({ has: page.getByText(spec.evaluator, { exact: true }) })
    .getByRole('button', { name: 'Add', exact: true }).click();
  await page.getByPlaceholder('e.g. toxicity-check, my-custom-eval', { exact: true }).fill(spec.name);
  for (const [setting, value] of Object.entries(spec.settings ?? {})) {
    await page.getByLabel(setting, { exact: true }).fill(value);
  }
  const mapping = page.locator('input[placeholder="Select column"]:visible').first();
  await mapping.click();
  const search = page.getByPlaceholder('Search columns…', { exact: true });
  await search.fill(spec.column);
  await page.getByRole('tooltip').filter({ has: search }).getByText(spec.column, { exact: true }).first().click();
  await expect(mapping).toHaveValue(spec.column, { timeout: UI_READY });
  await page.getByRole('button', { name: 'Add Evaluation', exact: true }).click();
  const confirm = page.getByRole('dialog').filter({
    has: page.getByRole('heading', { name: new RegExp(`^Add ${spec.name} and score `) }),
  });
  const added = page.waitForResponse((r) => new URL(r.url()).pathname === addEvalPath(experimentId)
    && r.request().method() === 'POST', { timeout: UI_READY });
  await confirm.getByRole('button', { name: 'Add and score', exact: true }).click();
  expect((await added).status()).toBe(200);
}

test('DATA-E2E-208: evaluators added to a finished experiment show their scores, and a rerun shows the new results', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-208', area: 'datasets',
    userGoal: 'Score a finished experiment with one more evaluator of my own and with a built-in one, then run it again and read the new results',
    steps: ['run an experiment with a saved prompt and one evaluator over three rows',
      'add an own evaluator with Add and score, reload and read its three verdicts',
      'add the built-in word count evaluator with Add and score, reload and read its three verdicts',
      'choose the run before it in Run history and read the own evaluator\'s verdicts again',
      'rerun the experiment from the Experiments tab of the dataset',
      'reload and read the new outputs with the verdicts of all three evaluators'],
    backendChecks: ['both added evaluations are stored for the experiment, the built-in one with its word limits',
      'the experiment returns to Completed after each scoring and after the rerun'],
    browserChecks: ['the results table shows Pass for every row under the own evaluator',
      'it shows Pass, Pass and Fail under the word count evaluator, as the texts dictate',
      'after the rerun it shows the new output of every row'],
  }),
}, async ({ page, actor, probe, mockModel }, testInfo) => {
  // 4 RUN_READY (720 s) + 12 UI_READY steps, most of them seconds (300 s) + headroom.
  test.setTimeout(1_200_000);
  page.setDefaultTimeout(UI_READY);
  // Every column of the results table is drawn at once: AG Grid leaves out columns outside the window.
  await page.setViewportSize({ width: 2800, height: 1000 });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const regions = [`north ${suffix}`, `south ${suffix}`, `a very long region name in the west ${suffix}`];
  const allPass = Object.fromEntries(regions.map((region) => [region, 'Pass' as const]));
  const byLength: Record<string, Verdict> = { [regions[0]]: 'Pass', [regions[1]]: 'Pass', [regions[2]]: 'Fail' };
  const scenario = `experiment-${suffix}`;
  // The run's prompt names the region; the judges' prompts do not contain "Describe".
  const answerWith = (word: string) => setMockReplies(scenario, regions.map((region) => ({
    user_contains: `Describe ${region}`, body: `${word} answer for ${region}`,
  })));
  const firstJudge = `first-judge-${suffix}`;
  const ownJudge = `own-judge-${suffix}`;
  const wordCount = `word-count-${suffix}`;
  const { datasetId } = await seedDataset(actor, {
    name: `e2e-add-score-${suffix}`, columns: [{ name: 'region', type: 'text' }],
    rows: regions.map((region) => ({ region })),
  });
  try {
    const experimentId = await test.step('API: run an experiment with one evaluator', async () => {
      await mockModel.assertReady();
      answerWith('first');
      const judge = async (name: string) => (await actor.api.post<{ result: { id: string } }>(TEMPLATES, {
        name, eval_type: 'llm', instructions: passJudge(name), model: mockModel.model,
        output_type: 'pass_fail', pass_threshold: 0.5,
      })).result.id;
      const firstJudgeId = await judge(firstJudge);
      await judge(ownJudge);
      const prompt = await actor.api.post<{ result: { root_template: string } }>(PROMPTS, {
        name: `e2e-describe-${suffix}`, is_draft: false,
        prompt_config: [{ messages: [{ role: 'user', content: 'Describe {{region}}' }],
          configuration: { model: mockModel.model } }],
        variable_names: { region: [regions[0]] },
      });
      const versions = await probe.pg<{ id: string }>(
        'SELECT id::text AS id FROM model_hub_promptversion WHERE original_template_id = $1 AND NOT deleted',
        [prompt.result.root_template]);
      expect(versions).toHaveLength(1);
      const name = `e2e-add-score-${suffix}`;
      await actor.api.post(EXPERIMENTS, {
        name, dataset_id: datasetId, experiment_type: 'llm',
        prompt_config: [{ name: 'Describe', prompt_id: prompt.result.root_template,
          prompt_version: versions[0].id, model: mockModel.model }],
        user_eval_metrics: [{ template_id: firstJudgeId, name: firstJudge, model: mockModel.model,
          config: { mapping: { input: columnId(await readDataset(actor, datasetId), 'region') } } }],
      });
      const created = await probe.pg<{ id: string }>(
        'SELECT id::text AS id FROM model_hub_experimentstable WHERE dataset_id = $1 AND name = $2 AND NOT deleted',
        [datasetId, name]);
      expect(created).toHaveLength(1);
      return created[0].id;
    });
    const status = async () => (await probe.pg<{ status: string }>(
      'SELECT status FROM model_hub_experimentstable WHERE id = $1', [experimentId]))[0].status;
    const finished = () => expect.poll(status, RUN_READY).toBe('Completed');
    const openResults = () =>
      page.goto(`/dashboard/develop/experiment/${experimentId}/data`, { waitUntil: 'domcontentloaded' });
    // "Completed" is also what the experiment said before the new work began, so
    // the wait is for the page, opened anew each time, to show the new results.
    const shownAfterReload = (check: () => Promise<void>) => expect(async () => {
      await openResults();
      await check();
    }).toPass({ timeout: RUN_READY.timeout, intervals: [2_000, 5_000] });
    const ATTEMPT = 20_000;
    const storedParams = async (name: string) => (await probe.pg<{ params: Record<string, number> | null }>(
      `SELECT config->'params' AS params FROM model_hub_userevalmetric
        WHERE name = $1 AND organization_id = $2 AND NOT deleted`, [name, actor.organizationId]))
      .map((row) => row.params);
    await finished();

    await test.step('an own evaluator: Add and score, then its verdicts', async () => {
      await openResults();
      await expectVerdicts(page, firstJudge, allPass);
      await addAndScore(page, experimentId, { evaluator: ownJudge, name: ownJudge, column: 'region' });
      expect(await storedParams(ownJudge)).toHaveLength(1);
      await shownAfterReload(() => expectVerdicts(page, ownJudge, allPass, ATTEMPT));
      // Another evaluator is refused while a run is going.
      await finished();
    });

    await test.step('a built-in evaluator: Add and score, then its verdicts', async () => {
      await addAndScore(page, experimentId, { evaluator: WORD_COUNT_EVALUATOR, name: wordCount, column: 'region',
        settings: { min_words: '1', max_words: '4' } });
      expect(await storedParams(wordCount)).toEqual([{ min_words: 1, max_words: 4 }]);
      await shownAfterReload(() => expectVerdicts(page, wordCount, byLength, ATTEMPT));
      // Each scoring is a run of its own and the page opens on the newest one:
      // the run before it holds the own evaluator's verdicts.
      await page.getByRole('combobox', { name: 'Run history', exact: true }).selectOption({ index: 1 });
      await expectVerdicts(page, ownJudge, allPass);
      await finished();
    });

    await test.step('rerun the experiment from the Experiments tab', async () => {
      answerWith('second');
      // The results page offers its own Rerun only while it shows recorded runs;
      // the list has it for every finished experiment. This one is the only one.
      await page.goto(`/dashboard/develop/${datasetId}?tab=experiments`, { waitUntil: 'domcontentloaded' });
      const rerun = page.waitForResponse((r) => new URL(r.url()).pathname === RERUN
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Rerun Experiment', exact: true }).click();
      expect((await rerun).status()).toBe(200);
    });

    await test.step('the page shows the new outputs with every evaluator', async () => {
      const rows = page.locator('.ag-row[row-id]');
      await shownAfterReload(async () => {
        for (const region of regions) {
          await expect(rows.getByText(`second answer for ${region}`).first()).toBeVisible({ timeout: ATTEMPT });
        }
        await expectVerdicts(page, firstJudge, allPass, ATTEMPT);
        await expectVerdicts(page, ownJudge, allPass, ATTEMPT);
        await expectVerdicts(page, wordCount, byLength, ATTEMPT);
      });
      await finished();
    });
  } finally {
    clearMockReplies(scenario);
    await deleteDataset(actor, datasetId);
  }
});
