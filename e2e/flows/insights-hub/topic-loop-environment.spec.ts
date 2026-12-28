import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { seedEnvironment } from '../../lib/environment-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { landEvidenceBatch } from '../../lib/simulate-seed';
import { createEval, drawer, ensureTypesafeKey, EVAL_DONE, expectCard, idsOf, NOTHING_DONE, onTopic, openTopic,
  rowOf, seedLoopProject, stopLoop, tile, track, TRACK_DONE, ui, UI_READY, undoEval, undoTrack, WENT_WRONG,
  type LoopProject,
} from './loop-steps';
import { backToTopic, importsOf, sendCases, suiteOf } from './loop-environment';

// Drafting is the builder's work in a sandbox, which this stack does not start. The hand-over, the drafting
// request, the review, the add and everything the topic's page says are the product's; the builder's answer
// is a stand-in run outside the browser (lib/simulate-seed.ts landEvidenceBatch, through the platform's own
// services), as SIM-E2E-054 uses it.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. seed the environment without its owner: the step does not open on Environment.
// 2. expect the unclear session among the cases: only the three that went wrong are sent.
// 3. skip the stand-in: the tile stays at "3 being drafted".
// 4. untick one draft: two are added.
// 5. take the topic off the import before the reload: the tests are there "through another topic".
// And with the server broken: an import saved without its topic (views/harness_environment.py
// _selection_with_topic), drafts that are added and never saved in the suite (services/evidence_import.py
// _save_added), an eval that is said to be removed and is still in Tasks (views/eval_task.py
// mark_eval_tasks_deleted).

const CASES = WENT_WRONG.length;
const ENVIRONMENT_DONE = 'Build testsEnvironment';

let started: LoopProject | undefined;
test.afterEach(async ({ actor, probe }) => {
  if (!started) return;
  const { projectId } = started;
  started = undefined;
  await stopLoop(actor, probe, projectId);
});

test.use({ viewport: { width: 1600, height: 1100 } });

