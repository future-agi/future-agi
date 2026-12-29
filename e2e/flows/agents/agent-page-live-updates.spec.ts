import type { WebSocket } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { finishBuildAndStartRun, finishRun, rewindToBuilding } from './agent-page-live-updates.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/hooks/useEnvironmentStatusSocket.ts: a list refetches 250 ms after an event and has no poll while its
// socket is connected.
const LIVE_UPDATE = 30_000;
// frontend/src/hooks/useEpochSocket.ts openAuthenticatedSocket.
const UPDATES_SOCKET = '/ws/simulation-updates/';
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Agents" link.
const NAV_AGENTS = 'Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const AGENT_SEARCH = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentDetailLayout.jsx tabLabel: the tab counts environments.
const ENVIRONMENTS_TAB = 'Environments 1';
const OVERVIEW_TAB = 'Overview';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: a row's cells. LastResult there
// and pairLabel in runFacts.js write the last result.
const environmentStatus = (id: string) => `env-status-${id}`;
const lastResult = (id: string) => `last-result-${id}`;
const NO_RUNS = 'No runs yet';
const RUN_PAIR = 'agent v1 × environment v1';
// frontend/src/sections/simulate/environments/myEnvironments.constants.js STATUS_META.
const BUILDING = 'Building';
const READY = 'Ready';
// frontend/src/sections/agent-playground/connected/detail/AgentOverviewTab.jsx: a recent run's status cell, with the
// labels of STATUS_META in frontend/src/sections/simulate/environments/workspace/runs/runs.constants.js.
const runStatus = (testExecutionId: string) => `run-status-${testExecutionId}`;
const RUNNING = 'Running';
const COMPLETED = 'Completed';
// futureagi/simulate/urls.py: an agent's environments and its recent runs, which the two tabs read.
const ENVIRONMENTS = '/simulate/api/harness-environments/';
const agentRuns = (agentId: string) => `/simulate/agent-definitions/${agentId}/runs/`;

type RunRef = { test_execution_id: string; status: string };
type EnvironmentsPage = { results: { id: string; status: string; last_run: RunRef | null }[] };
type AgentRuns = { results: (RunRef & { environment: { id: string } | null })[] };
type StoredState = { environment_state: string; run_state: string; execution_status: string };

