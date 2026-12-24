import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { seedUnscoredCalls } from './evidence-missing-call.seed';

// A call whose tool evidence was not captured is not scored, and its drawer says "Evidence missing", not "Simulated
// caller". The harness reports that failure with domain simulator, so the platform corrects it twice: when a receipt
// is stored, and when a call is read, which covers receipts stored before. The run holds one call of each kind, and a
// third whose simulated caller really stalled. That one still reads "Simulated caller", so a page that lost the
// caller's copy, or gave every unscored call the evidence copy, fails here too.
//
// Not claimed: the harness's own report of the failure (the stack starts no sandbox, so the receipts are seeded), the
// live view, and the compare drawer (workspace/runs/compare/__tests__/CompareRowDrawer.test.jsx covers it).
//
// What turns each check red:
// - check 1: constants/hosted_harness.py FAILURE_DOMAIN_BY_CODE without evidence_missing stores the fresh call's domain
//   as simulator;
// - check 2: run_results_v3.py _failure_fields without failure_domain_of reads the stored call as simulator, and
//   REGISTRY_TRIAL_FAILURES without evidence_missing reads the stored call's generic error message;
// - check 3: sideNotes.js without its artifact note shows neither the title nor the fix; evidence copy on every
//   unscored call fails on the stalled caller's drawer.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// The way to the run, by clicks after sign-in, pinned as flows/simulate/run-eval-input-missing.spec.ts pins it:
// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspace.constants.js (the Runs tab, "Runs" and a count badge); workspace/runs/summary/SummaryTable.jsx
// (a run's row opens the run; its box is "Select <run label>", and the label's text is clicked).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// frontend/src/utils/axios.js endpoints.runResultsV3.calls.
const callsRoute = (run: string) => `/simulate/v3/test-executions/${run}/calls/`;
// workspace/runs/detail/trace/RunTraceTable.jsx: the calls open grouped and closed; Expand all shows them.
const EXPAND_ALL = 'Expand all';
// workspace/runs/ScenarioResult.jsx: a row's result and the side that failed, "<result> · <domain>".
const notScored = (domain: string) => `Not scored · ${domain}`;
// workspace/runs/detail/ChatCallDrawer.jsx: the drawer's header names the call's id and holds the Close button.
const CLOSE = 'Close';
// The drawer's note, from workspace/workspace.constants.js COMPARE_COPY (artifactTitle and artifactFix, simulatorTitle
// and simulatorFix), as workspace/runs/detail/sideNotes.js picks it.
const EVIDENCE_TITLE = 'Evidence missing · not scored';
const EVIDENCE_FIX = "Required trial evidence wasn't captured, so it says nothing about the agent. "
  + 'Run it again, or check tool capture if this keeps happening.';
const CALLER_TITLE = 'Simulated caller · not scored';
const CALLER_FIX = "A caller that won't follow the scenario isn't a test. "
  + "Fix the scenario's simulator policy, not the agent.";
// futureagi/simulate/services/harness_failure_attribution.py _RECEIPT_FAILURE_COPY["evidence_missing"].
const EVIDENCE_REASON = "This trial couldn't be scored because required tool evidence wasn't captured.";
const EVIDENCE_MISSING = 'evidence_missing';
const CALLER_STALLED = 'simulator_stalled';

interface EnvironmentDetail { overview: { name: string } }
interface CallRow {
  id: string; outcome: string; failure_domain: string | null; failure_code: string | null;
  outcome_reason: string | null;
}

