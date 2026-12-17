import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedAgentListOrder } from '../../lib/simulate-seed';

const UI_READY = 60_000;
// frontend/src/utils/axios.js endpoints.agentDefinitions.list: the Connected agents table reads this list
// (frontend/src/api/agents/connectedAgents.js, with `search` and `limit`).
const AGENT_LIST = '/simulate/agent-definitions/';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// futureagi/simulate/views/agent_version.py CreateAgentVersionView: POST /simulate/agent-definitions/{id}/versions/create/
// takes {commit_message} and answers 201 (shape from futureagi/simulate/tests/test_agent_version_api.py). It refuses an
// agent connected on the Agents page (409 use_agents_page) and one an environment owns (409 managed_by_environment), so
// the seed makes plain agents.
const newVersionPath = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/create/`;

interface AgentRow { id: string; agent_name: string }
interface AgentList { results: AgentRow[] }

test('AGENT-E2E-022: an agent that gets a new version lists above agents created after it on Connected agents', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-022',
    area: 'agents',
    userGoal: 'A developer who saves a new version of an agent that is not connected on the Agents page sees it at the top of Connected agents, not buried behind agents created after it',
    steps: [
      'seed two agents with one version each, the older created first',
      'save a new version of the older agent through the Agents API, as the Agents page does',
      'sign in through the sign-in page',
      'open Agents from the sidebar, which lands on Connected agents',
      'search for the two seeded names',
      'see the older agent listed before the newer one',
    ],
    backendChecks: [
      'both seeded definitions are in the actor org; the older was created first and, after the new version, has the later updated_at (storage lane, Postgres)',
      'the Connected agents table shows the older agent before the newer one (UI lane)',
      'GET /simulate/agent-definitions/ returns the older definition before the newer one (API lane, the endpoint the table calls)',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seed through docker (cp and exec, up to 60 s) + sign-in UI_READY + sidebar and search UI_READY + the table's UI_READY.
  test.setTimeout(3 * UI_READY + 60_000);
  const seed = seedAgentListOrder({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
  await testInfo.attach('seeded-agents', {
    contentType: 'application/json',
    body: JSON.stringify({ ...seed, organizationId: actor.organizationId }),
  });

  await test.step('save a new version of the older agent', async () => {
    const reused = await actor.api.request('post', newVersionPath(seed.olderId), {
      data: { commit_message: `e2e reuse ${seed.token}` },
    });
    expect(reused.status, JSON.stringify(reused.body)).toBe(201);
  });

  // Storage lane: the order the list should show is the updated_at order, not the creation order.
  await test.step('the older agent was created first and updated last', async () => {
    const rows = await probe.pg<{ id: string; organization_id: string; created_at: Date; updated_at: Date }>(
      'SELECT id, organization_id, created_at, updated_at FROM simulate_agent_definition WHERE id = ANY($1::uuid[])',
      [[seed.olderId, seed.newerId]],
    );
    const older = rows.find((r) => r.id === seed.olderId)!;
    const newer = rows.find((r) => r.id === seed.newerId)!;
    expect(rows).toHaveLength(2);
    expect(older.organization_id).toBe(actor.organizationId);
    expect(newer.organization_id).toBe(actor.organizationId);
    expect(older.created_at.getTime()).toBeLessThan(newer.created_at.getTime());
    expect(older.updated_at.getTime()).toBeGreaterThan(newer.updated_at.getTime());
  });

  // UI lane. Both names end in the per-seed token, which narrows the table to this flow's two rows; the actor is
  // shared, so the order is read from both minted names, never from "the first row".
  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('the table lists the older agent first', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(seed.token);
    const names = page.getByText(new RegExp(`^e2e-agent-order-(older|newer)-${seed.token}$`));
    await expect(names).toHaveText([seed.olderName, seed.newerName], { timeout: UI_READY });
  }, { timeout: UI_READY });

  // API lane: the same list endpoint the table calls.
  await test.step('the list endpoint returns the same order', async () => {
    const list = await actor.api.get<AgentList>(AGENT_LIST, { search: seed.token, limit: 25 });
    expect(list.results.map((a) => a.agent_name)).toEqual([seed.olderName, seed.newerName]);
  });
});
