import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';
const UI_READY = 60_000;

type Graph = {
  result: {
    id: string;
    name: string;
    active_version: {
      id: string;
      status: string;
      nodes: Array<{ id: string; name: string; config?: Record<string, unknown> }>;
    };
  };
};

test('AGENT-E2E-027: prompt node drawer opens Test this node panel without mutating saved node', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-027',
    area: 'agents',
    userGoal: 'Open the collapsible Test this node panel inside a prompt node drawer and run a test check without modifying the saved node.',
    steps: [
      'seed a draft agent graph and an llm_prompt node through the public API',
      'open the Agent Playground builder and click the seeded prompt node to open its drawer',
      'expand the Test this node panel and verify the Run test control is available',
      'trigger the node test endpoint and confirm the saved node remains unchanged',
    ],
    backendChecks: [
      'POST /agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/test/ responds without a 500 error',
      'GET /agent-playground/graphs/{id}/ retains the exact seeded node and draft version without side effects',
    ],
  }),
}, async ({ browser, scopeActors }, testInfo) => {
  test.setTimeout(300_000);
  const { ownerA } = scopeActors;
  const name = `e2e-test-node-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const graph = (await ownerA.api.post<Graph>(GRAPHS, { name })).result;
  const versionId = graph.active_version.id;
  expect(graph.active_version.status).toBe('draft');

  const templates = await ownerA.api.get<{
    result: { node_templates: Array<{ id: string; name: string }> };
  }>(TEMPLATES);
  const template = templates.result.node_templates.find((item) => item.name === 'llm_prompt');
  expect(template).toBeDefined();

  const nodeId = randomUUID();
  const nodeName = `e2e_test_node_${testInfo.workerIndex}_${Date.now().toString(36)}_prompt`;
  const versionPath = `${GRAPHS}${graph.id}/versions/${versionId}/`;
  const testPath = `${versionPath}nodes/${nodeId}/test/`;
  await ownerA.api.post(`${versionPath}nodes/`, {
    id: nodeId,
    type: 'atomic',
    name: nodeName,
    node_template_id: template!.id,
    position: { x: 300, y: 120 },
    prompt_template: {
      model: 'gpt-4o-mini',
      messages: [
        {
          id: 'msg-0',
          role: 'user',
          content: [{ type: 'text', text: 'Say hello in one word.' }],
        },
      ],
    },
  });

  const route = `/dashboard/agents/playground/${graph.id}/build`;
  const ownerContext = await scopeActors.openContext(browser, ownerA);
  const page = await ownerContext.newPage();
  page.setDefaultTimeout(UI_READY);

  await test.step('open prompt node drawer and expand Test this node panel', async () => {
    await page.goto(route);
    const canvasNode = page.locator(`.react-flow__node[data-id="${nodeId}"]`);
    await expect(canvasNode).toBeVisible({ timeout: UI_READY });
    await canvasNode.getByText(nodeName, { exact: true }).click();

    const toggleButton = page.getByRole('button', { name: 'Test this node', exact: true });
    await expect(toggleButton).toBeVisible({ timeout: UI_READY });
    await toggleButton.click();

    const runButton = page.getByRole('button', { name: 'Run test', exact: true });
    await expect(runButton).toBeVisible({ timeout: UI_READY });

    const [response] = await Promise.all([
      page.waitForResponse(
        (r) => new URL(r.url()).pathname === testPath && r.request().method() === 'POST',
        { timeout: UI_READY },
      ),
      runButton.click(),
    ]);
    expect(response.status()).toBeLessThan(500);
  }, { timeout: UI_READY });

  await test.step('verify saved node and draft version are unchanged after test run', async () => {
    const after = (await ownerA.api.get<Graph>(`${GRAPHS}${graph.id}/`)).result;
    expect(after.active_version.id).toBe(versionId);
    expect(after.active_version.status).toBe('draft');
    expect(after.active_version.nodes.map((node) => ({ id: node.id, name: node.name }))).toEqual([
      { id: nodeId, name: nodeName },
    ]);
  });
});
