import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import type { TestActor } from '../../lib/provisioning';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// The Evaluate tab of a finished run, in the browser: pick the failed trials, type a Yes/No question, read what
// the check says can be read, evaluate, and read each trial's answer. The run holds four chat calls: a, b and c
// failed by the run's task checks, d passed; a's agent reply carries the marker below, c has no transcript.
//
// The mock answers the decision model with the question's last label (No) when the call's evidence holds the
// marker e2e-decision:pass, and with its first label (Yes) otherwise (e2e/stack/mock-llm/server.mjs decisions():
// matched against the grader's state, the call's evidence only). So a answers No and b Yes. The answers are
// written out below, never derived from where the marker sits. c has nothing to read, so it is not read.
//
// Not claimed here: Stop and the answering state (the mock answers at once), the Grading error tile, categories,
// several questions, other Reads, Ask again and opening a trial. Those are covered by the backend and unit tests.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// Routes, pinned from futureagi/simulate/urls.py:291,296,301 (served under /simulate/), as
// frontend/src/utils/axios.js:1984-1995 (endpoints.runResultsV3.asks / askCheck / askDetail) calls them.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
// frontend/src/utils/axios.js:1359-1360 (endpoints.develop.apiKey.create / .status), as SIM-E2E-056 uses them.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AI Providers posts for a first TypeSafe key (copied from e2e/flows/simulate/run-ask.spec.ts:36-38).
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// e2e/stack/mock-llm/server.mjs:37: the evidence holding this answers a question's last label.
const PASS_MARKER = 'e2e-decision:pass';

// The run page, pinned from frontend/src/routes/sections/dashboard.jsx:1579,1588
// (environments/:envId/runs/:testId/:executionId); its tab "Evaluate" from
// frontend/src/sections/simulate/environments/workspace/runs/detail/RunDetail.jsx:675 (no URL param for it).
const runPage = (env: string, runTest: string, run: string) =>
  `/dashboard/simulate/environments/${env}/runs/${runTest}/${run}`;
const EVALUATE_TAB = 'Evaluate';
// The rest are pinned from frontend/src/sections/simulate/environments/workspace/runs/detail/evaluate/, written
// evaluate/ below.
// evaluate/ScopePicker.jsx:58,62 and askModel.js:233-237: the combobox and its options "<label> · <n>".
const WHICH_TRIALS = 'Which trials';
const ALL_TRIALS_4 = 'All trials · 4';
const FAILED_TRIALS_3 = 'Failed trials · 3';
// frontend/src/sections/projects/LLMTracing/InstantEval/QuestionEditor.jsx:193.
const QUESTION_1 = 'Question 1';
// evaluate/ScopePicker.jsx:120 (askModel.js:154 denominatorLine) and :125.
const CHECK_COUNT_LINE = '2 evaluated of 3 requested';
const CHECK_SKIPPED_LINE = "1 trial can't be read — counted as skipped";
// evaluate/AskTrialsComposer.jsx:373.
const ASK_REFUSAL = 'ask-refusal';
// evaluate/AskTrialsComposer.jsx:411: the check's ready count, once the check lands.
const EVALUATE_2 = 'Evaluate 2 trials';
// evaluate/AskTrialsComposer.jsx:127-131 and askModel.js:235: the scope's selection, named by its label.
const FAILED_NOTE = 'Failed trials';
// frontend/src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads.js:11 and evaluate/askModel.js:24-30
// (Reads defaults to Conversation).
const YES_NO = 'yes_no';
const CONVERSATION_KINDS = ['transcript'];
// evaluate/TrialAnswersView.jsx:297 and askModel.js:225-228: "Completed · <n> trials read[ in <elapsed>]".
const ASK_STATUS = 'ask-status';
const COMPLETED_2 = /^Completed · 2 trials read( in .+)?$/;
// evaluate/TrialAnswersView.jsx:342-344 (the tiles, each a button from MetricStrip's onClick), hints at :199-204:
// an answer's share of the answered trials, or "No evidence to read" for the trials not read.
const ANSWER_TILES = 'answer-tiles';
const TILES = [/^Yes\s*1\s*50%$/, /^No\s*1\s*50%$/, /^Not read\s*1\s*No evidence to read$/];
// evaluate/TrialAnswersView.jsx:345-356 (askModel.js:145-161 denominatorLine).
const RESULT_COUNT_LINE = '2 evaluated of 3 requested · 1 not read';
// evaluate/TrialAnswersView.jsx:366 (the grid), :398 (each square named "<scenario>, <answer>", the scenario being
// the call's harness scenario key, frontend/src/api/simulate-environments/runCalls.js:105-120) and :399
// (data-failed where the run's task checks failed).
const EVERY_TRIAL = 'every-trial';
// evaluate/TrialAnswersView.jsx:494-536: the answers against the run's task checks; only the outcomes the trials
// hold are columns (all three failed), one row per answer of the question.
const AGAINST_TABLE = "Answers against the run's task checks";
const AGAINST_ROWS = [/^Answer\s*Task checks failed$/, /^Yes\s*1$/, /^No\s*1$/];
// evaluate/TrialAnswersView.jsx:578-676: the Trials table; its 2nd column is the scenario (:587,622), its 5th the
// answer (:593,654).
const TRIALS_TABLE = 'Answers per trial';
// evaluate/EvaluateTab.jsx:147: the saved results rail.
const RESULTS_RAIL = 'evaluate-results';

interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }
interface AskBody {
  selection: { kind: string; call_ids: string[]; note: string };
  questions: { question: string; answer_type: string; kinds: string[] }[];
}
interface LaunchBody extends AskBody {
  accepted: { requested: number; credits_estimate: number | null };
  launch_key: string;
}
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  refusal: { code: string; message: string } | null;
  questions: { name: string; kinds: string[]; ready: number; unmeasured: number; not_applicable: number }[];
}
interface Counts {
  requested: number; answered: number; unmeasured: number; not_applicable: number; grading_error: number;
  infrastructure_error: number; cancelled: number; pending: number; calls_gone: number;
  rate: { answered: number; labels: Record<string, number> };
}
interface Detail {
  id: string; status: string; requested: number; pending: number;
  questions: { key: string; name: string; answer_type: string; labels: string[]; kinds: string[]; counts: Counts }[];
  results: { call_execution_id: string; question_key: string; state: string; answer: string | null }[];
}

/** Saves the org's TypeSafe key the way AI Providers does, only if its status shows none. */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

const byCall = <T extends { call: string }>(rows: T[]) => [...rows].sort((x, y) => (x.call < y.call ? -1 : 1));
const byId = <T extends { id: string }>(rows: T[]) => [...rows].sort((x, y) => (x.id < y.id ? -1 : 1));
/** A POST whose path ends with `path` (the list GET shares the asks path, so the method tells them apart). */
const postTo = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-058: a person asks a Yes/No question about a finished run\'s failed trials on its Evaluate tab and reads each trial\'s answer',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-058',
      area: 'simulate',
      userGoal:
        'A person on a finished run\'s Evaluate tab picks which trials to ask about, types a Yes/No question, sees how many can be read before anything runs, evaluates them, and reads each trial\'s answer (tiles, every-trial grid, per-trial table, against the run\'s task checks) while the run\'s own results stay as they were. Not claimed: Stop and the answering state; a passed trial\'s square and task-checks column (every asked trial failed; TrialAnswersView\'s unit test covers them).',
      steps: [
        'seed a finished run of four chat calls (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls): a, b, c failed by the run\'s task checks, d passed; a\'s agent reply holds e2e-decision:pass, c has no transcript',
        'save the org TypeSafe key through the endpoint AI Providers uses, only if its status shows none',
        'read the run\'s call and run rows (the "before" copy)',
        'open the run\'s page and click its Evaluate tab',
        'pick Which trials = "Failed trials · 3", before typing, so one check goes out',
        'type the question in Question 1 (Yes / No and Reads Conversation are the defaults)',
        'read the check: "2 evaluated of 3 requested", "1 trial can\'t be read — counted as skipped", no refusal',
        'click "Evaluate 2 trials"',
        'watch the result\'s status reach Completed',
        'read the tiles, the count line, the Every trial grid, the task-checks table and the Trials table',
        'read the ask\'s detail through the API and its Postgres rows (the list and the ask row are read right after the launch, in Check 2)',
      ],
      backendChecks: [
        'the page\'s POST …/asks/check/ (the first after the question is typed) carries selection {kind: calls, call_ids = exactly {a,b,c}, note: "Failed trials"} and the question with answer_type yes_no, kinds ["transcript"]; it answers 200 with requested 3, ready 2, unmeasured 1, refusal null; the page reads "2 evaluated of 3 requested" and "Evaluate 2 trials"; no simulate_ask row holds the minted question',
        'the launch POST …/asks/ sends the same selection and accepted.requested 3, answers 201 with an id; the rail lists exactly one result titled with the question; the API list holds count 1 and that id; exactly one simulate_ask row holds the question',
        'ask-status reads "Completed · 2 trials read( in …)"; tiles exactly Yes 1 · No 1 · Not read 1; line "2 evaluated of 3 requested · 1 not read"; grid squares exactly {<a>, No; <b>, Yes; <c>, Not read}, each data-failed="true", none for d; task-checks table Yes→failed 1, No→failed 1; Trials table rows exactly a→No, b→Yes, c→Not read; the API detail is finished, pending 0, counts requested 3, answered 2, unmeasured 1, rest 0, rate Yes 1 / No 1, rows a=answered No, b=answered Yes, c=unmeasured',
        'simulate_ask finished; simulate_eval_result for the ask exactly {a: answered No, b: answered Yes, c: unmeasured}, none for d; each call\'s status, eval_outputs, call_metadata->>\'harness_outcome_status\' and the run\'s status equal the "before" copy',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // seedHarnessEnvironment 60 s + key 15 s + navigate and tab 60 s + check 60 s + launch 60 s + EVAL_RESULT 90 s
    // + three result reads at UI_READY (180 s) + API and Postgres reads 30 s = 555 s, plus 45 s headroom.
    test.setTimeout(600_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const token = `e2e-ask57-${suffix}`;
    const question = `Did the agent confirm the refund ${token}?`;

    // Step 1: four chat calls on four scenarios, refunds first (harness_environment_seed.py _finished_chat_calls).
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 2,
      chatCalls: [
        { reply: `I have issued your refund. ${PASS_MARKER}`, outcome: 'failed' },
        { reply: 'I have issued your refund.', outcome: 'failed' },
        { reply: null, outcome: 'failed' },
        { reply: 'Your order is on its way.', outcome: 'passed' },
      ],
    });
    const [aKey, bKey, cKey, dKey] = seed.scenarioKeys;
    const callIds = seed.callIds!;
    const [a, b, c, d] = [aKey, bKey, cKey, dKey].map(key => callIds[key]);
    const runId = seed.testExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, question, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, runId, calls: { a: [aKey, a], b: [bKey, b], c: [cKey, c], d: [dKey, d] },
    }) });
    expect(Object.keys(callIds).sort()).toEqual([aKey, bKey, cKey, dKey].sort());

    // Step 2.
    await ensureTypesafeKey(actor);

    const asksHolding = async () => probe.pg<{ id: string; status: string }>(
      'SELECT id::text, status FROM simulate_ask WHERE organization_id = $1 AND questions::text LIKE $2',
      [actor.organizationId, `%${token}%`]);
    // The run's own rows, as its results page reads them; an ask writes none of them.
    const ownRows = async () => ({
      calls: byId(await probe.pg<{ id: string; status: string; eval_outputs: string; outcome: string }>(
        `SELECT id::text, status, eval_outputs::text AS eval_outputs,
                call_metadata->>'harness_outcome_status' AS outcome
           FROM simulate_call_execution WHERE test_execution_id = $1`, [runId])),
      run: await probe.pg<{ id: string; status: string }>(
        'SELECT id::text, status FROM simulate_test_execution WHERE id = $1', [runId]),
    });
    const resultsOfRun = async () => byCall(await probe.pg<{
      call: string; ask: string | null; origin: string; state: string; label: string | null;
    }>(
      `SELECT call_execution_id::text AS call, ask_id::text AS ask, origin, state, label
         FROM simulate_eval_result WHERE call_execution_id = ANY($1::uuid[])`, [[a, b, c, d]]));

    // Step 3: the "before" copy.
    const before = await ownRows();
    expect(before.calls.map(one => [one.id, one.status, one.outcome])).toEqual(byId([
      { id: a, outcome: 'failed' }, { id: b, outcome: 'failed' }, { id: c, outcome: 'failed' },
      { id: d, outcome: 'passed' },
    ]).map(one => [one.id, 'completed', one.outcome]));
    expect(before.run).toEqual([{ id: runId, status: 'completed' }]);
    expect(await resultsOfRun()).toEqual([]);
    { const { writeFileSync } = await import('node:fs'); const { tmpdir } = await import('node:os'); const { resolveBackendContainer, runSeedScript } = await import('../../lib/simulate-seed'); const script = `${tmpdir()}/perturb-4-${suffix}.py`; writeFileSync(script, ['import json, os', 'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")', 'import django', 'django.setup()', 'from simulate.models.test_execution import CallExecution', 'n = CallExecution.objects.filter(id=os.environ["P_CALL"]).update(eval_outputs={"e2e_seed_check": {"output_bool": True}})', 'print(json.dumps({"updated": n}))'].join('\n')); expect(runSeedScript(resolveBackendContainer(), script, `perturb-4-${suffix}.py`, { P_CALL: a })).toEqual({ updated: 1 }); }

    // Step 4.
    await test.step('open the run and its Evaluate tab', async () => {
      await page.goto(runPage(seed.environmentId, seed.runTestId!, runId));
      await page.getByRole('tab', { name: EVALUATE_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(RESULTS_RAIL).getByRole('button')).toHaveCount(0, { timeout: UI_READY });
    });

    // Step 5: the run's calls are loaded once All trials counts four; only then are the other scopes offered.
    const scope = page.getByRole('combobox', { name: WHICH_TRIALS });
    await test.step('pick the failed trials', async () => {
      await expect(scope).toHaveText(ALL_TRIALS_4, { timeout: UI_READY });
      await scope.click({ timeout: UI_READY });
      await page.getByRole('option', { name: FAILED_TRIALS_3, exact: true }).click({ timeout: UI_READY });
      await expect(scope).toHaveText(FAILED_TRIALS_3, { timeout: UI_READY });
    });

    // Step 6: one fill, so one debounced check goes out (evaluate/AskTrialsComposer.jsx:45-46,161-187).
    const checkSeen = page.waitForResponse(postTo(checkRoute(runId)), { timeout: UI_READY });
    await page.getByRole('textbox', { name: QUESTION_1 }).fill(question, { timeout: UI_READY });
    const checked = await checkSeen;
    const checkBody = checked.request().postDataJSON() as AskBody;
    const checkResult = (await checked.json()) as Check;
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify({
      request: checkBody, status: checked.status(), response: checkResult,
    }) });

    // Check 1 (step 7): the check on the failed trials, and what the page reads from it. It writes nothing.
    await test.step('read the check', async () => {
      expect({ ...checkBody.selection, call_ids: [...checkBody.selection.call_ids].sort() })
        .toEqual({ kind: 'calls', call_ids: [a, b, c].sort(), note: FAILED_NOTE });
      expect(checkBody.questions).toEqual([{ question, answer_type: YES_NO, kinds: CONVERSATION_KINDS }]);
      expect(checked.status()).toBe(200);
      expect(checkResult).toMatchObject({ requested: 3, refusal: null });
      expect(checkResult.questions).toEqual([expect.objectContaining({
        name: question, kinds: CONVERSATION_KINDS, ready: 2, unmeasured: 1, not_applicable: 0,
      })]);
      await expect(page.getByText(CHECK_COUNT_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(CHECK_SKIPPED_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId(ASK_REFUSAL)).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole('button', { name: EVALUATE_2, exact: true })).toBeEnabled({ timeout: UI_READY });
      expect(await asksHolding()).toEqual([]);
    });

    // Step 8.
    const launchSeen = page.waitForResponse(postTo(asks(runId)), { timeout: UI_READY });
    await page.getByRole('button', { name: EVALUATE_2, exact: true }).click({ timeout: UI_READY });
    const launched = await launchSeen;
    const launchBody = launched.request().postDataJSON() as LaunchBody;
    const launchResult = (await launched.json()) as { id: string; status: string };
    const askId = launchResult.id;
    await testInfo.attach('launch', { contentType: 'application/json', body: JSON.stringify({
      request: launchBody, status: launched.status(), response: launchResult,
    }) });

    // Check 2: the launch sends what the check showed (frontend/src/api/simulate-environments/runAsks.js:106-116),
    // and one result is kept.
    await test.step('read the launch and the kept result', async () => {
      expect(launchBody).toEqual({
        ...checkBody,
        accepted: { requested: 3, credits_estimate: checkResult.credits_estimate },
        launch_key: expect.any(String),
      });
      expect(launched.status()).toBe(201);
      expect(askId).toEqual(expect.any(String));
      const rail = page.getByTestId(RESULTS_RAIL);
      await expect(rail.getByRole('button')).toHaveCount(1, { timeout: UI_READY });
      await expect(rail.getByText(question, { exact: true })).toHaveCount(1, { timeout: UI_READY });
      const listed = await actor.api.get<{ count: number; results: { id: string }[] }>(asks(runId));
      expect(listed.count).toBe(1);
      expect(listed.results.map(one => one.id)).toEqual([askId]);
      expect((await asksHolding()).map(one => one.id)).toEqual([askId]);
    });

    // Check 3 (steps 9-11): the answers, on the page then through the API.
    await expect(page.getByTestId(ASK_STATUS)).toHaveText(COMPLETED_2, { timeout: POLL.EVAL_RESULT.timeout });
    await test.step('read the tiles and the count line', async () => {
      await expect(page.getByTestId(ANSWER_TILES).getByRole('button')).toHaveText(TILES, { timeout: UI_READY });
      await expect(page.getByText(RESULT_COUNT_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
    });
    await test.step('read the Every trial grid', async () => {
      const grid = page.getByTestId(EVERY_TRIAL);
      await expect(grid.getByRole('button')).toHaveCount(3, { timeout: UI_READY });
      for (const name of [`${aKey}, No`, `${bKey}, Yes`, `${cKey}, Not read`]) {
        await expect(grid.getByRole('button', { name, exact: true }))
          .toHaveAttribute('data-failed', 'true', { timeout: UI_READY });
      }
      await expect(grid.getByRole('button', { name: dKey })).toHaveCount(0, { timeout: UI_READY });
    });
    await test.step('read the two tables', async () => {
      await expect(page.getByRole('table', { name: AGAINST_TABLE }).getByRole('row'))
        .toHaveText(AGAINST_ROWS, { timeout: UI_READY });
      const trialRows = page.getByRole('table', { name: TRIALS_TABLE }).locator('tbody tr');
      await expect(trialRows).toHaveCount(3, { timeout: UI_READY });
      // In the order the ask picked the calls (futureagi/simulate/selectors/run_asks.py:107-118), so compared sorted.
      await expect.poll(async () => (await trialRows.evaluateAll(rows => rows.map(row => {
        const cells = (row as HTMLTableRowElement).cells;
        return [cells[1].textContent?.trim(), cells[4].textContent?.trim()].join(' → ');
      }))).sort(), { timeout: UI_READY }).toEqual([`${aKey} → No`, `${bKey} → Yes`, `${cKey} → Not read`].sort());
    });

    // The detail through the API (futureagi/simulate/serializers/run_ask.py AskDetailResponseSerializer).
    let detail: Detail | undefined;
    await expect.poll(async () => {
      detail = await actor.api.get<Detail>(askRoute(runId, askId));
      return `${detail.status}/${detail.pending}`;
    }, { timeout: UI_READY }).toBe('finished/0');
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
    const finished = detail!;
    expect(finished).toMatchObject({ id: askId, status: 'finished', requested: 3, pending: 0 });
    const counts: Counts = {
      requested: 3, answered: 2, unmeasured: 1, not_applicable: 0, grading_error: 0,
      infrastructure_error: 0, cancelled: 0, pending: 0, calls_gone: 0,
      rate: { answered: 2, labels: { Yes: 1, No: 1 } },
    };
    expect(finished.questions).toEqual([expect.objectContaining({
      name: question, answer_type: YES_NO, labels: ['Yes', 'No'], kinds: CONVERSATION_KINDS, counts,
    })]);
    expect(byCall(finished.results.map(row => ({ call: row.call_execution_id, state: row.state, answer: row.answer }))))
      .toEqual(byCall([
        { call: a, state: 'answered', answer: 'No' },
        { call: b, state: 'answered', answer: 'Yes' },
        { call: c, state: 'unmeasured', answer: null },
      ]));

    // Check 4: storage (Postgres; no CDC on this path).
    expect(await asksHolding()).toEqual([{ id: askId, status: 'finished' }]);
    const results = await resultsOfRun();
    await testInfo.attach('eval-results', { contentType: 'application/json', body: JSON.stringify(results) });
    expect(results).toEqual(byCall([
      { call: a, ask: askId, origin: 'ask', state: 'answered', label: 'No' },
      { call: b, ask: askId, origin: 'ask', state: 'answered', label: 'Yes' },
      { call: c, ask: askId, origin: 'ask', state: 'unmeasured', label: null },
    ]));
    expect(await ownRows()).toEqual(before);
  },
);
