import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Asking about calls ticked in a finished run's calls table, reached as a customer reaches it: sign in on the
// sign-in page, then Environments in the sidebar, the seeded environment, its Runs tab and the run. Tick two of three, choose "Ask a question", land on the
// Evaluate tab with exactly those calls as "Selected trials", and launch. The run holds three chat calls: a and b
// failed by the run's task checks, c passed. a and c are ticked: that pair is neither the failed set {a,b}, nor the
// passed set {c}, nor all three, so a page that fell back to any built-in scope fails the exact-set checks.
//
// Not claimed here: that a ticked scenario row hands over every trial it ran, and "Select all N matching" across
// pages (the seed makes one trial per scenario, e2e/lib/harness_environment_seed.py _finished_chat_calls); the
// 500-call limit, the button's disabled reasons, letting a hand-off go on Cancel, Ask again ignoring it, and the
// lost-scope notice (RunTraceTable.rerun.test.jsx, EvaluateTab.test.jsx and AskTrialsComposer.test.jsx pin those);
// what the answers say (SIM-E2E-058); re-running from the selection bar.
//
// Fallibility, one side each (the assertion named is the first to go red; the quoted failures are in the PR):
// - check 1: AskTrialsComposer.jsx:169 sends scopeIds.failed ({a,b}) for the selected scope; Which trials still reads
//   "Selected trials · 2", so the check body's call_ids toEqual goes red (needs a frontend build);
// - check 2: runAsks.js:127 sends requested + 1; the launch body's toEqual goes red on accepted.requested
//   (frontend build);
// - check 3: futureagi/simulate/services/run_asks.py:60 stores note ""; the simulate_ask row's toEqual goes red on
//   note (backend build);
// - check 4: a's seeded reply also holds e2e-decision:refuse (e2e/stack/mock-llm/server.mjs decisions()). A typed
//   question is graded on the Jev path, which rejects the refusal (JEV_RESPONSE_INVALID); ask_engine stores a
//   grading_error for a and the ask still finishes (no pending row left), so the detail's states toEqual goes red
//   on a (no build).
// Run evidence, on a managed stack built from 12f1bf6f95 (the commit before this note): the flow passed (1 passed),
// and each of the four perturbations above turned it red at the assertion named for it. None was committed.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// Routes, pinned from futureagi/simulate/urls.py:367,372,377 (served under /simulate/), as
// frontend/src/utils/axios.js:2016-2027 (endpoints.runResultsV3.asks / askCheck / askDetail) calls them.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
// frontend/src/utils/axios.js:1375-1376 (endpoints.develop.apiKey.create / .status), as SIM-E2E-058 uses them.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AI Providers posts for a first TypeSafe key (as e2e/flows/simulate/run-evaluate-tab.spec.ts posts it).
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };

// The environment's detail, pinned from frontend/src/api/simulate-environments/harnessEnvironments.js:22; its
// overview.name is the name the environments list shows (e2e/lib/harness_environment_seed.py:608 sets it).
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// The way in. frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Environments" link.
const NAV_ENVIRONMENT = 'Environments';
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx:170: the list's search box. The
// worker's org is shared with other specs, so the list is searched by the seeded name rather than paged.
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/workspace.constants.js:31-35: the Runs tab ("Runs" and a
// count badge); workspace/runs/summary/SummaryTable.jsx:222 (a run's row opens the run), :254 and
// workspace.constants.js:807 (its box "Select <run label>"), :295 (the label's text, clicked rather than the row's
// centre, where a later control could sit).
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// The run page's route (frontend/src/routes/sections/dashboard.jsx:1692,1701: environments/:envId, then
// runs/:testId/:executionId),
// read only to confirm where the clicks landed. The rest are pinned from
// frontend/src/sections/simulate/environments/workspace/runs/detail/, written detail/ below.
// detail/RunDetail.jsx:849 ("Test runs (<n>)") and :864 (the Evaluate tab, backed runs only); no URL param for either.
const TEST_RUNS_TAB = /^Test runs/;
const EVALUATE_TAB = 'Evaluate';
// detail/trace/RunTraceTable.jsx:932: the calls open grouped and closed; Expand all shows them.
const EXPAND_ALL = 'Expand all';
// detail/trace/TraceTable.jsx: each call's tick box is "Select <scenario>", the scenario being the call's harness
// scenario key with no "· Trial n" for a single trial (frontend/src/api/simulate-environments/runCalls.js), as
// e2e/harness/chat-calls-seed.spec.ts proves for this seed.
const tickBox = (key: string) => `Select ${key}`;
// detail/trace/RerunSelectionBar.jsx:217. A button: the Evaluate tab has a mode tab with the same name.
const ASK_A_QUESTION = 'Ask a question';
// detail/evaluate/ScopePicker.jsx:58,62 and askModel.js:241 (SELECTED_SCOPE): "<label> · <n>".
const WHICH_TRIALS = 'Which trials';
const SELECTED_TRIALS_2 = 'Selected trials · 2';
// frontend/src/sections/projects/LLMTracing/InstantEval/QuestionEditor.jsx, as SIM-E2E-058 pins it.
const QUESTION_1 = 'Question 1';
// detail/evaluate/AskTrialsComposer.jsx:483: the check's ready count, once the check lands.
const EVALUATE_2 = 'Evaluate 2 trials';
// detail/evaluate/AskTrialsComposer.jsx:169 and askModel.js:241: a hand-off's selection, named by its label.
const SELECTED_NOTE = 'Selected trials';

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
  credits_estimate: number | null;
  refusal: { code: string; message: string } | null;
}
interface Listed { count: number; results: { id: string; selection_kind: string; note: string }[] }
interface Detail {
  id: string; status: string; requested: number; pending: number;
  results: { call_execution_id: string; state: string }[];
}
interface EnvironmentDetail { overview: { name: string } }

