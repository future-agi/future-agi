import type { APIResponse, Route } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { fetchRoute } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { seedSavedAgentWithoutWorkspace } from '../../lib/saved-agent-seed';

// frontend/src/routes/sections/dashboard.jsx: connected/:agentId/overview and /environments under /dashboard/agents.
const OVERVIEW = (agentId: string) => `/dashboard/agents/connected/${agentId}/overview`;
const TAB = (agentId: string) => `/dashboard/agents/connected/${agentId}/environments`;
// frontend/src/routes/paths.js simulate.environments.detail, where BuildEnvironmentDialog navigates after the create.
const ENVIRONMENT_URL = /\/dashboard\/simulate\/environments\/([0-9a-f-]{36})$/;
// frontend/src/api/simulate-environments/harnessEnvironments.js listHarnessEnvironments, called by
// useAgentEnvironments (frontend/src/api/agents/agentDetail.js) with agent_definition_id, page 1, limit 100.
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// frontend/src/utils/axios.js endpoints.agentDefinitions.detail; AgentDefinitionDetailView.get serves environment_count.
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
// AgentEnvironmentsTab.jsx: each row's Testing cell is data-testid `testing-${env.id}`.
const ROW_PREFIX = 'testing-';
// e2e/README.md first-paint budget.
const UI_READY = 60_000;

type EnvironmentsPage = { count: number; results: { id: string }[] };
type AgentDetail = { id: string; environment_count: number };
type SeededAgentRow = { id: string; workspace_id: string | null; organization_id: string; version_workspace_id: string | null };
type JobRow = {
  id: string;
  agent_version_id: string;
  agent_definition_id: string | null;
  owner: string | null;
  build_agent_version_id: string | null;
  requested_agent_definition_id: string | null;
};

