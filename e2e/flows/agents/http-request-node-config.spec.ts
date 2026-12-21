import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/agent_playground/urls.py and e2e/flows/agents/saved-agent-node-position.spec.ts.
const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';
// e2e/README.md: first-paint budget, not a model or CDC wait.
const UI_READY = 60_000;
const INITIAL_POSITION = { x: 240, y: 120 };

// futureagi/agent_playground/templates/http_request.py: credentials are {{variable}} references only.
const HTTP_CONFIG = {
  method: 'POST',
  url: 'https://api.example.com/users/{{user_id}}',
  headers: { Authorization: '{{auth_header}}', Accept: 'application/json' },
  body: { name: '{{user_name}}' },
  auth: { type: 'none' },
  timeout: 15,
  retries: 0,
};

interface GraphPort {
  display_name: string;
  direction: string;
}

interface GraphNode {
  id: string;
  name: string;
  config: Record<string, unknown>;
  node_template_name?: string | null;
  ports?: GraphPort[];
}

interface GraphVersion {
  id: string;
  version_number: number;
  status: string;
  nodes: GraphNode[];
}

interface GraphDetailResponse {
  result: { id: string; active_version: GraphVersion };
}

interface VersionResponse {
  result: GraphVersion;
}

interface NodeTemplatesResponse {
  result: { node_templates: Array<{ id: string; name: string }> };
}

