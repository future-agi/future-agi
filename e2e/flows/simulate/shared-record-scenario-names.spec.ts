import { flowAnnotation } from '../../lib/flow-meta';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { nameRunScenarios } from './shared-record-scenario-names.seed';

const UI_READY = 60_000;

// The way to the run, pinned as flows/simulate/evidence-missing-call.spec.ts pins it: config-navigation.jsx (the
// sidebar's link), EnvironmentFilters.jsx (the list's search box), workspace.constants.js (the Runs tab) and
// workspace/runs/summary/SummaryTable.jsx (a run's row and its "Select <run label>" box).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// workspace/runs/detail/trace/TraceGroupHeaderRow.jsx (a group's heading) and TraceViewControls.tsx. The table opens
// grouped by use case, and a scenario without one is grouped under its name.
const GROUP_LABEL = 'trace-group-label';
const EXPAND_ALL = 'Expand all';
// workspace/runs/runs.constants.js SCENARIO_RESULT_META.passed, shown beside the name in a row's first cell.
const PASSED = 'Passed';
// workspace/runs/detail/ChatCallDrawer.jsx.
const CLOSE = 'Close';
// frontend/src/utils/axios.js endpoints.runResultsV3.
const callsRoute = (run: string) => `/simulate/v3/test-executions/${run}/calls/`;
const exportRoute = (run: string) => `/simulate/v3/test-executions/${run}/export/`;
const environmentPath = (id: string) => `/simulate/api/harness-environments/${id}/`;

interface CallRow { id: string; scenario: string; source_scenario_key: string | null }
interface LinkRow {
  call: string; record: string; record_name: string; record_type: string; has_dataset: boolean; key: string; own: string;
}

