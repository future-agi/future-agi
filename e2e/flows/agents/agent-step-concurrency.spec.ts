import { randomUUID } from 'node:crypto';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/agent_playground/urls.py and e2e/flows/agents/saved-agent-node-position.spec.ts.
const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';
// e2e/README.md: first-paint budget, not a model or CDC wait.
const UI_READY = 60_000;
// futureagi/tfc/temporal/agent_playground/types.py DEFAULT_MAX_CONCURRENT_NODES.
const DEFAULT_CONCURRENCY = 10;
const NEW_CONCURRENCY = 3;
// frontend/src/sections/agent-playground/utils/constants.js MAX_CONCURRENT_NODES_ERROR.
const INVALID_MESSAGE = 'Step concurrency must be an integer greater than zero.';

interface GraphDetailResponse {
  result: {
    id: string;
    name: string;
    max_concurrent_nodes: number;
    active_version: { id: string; status: string };
  };
}

interface NodeTemplatesResponse {
  result: {
    node_templates: Array<{ id: string; name: string }>;
  };
}

test('AGENT-E2E-025: a developer sets how many steps of an agent run at once and it persists', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-025',
    area: 'agents',
    userGoal:
      'A developer changes the Concurrent steps value next to Run in Agent Builder; the new value is saved on the agent, survives a reload, and a zero is refused without changing the saved value',
    steps: [
      'seed an agent with one prompt node through the public API',
      'sign in through the sign-in page',
      'open Agents from the sidebar, then the Agent Playground tab, and click the seeded agent',
      'see Concurrent steps at the default of 10 in Agent Builder',
      'set Concurrent steps to 3 and confirm it with Enter',
      'reload Agent Builder and see Concurrent steps still at 3',
      'enter 0 and confirm it with Enter',
    ],
    backendChecks: [
      'a new agent reports max_concurrent_nodes 10 from GET /agent-playground/graphs/<id>/',
      'confirming 3 sends PATCH /agent-playground/graphs/<id>/ and it answers 200 with max_concurrent_nodes 3',
      'GET /agent-playground/graphs/<id>/ and Postgres agent_playground_graph.max_concurrent_nodes record 3',
      'entering 0 shows the allowed-values message, sends no PATCH, and Postgres still records 3',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in + open + 3 steps, each UI_READY, plus 60s API/storage headroom.
  test.setTimeout(5 * UI_READY + 60_000);
  page.setDefaultTimeout(UI_READY);

  const name = `e2e-agent-concurrency-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = (await actor.api.post<GraphDetailResponse>(GRAPHS, { name })).result;
  const graphPath = `${GRAPHS}${created.id}/`;

  // futureagi/agent_playground/management/commands/seed_node_templates.py ships llm_prompt.
  const templates = await actor.api.get<NodeTemplatesResponse>(TEMPLATES);
  const template = templates.result.node_templates.find((item) => item.name === 'llm_prompt');
  expect(template).toBeDefined();

  // BuilderActions.jsx shows the control only when the agent has nodes.
  const nodeId = randomUUID();
  await actor.api.post(`${graphPath}versions/${created.active_version.id}/nodes/`, {
    id: nodeId,
    type: 'atomic',
    name: `${name}-node`,
    node_template_id: template!.id,
    position: { x: 240, y: 120 },
  });

  const seeded = (await actor.api.get<GraphDetailResponse>(graphPath)).result;
  expect(seeded.max_concurrent_nodes).toBe(DEFAULT_CONCURRENCY);
  await testInfo.attach('seeded-agent', {
    contentType: 'application/json',
    body: JSON.stringify({ graphId: created.id, nodeId }),
  });

  const storedConcurrency = async (): Promise<number> => {
    const rows = await probe.pg<{ max_concurrent_nodes: number }>(
      'SELECT max_concurrent_nodes FROM agent_playground_graph WHERE id = $1',
      [created.id],
    );
    expect(rows).toHaveLength(1);
    return rows[0].max_concurrent_nodes;
  };

  // StepConcurrencyControl.jsx: the input's aria-label.
  const control = page.getByLabel('Concurrent steps');

  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('open the agent from the Agent Playground list and see the default step concurrency', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    // frontend/src/sections/agent-playground/AgentsLanding.jsx: the Agent Playground tab.
    await page.getByRole('tab', { name: 'Agent Playground', exact: true }).click();
    // AgentListView.jsx: the name cell's test id; the list is newest first (GraphViewSet.get_queryset).
    await page.getByTestId('agent-name-link').filter({ hasText: name }).click();
    // AgentListView.jsx handleRowClick opens /dashboard/agents/playground/<id>/build.
    await expect(page).toHaveURL(new RegExp(`/dashboard/agents/playground/${created.id}/build`), { timeout: UI_READY });
    await expect(page.locator(`.react-flow__node[data-id="${nodeId}"]`)).toBeVisible({ timeout: UI_READY });
    await expect(control).toBeEnabled({ timeout: UI_READY });
    await expect(control).toHaveValue(String(DEFAULT_CONCURRENCY));
  }, { timeout: UI_READY });

  await test.step('set step concurrency to 3 and see it saved', async () => {
    const [patchResponse] = await Promise.all([
      page.waitForResponse(
        (res) =>
          new URL(res.url()).pathname.endsWith(graphPath) &&
          res.request().method() === 'PATCH',
        { timeout: UI_READY },
      ),
      (async () => {
        await control.fill(String(NEW_CONCURRENCY));
        await control.press('Enter');
      })(),
    ]);

    expect(patchResponse.status()).toBe(200);
    expect(patchResponse.request().postDataJSON()).toEqual({ max_concurrent_nodes: NEW_CONCURRENCY });
    const patched = (await patchResponse.json()) as GraphDetailResponse;
    expect(patched.result.max_concurrent_nodes).toBe(NEW_CONCURRENCY);

    const detail = (await actor.api.get<GraphDetailResponse>(graphPath)).result;
    expect(detail.max_concurrent_nodes).toBe(NEW_CONCURRENCY);
    expect(await storedConcurrency()).toBe(NEW_CONCURRENCY);
  }, { timeout: UI_READY });

  await test.step('reload Agent Builder and see the saved value', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(control).toBeEnabled({ timeout: UI_READY });
    await expect(control).toHaveValue(String(NEW_CONCURRENCY));
  }, { timeout: UI_READY });

  await test.step('enter zero and see it refused without a save', async () => {
    const patches: string[] = [];
    page.on('request', (req) => {
      if (req.method() === 'PATCH' && new URL(req.url()).pathname.endsWith(graphPath)) {
        patches.push(req.url());
      }
    });

    await control.fill('0');
    await control.press('Enter');

    await expect(page.getByText(INVALID_MESSAGE)).toBeVisible({ timeout: UI_READY });
    await expect(control).toHaveValue(String(NEW_CONCURRENCY));
    expect(patches).toEqual([]);
    expect(await storedConcurrency()).toBe(NEW_CONCURRENCY);
  }, { timeout: UI_READY });
});