test(
  'SIM-E2E-129: a person opens a call whose tool evidence was not captured and reads that evidence is missing, not that the simulated caller failed',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-129',
      area: 'simulate',
      userGoal:
        'A person signs in, opens a finished run and opens a call that was not scored because its tool evidence was not captured: the drawer says the evidence is missing and what to do, and does not blame the simulated caller, for a receipt stored now and for one stored before. A call whose simulated caller really stalled still says so. Not claimed: the harness\'s own report of the failure, the live view and the compare drawer.',
      steps: [
        'seed a finished run of three calls on three scenarios (lib/simulate-seed.ts, seedHarnessEnvironment with completedRuns), then give each its receipt (evidence-missing-call.seed.ts): fresh and stored both reported as domain simulator, code evidence_missing, fresh stored through the ingest and stored as it was kept before; caller reported as simulator_stalled',
        'read each call\'s stored receipt from Postgres',
        'read the run\'s calls through the API',
        'sign in through the sign-in page',
        'reach the run by clicks: Environments in the sidebar, a search for the seeded environment, its Runs tab and the run',
        'turn on Expand all',
        'open each call from its row, read its drawer and close it',
      ],
      backendChecks: [
        'simulate_hosted_harness_receipt.body and simulate_call_execution.call_metadata hold the same failure for each of exactly the three calls: fresh artifact and evidence_missing, stored simulator and evidence_missing, caller simulator and simulator_stalled',
        'GET …/test-executions/{run}/calls/ returns exactly the three calls, each with outcome error: fresh and stored with failure_domain artifact, failure_code evidence_missing and the missing-evidence reason; caller with failure_domain simulator and failure_code simulator_stalled',
      ],
      browserChecks: [
        'fresh\'s and stored\'s rows read "Not scored · artifact", and their drawers show "Evidence missing · not scored", the reason and the evidence fix, with neither "Simulated caller · not scored" nor its fix',
        'caller\'s row reads "Not scored · simulator", and its drawer shows "Simulated caller · not scored" and its fix, with neither "Evidence missing · not scored" nor its fix',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Each browser step carries its own timeout: sign-in 2 × UI_READY 120 s; the environments list, the search, the
    // run and Expand all at UI_READY 240 s; three drawers at 2 × UI_READY 360 s = 720 s at most, plus 60 s for the two
    // seeds, the Postgres read and the two API reads, which carry no budget of their own.
    test.setTimeout(780_000);

    // Step 1.
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 1,
      completedRuns: [{ outcomes: { '@0': ['failed'], '@1': ['failed'], '@2': ['failed'] } }],
    });
    const [freshKey, storedKey, callerKey] = seed.scenarioKeys;
    const [run] = seed.completedRuns!;
    const calls = seedUnscoredCalls({
      organizationId: actor.organizationId,
      runId: run.runId,
      keys: { fresh: freshKey, stored: storedKey, caller: callerKey },
    });
    const executionId = run.testExecutionId;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId,
      runId: run.runId, executionId,
      calls: { fresh: [freshKey, calls.fresh], stored: [storedKey, calls.stored], caller: [callerKey, calls.caller] },
    }) });

    // Check 1 (step 2): what each call is stored with, in both places the ingest keeps it.
    const kept = await probe.pg<{
      id: string; receipt_domain: string; receipt_code: string; call_domain: string; call_code: string;
    }>(
      `SELECT c.id::text,
              r.body #>> '{failure,domain}' AS receipt_domain, r.body #>> '{failure,code}' AS receipt_code,
              c.call_metadata #>> '{hosted_harness_receipt,failure,domain}' AS call_domain,
              c.call_metadata #>> '{hosted_harness_receipt,failure,code}' AS call_code
         FROM simulate_call_execution c
         JOIN simulate_hosted_harness_execution e ON e.call_execution_id = c.id
         JOIN simulate_hosted_harness_receipt r ON r.execution_id = e.id
        WHERE c.test_execution_id = $1`, [executionId]);
    await testInfo.attach('stored-receipts', { contentType: 'application/json', body: JSON.stringify(kept) });
    const failure = (domain: string, code: string) =>
      ({ receipt_domain: domain, receipt_code: code, call_domain: domain, call_code: code });
    expect(kept).toHaveLength(3);
    expect(Object.fromEntries(kept.map(({ id, ...rest }) => [id, rest]))).toEqual({
      [calls.fresh]: failure('artifact', EVIDENCE_MISSING),
      [calls.stored]: failure('simulator', EVIDENCE_MISSING),
      [calls.caller]: failure('simulator', CALLER_STALLED),
    });

    // Check 2 (step 3): what the run page is served.
    const served = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId));
    await testInfo.attach('calls', { contentType: 'application/json', body: JSON.stringify(served.results) });
    const evidenceMissing = {
      outcome: 'error', failure_domain: 'artifact', failure_code: EVIDENCE_MISSING, outcome_reason: EVIDENCE_REASON,
    };
    expect(served.results).toHaveLength(3);
    expect(Object.fromEntries(served.results.map(row => [row.id, row]))).toEqual({
      [calls.fresh]: expect.objectContaining(evidenceMissing),
      [calls.stored]: expect.objectContaining(evidenceMissing),
      [calls.caller]: expect.objectContaining({
        outcome: 'error', failure_domain: 'simulator', failure_code: CALLER_STALLED,
      }),
    });

    // The name the environments list shows, read before the browser opens.
    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    // Step 4.
    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      // Wait out the redirect after sign-in before the first sidebar click.
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    // Step 5: by clicks, as a person reaches a run.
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
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${executionId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });
    // Step 6.
    await test.step('show the run\'s calls', async () => {
      const expandAll = page.getByLabel(EXPAND_ALL, { exact: true });
      await expect(expandAll).toBeEnabled({ timeout: UI_READY });
      await expect(async () => {
        if (!(await expandAll.isChecked())) await expandAll.click();
        await expect(expandAll).toBeChecked();
      }).toPass({ timeout: UI_READY });
    }, { timeout: UI_READY });

    // Check 3 (step 7): each call as its row and its drawer show it.
    const evidenceNote = { shown: [EVIDENCE_TITLE, EVIDENCE_REASON, EVIDENCE_FIX], absent: [CALLER_TITLE, CALLER_FIX] };
    for (const { name, key, id, domain, shown, absent } of [
      { name: 'fresh', key: freshKey, id: calls.fresh, domain: 'artifact', ...evidenceNote },
      { name: 'stored', key: storedKey, id: calls.stored, domain: 'artifact', ...evidenceNote },
      {
        name: 'caller', key: callerKey, id: calls.caller, domain: 'simulator',
        shown: [CALLER_TITLE, CALLER_FIX], absent: [EVIDENCE_TITLE, EVIDENCE_FIX],
      },
    ]) {
      await test.step(`open the ${name} call and read its drawer`, async () => {
        const scenario = page.getByText(key, { exact: true });
        await page.getByRole('cell').filter({ has: scenario }).filter({ hasText: notScored(domain) })
          .getByText(key, { exact: true }).click({ timeout: UI_READY });
        const drawer = page.locator('.MuiDrawer-paper').filter({ has: page.getByText(id, { exact: true }) });
        for (const text of shown) {
          await expect(drawer.getByText(text, { exact: true })).toBeVisible({ timeout: UI_READY });
        }
        for (const text of absent) await expect(drawer.getByText(text, { exact: true })).toHaveCount(0);
        await drawer.getByRole('button', { name: CLOSE, exact: true }).click({ timeout: UI_READY });
        await expect(drawer).toHaveCount(0, { timeout: UI_READY });
      }, { timeout: 2 * UI_READY });
    }
  },
);
