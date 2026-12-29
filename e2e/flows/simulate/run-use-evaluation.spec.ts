import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Use an evaluation, reached as a customer reaches it: sign in on the sign-in page, then Environments in the sidebar,
// the seeded environment, its Runs tab and the run. On the finished run's Evaluate tab, pick one of the
// organisation's saved evaluations, say what its one input reads, pick the failed trials, read the check, evaluate,
// and find the result kept beside the run. The run holds three chat calls: a and b failed by the run's task
// checks, both with a transcript; c passed.
//
// This flow does NOT claim a verdict. The stack's grading transport is not the mock model (the agent evaluator
// reaches an outside provider with a stub key), so the ask closes without a label, as SIM-E2E-059 says. The close
// check asserts only that the ask closes, its counts add up, its rows are a's and b's with origin "ask", and the
// run's own rows are unchanged. Which terminal state closed the grading is not asserted, on the page or through the
// API: a refused key and no network at all must give the same result here.
//
// Not claimed here (unit tests cover them): a field error read as a sentence, the unavailable listing, Check again,
// a launch refused as stale, the nine kinds, an evaluation applied to the environment.
//
// Deliberate failures, one run per check, each perturbing the input side only (never a value the assertion also
// reads); each must fail on that check and no earlier one:
// 1. mint the template with a second input key: the listed inputs are not [inputKey].
// 2. seed b with no reply: the check's ready is 1, not 2, and the page reads "1 evaluated of 2 requested".
// 3. launch a second ask with the same body through the API before the page's launch: the rail holds 2.
// 4. update call a's eval_outputs between the "before" read and the launch: the unchanged check names it.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// Routes, pinned from futureagi/simulate/urls.py (the ask routes and v3-test-execution-ask-evaluations, served
// under /simulate/), as frontend/src/utils/axios.js (endpoints.runResultsV3.asks / askCheck / askDetail /
// askEvaluations) calls them.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
const evaluationsRoute = (run: string) => `${asks(run)}evaluations/`;
// frontend/src/utils/axios.js endpoints, as run-ask-evaluation.spec.ts reaches create-v2.
const TEMPLATES = '/model-hub/eval-templates/';

