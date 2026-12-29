import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedDesignReview } from '../../lib/design-review-seed';
import { giveEnvironmentToAgent } from './next-steps-environment-not-ready.seed';

// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/api/simulate-environments/harnessEnvironments.js listHarnessEnvironments, called by
// useAgentEnvironments (frontend/src/api/agents/agentDetail.js) with agent_definition_id, page 1, limit 100.
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// frontend/src/utils/axios.js endpoints.agentDefinitions.detail; AgentDefinitionDetailView.get serves environment_count.
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
// futureagi/simulate/constants/harness_environment.py STATUS_AWAITING_APPROVAL, and
// futureagi/simulate/services/harness_design_review.py AWAITING_STAGE.
const AWAITING_APPROVAL = 'awaiting_approval';
// frontend/src/sections/agent-playground/connected/detail/AgentNextSteps.jsx: the In simulation cell's data-testid,
// its title, body and button while the agent's environments exist but none is ready or has run.
const ENVIRONMENT_CELL = 'next-step-environment';
const NOT_READY_TITLE = '1 environment not ready yet';
const NOT_READY_BODY = 'Environment · approve or finish building it before scenarios can run';
const REVIEW_ENVIRONMENTS = 'Review environments';
const DONE = 'Done';
// AgentEnvironmentsTab.jsx: each row's Testing cell is data-testid `testing-${env.id}`.
const ROW_PREFIX = 'testing-';
const UI_READY = 60_000;

type EnvironmentsPage = { count: number; results: { id: string; status: string; last_run: unknown }[] };
type AgentDetail = { id: string; environment_count: number };
type JobRow = { id: string; name: string; run_test_id: string | null; agent_version_id: string; current_stage: string; completed: boolean };

test(
  'AGENT-E2E-021: an agent whose only environment waits for approval is not marked Done in simulation, and Next steps sends the person to review it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-021',
      area: 'agents',
      userGoal: 'A developer whose agent has an environment still waiting for approval, with no run yet, opens the agent and is told the environment is not ready, not that simulation is done, and can go straight to its environments to review it',
      steps: [
        'seed an agent with one environment whose design waits for approval (lib/design-review-seed.ts), owned by the agent through its version and never run',
        'read the environment\'s job row from Postgres',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'read the In simulation step of Next steps on the Overview',
        'press Review environments',
      ],
      backendChecks: [
        'the job has no test linked, belongs to the seeded agent version and waits at awaiting_approval, not completed',
        'the environments list the Overview requests for the agent returns exactly the seeded environment, awaiting_approval with no last run',
        'the agent\'s environment_count is 1, the number of environments the list returns',
      ],
      browserChecks: [
        'the In simulation step reads 1 environment not ready yet, is not marked Done, and offers only Review environments',
        'Review environments opens the agent\'s Environments tab with exactly the seeded environment\'s row',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Two docker exec seeds and the Postgres read (60 s), then sign-in 2 x UI_READY, the list and the agent 2 x
    // UI_READY, the Overview step and the tab 2 x UI_READY.
    test.setTimeout(420_000);
    const name = `e2e-agent21-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const environmentName = `${name}-env`;
    const review = seedDesignReview({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, name });
    const owner = giveEnvironmentToAgent({
      organizationId: actor.organizationId,
      environmentId: review.environmentId,
      agentVersionId: review.agentVersionId,
      environmentName,
    });
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({ ...review, ...owner, environmentName, organizationId: actor.organizationId, workspaceId: actor.workspaceId }, null, 2),
    });

    await test.step('storage: the environment is the agent\'s, waits for approval and never ran', async () => {
      const rows = await probe.pg<JobRow>(
        `SELECT id::text, name, run_test_id::text, agent_version_id::text, current_stage, state = 'completed' AS completed
           FROM simulate_hosted_harness_job WHERE id = $1::uuid AND organization_id = $2::uuid`,
        [review.environmentId, actor.organizationId],
      );
      await testInfo.attach('job', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      expect(rows).toEqual([{
        id: review.environmentId,
        name: environmentName,
        run_test_id: null,
        agent_version_id: review.agentVersionId,
        current_stage: AWAITING_APPROVAL,
        completed: false,
      }]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const listed = await test.step('open the agent from the Agents list', async () => {
      const environments = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return response.request().method() === 'GET' && url.pathname === ENVIRONMENTS
          && url.searchParams.get('agent_definition_id') === owner.agentDefinitionId;
      }, { timeout: 2 * UI_READY });
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(name, { timeout: UI_READY });
      await page.getByText(name, { exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${owner.agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      const response = await environments;
      const raw = await response.text();
      expect(response.status(), raw).toBe(200);
      await testInfo.attach('overview-environments', { contentType: 'application/json', body: raw });
      return JSON.parse(raw) as EnvironmentsPage;
    }, { timeout: 2 * UI_READY });

    await test.step('api: the Overview\'s list holds only the waiting environment, with no run', async () => {
      expect(listed.count).toBe(1);
      expect(listed.results.map(({ id, status, last_run }) => ({ id, status, last_run }))).toEqual([
        { id: review.environmentId, status: AWAITING_APPROVAL, last_run: null },
      ]);
    });

    const cell = page.getByTestId(ENVIRONMENT_CELL);
    await test.step('ui: In simulation says the environment is not ready and is not Done', async () => {
      await expect(cell.getByText(NOT_READY_TITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(cell.getByText(NOT_READY_BODY, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(cell.getByText(DONE, { exact: true })).toHaveCount(0);
      await expect(cell.getByRole('button')).toHaveText([REVIEW_ENVIRONMENTS], { timeout: UI_READY });
      await testInfo.attach('overview', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
    }, { timeout: UI_READY });

    await test.step('ui: Review environments opens the agent\'s Environments tab on the waiting environment', async () => {
      await cell.getByRole('button', { name: REVIEW_ENVIRONMENTS, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${owner.agentDefinitionId}/environments`),
        { timeout: UI_READY },
      );
      const rows = page.locator(`[data-testid^="${ROW_PREFIX}"]`);
      await expect(rows).toHaveCount(1, { timeout: UI_READY });
      await expect(rows).toHaveAttribute('data-testid', `${ROW_PREFIX}${review.environmentId}`);
    }, { timeout: UI_READY });

    await test.step('api: the agent\'s count agrees with its one environment', async () => {
      const agent = await actor.api.get<AgentDetail>(AGENT(owner.agentDefinitionId));
      await testInfo.attach('agent', { contentType: 'application/json', body: JSON.stringify(agent, null, 2) });
      expect(agent.id).toBe(owner.agentDefinitionId);
      expect(agent.environment_count).toBe(1);
    });
  },
);