test('AGENT-E2E-026: an HTTP Request node keeps its config across a saved-agent draft and rejects out-of-range settings', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-026',
    area: 'agents',
    userGoal:
      'A developer adds an HTTP Request node to an agent; its method, URL, headers and body survive saving, a draft created from the saved agent and a reload, and the server refuses settings the form would never allow',
    steps: [
      'seed a graph with one HTTP Request node through the public node API and promote v1 to an active saved version',
      'open the saved agent in Agent Builder and confirm the node shows its method and URL',
      'drag the node so Agent Builder posts a new draft version from the canvas',
      'reload Agent Builder and confirm the draft node still shows its URL',
      'send an out-of-range retries value and a literal credential to the draft node and confirm both are refused',
    ],
    backendChecks: [
      'POST /agent-playground/graphs/<id>/versions/<v1>/nodes/ stores the config and creates one input port per {{variable}} plus the response output port',
      'the draft version Agent Builder posts carries the same HTTP config (no prompt template) and the same input ports',
      'PATCH with retries 100000 or a literal bearer token answers 400 and Postgres agent_playground_node.config is unchanged',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 4 * UI_READY + 60s API/storage headroom.
  test.setTimeout(4 * UI_READY + 60_000);
  page.setDefaultTimeout(UI_READY);

  const name = `e2e-agent-http-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const graph = (await actor.api.post<GraphDetailResponse>(GRAPHS, { name })).result;
  const savedVersionId = graph.active_version.id;

  // futureagi/agent_playground/apps.py seeds every registry template, http_request included.
  const templates = await actor.api.get<NodeTemplatesResponse>(TEMPLATES);
  const template = templates.result.node_templates.find((item) => item.name === 'http_request');
  expect(template).toBeDefined();

  const nodeId = randomUUID();
  const nodeName = `${name}-node`.replace(/-/g, '_');
  const versionsPath = `${GRAPHS}${graph.id}/versions/`;
  const savedVersionPath = `${versionsPath}${savedVersionId}/`;

  await actor.api.post(`${savedVersionPath}nodes/`, {
    id: nodeId,
    type: 'atomic',
    name: nodeName,
    node_template_id: template!.id,
    position: INITIAL_POSITION,
    config: HTTP_CONFIG,
  });

  const expectedInputs = ['auth_header', 'user_id', 'user_name'];
  const inputNames = (node: GraphNode) =>
    (node.ports ?? [])
      .filter((p) => p.direction === 'input')
      .map((p) => p.display_name)
      .sort();

  const seeded = (await actor.api.get<VersionResponse>(savedVersionPath)).result;
  expect(seeded.nodes).toHaveLength(1);
  expect(seeded.nodes[0]).toMatchObject({ id: nodeId, config: HTTP_CONFIG, node_template_name: 'http_request' });
  expect(inputNames(seeded.nodes[0])).toEqual(expectedInputs);

  const promoted = (
    await actor.api.patch<VersionResponse>(savedVersionPath, {
      status: 'active',
      commit_message: 'Initial saved version',
    })
  ).result;
  expect(promoted.status).toBe('active');

  // frontend/src/routes/sections/dashboard.jsx: AgentPlayground > AgentBuilder.
  const builderRoute = `/dashboard/agents/playground/${graph.id}/build`;
  const savedCanvasNode = page.locator(`.react-flow__node[data-id="${nodeId}"]`);

  await test.step('open the saved agent and see the node method and URL', async () => {
    await page.goto(builderRoute, { waitUntil: 'domcontentloaded' });
    await expect(savedCanvasNode).toBeVisible({ timeout: UI_READY });
    await expect(savedCanvasNode).toContainText(nodeName, { timeout: UI_READY });
    await expect(savedCanvasNode).toContainText('POST');
    await expect(savedCanvasNode).toContainText('https://api.example.com');
  }, { timeout: UI_READY });

  let draftVersionId = '';
  let draftNodeId = '';

  await test.step('drag the node so Agent Builder posts a draft carrying the HTTP config', async () => {
    const box = await savedCanvasNode.boundingBox();
    expect(box).not.toBeNull();
    const startX = box!.x + box!.width / 2;
    const startY = box!.y + box!.height / 2;

    // GraphView.jsx onNodeDragStop debounces 500ms, then useSaveDraft.js ensureDraft POSTs a new draft version.
    const [createDraftResponse] = await Promise.all([
      page.waitForResponse(
        (res) =>
          new URL(res.url()).pathname === versionsPath &&
          res.request().method() === 'POST',
        { timeout: UI_READY },
      ),
      (async () => {
        await page.mouse.move(startX, startY);
        await page.mouse.down();
        await page.mouse.move(startX + 140, startY + 80, { steps: 12 });
        await page.mouse.up();
      })(),
    ]);

    expect(createDraftResponse.status()).toBe(201);
    const created = (await createDraftResponse.json() as VersionResponse).result;
    expect(created.status).toBe('draft');
    const draftNode = created.nodes.find((n) => n.name === nodeName);
    expect(draftNode).toBeDefined();
    expect(draftNode!.config).toEqual(HTTP_CONFIG);
    draftVersionId = created.id;
    draftNodeId = draftNode!.id;

    const draft = (await actor.api.get<VersionResponse>(`${versionsPath}${draftVersionId}/`)).result;
    expect(inputNames(draft.nodes[0])).toEqual(expectedInputs);
  }, { timeout: UI_READY });

  await test.step('reload Agent Builder and see the draft node URL', async () => {
    const draftCanvasNode = page.locator(`.react-flow__node[data-id="${draftNodeId}"]`);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(draftCanvasNode).toBeVisible({ timeout: UI_READY });
    await expect(draftCanvasNode).toContainText('https://api.example.com', { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('out-of-range settings and literal credentials are refused', async () => {
    const draftNodePath = `${versionsPath}${draftVersionId}/nodes/${draftNodeId}/`;
    for (const config of [
      { ...HTTP_CONFIG, retries: 100000 },
      { ...HTTP_CONFIG, auth: { type: 'bearer', token: 'literal-token-value' } },
    ]) {
      const error = await actor.api.patch(draftNodePath, { config }).then(
        () => null,
        (e: unknown) => e,
      );
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).status).toBe(400);
    }

    const pgNodes = await probe.pg<{ config: Record<string, unknown> }>(
      'SELECT config FROM agent_playground_node WHERE id = $1 AND deleted = false',
      [draftNodeId],
    );
    expect(pgNodes).toEqual([{ config: HTTP_CONFIG }]);
  });
});