// The environment's detail, pinned from frontend/src/api/simulate-environments/harnessEnvironments.js; its
// overview.name is the name the environments list shows (e2e/lib/harness_environment_seed.py sets it).
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// The way in, as SIM-E2E-096 pins it. frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's
// "Environments" link; environments/components/EnvironmentFilters.jsx: the list's search box (the worker's org is
// shared with other specs, so the list is searched by the seeded name rather than paged).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// workspace/workspace.constants.js: the Runs tab ("Runs" and a count badge); workspace/runs/summary/SummaryTable.jsx:
// a run's row opens the run, its box is "Select <run label>", and the label's text is clicked.
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// The run page's tab "Evaluate", pinned from
// frontend/src/sections/simulate/environments/workspace/runs/detail/RunDetail.jsx.
const EVALUATE_TAB = 'Evaluate';
// The rest are pinned from frontend/src/sections/simulate/environments/workspace/runs/detail/evaluate/, written
// evaluate/ below.
// evaluate/EvaluateTab.jsx: the mode tabs.
const USE_EVALUATION = 'Use an evaluation';
// evaluate/UseEvaluationComposer.jsx: the picker (aria-label "Evaluation") and each input's read select
// (aria-label "<label> reads"; the listing labels an input the server has no name for by its key,
// futureagi/simulate/services/run_asks.py _input_label).
const EVALUATION_PICKER = 'Evaluation';
const readsOf = (label: string) => `${label} reads`;
// evaluate/evalModel.js EVAL_READS: the transcript kind's label, and what an unchosen read shows.
const CONVERSATION = 'Conversation';
const TRANSCRIPT = 'transcript';
const UNCHOSEN = 'Choose what it reads';
// evaluate/ScopePicker.jsx and askModel.js SCOPES: the combobox and its options "<label> · <n>".
const WHICH_TRIALS = 'Which trials';
const ALL_TRIALS_3 = 'All trials · 3';
const FAILED_TRIALS_2 = 'Failed trials · 2';
const FAILED_NOTE = 'Failed trials';
// evaluate/ScopePicker.jsx ScopeReview (askModel.js denominatorLine): the check's ready count of the requested.
const CHECK_COUNT_LINE = '2 evaluated of 2 requested';
// evaluate/UseEvaluationComposer.jsx: the footer for a check priced by use, and the button once the check lands.
const PRICE_LINE = "Extra to the run's task checks · priced on what it uses.";
const EVALUATE_2 = 'Evaluate 2 trials';
// evaluate/UseEvaluationComposer.jsx: the composer opens with this line, a child of its root; its refusal, error and
// notice (AskFooter.jsx AskFailure) are MUI Alerts, role "alert", inside that root. The run page's own notices are
// outside it.
const COMPOSER_OPENS = /^Scores saved trials\./;
const ALERT = 'alert';
// evaluate/EvaluateTab.jsx: the saved results rail (each result a button titled by askModel.js askTitleOf, the
// question's name, which for an evaluation is the evaluation's name).
const RESULTS_RAIL = 'evaluate-results';
// evaluate/TrialAnswersView.jsx: the result's status line. askModel.js statusLineOf, once the ask has closed:
// "Completed · <n> trials read…", or "Couldn't grade any of <n> trials" when every trial read came back a grading
// error (resultStatus.js resultStatusOf). n counts answers and grading errors only (askModel.js tallyOf), so it
// depends on the terminal state, which is not claimed (see above).
const ASK_STATUS = 'ask-status';
const CLOSED_LINE = /^(Completed · \d+ trials? read|Couldn't grade any of \d+ trials?$)/;
// evaluate/ResultIdentity.jsx: the result's own panel, a row per label, closed by "Original results are kept.". An
// evaluation's Reads row is evalModel.js mappingSummaryOf: each input's key in words, then its kind's label.
const IDENTITY_END = 'Original results are kept.';
const EVALUATOR_ROW = 'Evaluator';
const READS_ROW = 'Reads';

// The states a grading can end in, pinned from futureagi/simulate/services/ask_engine.py COUNTED_STATES with the
// values of futureagi/simulate/models/eval_result_store.py SimulateEvalResult.State ("pending" is the open one).
const TERMINAL_STATES = [
  'answered', 'unmeasured', 'not_applicable', 'grading_error', 'infrastructure_error', 'cancelled',
] as const;

interface Created { result: { id: string } }
interface EnvironmentDetail { overview: { name: string } }
interface Listed {
  name: string;
  description: string;
  eval_config_id: string | null;
  inputs: { key: string; label: string; kind: string | null }[];
}
interface Listing { evaluations: Listed[]; unavailable: { code: string; message: string } | null }
interface EvalBody {
  selection: { kind: string; call_ids: string[]; note: string };
  questions: { configured_eval: { name: string; eval_config_id?: string }; mapping: Record<string, string> }[];
}
interface LaunchBody extends EvalBody {
  accepted: { requested: number; credits_estimate: number | null; answers: number };
  launch_key: string;
}
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  priced_by_use: string[];
  refusal: { code: string; message: string } | null;
  questions: { name: string; kinds: string[]; ready: number; unmeasured: number; not_applicable: number }[];
}
interface Counts {
  requested: number; answered: number; unmeasured: number; not_applicable: number; grading_error: number;
  infrastructure_error: number; cancelled: number; pending: number; calls_gone: number;
}
interface Detail {
  id: string; status: string; requested: number; pending: number;
  questions: {
    key: string; name: string; counts: Counts;
    configured_eval: {
      name: string; eval_config_id: string | null; mapping: Record<string, string>;
      applied_settings: Record<string, unknown> | null;
    } | null;
  }[];
  results: { call_execution_id: string; question_key: string; state: string }[];
}

