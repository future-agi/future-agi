import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL, type StateProbe } from '../../lib/state-probe';
import { answersNewSession, createEval, drawer, ensureTypesafeKey, EVAL_DONE, expectCard, NOTHING_DONE, onTopic,
  openTopic, rowOf, seedLoopProject, seeAlertInAlerts, seeEvalInTasks, SESSIONS, stopLoop, tile, track, TRACK_DONE,
  ui, UI_READY, undoEval, undoIn, undoTrack, WENT_RIGHT, WENT_WRONG, type LoopProject, type SessionKey,
} from './loop-steps';

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. expect the unsorted session among the run's answers in place of one of the topic's.
// 2. pause the live eval as the later session is sent: it is never answered.
// 3. expect rows of the other topic's session in place of one of this topic's.
// 4. sort the sessions with another failure text: each row says what its own reading said.
// 5. expect the alert on the other topic.
// 6. take the topic off the dataset before the reload: the step is no longer done.
// 7. put the dataset back after its Undo: the store has it again.
// 8. press Keep in place of Remove: nothing is undone.
// And with the server broken: a dataset saved without its topic (views/dataset.py), an abandoned session that
// does not count as gone wrong (services/topics/loop.py WRONG_OUTCOMES), an alert that is said to be removed and
// is not (views/topics/alerts.py delete).

// frontend/src/sections/topics/explore/topic/loop/loopModel.js datasetColumns, in the order they are made.
const COLUMNS = ['input', 'output', 'result', 'outcome', 'what_went_wrong', 'model', 'cost', 'latency_ms',
  'session_id', 'trace_id'];
// tracer/services/topics/loop.py RESULT_WORDS, and tracer/models/topics.py FactOutcome's labels.
const OUTCOMES: Partial<Record<string, string>> = { unresolved: 'Unresolved', escalated: 'Escalated',
  abandoned: 'Abandoned', resolved: 'Resolved' };
const DATASET_DONE = 'Build testsDataset';

let started: LoopProject | undefined;
test.afterEach(async ({ actor, probe }) => {
  if (!started) return;
  const { projectId } = started;
  started = undefined;
  await stopLoop(actor, probe, projectId);
});

interface DatasetRow { id: string; name: string; deleted: boolean; topic_id: string | null; expected: number | null }
/** Every dataset ever built from the topic, by the topic's id kept with it (loop.py topic_reference). */
const datasetsOf = (probe: StateProbe, topicId: string) => probe.pg<DatasetRow>(
  `SELECT id::text AS id, name, deleted, metadata->'topic'->>'topic_id' AS topic_id,
          (metadata->'topic'->>'rows')::int AS expected
     FROM model_hub_dataset WHERE metadata->'topic'->>'topic_id' = $1`, [topicId]);

/** The dataset's rows as `{column: value}`, by trace. */
async function rowsOf(probe: StateProbe, datasetId: string): Promise<Record<string, string>[]> {
  const cells = await probe.pg<{ row_id: string; name: string; value: string | null }>(
    `SELECT c.row_id::text AS row_id, col.name, c.value FROM model_hub_cell c
       JOIN model_hub_column col ON col.id = c.column_id JOIN model_hub_row r ON r.id = c.row_id
      WHERE c.dataset_id = $1 AND c.deleted = false AND col.deleted = false AND r.deleted = false`, [datasetId]);
  const rows = new Map<string, Record<string, string>>();
  for (const { row_id, name, value } of cells) rows.set(row_id, { ...rows.get(row_id), [name]: value ?? '' });
  return [...rows.values()].sort((one, other) => one.trace_id.localeCompare(other.trace_id));
}

/** The rows a topic's cases make: one for each turn, how its session went said on each. */
const expectedRows = (loop: LoopProject, keys: readonly SessionKey[]) => keys.flatMap((key) => {
  const { outcome, turns } = SESSIONS[key];
  const failure = 'failure' in SESSIONS[key] ? (SESSIONS[key] as { failure: string }).failure : '';
  // input and output are JSON columns, so a cell holds the text as JSON writes it.
  return turns.map(([input, output], index) => ({
    input: JSON.stringify(input), output: JSON.stringify(output),
    result: outcome === 'resolved' ? 'Went right' : 'Went wrong', outcome: OUTCOMES[outcome],
    what_went_wrong: failure, model: 'gpt-4o-mini', session_id: loop.sessions[key].id,
    trace_id: loop.sessions[key].traceIds[index],
  }));
}).sort((one, other) => one.trace_id.localeCompare(other.trace_id));

