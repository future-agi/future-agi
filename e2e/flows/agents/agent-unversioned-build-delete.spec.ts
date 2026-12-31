import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedUnversionedAgentBuild } from '../../lib/agent-build-seed';

const UI_READY = 60_000;
// frontend/src/utils/axios.js endpoints.agentDefinitions.list and .delete: the Agents table reads this list
// (frontend/src/api/agents/connectedAgents.js) and bulk-deletes through DELETE on the same path with {agent_ids}.
const AGENT_LIST = '/simulate/agent-definitions/';
// The agent's Environments tab lists this endpoint filtered by agent_definition_id (AGENT-E2E-005).
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx row test id.
const ROW_PREFIX = 'testing-';
// deleteResultMessage in frontend/src/sections/agent-playground/connected/connectedAgentLabels.js.
const DELETED = '1 agent deleted.';

interface AgentRow {
  id: string;
  agent_name: string;
  environment_count: number;
  environments: { id: string; name: string }[];
  tested_by_environment: boolean;
}
interface AgentList { results: AgentRow[] }
interface EnvironmentsPage { count: number; results: { id: string }[] }
// futureagi/simulate/views/agent_definition.py bulk delete: AgentDefinitionBulkDeleteResponseSerializer.
interface BulkDelete { agents_updated: number; skipped_agent_ids: string[] }
interface JobRow {
  id: string;
  run_test_id: string | null;
  agent_version_id: string | null;
  organization_id: string;
  workspace_id: string | null;
  named_agent: string | null;
}