test(
  'SIM-E2E-147: scenarios that share one dataset-backed record each keep their own name on the run page, in the call drawer, in the run\'s search and in its CSV export',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-147',
      area: 'simulate',
      userGoal:
        'A person opens a finished run of two scenarios that share one dataset-backed scenario record and tells them apart by name: each has its own heading and row in the results, its own name in the call drawer, is found by that name in the search of the run\'s calls, and carries it in the CSV export. Not claimed: a search box, which the results table does not have, and the page with Live View on.',
      steps: [
        'seed an environment of two scenarios with one finished run; the product\'s own provisioning gives both one shared dataset record. Then give each scenario its own name, different from its key (shared-record-scenario-names.seed.ts)',
        'sign in through the sign-in page',
        'reach the run by clicks: Environments in the sidebar, a search for the environment, its Runs tab and the run',
        'read the results\' headings, then turn on Expand all',
        'open each scenario\'s call from its row, read the drawer\'s headline and close it',
        'search the run\'s calls for each name, and export the run as CSV, through the API',
      ],
      backendChecks: [
        'before: both calls point at one simulate_scenarios row of type dataset, whose name is neither scenario\'s name',
        'GET …/test-executions/{run}/calls/ gives each call its own scenario name, and with search set to a name returns exactly that scenario\'s call',
        'POST …/test-executions/{run}/export/ writes the names, not the keys, in the scenario column of exactly the two calls',
      ],
      browserChecks: [
        'the results have exactly two headings, the two names',
        'each name has one row, and the drawer opened from it names the same scenario and the call that ran it',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(12 * UI_READY);
    const token = `${testInfo.workerIndex}${Date.now().toString(36)}`;
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 0,
      completedRuns: [{ outcomes: { '@0': ['passed'], '@1': ['passed'] } }],
    });
    const [lampKey, deliveryKey] = seed.scenarioKeys;
    const [run] = seed.completedRuns!;
    const names = {
      [lampKey]: `Refund a cracked lamp ${token}`,
      [deliveryKey]: `Move the delivery day ${token}`,
    };
    const callIds = nameRunScenarios({ organizationId: actor.organizationId, runId: run.runId, names });
    const executionId = run.testExecutionId;
    const scenarios = [lampKey, deliveryKey].map((key) => ({ key, name: names[key], callId: callIds[key] }));
    const nameByCall = Object.fromEntries(scenarios.map((one) => [one.callId, one.name]));
    const { overview: { name: envName } } = await actor.api.get<{ overview: { name: string } }>(
      environmentPath(seed.environmentId));
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, environmentId: seed.environmentId, envName, runTestId: seed.runTestId,
      runId: run.runId, executionId, scenarios,
    }) });

    await test.step('storage: both calls point at one dataset record with another name', async () => {
      const links = await probe.pg<LinkRow>(
        `SELECT c.id::text AS call, s.id::text AS record, s.name AS record_name, s.scenario_type AS record_type,
                s.dataset_id IS NOT NULL AS has_dataset, h.scenario_key AS key, h.name AS own
           FROM simulate_call_execution c
           JOIN simulate_scenarios s ON s.id = c.scenario_id
           JOIN simulate_hosted_harness_execution e ON e.call_execution_id = c.id
           JOIN simulate_hosted_harness_scenario h ON h.id = e.source_scenario_id
          WHERE c.test_execution_id = $1`, [executionId]);
      await testInfo.attach('stored-links', { contentType: 'application/json', body: JSON.stringify(links) });
      expect(links).toHaveLength(2);
      expect(Object.fromEntries(links.map((one) => [one.call, [one.key, one.own]])))
        .toEqual(Object.fromEntries(scenarios.map((one) => [one.callId, [one.key, one.name]])));
      expect(links[0].record).toBe(links[1].record);
      for (const link of links) {
        expect(link).toEqual(expect.objectContaining({ record_type: 'dataset', has_dataset: true }));
        expect(scenarios.map((one) => one.name)).not.toContain(link.record_name);
      }
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the environment', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(envName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: envName }).getByText(envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open its finished run', async () => {
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
      const runBox = page.getByRole('checkbox', { name: RUN_ROW_BOX });
      await expect(runBox).toHaveCount(1, { timeout: UI_READY });
      const runLabel = (await runBox.getAttribute('aria-label', { timeout: UI_READY }))!.slice(RUN_BOX_PREFIX.length);
      await page.getByRole('row').filter({ has: runBox }).getByText(runLabel).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${executionId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the results have one heading for each scenario, its own name', async () => {
      await expect.poll(async () => (await page.getByTestId(GROUP_LABEL).allTextContents()).sort(),
        { timeout: UI_READY }).toEqual(scenarios.map((one) => one.name).sort());
    }, { timeout: UI_READY + 5_000 });

    await test.step('show the run\'s calls', async () => {
      const expandAll = page.getByLabel(EXPAND_ALL, { exact: true });
      await expect(expandAll).toBeEnabled({ timeout: UI_READY });
      await expect(async () => {
        if (!(await expandAll.isChecked())) await expandAll.click();
        await expect(expandAll).toBeChecked();
      }).toPass({ timeout: UI_READY });
    }, { timeout: UI_READY });

    for (const { name, callId } of scenarios) {
      await test.step(`open the call of "${name}" and read its drawer`, async () => {
        const row = page.getByRole('row').filter({ has: page.getByText(name, { exact: true }) })
          .filter({ hasNot: page.getByTestId(GROUP_LABEL) });
        await expect(row).toHaveCount(1, { timeout: UI_READY });
        await row.getByRole('cell').filter({ hasText: PASSED }).getByText(name, { exact: true })
          .click({ timeout: UI_READY });
        const drawer = page.locator('.MuiDrawer-paper').filter({ has: page.getByText(callId, { exact: true }) });
        await expect(drawer.getByTitle(new RegExp(`^[^·]+ · ${name}(?: · |$)`))).toBeVisible({ timeout: UI_READY });
        await drawer.getByRole('button', { name: CLOSE, exact: true }).click({ timeout: UI_READY });
        await expect(drawer).toHaveCount(0, { timeout: UI_READY });
      }, { timeout: 2 * UI_READY });
    }

    await test.step('api: the run\'s calls carry the names, and each name finds its own call', async () => {
      const served = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId));
      await testInfo.attach('calls', { contentType: 'application/json', body: JSON.stringify(
        served.results.map((one) => ({ id: one.id, scenario: one.scenario, key: one.source_scenario_key }))) });
      expect(served.results).toHaveLength(2);
      expect(Object.fromEntries(served.results.map((one) => [one.id, one.scenario]))).toEqual(nameByCall);
      for (const { name, callId } of scenarios) {
        const found = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId), { search: name });
        expect(found.results.map((one) => one.id), `search for "${name}"`).toEqual([callId]);
      }
    });

    await test.step('api: the CSV export writes the names', async () => {
      const { status, body } = await actor.api.request<{ raw: string }>('post', exportRoute(executionId), { data: {} });
      await testInfo.attach('export', { contentType: 'text/csv', body: body.raw ?? JSON.stringify(body) });
      expect(status).toBe(200);
      const lines = body.raw.split(/\r?\n/);
      expect(lines[0].split(',').slice(0, 2)).toEqual(['call_id', 'scenario']);
      const rows = lines.filter((line) => scenarios.some((one) => line.startsWith(`${one.callId},`)));
      expect(rows).toHaveLength(2);
      expect(Object.fromEntries(rows.map((line) => line.split(',').slice(0, 2)))).toEqual(nameByCall);
    });
  },
);