test('AGENT-E2E-009: building an environment from a saved agent with no workspace builds from that agent, not a copy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-009', area: 'agents',
    userGoal: 'A developer builds an environment from a saved agent that was connected before agents stored a workspace, and the environment is built from that agent, not from a new copy named after the environment',
    steps: [
      'seed a connected agent with no workspace, with one ready version in production',
      'open the agent\'s page',
      'click Build environment, keep the production version, type the environment name and submit',
      'land on the new environment\'s page',
      'open the agent\'s Environments tab',
    ],
    backendChecks: [
      'the seeded agent and its version have no workspace and are in the actor\'s organization',
      'the created job names the seeded agent and version as a connected agent, with no requested_agent_definition_id',
      'no agent named after the environment exists and the organization\'s agent count is unchanged by the submit',
      'the agent\'s environments list returns exactly the new environment and its environment_count is 1',
    ],
    browserChecks: [
      'the submit lands on the new environment\'s page',
      'the agent\'s Environments tab shows exactly the new environment\'s row and reads Environments 1',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seeding through docker exec, then four 60s browser steps, with headroom.
  test.setTimeout(300_000);
  // Suppress third-party analytics; product traffic still reaches the real stack.
  const allowedOrigins = new Set([new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin]);
  await page.route('**/*', route => allowedOrigins.has(new URL(route.request().url()).origin)
    ? route.continue() : route.abort());

  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const agentName = `e2e-agent9-agent-${suffix}`;
  const environmentName = `e2e-agent9-env-${suffix}`;
  const seed = seedSavedAgentWithoutWorkspace({
    organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: agentName,
  });
  await testInfo.attach('saved-agent-seed', {
    contentType: 'application/json',
    body: JSON.stringify({ ...seed, environmentName, organizationId: actor.organizationId, workspaceId: actor.workspaceId }, null, 2),
  });

  const countAgents = async () => {
    const rows = await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_agent_definition WHERE organization_id = $1::uuid AND deleted = false',
      [actor.organizationId],
    );
    return Number(rows[0].n);
  };

  await test.step('storage: the seeded agent and its version have no workspace', async () => {
    const rows = await probe.pg<SeededAgentRow>(
      `SELECT d.id::text, d.workspace_id::text, d.organization_id::text, v.workspace_id::text AS version_workspace_id
         FROM simulate_agent_definition d JOIN simulate_agent_version v ON v.agent_definition_id = d.id
        WHERE d.id = $1::uuid AND v.id = $2::uuid`,
      [seed.agentDefinitionId, seed.agentVersionId],
    );
    expect(rows).toEqual([{
      id: seed.agentDefinitionId, workspace_id: null, organization_id: actor.organizationId, version_workspace_id: null,
    }]);
  });
  const agentsBefore = await countAgents();

  const jobId = await test.step('ui: Build environment from the agent\'s page lands on the new environment', async () => {
    await page.goto(OVERVIEW(seed.agentDefinitionId), { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Build environment', exact: true }).click({ timeout: UI_READY });
    const dialog = page.getByRole('dialog', { name: `Build an environment for ${agentName}` });
    await expect(dialog).toBeVisible({ timeout: UI_READY });
    const name = dialog.getByLabel('Name');
    await name.fill(environmentName);
    const submit = dialog.getByRole('button', { name: 'Build environment', exact: true });
    await expect(submit).toBeEnabled({ timeout: UI_READY });
    await submit.click();
    await expect(page).toHaveURL(ENVIRONMENT_URL, { timeout: UI_READY });
    const id = ENVIRONMENT_URL.exec(new URL(page.url()).pathname)?.[1] ?? '';
    await testInfo.attach('job-id', { body: id, contentType: 'text/plain' });
    return id;
  }, { timeout: UI_READY * 2 });

  await test.step('storage: the job is bound to the seeded agent and version', async () => {
    const rows = await probe.pg<JobRow>(
      `SELECT id::text, agent_version_id::text,
              payload->'metadata'->>'agent_definition_id' AS agent_definition_id,
              payload->'metadata'->>'agent_definition_owner' AS owner,
              payload->'metadata'->>'build_agent_version_id' AS build_agent_version_id,
              payload->'metadata'->>'requested_agent_definition_id' AS requested_agent_definition_id
         FROM simulate_hosted_harness_job
        WHERE organization_id = $1::uuid AND payload->'metadata'->>'name' = $2`,
      [actor.organizationId, environmentName],
    );
    await testInfo.attach('job', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
    expect(rows).toEqual([{
      id: jobId,
      agent_version_id: seed.agentVersionId,
      agent_definition_id: seed.agentDefinitionId,
      owner: 'connected',
      build_agent_version_id: seed.agentVersionId,
      requested_agent_definition_id: null,
    }]);
  });

  await test.step('storage: no agent was made for the environment', async () => {
    const named = await probe.pg<{ id: string }>(
      'SELECT id::text FROM simulate_agent_definition WHERE organization_id = $1::uuid AND agent_name = $2',
      [actor.organizationId, environmentName],
    );
    expect(named).toEqual([]);
    expect(await countAgents()).toBe(agentsBefore);
  });

  const listed = await test.step('ui: the agent\'s Environments tab lists exactly the new environment', async () => {
    let resolveBody!: (body: EnvironmentsPage) => void;
    let rejectBody!: (error: unknown) => void;
    const bodyPromise = new Promise<EnvironmentsPage>((resolve, reject) => {
      resolveBody = resolve;
      rejectBody = reject;
    });
    const environmentsRoute = (url: URL) => url.pathname === ENVIRONMENTS &&
      url.searchParams.get('agent_definition_id') === seed.agentDefinitionId;
    const captureEnvironments = async (route: Route): Promise<void> => {
      const request = route.request();
      if (request.method() !== 'GET' || !environmentsRoute(new URL(request.url()))) {
        await route.continue();
        return;
      }

      let response: APIResponse | undefined;
      let fulfilled = false;
      try {
        response = await fetchRoute(route);
        expect(response.status()).toBe(200);
        const body = await response.json() as EnvironmentsPage;
        await route.fulfill({ response });
        fulfilled = true;
        resolveBody(body);
      } catch (error) {
        rejectBody(error);
        if (!fulfilled) await route.abort().catch(() => undefined);
      }
    };
    let responseTimeout: ReturnType<typeof setTimeout> | undefined;
    const onPageCrash = () => rejectBody(new Error('Page crashed while waiting for the environments response'));
    const onPageClose = () => rejectBody(new Error('Page closed while waiting for the environments response'));
    let body: EnvironmentsPage;
    try {
      responseTimeout = setTimeout(
        () => rejectBody(new Error('Timed out waiting for the environments response')), UI_READY,
      );
      page.on('crash', onPageCrash);
      page.on('close', onPageClose);
      await page.route(environmentsRoute, captureEnvironments);
      [, body] = await Promise.all([
        page.goto(TAB(seed.agentDefinitionId), { waitUntil: 'domcontentloaded' }),
        bodyPromise,
      ]);
    } finally {
      if (responseTimeout !== undefined) clearTimeout(responseTimeout);
      page.off('crash', onPageCrash);
      page.off('close', onPageClose);
      await page.unroute(environmentsRoute, captureEnvironments).catch(() => undefined);
    }
    await testInfo.attach('tab-list-response', { contentType: 'application/json', body: JSON.stringify(body, null, 2) });

    const rows = page.locator(`[data-testid^="${ROW_PREFIX}"]`);
    await expect(rows).toHaveCount(1, { timeout: UI_READY });
    await expect(rows).toHaveAttribute('data-testid', `${ROW_PREFIX}${jobId}`);
    await expect(page.getByRole('tab', { name: 'Environments 1', exact: true })).toBeVisible({ timeout: UI_READY });
    return body;
  }, { timeout: UI_READY * 3 });

  await test.step('api: the list and the agent\'s count agree on the one environment', async () => {
    const replay = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, {
      agent_definition_id: seed.agentDefinitionId, page: 1, limit: 100,
    });
    const agent = await actor.api.get<AgentDetail>(AGENT(seed.agentDefinitionId));
    await testInfo.attach('api-replay', { contentType: 'application/json', body: JSON.stringify({ replay, agent }, null, 2) });
    for (const body of [listed, replay]) {
      expect(body.count).toBe(1);
      expect(body.results.map(row => row.id)).toEqual([jobId]);
    }
    expect(agent.id).toBe(seed.agentDefinitionId);
    expect(agent.environment_count).toBe(1);
  });
});
