import type { Request, Response } from '@playwright/test';
import { backdateToExistingCustomer } from '../../lib/existing-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { test as signInTest, expect, signInThroughPage } from '../../lib/page-sign-in';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { POLL } from '../../lib/state-probe';
import { exactPath } from '../../lib/url';
import { seedRecordedToolCall } from './hosted-chat-tool-evaluation.seed';

// futureagi/accounts/services/simulate_access.py: only an organization from before the cutoff keeps Run Simulation in
// its menu, as flows/simulate/existing-customer-pages.spec.ts dates it.
const test = signInTest.extend({
  actor: [async ({ actor }, use) => {
    await backdateToExistingCustomer(actor.organizationId);
    await use(actor);
  }, { scope: 'worker' }],
});

// frontend/src/sections/test-detail/TestRunDetailGrid.jsx draws only the columns inside the window, and the tool
// columns come last.
test.use({ viewport: { width: 3200, height: 1200 } });

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's links) and
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box).
const NAV_ENVIRONMENT = 'Environments';
const NAV_RUN_SIMULATION = 'Run Simulation';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/WorkspaceTabLabel.jsx: the label, then a count.
const EVALUATIONS_TAB = /^Evaluations\b/;
const RUNS_TAB = /^Runs\b/;
// frontend/src/sections/simulate/environments/workspace/evals/evals.constants.js EVALS_COPY.toolCall.title.
const TOOL_CALL_SWITCH = 'Enable tool call evaluation';
// frontend/src/sections/simulate/environments/workspace/runs/summary/SummaryTable.jsx, as
// flows/simulate/run-use-evaluation.spec.ts opens a run.
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// frontend/src/sections/simulate/environments/workspace/runs/detail/TestRepairedBanner.tsx.
const REPAIRED_BANNER = 'test-repaired-banner';
const REGRADE_BUTTON = 'test-repaired-regrade-btn';
const REPAIRED_TEXT = 'tool-call checks were turned on. Re-grade 1 scenario from saved calls.';
// frontend/src/sections/test-detail/common.js getTestRunDetailGridColumnDefs.
const TOOL_GROUP = 'Tool Evaluation';
// frontend/src/api/simulate-environments/harnessEnvironments.js setToolCallEvaluation and runEvaluationsAgain.
const environmentPath = (id: string) => `/simulate/api/harness-environments/${id}/`;
const toolCallPath = (id: string) => `${environmentPath(id)}evaluations/tool-call/`;
const regradePath = (id: string, run: string) => `${environmentPath(id)}runs/${run}/evaluations/run/`;
// frontend/src/routes/paths.js dashboard.simulate.
const SIMULATIONS = '/dashboard/simulate/test';

interface ToolOutput { name: string; status: string }
interface ToolColumn { column_name: string; type: string; eval_config: { tool_name: string; tool_call_id: string } }
interface CallRow {
  tool_outputs: Record<string, ToolOutput> | null;
  evaluation_data: { tool_column_order?: ToolColumn[] } | null;
}