test('INSIGHTSHUB-E2E-027: close a topic\'s loop with an eval, tests in a linked environment and an alert', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-027', area: 'insights-hub',
    userGoal: 'From the page of a topic that goes wrong, save an eval, make the sessions that went wrong tests of the environment that runs my agent, be told when the topic is better, and see all three done when I come back',
    steps: [
      'send 9 sessions to a new Observe project and sort them: 6 into one topic, 2 into another, 1 into none',
      'seed a built environment whose code agent is linked to the project, and save the org TypeSafe key',
      'sign in, open Insights from the sidebar, choose the project and click the topic in its Topics table',
      'on Close the loop, create the eval',
      'click Build tests, which opens on Environment, and add its cases to the environment',
      'in the environment, see the sessions picked, continue and create the drafts, then go back to the topic by the banner',
      'once the builder\'s stand-in has drafted them, open the review from the step and add the drafts to the suite',
      'go back to the topic and save the alert',
      'reload the page and open Build tests again',
      'undo the alert and the eval, each from its step',
    ],
    backendChecks: [
      'Postgres holds one import in the linked environment, kept with this topic, whose cases are exactly its 3 sessions that went wrong; the 2 that went right, the unclear one and the other topic\'s are not sent',
      'the environment\'s saved suite holds its own 2 scenarios and 3 more, one for each case, and the cases are added',
      'Postgres holds the eval run on the topic with its 6 answers, one live eval, and one alert on the topic',
      'after its Undo the alert and the live eval are gone; the import and the suite stay',
    ],
    browserChecks: [
      'the step says 3 being drafted, then 3 drafts to review, and is done only once they are in the suite',
      'the card reads 3/3 done after a reload, and the step says the 3 tests and that no other case is left to add',
      'the card reads 1/3 done after both Undos: the tests are still there',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 2 SPAN_VISIBLE 30 + EVAL_RESULT 90 + the seeds 90 + the builder's stand-in 240 + sign-in 2 UI_READY 120 +
  // the eleven steps in the page 660 = 1,230 s.
  test.setTimeout(1_230_000);
  page.setDefaultTimeout(UI_READY);
  // The sessions' text goes through redaction on its way into the environment.
  const suffix = redactionSafeSuffix(testInfo.workerIndex);
  const loop = await test.step('seed: 9 sessions, sorted into topics', () =>
    seedLoopProject(actor, probe, testInfo, 'hub27', suffix));
  started = loop;
  await ensureTypesafeKey(actor);
  const environment = await test.step('seed: a built environment of the project\'s agent', async () => {
    const seeded = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-hub27-env-${suffix}`,
      owner: { projectId: loop.projectId }, refuseSourceAtLaunch: true,
    });
    await testInfo.attach('environment', { contentType: 'application/json', body: JSON.stringify(seeded) });
    return seeded;
  });

  await test.step('UI: sign in and open the topic', async () => {
    await signInThroughPage(page, actor);
    await openTopic(page, loop);
    await expectCard(page, { ...NOTHING_DONE, 'Build tests': '2Build testsEnvironment ready' }, 0);
  }, { timeout: 3 * UI_READY });
  const made = await test.step('UI + PG: Create eval', () => createEval(page, probe, loop, testInfo));

  await test.step('UI: Build tests opens on the environment and says what goes there', async () => {
    await tile(page, 'Build tests').click();
    const open = drawer(page, 'Build tests');
    await ui(open.getByRole('radio', { name: /^Environment/ })).toBeChecked();
    await ui(rowOf(open, 'Cases')).toHaveText(`${CASES} that went wrong`);
    await ui(rowOf(open, 'Goes to')).toHaveText(environment.name);
    await ui(rowOf(open, 'Runs')).toHaveText(environment.owner!.name);
    await open.getByRole('button', { name: 'Add to environment', exact: true }).click();
  }, { timeout: UI_READY });

  await test.step('UI: the environment takes them, and the banner leads back', () =>
    sendCases(page, loop, environment.environmentId, CASES), { timeout: 4 * UI_READY });
  const importId = await test.step('PG: the import holds the topic\'s sessions that went wrong, and no other', async () => {
    const imports = await importsOf(probe, loop.projectId);
    await testInfo.attach('imports', { contentType: 'application/json', body: JSON.stringify(imports) });
    expect(imports).toEqual([{ id: expect.any(String), environment_id: environment.environmentId,
      topic_id: loop.topicId, source_kind: 'session', cases: idsOf(loop, WENT_WRONG).map((id) => `${id} queued`) }]);
    return imports[0].id;
  });
  await expectCard(page, { ...NOTHING_DONE, 'Create eval': EVAL_DONE, 'Build tests': `2Build tests${CASES} being drafted` }, 1);

  await test.step('UI: the drafts wait for a review, and the step is not done yet', async () => {
    const landed = landEvidenceBatch({ importId });
    await testInfo.attach('landed', { contentType: 'application/json', body: JSON.stringify(landed) });
    expect(landed.drafted).toHaveLength(CASES);
    // Looked at again every 20 seconds while they are drafted (loopApi.js DRAFTING_MS).
    await expectCard(page, { ...NOTHING_DONE, 'Create eval': EVAL_DONE,
      'Build tests': `2Build tests${CASES} drafts to review` }, 1);
  });

  await test.step('UI: review the drafts and add them to the suite', async () => {
    await tile(page, 'Build tests').click();
    await drawer(page, 'Build tests').getByRole('button', { name: 'Review drafts', exact: true }).click();
    await ui(page).toHaveURL((url) => url.pathname === `/dashboard/simulate/environments/${environment.environmentId}`);
    const review = page.getByTestId('evidence-review');
    await ui(review.getByTestId('draft-list').locator('[data-testid^="draft-row-"]')).toHaveCount(CASES);
    await review.getByRole('button', { name: `Add ${CASES} to the suite`, exact: true }).click();
    await ui(review.getByTestId('draft-list').getByText('Added', { exact: true })).toHaveCount(CASES);
    await page.getByRole('button', { name: 'Close', exact: true }).click();
    await ui(review).toBeHidden();
    await backToTopic(page, loop);
  }, { timeout: 3 * UI_READY });
  await test.step('PG: the saved suite holds a scenario for each case', async () => {
    expect((await importsOf(probe, loop.projectId)).flatMap((one) => one.cases))
      .toEqual(idsOf(loop, WENT_WRONG).map((id) => `${id} added`));
    const suite = await suiteOf(probe, environment.environmentId);
    await testInfo.attach('suite', { contentType: 'application/json', body: JSON.stringify(suite) });
    expect(suite.filter((one) => one.source_id === null).map((one) => one.scenario_key).sort())
      .toEqual([...environment.scenarioKeys].sort());
    expect(suite.flatMap((one) => one.source_id ?? []).sort()).toEqual(idsOf(loop, WENT_WRONG));
  });
  await expectCard(page, { ...NOTHING_DONE, 'Create eval': EVAL_DONE, 'Build tests': ENVIRONMENT_DONE }, 2);
  await test.step('UI + PG: Track saves one alert on the topic', () => track(page, probe, loop, actor.email));

  await test.step('UI: all three are done after a reload', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await onTopic(page, loop);
    await expectCard(page, { 'Create eval': EVAL_DONE, 'Build tests': ENVIRONMENT_DONE, Track: TRACK_DONE }, 3);
    await tile(page, 'Build tests').click();
    const open = drawer(page, 'Build tests');
    await ui(rowOf(open, 'In')).toHaveText(`${environment.name} · ${CASES} tests`);
    // Every case is there, so there is no other to add.
    await ui(open.getByRole('button', { name: 'Add more', exact: true })).toBeDisabled();
    await testInfo.attach('done', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
    await open.getByRole('button', { name: 'Close', exact: true }).last().click();
    await ui(open).toBeHidden();
  }, { timeout: 2 * UI_READY });

  await test.step('UI + PG: undo the alert', () => undoTrack(page, probe, loop), { timeout: 2 * UI_READY });
  await test.step('UI + PG: undo the eval', () => undoEval(page, probe, loop, made), { timeout: 2 * UI_READY });
  await test.step('UI + PG: the tests are still there', async () => {
    await expectCard(page, { ...NOTHING_DONE, 'Build tests': ENVIRONMENT_DONE }, 1);
    expect((await importsOf(probe, loop.projectId)).map((one) => one.id)).toEqual([importId]);
    expect(await suiteOf(probe, environment.environmentId)).toHaveLength(environment.scenarioKeys.length + CASES);
  });
});