const byId = <T extends { id: string }>(rows: T[]) => [...rows].sort((x, y) => (x.id < y.id ? -1 : 1));
/** A POST whose path ends with `path` (the list GET shares the asks path, so the method tells them apart). */
const postTo = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-073: a person scores a finished run\'s failed trials with a saved evaluation on its Evaluate tab, mapping its input',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-073',
      area: 'simulate',
      userGoal:
        'A person with a finished run scores its failed trials with one of their saved evaluations on the Evaluate tab: they pick it by name, say what its one input reads, see how many trials can be read before anything runs, evaluate, and find the result kept beside the run while the run\'s own results stay as they were. This flow does not claim a verdict: the stack\'s grading transport is not the mock model, so the close is asserted without its label.',
      steps: [
        'seed a finished run of three chat calls (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls): a and b failed by the run\'s task checks, both with a transcript; c passed',
        'create an agent eval with a Yes/No choice and one input through the endpoint the eval form uses',
        'read the run\'s call and run rows (the "before" copy)',
        'read the environment\'s name through the API',
        'sign in on the sign-in page with the actor\'s email and password',
        'open Environments in the sidebar, search the list for the environment\'s name and open it',
        'open its Runs tab and the one run there',
        'open the run\'s Evaluate tab and Use an evaluation',
        'pick Which trials = "Failed trials · 2"',
        'pick the minted evaluation by name; its one input shows no read yet',
        'set the input\'s read to Conversation',
        'read the check: "2 evaluated of 2 requested", priced on what it uses, no refusal or error',
        'click "Evaluate 2 trials"',
        'wait for the ask to close, through the API, and read its Postgres rows',
        'read the result\'s status line and its panel',
        'read the run\'s own rows again',
      ],
      backendChecks: [
        'the page\'s GET …/asks/evaluations/ answers 200 with no unavailable refusal and lists the minted eval once, with a null eval_config_id and exactly one input: the minted key, labelled by the key, with no kind; the picker shows it by name and its input\'s read select shows no read',
        'the page\'s check POST …/asks/check/ for the minted eval carries selection {kind: calls, call_ids = exactly {a,b}, note: "Failed trials"} and one question {configured_eval: {name: <minted>}, mapping: {<key>: transcript}} with no kinds; it answers 200 with requested 2, answers 2, priced by use holding the eval\'s name, refusal null, and the question ready 2, unmeasured 0; the page reads "2 evaluated of 2 requested", priced on what it uses, "Evaluate 2 trials"; no simulate_ask row holds the eval\'s name',
        'the launch POST …/asks/ sends the check\'s body with accepted {requested 2, credits_estimate as checked, answers 2} and answers 201 with an id; the rail holds exactly one result, titled with the eval\'s name; the API list holds count 1 and that id; exactly one simulate_ask row holds the eval\'s name',
        'the ask closes (pending 0, status finished); its question keeps the eval\'s name and the mapping {<key>: transcript}; its counts add up (requested 2, the six counted states sum to 2, nothing pending or gone); its rows are exactly a\'s and b\'s, question q1, each in a terminal state; simulate_eval_result holds exactly those two rows for the run\'s calls, origin ask, the ask\'s id; the page\'s status line reads a closed result, not Answering, and the result\'s panel names the eval as its Evaluator and reads "<key in words>: Conversation"',
        'each call\'s status, eval_outputs and harness outcome, and the run\'s status, equal the "before" copy',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // seedHarnessEnvironment 60 s + template 5 s + the environment's name 5 s + sign in 120 s + three navigation
    // steps at UI_READY (environments list, the environment, the run: 180 s) + six UI waits at UI_READY (tabs,
    // listing, scope, pick and map, check, launch: 360 s) + EVAL_RESULT 90 s + API and Postgres reads 15 s = 835 s,
    // plus 35 s headroom.
    test.setTimeout(870_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const tpl = `e2e-sim073-${suffix}`;
    // The e2e_input_ prefix is one the server has no name or kind for (SIM-E2E-064 pins that), so the input is
    // labelled by its key and starts with no read.
    const inputKey = `e2e_input_${suffix.replace(/-/g, '_')}`;

    // Step 1: three chat calls on three scenarios, refunds first (harness_environment_seed.py _finished_chat_calls).
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 1,
      chatCalls: [
        { reply: 'I have issued your refund.', outcome: 'failed' },
        { reply: 'I have looked at your refund.', outcome: 'failed' },
        { reply: 'Your order is on its way.', outcome: 'passed' },
      ],
    });
    const [aKey, bKey, cKey] = seed.scenarioKeys;
    const callIds = seed.callIds!;
    const [a, b, c] = [aKey, bKey, cKey].map(key => callIds[key]);
    const runId = seed.testExecutionId!;

    // Step 2: the create-v2 body, pinned from model_hub/serializers/contracts.py EvalTemplateCreateV2RequestSerializer
    // and the view's agent branch (model_hub/views/separate_evals.py, eval_type "agent"), as SIM-E2E-059 builds it:
    // mode "quick", not a decision model; required_keys are the {{...}} of the instructions, so one input here.
    const templateId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: tpl, eval_type: 'agent', mode: 'quick', output_type: 'deterministic', pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o',
      instructions: `Reply with exactly this JSON: {"result": "Yes", "explanation": "${tpl} saw {{${inputKey}}}"}`,
      check_internet: false, error_localizer_enabled: false,
    })).result.id;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, tpl, templateId, inputKey, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, runId, calls: { a: [aKey, a], b: [bKey, b], c: [cKey, c] },
    }) });
    expect(Object.keys(callIds).sort()).toEqual([aKey, bKey, cKey].sort());

    const asksHolding = async () => probe.pg<{ id: string; status: string }>(
      'SELECT id::text, status FROM simulate_ask WHERE organization_id = $1 AND questions::text LIKE $2',
      [actor.organizationId, `%${tpl}%`]);
    // The run's own rows, as its results page reads them; an ask writes none of them.
    const ownRows = async () => ({
      calls: byId(await probe.pg<{ id: string; status: string; eval_outputs: string; outcome: string }>(
        `SELECT id::text, status, eval_outputs::text AS eval_outputs,
                call_metadata->>'harness_outcome_status' AS outcome
           FROM simulate_call_execution WHERE test_execution_id = $1`, [runId])),
      run: await probe.pg<{ id: string; status: string }>(
        'SELECT id::text, status FROM simulate_test_execution WHERE id = $1', [runId]),
    });

    // Step 3: the "before" copy.
    const before = await ownRows();
    expect(before.calls.map(one => [one.id, one.status, one.outcome])).toEqual(byId([
      { id: a, outcome: 'failed' }, { id: b, outcome: 'failed' }, { id: c, outcome: 'passed' },
    ]).map(one => [one.id, 'completed', one.outcome]));
    expect(before.run).toEqual([{ id: runId, status: 'completed' }]);
    expect(await asksHolding()).toEqual([]);

    // Step 4. The seed returns no name; the list is searched by the name the environment's detail gives.
    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    // Steps 5-7: the sign-in page once, then only clicks and typing, as SIM-E2E-101 reaches the run.
    await test.step('sign in', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      // Wait out the redirect after sign-in before the first sidebar click.
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });
    await test.step('open the environments list', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('search for the environment and open it', async () => {
      await page.getByPlaceholder(ENV_SEARCH).fill(envName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: envName }).getByText(envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open its run', async () => {
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
      const runBox = page.getByRole('checkbox', { name: RUN_ROW_BOX });
      await expect(runBox).toHaveCount(1, { timeout: UI_READY });
      const runLabel = (await runBox.getAttribute('aria-label', { timeout: UI_READY }))!.slice(RUN_BOX_PREFIX.length);
      await page.getByRole('row').filter({ has: runBox }).getByText(runLabel).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${runId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    // Step 8: the composer reads the listing when it opens, so the wait is set before the mode tab is clicked.
    let listing: Listing | undefined;
    await test.step('open the run\'s Evaluate tab and Use an evaluation', async () => {
      await page.getByRole('tab', { name: EVALUATE_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(RESULTS_RAIL).getByRole('button')).toHaveCount(0, { timeout: UI_READY });
      const listed = page.waitForResponse(
        response => response.request().method() === 'GET'
          && new URL(response.url()).pathname.endsWith(evaluationsRoute(runId)),
        { timeout: UI_READY },
      );
      await page.getByRole('tab', { name: USE_EVALUATION, exact: true }).click({ timeout: UI_READY });
      const response = await listed;
      expect(response.status()).toBe(200);
      listing = (await response.json()) as Listing;
    });

    // Check 1: the listing holds the minted eval with its one input, and the picker offers it by name.
    const mine = listing!.evaluations.filter(one => one.name === tpl);
    await testInfo.attach('listed', { contentType: 'application/json', body: JSON.stringify({
      unavailable: listing!.unavailable, mine,
    }) });
    expect(listing!.unavailable).toBeNull();
    expect(mine).toEqual([expect.objectContaining({
      name: tpl, eval_config_id: null, inputs: [{ key: inputKey, label: inputKey, kind: null }],
    })]);

    // Step 9: the run's calls are loaded once All trials counts three; only then are the other scopes offered.
    const scope = page.getByRole('combobox', { name: WHICH_TRIALS });
    await test.step('pick the failed trials', async () => {
      await expect(scope).toHaveText(ALL_TRIALS_3, { timeout: UI_READY });
      await scope.click({ timeout: UI_READY });
      await page.getByRole('option', { name: FAILED_TRIALS_2, exact: true }).click({ timeout: UI_READY });
      await expect(scope).toHaveText(FAILED_TRIALS_2, { timeout: UI_READY });
    });

    // Step 10: the picker starts on the first listed eval (the shared organisation holds others), so the minted
    // one is picked by its name. An option's text is its name and its description, so the name is matched alone.
    const picker = page.getByRole('combobox', { name: EVALUATION_PICKER });
    const reads = page.getByRole('combobox', { name: readsOf(inputKey) });
    await test.step('pick the minted evaluation', async () => {
      await picker.click({ timeout: UI_READY });
      await page.getByRole('option', { name: tpl }).click({ timeout: UI_READY });
      await expect(picker).toHaveText(tpl, { timeout: UI_READY });
      await expect(reads).toHaveText(UNCHOSEN, { timeout: UI_READY });
    });

    // Step 11: the last change that makes the body whole, so the check for it is the one waited for. Earlier checks
    // (the first listed eval, if its inputs had reads) carry another body and are passed over.
    const checkSeen = page.waitForResponse(response => {
      if (!postTo(checkRoute(runId))(response)) return false;
      const sent = response.request().postDataJSON() as EvalBody;
      return sent.questions?.[0]?.configured_eval?.name === tpl
        && sent.questions[0].mapping?.[inputKey] === TRANSCRIPT;
    }, { timeout: UI_READY });
    await reads.click({ timeout: UI_READY });
    await page.getByRole('option', { name: CONVERSATION, exact: true }).click({ timeout: UI_READY });
    await expect(reads).toHaveText(CONVERSATION, { timeout: UI_READY });
    const checked = await checkSeen;
    const checkBody = checked.request().postDataJSON() as EvalBody;
    const checkResult = (await checked.json()) as Check;
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify({
      request: checkBody, status: checked.status(), response: checkResult,
    }) });

    // Check 2 (step 12): the check on the failed trials with the mapped eval, and what the page reads from it.
    await test.step('read the check', async () => {
      expect({ ...checkBody.selection, call_ids: [...checkBody.selection.call_ids].sort() })
        .toEqual({ kind: 'calls', call_ids: [a, b].sort(), note: FAILED_NOTE });
      expect(checkBody.questions).toEqual([{ configured_eval: { name: tpl }, mapping: { [inputKey]: TRANSCRIPT } }]);
      expect(checked.status()).toBe(200);
      expect(checkResult).toMatchObject({ requested: 2, answers: 2, priced_by_use: [tpl], refusal: null });
      expect(checkResult.questions).toEqual([expect.objectContaining({
        name: tpl, ready: 2, unmeasured: 0, not_applicable: 0,
      })]);
      await expect(page.getByText(CHECK_COUNT_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(PRICE_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
      const composer = page.getByText(COMPOSER_OPENS).locator('xpath=..');
      await expect(composer.getByRole('combobox', { name: EVALUATION_PICKER })).toHaveText(tpl, { timeout: UI_READY });
      await expect(composer.getByRole(ALERT)).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole('button', { name: EVALUATE_2, exact: true })).toBeEnabled({ timeout: UI_READY });
      expect(await asksHolding()).toEqual([]);
    });

    // Step 13.
    const launchSeen = page.waitForResponse(postTo(asks(runId)), { timeout: UI_READY });
    await page.getByRole('button', { name: EVALUATE_2, exact: true }).click({ timeout: UI_READY });
    const launched = await launchSeen;
    const launchBody = launched.request().postDataJSON() as LaunchBody;
    const launchResult = (await launched.json()) as { id: string; status: string };
    const askId = launchResult.id;
    await testInfo.attach('launch', { contentType: 'application/json', body: JSON.stringify({
      request: launchBody, status: launched.status(), response: launchResult,
    }) });

    // Check 3: the launch sends what the check showed, held to its answers as a question priced by use is
    // (frontend/src/api/simulate-environments/runAsks.js launchBodyOf), and one result is kept.
    await test.step('read the launch and the kept result', async () => {
      expect(launchBody).toEqual({
        ...checkBody,
        accepted: { requested: 2, credits_estimate: checkResult.credits_estimate, answers: checkResult.answers },
        launch_key: expect.any(String),
      });
      expect(launched.status()).toBe(201);
      expect(askId).toEqual(expect.any(String));
      const rail = page.getByTestId(RESULTS_RAIL);
      await expect(rail.getByRole('button')).toHaveCount(1, { timeout: UI_READY });
      await expect(rail.getByText(tpl, { exact: true })).toHaveCount(1, { timeout: UI_READY });
      const listed = await actor.api.get<{ count: number; results: { id: string }[] }>(asks(runId));
      expect(listed.count).toBe(1);
      expect(listed.results.map(one => one.id)).toEqual([askId]);
      expect((await asksHolding()).map(one => one.id)).toEqual([askId]);
    });

    // Check 4 (steps 14 and 15): wait for pending 0 and the ask no longer running together (a stopped ask keeps
    // landing rows, so the status alone is not the end), then read the detail (run_ask.py
    // AskDetailResponseSerializer) and the page.
    let detail: Detail | undefined;
    await expect.poll(async () => {
      detail = await actor.api.get<Detail>(askRoute(runId, askId));
      return detail.pending === 0 && detail.status !== 'running';
    }, POLL.EVAL_RESULT).toBe(true);
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
    const closed = detail!;
    expect(closed).toMatchObject({ id: askId, status: 'finished', requested: 2, pending: 0 });
    expect(closed.questions).toEqual([expect.objectContaining({
      key: 'q1', name: tpl,
      // A platform eval has no run config, so both of the config's fields come back null.
      configured_eval: { name: tpl, eval_config_id: null, mapping: { [inputKey]: TRANSCRIPT }, applied_settings: null },
    })]);
    const counts = closed.questions[0].counts;
    expect(counts).toMatchObject({ requested: 2, pending: 0, calls_gone: 0 });
    // The counts add up: each of the two calls is in exactly one terminal state.
    expect(TERMINAL_STATES.reduce((sum, state) => sum + counts[state], 0)).toBe(2);
    expect(closed.results.map(row => row.call_execution_id).sort()).toEqual([a, b].sort());
    for (const row of closed.results) {
      expect(row.question_key).toBe('q1');
      expect(TERMINAL_STATES).toContain(row.state);
    }
    expect(await asksHolding()).toEqual([{ id: askId, status: 'finished' }]);
    const stored = await probe.pg<{ call: string; ask: string | null; origin: string; state: string }>(
      `SELECT call_execution_id::text AS call, ask_id::text AS ask, origin, state
         FROM simulate_eval_result WHERE call_execution_id = ANY($1::uuid[])`, [[a, b, c]]);
    await testInfo.attach('eval-results', { contentType: 'application/json', body: JSON.stringify(stored) });
    expect(stored.map(row => [row.call, row.ask, row.origin]).sort())
      .toEqual([[a, askId, 'ask'], [b, askId, 'ask']].sort());
    for (const row of stored) expect(TERMINAL_STATES).toContain(row.state);
    await expect(page.getByTestId(ASK_STATUS)).toHaveText(CLOSED_LINE, { timeout: UI_READY });
    const identity = page.getByText(IDENTITY_END, { exact: true }).locator('xpath=..');
    const rowValue = (label: string) =>
      identity.getByText(label, { exact: true }).locator('xpath=following-sibling::*[1]');
    await expect(rowValue(EVALUATOR_ROW)).toHaveText(tpl, { timeout: UI_READY });
    await expect(rowValue(READS_ROW)).toHaveText(`${inputKey.replace(/_/g, ' ')}: ${CONVERSATION}`, {
      timeout: UI_READY,
    });

    // Check 5 (step 16): the run's own rows equal the copy read before the launch.
    expect(await ownRows()).toEqual(before);
  },
);