/** Saves the org's TypeSafe key the way AI Providers does, only if its status shows none. */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

const sorted = (ids: string[]) => [...ids].sort();
const sortedSelection = (selection: AskBody['selection']) => ({ ...selection, call_ids: sorted(selection.call_ids) });
/** A POST whose path ends with `path` (the list GET shares the asks path, so the method tells them apart). */
const postTo = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-096: a person ticks calls in a finished run\'s table, asks a question about exactly those calls, and the ask is kept for them',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-096',
      area: 'simulate',
      userGoal:
        'A person signs in, opens a finished run\'s Test runs table from its environment, ticks some calls and chooses "Ask a question": the run moves to its Evaluate tab with Which trials set to exactly those calls, and the ask they launch is kept, and answered, for exactly those calls. Not claimed: a ticked scenario row\'s every trial and "all matching" across pages (the seed makes one trial per scenario); the 500-call limit, disabled reasons and letting a hand-off go (unit tests); what the answers say (SIM-E2E-058).',
      steps: [
        'seed a finished run of three chat calls (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls): a and b failed by the run\'s task checks, c passed, each with a minted reply',
        'save the org TypeSafe key through the endpoint AI Providers uses, only if its status shows none',
        'read the environment\'s name and the run\'s asks through the API: no asks',
        'sign in on the sign-in page with the actor\'s email and password',
        'open Environments in the sidebar, search the list for the environment\'s name and open it',
        'open its Runs tab and the one run there, landing on the run\'s Test runs table',
        'turn on Expand all',
        'tick a\'s and c\'s calls, leaving b unticked',
        'click "Ask a question" in the selection bar',
        'read the tabs and Which trials',
        'type the minted question in Question 1',
        'click "Evaluate 2 trials"',
        'read the kept ask and its result rows through the API and Postgres, and wait for it to finish',
      ],
      backendChecks: [
        'b\'s box stays unticked; the Evaluate tab is selected and Test runs is not; Which trials reads exactly "Selected trials · 2"; the page\'s first POST …/asks/check/ after the question is typed carries selection {kind: calls, call_ids = exactly {a,c}, note: "Selected trials"} and answers 200 with requested 2, refusal null; no simulate_ask row holds the minted question',
        'the launch POST …/asks/ sends the same selection and question, accepted.requested 2 and a launch_key, and answers 201 with an id',
        'exactly one simulate_ask row of the actor\'s org holds the minted question, with that id, selection kind calls, call_ids exactly {a,c} and note "Selected trials" (selection->\'call_ids\' and selection->\'description\'->>\'note\', compared sorted); the API list holds count 1, that id, selection_kind calls and note "Selected trials"; simulate_eval_result holds rows of that ask, origin ask, for exactly {a,c} and none for b (written with the ask, before the 201)',
        'the ask\'s API detail reaches finished with requested 2 and pending 0, its result rows exactly {a: answered, c: answered}; simulate_eval_result reads answered for a and c',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Each browser step is capped by its own timeout, so the caps bound every wait inside them:
    // seedHarnessEnvironment 60 s + key, name and asks reads 30 s + sign in 120 s + ten steps of UI_READY 600 s
    // (environments list, the environment, the run, Expand all, ticks, Ask, Which trials, the check request, the
    // check, the launch) + check 3's reads 15 s + EVAL_RESULT 90 s + check 4's reads 15 s = 930 s,
    // plus 30 s headroom.
    test.setTimeout(960_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const token = `e2e-ask96-${suffix}`;
    const question = `Did the agent answer ${token}?`;

    // Step 1: three chat calls on three scenarios, refunds first (harness_environment_seed.py _finished_chat_calls).
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 1,
      chatCalls: [
        { reply: `e2e-ask96-a-${suffix}`, outcome: 'failed' },
        { reply: `e2e-ask96-b-${suffix}`, outcome: 'failed' },
        { reply: `e2e-ask96-c-${suffix}`, outcome: 'passed' },
      ],
    });
    const [aKey, bKey, cKey] = seed.scenarioKeys;
    const callIds = seed.callIds!;
    const [a, b, c] = [aKey, bKey, cKey].map(key => callIds[key]);
    const runId = seed.testExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, question, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, runId, calls: { a: [aKey, a], b: [bKey, b], c: [cKey, c] },
    }) });
    expect(sorted(Object.keys(callIds))).toEqual(sorted([aKey, bKey, cKey]));

    // Step 2.
    await ensureTypesafeKey(actor);

    // Postgres and JavaScript order text differently, so every id list is sorted here.
    const asksHolding = async () => (await probe.pg<{
      id: string; status: string; kind: string; call_ids: string; note: string;
    }>(
      `SELECT id::text, status, selection->>'kind' AS kind, (selection->'call_ids')::text AS call_ids,
              selection->'description'->>'note' AS note
         FROM simulate_ask WHERE organization_id = $1 AND questions::text LIKE $2`,
      [actor.organizationId, `%${token}%`]))
      .map(row => ({ ...row, call_ids: sorted(JSON.parse(row.call_ids) as string[]) }));
    const resultsOfRun = async () => (await probe.pg<{
      call: string; ask: string | null; origin: string; state: string;
    }>(
      `SELECT call_execution_id::text AS call, ask_id::text AS ask, origin, state
         FROM simulate_eval_result WHERE call_execution_id = ANY($1::uuid[])`, [[a, b, c]]))
      .sort((x, y) => (x.call < y.call ? -1 : 1));

    // Step 3. The seed returns no name; the list is searched by the name the environment's detail gives.
    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);
    // Nothing asked about this run yet.
    expect((await actor.api.get<Listed>(asks(runId))).count).toBe(0);
    expect(await resultsOfRun()).toEqual([]);

    // Steps 4-6: the sign-in page once, then only clicks and typing.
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
    // Step 7.
    await test.step('show the run\'s calls', async () => {
      const expandAll = page.getByLabel(EXPAND_ALL, { exact: true });
      await expect(page.getByRole('tab', { name: TEST_RUNS_TAB })).toBeVisible({ timeout: UI_READY });
      await expect(expandAll).toBeVisible({ timeout: UI_READY });
      await expect(expandAll).toBeEnabled({ timeout: UI_READY });
      await expect(async () => {
        if (!(await expandAll.isChecked())) {
          await expandAll.click();
        }
        await expect(expandAll).toBeChecked();
      }).toPass({ timeout: UI_READY });
    }, { timeout: UI_READY });
    // Step 8.
    await test.step('tick a and c', async () => {
      await page.getByRole('checkbox', { name: tickBox(aKey), exact: true }).check({ timeout: UI_READY });
      await page.getByRole('checkbox', { name: tickBox(cKey), exact: true }).check({ timeout: UI_READY });
      await expect(page.getByRole('checkbox', { name: tickBox(bKey), exact: true }))
        .not.toBeChecked({ timeout: UI_READY });
    }, { timeout: UI_READY });

    // Steps 9-10: the hand-off moves the page to Evaluate, its composer on exactly the ticked calls.
    const scope = page.getByRole('combobox', { name: WHICH_TRIALS });
    await test.step('ask about the ticked calls', async () => {
      await page.getByRole('button', { name: ASK_A_QUESTION, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole('tab', { name: EVALUATE_TAB, exact: true }))
        .toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(page.getByRole('tab', { name: TEST_RUNS_TAB }))
        .toHaveAttribute('aria-selected', 'false', { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('read Which trials', async () => {
      await expect(scope).toHaveText(SELECTED_TRIALS_2, { timeout: UI_READY });
    }, { timeout: UI_READY });

    // Step 11: one fill, so one debounced check goes out (detail/evaluate/AskTrialsComposer.jsx).
    const checked = await test.step('type the question', async () => {
      const checkSeen = page.waitForResponse(postTo(checkRoute(runId)), { timeout: UI_READY });
      await page.getByRole('textbox', { name: QUESTION_1 }).fill(question, { timeout: UI_READY });
      return checkSeen;
    }, { timeout: UI_READY });
    const checkBody = checked.request().postDataJSON() as AskBody;
    const checkResult = (await checked.json()) as Check;
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify({
      request: checkBody, status: checked.status(), response: checkResult,
    }) });

    // Check 1: the check reads exactly the ticked calls, and writes nothing.
    await test.step('read the check', async () => {
      expect(sortedSelection(checkBody.selection))
        .toEqual({ kind: 'calls', call_ids: sorted([a, c]), note: SELECTED_NOTE });
      expect(checked.status()).toBe(200);
      expect(checkResult).toMatchObject({ requested: 2, refusal: null });
      await expect(page.getByRole('button', { name: EVALUATE_2, exact: true })).toBeEnabled({ timeout: UI_READY });
      expect(await asksHolding()).toEqual([]);
    }, { timeout: UI_READY });

    // Step 12.
    const launched = await test.step('launch', async () => {
      const launchSeen = page.waitForResponse(postTo(asks(runId)), { timeout: UI_READY });
      await page.getByRole('button', { name: EVALUATE_2, exact: true }).click({ timeout: UI_READY });
      return launchSeen;
    }, { timeout: UI_READY });
    const launchBody = launched.request().postDataJSON() as LaunchBody;
    const launchResult = (await launched.json()) as { id: string; status: string };
    const askId = launchResult.id;
    await testInfo.attach('launch', { contentType: 'application/json', body: JSON.stringify({
      request: launchBody, status: launched.status(), response: launchResult,
    }) });

    // Check 2: the launch sends what the check showed (frontend/src/api/simulate-environments/runAsks.js launchAsk).
    expect(launchBody).toEqual({
      ...checkBody,
      accepted: { requested: 2, credits_estimate: checkResult.credits_estimate },
      launch_key: expect.any(String),
    });
    expect(launched.status()).toBe(201);
    expect(askId).toEqual(expect.any(String));

    // Check 3 (step 13): the kept ask, in Postgres (written before the 201; no CDC on this path) and the API list
    // (futureagi/simulate/serializers/run_ask.py: selection_kind and note). launch_ask writes the ask's result rows,
    // pending, for exactly its call_ids in the same transaction (futureagi/simulate/services/ask_engine.py:682-708),
    // so the row set is decided here, before any grading.
    const kept = await asksHolding();
    await testInfo.attach('kept-ask', { contentType: 'application/json', body: JSON.stringify(kept) });
    expect(kept).toEqual([expect.objectContaining({
      id: askId, kind: 'calls', call_ids: sorted([a, c]), note: SELECTED_NOTE,
    })]);
    const listed = await actor.api.get<Listed>(asks(runId));
    expect(listed.count).toBe(1);
    expect(listed.results).toEqual([expect.objectContaining({ id: askId, selection_kind: 'calls', note: SELECTED_NOTE })]);
    const pending = await resultsOfRun();
    await testInfo.attach('result-rows-at-launch', { contentType: 'application/json', body: JSON.stringify(pending) });
    expect(pending.map(({ call, ask, origin }) => ({ call, ask, origin })))
      .toEqual(sorted([a, c]).map(call => ({ call, ask: askId, origin: 'ask' })));

    // Check 4: the ask is graded, and each of a and c answered.
    let detail: Detail | undefined;
    await expect.poll(async () => {
      detail = await actor.api.get<Detail>(askRoute(runId, askId));
      return `${detail.status}/${detail.pending}`;
    }, POLL.EVAL_RESULT).toBe('finished/0');
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
    expect(detail!).toMatchObject({ id: askId, status: 'finished', requested: 2, pending: 0 });
    expect(detail!.results.map(row => ({ call: row.call_execution_id, state: row.state }))
      .sort((x, y) => (x.call < y.call ? -1 : 1)))
      .toEqual(sorted([a, c]).map(call => ({ call, state: 'answered' })));
    const results = await resultsOfRun();
    await testInfo.attach('eval-results', { contentType: 'application/json', body: JSON.stringify(results) });
    expect(results).toEqual(sorted([a, c]).map(call => ({ call, ask: askId, origin: 'ask', state: 'answered' })));
  },
);
