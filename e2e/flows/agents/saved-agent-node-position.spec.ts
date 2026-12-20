import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/agent_playground/urls.py and e2e/flows/agents/node-editor-accessibility.spec.ts.
const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';
// e2e/README.md: first-paint budget, not a model or CDC wait.
const UI_READY = 60_000;
const INITIAL_POSITION = { x: 240, y: 120 };

interface NodePosition {
  x: number;
  y: number;
}

interface GraphNode {
  id: string;
  name: string;
  position: NodePosition;
}

interface GraphVersion {
  id: string;
  version_number: number;
  status: string;
  nodes: GraphNode[];
}

interface GraphDetailResponse {
  result: {
    id: string;
    name: string;
    active_version: GraphVersion;
  };
}

interface VersionResponse {
  result: GraphVersion;
}

interface NodeTemplatesResponse {
  result: {
    node_templates: Array<{ id: string; name: string }>;
  };
}

test('AGENT-E2E-023: moving a node on a saved Agent Playground agent keeps its position', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-023',
    area: 'agents',
    userGoal:
      'A developer drags a node on a saved Agent Playground agent; the agent promotes to a draft with the moved position, keeps the position after reload, and persists subsequent drags on the draft',
    steps: [
      'seed a graph with one uniquely named prompt node and promote v1 to an active saved version through the public API',
      'open the saved agent in Agent Builder and drag the node to a new canvas position',
      'wait for automatic draft creation carrying the moved node position',
      'reload Agent Builder and confirm the draft node renders at its moved position',
      'drag the node a second time on the draft and wait for the position PATCH to persist',
    ],
    backendChecks: [
      'dropping the node on the saved agent posts a new draft version (v2) with the moved position while v1 remains active at its original position',
      'GET /agent-playground/graphs/<id>/ and Postgres agent_playground_graph_version / agent_playground_node record the moved position on v2',
      'dragging again on the draft patches the existing draft node in place without creating v3',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 5 * UI_READY + 60s API/storage headroom.
  test.setTimeout(5 * UI_READY + 60_000);
  page.setDefaultTimeout(UI_READY);

  const name = `e2e-agent-drag-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const graph = (await actor.api.post<GraphDetailResponse>(GRAPHS, { name })).result;
  const savedVersionId = graph.active_version.id;
  expect(graph.active_version.status).toBe('draft');

  // futureagi/agent_playground/management/commands/seed_node_templates.py ships llm_prompt.
  const templates = await actor.api.get<NodeTemplatesResponse>(TEMPLATES);
  const template = templates.result.node_templates.find((item) => item.name === 'llm_prompt');
  expect(template).toBeDefined();

  const nodeId = randomUUID();
  const nodeName = `${name}-node`;
  const versionsPath = `${GRAPHS}${graph.id}/versions/`;
  const savedVersionPath = `${versionsPath}${savedVersionId}/`;

  await actor.api.post(`${savedVersionPath}nodes/`, {
    id: nodeId,
    type: 'atomic',
    name: nodeName,
    node_template_id: template!.id,
    position: INITIAL_POSITION,
  });

  // Promote v1 to an active (saved) version via VersionMetadataUpdateSerializer.
  const promoted = (
    await actor.api.patch<VersionResponse>(savedVersionPath, {
      status: 'active',
      commit_message: 'Initial saved version',
    })
  ).result;
  expect(promoted.status).toBe('active');
  expect(promoted.version_number).toBe(1);

  await testInfo.attach('seeded-saved-agent', {
    contentType: 'application/json',
    body: JSON.stringify({
      graphId: graph.id,
      savedVersionId,
      nodeId,
      nodeName,
      initialPosition: INITIAL_POSITION,
    }),
  });

  // frontend/src/routes/sections/dashboard.jsx: AgentPlayground > AgentBuilder.
  const builderRoute = `/dashboard/agents/playground/${graph.id}/build`;
  const savedCanvasNode = page.locator(`.react-flow__node[data-id="${nodeId}"]`);

  await test.step('open the saved agent in Agent Builder', async () => {
    await page.goto(builderRoute, { waitUntil: 'domcontentloaded' });
    await expect(savedCanvasNode).toBeVisible({ timeout: UI_READY });
    await expect(savedCanvasNode).toContainText(nodeName, { timeout: UI_READY });
  }, { timeout: UI_READY });

  let draftVersionId = '';
  let draftNodeId = '';
  let movedPosition: NodePosition = { x: 0, y: 0 };

  await test.step('drag the node on the saved agent and promote to a draft with the new position', async () => {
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
    expect(created.version_number).toBe(2);

    const movedNode = created.nodes.find((n) => n.name === nodeName);
    expect(movedNode).toBeDefined();
    draftVersionId = created.id;
    draftNodeId = movedNode!.id;
    movedPosition = movedNode!.position;

    expect(
      Math.hypot(
        movedPosition.x - INITIAL_POSITION.x,
        movedPosition.y - INITIAL_POSITION.y,
      ),
    ).toBeGreaterThan(20);
  }, { timeout: UI_READY });

  await testInfo.attach('draft-after-drag', {
    contentType: 'application/json',
    body: JSON.stringify({ draftVersionId, draftNodeId, movedPosition }),
  });

  await test.step('verify API and Postgres retain the moved position on v2 and original position on v1', async () => {
    const detail = (await actor.api.get<GraphDetailResponse>(`${GRAPHS}${graph.id}/`)).result;
    expect(detail.active_version.id).toBe(draftVersionId);
    expect(detail.active_version.status).toBe('draft');
    expect(detail.active_version.nodes).toHaveLength(1);
    expect(detail.active_version.nodes[0]).toMatchObject({
      id: draftNodeId,
      name: nodeName,
      position: movedPosition,
    });

    const originalVersion = (await actor.api.get<VersionResponse>(savedVersionPath)).result;
    expect(originalVersion.status).toBe('active');
    expect(originalVersion.nodes).toHaveLength(1);
    expect(originalVersion.nodes[0]).toMatchObject({
      id: nodeId,
      name: nodeName,
      position: INITIAL_POSITION,
    });

    const pgVersions = await probe.pg<{
      id: string;
      status: string;
      version_number: number;
    }>(
      'SELECT id::text AS id, status, version_number FROM agent_playground_graph_version WHERE graph_id = $1 AND deleted = false ORDER BY version_number',
      [graph.id],
    );
    expect(pgVersions).toEqual([
      { id: savedVersionId, status: 'active', version_number: 1 },
      { id: draftVersionId, status: 'draft', version_number: 2 },
    ]);

    const pgNodes = await probe.pg<{
      id: string;
      name: string;
      position: NodePosition;
    }>(
      'SELECT id::text AS id, name, position FROM agent_playground_node WHERE graph_version_id = $1 AND deleted = false',
      [draftVersionId],
    );
    expect(pgNodes).toEqual([
      { id: draftNodeId, name: nodeName, position: movedPosition },
    ]);
  });

  const draftCanvasNode = page.locator(`.react-flow__node[data-id="${draftNodeId}"]`);

  await test.step('reload Agent Builder and confirm the moved draft node persists at its moved coordinates', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(draftCanvasNode).toBeVisible({ timeout: UI_READY });
    await expect(draftCanvasNode).toContainText(nodeName, { timeout: UI_READY });

    // React Flow positions nodes via inline transform: translate(Xpx, Ypx) in flow coordinates.
    let renderedPosition: NodePosition | null = null;
    await expect
      .poll(
        async () => {
          const transform = await draftCanvasNode.evaluate(
            (el) => (el as HTMLElement).style.transform,
          );
          const match = /translate(?:3d)?\(\s*(-?\d+(?:\.\d+)?)px,\s*(-?\d+(?:\.\d+)?)px/.exec(
            transform,
          );
          if (!match) return null;
          renderedPosition = { x: Number(match[1]), y: Number(match[2]) };
          return (
            Math.abs(renderedPosition.x - movedPosition.x) <= 2 &&
            Math.abs(renderedPosition.y - movedPosition.y) <= 2
          );
        },
        { timeout: UI_READY },
      )
      .toBe(true);

    expect(renderedPosition).not.toBeNull();
    expect(
      Math.hypot(
        renderedPosition!.x - INITIAL_POSITION.x,
        renderedPosition!.y - INITIAL_POSITION.y,
      ),
    ).toBeGreaterThan(20);
  }, { timeout: UI_READY });

  await test.step('drag the node again on the draft and verify direct PATCH persistence', async () => {
    const box = await draftCanvasNode.boundingBox();
    expect(box).not.toBeNull();
    const startX = box!.x + box!.width / 2;
    const startY = box!.y + box!.height / 2;
    const draftNodePath = `${versionsPath}${draftVersionId}/nodes/${draftNodeId}/`;

    const [patchResponse] = await Promise.all([
      page.waitForResponse(
        (res) =>
          new URL(res.url()).pathname === draftNodePath &&
          res.request().method() === 'PATCH',
        { timeout: UI_READY },
      ),
      (async () => {
        await page.mouse.move(startX, startY);
        await page.mouse.down();
        await page.mouse.move(startX + 90, startY + 50, { steps: 10 });
        await page.mouse.up();
      })(),
    ]);

    expect(patchResponse.ok()).toBe(true);

    const afterSecondDrag = (
      await actor.api.get<GraphDetailResponse>(`${GRAPHS}${graph.id}/`)
    ).result;
    expect(afterSecondDrag.active_version.id).toBe(draftVersionId);
    expect(afterSecondDrag.active_version.version_number).toBe(2);
    expect(afterSecondDrag.active_version.nodes).toHaveLength(1);
    const secondPosition = afterSecondDrag.active_version.nodes[0].position;
    expect(
      Math.hypot(
        secondPosition.x - movedPosition.x,
        secondPosition.y - movedPosition.y,
      ),
    ).toBeGreaterThan(20);
  }, { timeout: UI_READY });
});