test.use({ viewport: { width: 1600, height: 1100 } });

test('INSIGHTSHUB-E2E-026: close a topic\'s loop with an eval, a dataset and an alert, and undo each', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-026', area: 'insights-hub',
    userGoal: 'From the page of a topic that goes wrong, save an eval that answers every new session, turn the topic\'s cases into a dataset and be told when the topic is better, see all three done when I come back, and take each back',
    steps: [
      'send 9 sessions to a new Observe project and sort them: 6 into one topic, 2 into another, 1 into none',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'sign in, open Insights from the sidebar, choose the project and click the topic in its Topics table',
      'on Close the loop, click Create eval, read what it answers and create it',
      'open the eval in Tasks from its step and go back',
      'click Build tests, keep Dataset, read its cases and build it',
      'open the dataset in Datasets from its step, read its rows and go back',
      'click Track, set the line to 80% and save the alert',
      'open the alert in Alerts from its step and go back',
      'reload the page',
      'send 1 more session to the project',
      'undo the alert, the dataset and the eval, each from its step, and reload again',
    ],
    backendChecks: [
      'Postgres holds one eval run asked of this topic and one live eval on the same question; the run answered the topic\'s 6 sessions and no other',
      'the live eval answers the session sent after it was made, and only that one',
      'Postgres holds one dataset kept with this topic, whose rows are the turns of its 3 sessions that went wrong and its 2 that went right, each with what was asked and answered, how it went and what went wrong; the unclear session and the other topic\'s are not in it',
      'Postgres holds one alert on this topic\'s resolution rate, back above 0.8, to the signed-in person, not muted',
      'after its Undo the alert, the dataset and the live eval with its answer are gone, and the run\'s 6 answers are still there',
    ],
    browserChecks: [
      'the card reads 0/3 done, then 1/3, 2/3 and 3/3 with each step\'s own words, and 3/3 again after a reload',
      'Tasks shows the eval\'s question, Datasets the 6 rows with their results, Alerts the alert',
      'each Undo says what goes before it does, and the card reads 0/3 done after the last reload',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 3 SPAN_VISIBLE 45 + 3 EVAL_RESULT 270 + ASYNC_JOB 60 + the seed 60 + sign-in 2 UI_READY 120 + the
  // eleven steps in the page 660 = 1,215 s.
  test.setTimeout(1_215_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const loop = await test.step('seed: 9 sessions, sorted into topics', () =>
    seedLoopProject(actor, probe, testInfo, 'hub26', suffix));
  started = loop;
  await ensureTypesafeKey(actor);

  await test.step('UI: sign in and open the topic', async () => {
    await signInThroughPage(page, actor);
    await openTopic(page, loop);
    await expectCard(page, NOTHING_DONE, 0);
  }, { timeout: 3 * UI_READY });

  const made = await test.step('UI + PG: Create eval answers the topic\'s sessions and saves one live eval', () =>
    createEval(page, probe, loop, testInfo));
  await expectCard(page, { ...NOTHING_DONE, 'Create eval': EVAL_DONE }, 1);
  await test.step('UI: the eval is in Tasks', () => seeEvalInTasks(page, loop, made), { timeout: 2 * UI_READY });

  const dataset = await test.step('UI: Build tests, as a dataset', async () => {
    await tile(page, 'Build tests').click();
    const open = drawer(page, 'Build tests');
    const choices = open.getByRole('radiogroup', { name: 'Build tests as', exact: true });
    // No environment is linked, so the step opens on the dataset.
    await ui(choices.getByRole('radio', { name: /^Dataset/ })).toBeChecked();
    await ui(rowOf(open, 'Cases')).toHaveText(
      `${WENT_WRONG.length} that went wrong + ${WENT_RIGHT.length} that went right`);
    await ui(open.getByText(/ 1 session with an unclear end is left out\.$/)).toBeVisible();
    await open.getByRole('button', { name: 'Build dataset', exact: true }).click();
    const toast = page.getByText(new RegExp(`^Dataset built: ${WENT_WRONG.length + WENT_RIGHT.length} sessions in “.+”\\.$`));
    await ui(toast).toBeVisible();
    await ui(open).toBeHidden();
    const built = await datasetsOf(probe, loop.topicId);
    expect(built).toHaveLength(1);
    await ui(toast).toContainText(`“${built[0].name}”`);
    expect(built[0].name).toMatch(new RegExp(`^${loop.topicName} · cases from [A-Z][a-z]{2} \\d{1,2}$`));
    return built[0];
  }, { timeout: 2 * UI_READY });

  const expected = expectedRows(loop, [...WENT_WRONG, ...WENT_RIGHT]);
  await test.step('PG: its rows are the turns of the sessions that went wrong and right, and no other', async () => {
    expect(dataset).toMatchObject({ deleted: false, expected: expected.length });
    await expect.poll(async () => (await rowsOf(probe, dataset.id)).length, POLL.ASYNC_JOB).toBe(expected.length);
    const rows = await rowsOf(probe, dataset.id);
    await testInfo.attach('dataset-rows', { contentType: 'application/json', body: JSON.stringify(rows) });
    expect(rows.map((row) => Object.keys(row).sort())).toEqual(rows.map(() => [...COLUMNS].sort()));
    expect(rows).toEqual(expected.map((row) => expect.objectContaining(row)));
  });
  await expectCard(page, { ...NOTHING_DONE, 'Create eval': EVAL_DONE, 'Build tests': DATASET_DONE }, 2);

  await test.step('UI: the dataset is in Datasets, with its rows', async () => {
    const [column] = await probe.pg<{ id: string }>(
      'SELECT id::text AS id FROM model_hub_column WHERE dataset_id = $1 AND name = $2 AND deleted = false',
      [dataset.id, 'result']);
    await tile(page, 'Build tests').click();
    const open = drawer(page, 'Build tests');
    await ui(rowOf(open, 'Name')).toHaveText(dataset.name);
    await ui(rowOf(open, 'Rows')).toHaveText(String(expected.length));
    await open.getByRole('button', { name: 'Open in Datasets', exact: true }).click();
    await ui(page).toHaveURL((url) => url.pathname === `/dashboard/develop/${dataset.id}`);
    const cells = page.locator(`.ag-row[row-id] [col-id="${column.id}"]`);
    await ui(cells).toHaveCount(expected.length);
    await ui.poll(async () => (await cells.allInnerTexts()).map((text) => text.trim()).sort())
      .toEqual(expected.map((row) => row.result).sort());
    await page.goBack();
    await onTopic(page, loop);
  }, { timeout: 2 * UI_READY });

  const alert = await test.step('UI + PG: Track saves one alert on the topic', () => track(page, probe, loop, actor.email));
  await test.step('UI: the alert is in Alerts', () => seeAlertInAlerts(page, loop, alert), { timeout: 2 * UI_READY });

  await test.step('UI: all three are done after a reload', async () => {
    const done = { 'Create eval': EVAL_DONE, 'Build tests': DATASET_DONE, Track: TRACK_DONE };
    await expectCard(page, done, 3);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await onTopic(page, loop);
    await expectCard(page, done, 3);
    await testInfo.attach('done', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
  }, { timeout: 2 * UI_READY });

  await test.step('PG: the live eval answers a session that comes after it', () => answersNewSession(probe, loop, made));

  await test.step('UI + PG: undo the alert', () => undoTrack(page, probe, loop), { timeout: 2 * UI_READY });
  await test.step('UI + PG: undo the dataset', async () => {
    await tile(page, 'Build tests').click();
    await undoIn(page, drawer(page, 'Build tests'),
      new RegExp(`^This removes it from Datasets with the ${expected.length} rows it has, also any that somebody added\\. If it changes before that, it stays\\.`),
      `Undone. “${dataset.name}” was removed from Datasets.`);
    await ui(tile(page, 'Build tests')).toHaveText(NOTHING_DONE['Build tests']);
    expect(await datasetsOf(probe, loop.topicId)).toEqual([{ ...dataset, deleted: true }]);
  }, { timeout: 2 * UI_READY });
  await test.step('UI + PG: undo the eval', () => undoEval(page, probe, loop, made), { timeout: 2 * UI_READY });

  await test.step('UI: nothing is done after another reload', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await onTopic(page, loop);
    await expectCard(page, NOTHING_DONE, 0);
  }, { timeout: UI_READY });
});