test(
  'AGENT-E2E-040: an agent page left open shows a build finish, its run start and that run finish without a reload',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-040',
      area: 'agents',
      userGoal: 'A developer who leaves an agent\'s page open sees an environment become ready and a run start and finish, without clicking or reloading. Not claimed: the build and the run themselves, which seed scripts write because the stack starts no sandbox, or the polling a page falls back to when its socket is down.',
      steps: [
        'seed an environment that tests one agent and is still building (lib/environment-seed.ts, agent-page-live-updates.seed.ts)',
        'sign in through the sign-in page, open Agents from the sidebar, search for the agent and open it',
        'open its Environments tab and see the environment building, with no runs',
        'a script finishes the build and starts a run; without touching the page, see Ready and the run on the row',
        'open the Overview tab and see the run running',
        'a script finishes the run; without touching the page, see it completed',
      ],
      backendChecks: [
        'Postgres: the environment, its run and the run\'s test execution are completed',
        'the agent\'s environments and its recent runs name that run as completed',
      ],
      browserChecks: [
        'the environment turns from Building to Ready and its last result names the new run within 30 s, with no action',
        'the run turns from Running to Completed under Recent runs within 30 s, with no action',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Two docker exec seeds and the reads (60 s), then sign-in 2, the agent 3, the build's script 1, the Overview tab 1
    // and the run's script 1, each x UI_READY, plus the two live waits.
    test.setTimeout(8 * UI_READY + 2 * LIVE_UPDATE + 60_000);
    const token = `e2e-agent40-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `${token}-agent`;
    const environmentName = `${token}-env`;

    const { environmentId, agentVersionId } = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: environmentName, agentName,
      agentVersion: true,
    });
    const environment = { organizationId: actor.organizationId, environmentId };
    const { agentDefinitionId } = rewindToBuilding(environment);
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentName, agentName, environmentId,
      agentDefinitionId, agentVersionId,
    }, null, 2) });

    const openSockets = new Set<WebSocket>();
    page.on('websocket', (socket) => {
      if (new URL(socket.url()).pathname !== UPDATES_SOCKET) return;
      openSockets.add(socket);
      socket.on('close', () => openSockets.delete(socket));
    });
    const isConnected = () => expect.poll(() => openSockets.size, { timeout: UI_READY }).toBeGreaterThan(0);

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the agent\'s Environments tab: the environment is building', async () => {
      await page.getByRole('navigation').getByRole('link', { name: NAV_AGENTS, exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(AGENT_SEARCH).fill(agentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: agentName }).getByText(agentName, { exact: true })
        .click({ timeout: UI_READY });
      await page.getByRole('tab', { name: ENVIRONMENTS_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${agentDefinitionId}/environments`),
        { timeout: UI_READY },
      );
      await expect(page.getByTestId(environmentStatus(environmentId))).toHaveText(BUILDING, { timeout: UI_READY });
      await expect(page.getByTestId(lastResult(environmentId))).toHaveText(NO_RUNS, { timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    const started = await test.step('the build finishes and a run starts: the open tab says so by itself', async () => {
      await isConnected();
      const seeded = finishBuildAndStartRun(environment);
      await testInfo.attach('started-run', { contentType: 'application/json', body: JSON.stringify(seeded, null, 2) });
      await expect(page.getByTestId(environmentStatus(environmentId))).toHaveText(READY, { timeout: LIVE_UPDATE });
      await expect(page.getByTestId(lastResult(environmentId))).toContainText(RUN_PAIR, { timeout: LIVE_UPDATE });
      await testInfo.attach('environment-ready', { body: await page.screenshot(), contentType: 'image/png' });
      return seeded;
    }, { timeout: UI_READY + LIVE_UPDATE });

    const status = page.getByTestId(runStatus(started.testExecutionId));
    await test.step('open the Overview tab: the run is running', async () => {
      await page.getByRole('tab', { name: OVERVIEW_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(status).toHaveText(RUNNING, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the run finishes: the open tab says so by itself', async () => {
      await isConnected();
      finishRun(environment, started.runId);
      await expect(status).toHaveText(COMPLETED, { timeout: LIVE_UPDATE });
      await testInfo.attach('run-completed', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: UI_READY + LIVE_UPDATE });

    await test.step('storage and api: the environment and its run are completed', async () => {
      const rows = await probe.pg<StoredState>(
        `SELECT environment.state AS environment_state, run.state AS run_state, execution.status AS execution_status
           FROM simulate_hosted_harness_job run
           JOIN simulate_hosted_harness_job environment ON environment.id = run.environment_id
           JOIN simulate_test_execution execution ON execution.id = run.test_execution_id
          WHERE run.environment_id = $1`,
        [environmentId],
      );
      const list = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, {
        agent_definition_id: agentDefinitionId, page: 1, limit: 100,
      });
      const runs = await actor.api.get<AgentRuns>(agentRuns(agentDefinitionId), { limit: 5 });
      await testInfo.attach('stored', {
        contentType: 'application/json', body: JSON.stringify({ rows, list, runs }, null, 2),
      });
      expect(rows).toEqual([
        { environment_state: 'completed', run_state: 'completed', execution_status: 'completed' },
      ]);
      expect(list.results.map(({ id, status: state, last_run }) => ({
        id, state, run: last_run?.test_execution_id, runStatus: last_run?.status,
      }))).toEqual([
        { id: environmentId, state: 'completed', run: started.testExecutionId, runStatus: 'completed' },
      ]);
      expect(runs.results.map((one) => ({
        run: one.test_execution_id, runStatus: one.status, environment: one.environment?.id,
      }))).toEqual([{ run: started.testExecutionId, runStatus: 'completed', environment: environmentId }]);
    });
  },
);