test('AGENT-E2E-029: an agent whose only build failed before it got a version counts that build and can be deleted', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-029',
    area: 'agents',
    userGoal: 'A developer whose agent\'s only environment build failed before it got a version sees that build counted on the Agents page, the same as on its Environments tab, and can still delete the agent',
    steps: [
      'seed an agent whose only build failed with no test and no version, plus a build in another organization naming the same agent',
      'sign in through the sign-in page',
      'open Agents from the sidebar and search for the agent',
      'see the build named in the row\'s Used in cell',
      'open the agent and its Environments tab, which lists the same one build',
      'go back to Agents, tick the row, and delete it',
    ],
    backendChecks: [
      'the seeded build has no test and no version and names the agent only in its metadata; the foreign build is in another organization (storage lane, Postgres)',
      'the agent list row counts exactly the seeded build, shows it as its environment, and reports tested_by_environment false; the Environments list for the agent returns the same one build (API lane, the endpoints the pages call)',
      'the Agents row names the build and the Environments tab lists exactly that build (UI lane)',
      'the bulk delete answers 200 with one agent deleted and none skipped, and the definition is soft-deleted (API and storage lanes)',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seed through docker (cp and exec, up to 60 s) + sign-in + six browser waits, each up to UI_READY.
  test.setTimeout(7 * UI_READY + 60_000);
  const seed = seedUnversionedAgentBuild({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
  await testInfo.attach('seeded-ids', {
    contentType: 'application/json',
    body: JSON.stringify({ ...seed, organizationId: actor.organizationId, workspaceId: actor.workspaceId }, null, 2),
  });

  await test.step('storage: the build has no test and no version; the foreign one is in another organization', async () => {
    const rows = await probe.pg<JobRow>(
      `SELECT id::text, run_test_id::text, agent_version_id::text, organization_id::text, workspace_id::text,
              payload->'metadata'->>'agent_definition_id' AS named_agent
         FROM simulate_hosted_harness_job WHERE id = ANY($1::uuid[])`,
      [[seed.buildId, seed.foreignBuildId]],
    );
    await testInfo.attach('seeded-jobs', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
    const byId = new Map(rows.map(row => [row.id, row]));
    expect(byId.get(seed.buildId)).toEqual({
      id: seed.buildId, run_test_id: null, agent_version_id: null, organization_id: actor.organizationId,
      workspace_id: actor.workspaceId, named_agent: seed.agentDefinitionId,
    });
    expect(byId.get(seed.foreignBuildId)).toEqual({
      id: seed.foreignBuildId, run_test_id: null, agent_version_id: null, organization_id: seed.foreignOrganizationId,
      workspace_id: null, named_agent: seed.agentDefinitionId,
    });
  });

  await test.step('api: the agent list counts the build the Environments list returns, and nothing tests the agent', async () => {
    const list = await actor.api.get<AgentList>(AGENT_LIST, { search: seed.agentName, limit: 25 });
    const tab = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, {
      agent_definition_id: seed.agentDefinitionId, page: 1, limit: 100,
    });
    await testInfo.attach('api-before-delete', { contentType: 'application/json', body: JSON.stringify({ list, tab }, null, 2) });
    const row = list.results.find(r => r.id === seed.agentDefinitionId);
    expect(row).toBeDefined();
    expect(tab.results.map(r => r.id)).toEqual([seed.buildId]);
    expect(row!.environment_count).toBe(tab.count);
    expect(row!.environments.map(env => env.id)).toEqual([seed.buildId]);
    expect(row!.tested_by_environment).toBe(false);
  });

  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  const agentsRow = () => page.getByRole('row').filter({ hasText: seed.agentName });

  await test.step('ui: the Agents row names the build as its environment', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(seed.agentName);
    await expect(agentsRow()).toHaveCount(1, { timeout: UI_READY });
    await expect(agentsRow().getByText(seed.buildName, { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: 2 * UI_READY });

  await test.step('ui: the agent\'s Environments tab lists exactly that build', async () => {
    await agentsRow().getByText(seed.agentName, { exact: true }).click();
    await page.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
    const rows = page.locator(`[data-testid^="${ROW_PREFIX}"]`);
    await expect(rows).toHaveCount(1, { timeout: UI_READY });
    await expect(page.getByTestId(`${ROW_PREFIX}${seed.buildId}`)).toBeVisible({ timeout: UI_READY });
  }, { timeout: 2 * UI_READY });

  await test.step('ui: Delete is offered and deletes the agent', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    const search = page.getByPlaceholder(SEARCH_PLACEHOLDER);
    // The list keeps prior rows while its debounced search changes.  Pass through a
    // unique empty result so the row selection starts after that query has settled.
    await search.fill(`${seed.agentName}-no-match`);
    await expect(page.getByText('No agents match your search or filters', { exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await search.fill(seed.agentName);
    await expect(agentsRow()).toHaveCount(1, { timeout: UI_READY });
    await expect(agentsRow().getByText(seed.buildName, { exact: true })).toBeVisible({ timeout: UI_READY });
    await agentsRow().getByRole('checkbox').check();
    // A blocked Delete carries its reason in the name ("Delete: ..."), so the exact name is only the offered one.
    const offered = page.getByRole('button', { name: 'Delete', exact: true });
    await expect(offered).toBeEnabled({ timeout: UI_READY });
    await offered.click();
    const dialog = page.getByRole('dialog').filter({ hasText: `Delete ${seed.agentName}?` });
    const deleted = page.waitForResponse(
      r => new URL(r.url()).pathname === AGENT_LIST && r.request().method() === 'DELETE',
      { timeout: UI_READY },
    );
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
    const response = await deleted;
    const body = await response.json() as BulkDelete;
    await testInfo.attach('bulk-delete-response', { contentType: 'application/json', body: JSON.stringify(body, null, 2) });
    expect(response.status()).toBe(200);
    expect(body.agents_updated).toBe(1);
    expect(body.skipped_agent_ids).toEqual([]);
    await expect(page.getByText(DELETED, { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: 3 * UI_READY });

  await test.step('storage: the agent is soft-deleted', async () => {
    const rows = await probe.pg<{ deleted: boolean }>(
      'SELECT deleted FROM simulate_agent_definition WHERE id = $1::uuid',
      [seed.agentDefinitionId],
    );
    expect(rows).toEqual([{ deleted: true }]);
  });
});