const answerTo = (method: string, path: string) => (response: Response) =>
  response.request().method() === method && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-146: re-grading a finished hosted chat run reads its recorded tool call and gives it a column (no verdict claimed)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-146',
      area: 'simulate',
      userGoal:
        'A person turns on tool call evaluation for an environment, re-grades a finished hosted chat run from its saved calls, and finds the tool call the run recorded as a column of the run\'s results. Not claimed: the verdict in that column, as the stack has no route to the judge\'s model.',
      steps: [
        'seed an environment with one finished chat call, then give the call one recorded tool call and the run a grading snapshot taken with tool call evaluation off (hosted-chat-tool-evaluation.seed.ts); the organization is dated before the Simulate cutoff so it keeps Run Simulation',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar and a search for its name',
        'open Evaluations and turn on Enable tool call evaluation',
        'open Runs and the finished run, then press Re-grade in the banner that says tool-call checks were turned on',
        'open Run Simulation in the sidebar, the simulation and its run',
      ],
      backendChecks: [
        'before: the call has no tool_outputs',
        'the page\'s PUT evaluations/tool-call/ and POST runs/{run}/evaluations/run/ both send enable_tool_evaluation true, and the re-grade is accepted for one call',
        'simulate_call_execution gets exactly one tool output, named after the recorded tool, and one tool column that carries the recorded tool name and id',
      ],
      browserChecks: [
        'the run\'s results have a Tool Evaluation group with the recorded tool\'s column',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(13 * UI_READY + POLL.EVAL_RESULT.timeout);
    const token = `${testInfo.workerIndex}${Date.now().toString(36)}`;
    const toolCall = {
      name: `lookup_order_${token}`,
      tool_call_id: `call_${token}`,
      arguments: { order_id: `order-${token}` },
      result: { status: 'shipped' },
      start_time_ms: 1_200,
    };
    const column = `${toolCall.name} #1`;
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      chatCalls: [{ reply: `Your order order-${token} has shipped.`, outcome: 'passed' }],
    });
    const runTestId = seed.runTestId!;
    const runId = seed.testExecutionId!;
    const callId = seed.callIds![seed.scenarioKeys[0]];
    const recorded = seedRecordedToolCall({
      organizationId: actor.organizationId, runTestId, executionId: runId, callId, toolCall,
    });
    const { overview: { name } } = await actor.api.get<{ overview: { name: string } }>(
      environmentPath(seed.environmentId));
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId, runId, callId,
      toolCall, ...recorded,
    }) });
    expect(recorded.snapshot.enable_tool_evaluation).toBe(false);

    const readCall = async () => {
      const rows = await probe.pg<CallRow>(
        'SELECT tool_outputs, evaluation_data FROM simulate_call_execution WHERE id = $1 AND test_execution_id = $2',
        [callId, runId]);
      expect(rows).toHaveLength(1);
      return rows[0];
    };
    const attachCall = async (label: string) => {
      const { tool_outputs: outputs, evaluation_data: data } = await readCall();
      await testInfo.attach(label, { contentType: 'application/json', body: JSON.stringify({
        statuses: Object.values(outputs ?? {}).map((one) => [one.name, one.status]), outputs, data,
      }) });
    };

    await test.step('storage: the call has no tool output yet', async () => {
      expect(Object.keys((await readCall()).tool_outputs ?? {})).toEqual([]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the environment', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(name, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: name }).getByText(name, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await test.step('turn on tool call evaluation', async () => {
      await page.getByRole('tab', { name: EVALUATIONS_TAB }).click({ timeout: UI_READY });
      const toolCallSwitch = page.getByRole('checkbox', { name: TOOL_CALL_SWITCH, exact: true });
      await expect(toolCallSwitch).toBeEnabled({ timeout: UI_READY });
      await expect(toolCallSwitch).not.toBeChecked({ timeout: UI_READY });
      const turnedOn = page.waitForResponse(answerTo('PUT', toolCallPath(seed.environmentId)), { timeout: UI_READY });
      await toolCallSwitch.click({ timeout: UI_READY });
      const response = await turnedOn;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON()).toEqual({ enable_tool_evaluation: true });
      await expect(toolCallSwitch).toBeChecked({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the finished run', async () => {
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
      const runBox = page.getByRole('checkbox', { name: RUN_ROW_BOX });
      await expect(runBox).toHaveCount(1, { timeout: UI_READY });
      const runLabel = (await runBox.getAttribute('aria-label', { timeout: UI_READY }))!.slice(RUN_BOX_PREFIX.length);
      await page.getByRole('row').filter({ has: runBox }).getByText(runLabel).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/runs/${runTestId}/${runId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('re-grade the run from its saved calls', async () => {
      await expect(page.getByTestId(REPAIRED_BANNER)).toContainText(REPAIRED_TEXT, { timeout: UI_READY });
      const accepted = page.waitForResponse(answerTo('POST', regradePath(seed.environmentId, runId)),
        { timeout: UI_READY });
      await page.getByTestId(REGRADE_BUTTON).click({ timeout: UI_READY });
      const response = await accepted;
      const raw = await response.text();
      await testInfo.attach('re-grade', { contentType: 'application/json', body: JSON.stringify({
        status: response.status(), sent: response.request().postData(), body: raw,
      }) });
      expect(response.status()).toBe(202);
      expect(response.request().postDataJSON()).toEqual({ eval_config_ids: [], enable_tool_evaluation: true });
      expect(JSON.parse(raw)).toEqual(expect.objectContaining({ call_execution_count: 1 }));
    }, { timeout: UI_READY });

    await test.step('storage: the recorded call became the call\'s one tool column', async () => {
      try {
        await expect.poll(async () => Object.values((await readCall()).tool_outputs ?? {}).map((one) => one.name),
          POLL.EVAL_RESULT).toEqual([column]);
      } finally {
        await attachCall('call-after-re-grade');
      }
      const columns = (await readCall()).evaluation_data?.tool_column_order ?? [];
      expect(columns.map((one) => ({ column: one.column_name, type: one.type, tool: one.eval_config.tool_name,
        id: one.eval_config.tool_call_id }))).toEqual([
        { column, type: 'tool_evaluation', tool: toolCall.name, id: toolCall.tool_call_id },
      ]);
    });

    await test.step('open the same run from Run Simulation', async () => {
      await page.getByRole('link', { name: NAV_RUN_SIMULATION, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(exactPath(SIMULATIONS), { timeout: UI_READY });
      await page.getByRole('grid').getByText(recorded.runTestName, { exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(exactPath(`${SIMULATIONS}/${runTestId}/runs`), { timeout: UI_READY });
      const cancelRequests: Request[] = [];
      const recordCancelRequest = (request: Request) => {
        if (request.method() === 'POST'
          && new URL(request.url()).pathname === `/simulate/test-executions/${runId}/cancel/`) {
          cancelRequests.push(request);
        }
      };
      page.on('request', recordCancelRequest);
      try {
        // The status cell can contain Stop while evaluating, so click the plain-text start_time cell to open the row.
        await page.getByRole('grid').locator(`[data-id="${runId}"] [data-field="start_time"]`).click({ timeout: UI_READY });
        expect(cancelRequests).toHaveLength(0);
      } finally {
        page.off('request', recordCancelRequest);
      }
      await expect(page).toHaveURL(new RegExp(`${SIMULATIONS}/${runTestId}/${runId}\\b`), { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('the results have the recorded tool\'s column', async () => {
      const headerOf = (text: string) =>
        page.getByRole('columnheader').filter({ has: page.getByText(text, { exact: true }) });
      await expect(headerOf(TOOL_GROUP)).toBeVisible({ timeout: UI_READY });
      await expect(headerOf(column)).toBeVisible({ timeout: UI_READY });
      await attachCall('call-at-the-end');
    }, { timeout: UI_READY });
  },
);
