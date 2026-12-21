import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { ApiError } from '../../lib/api-client';
import { flowAnnotation } from '../../lib/flow-meta';

const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';

interface GraphDetailResponse {
  result: {
    id: string;
    active_version: {
      id: string;
      status: string;
      nodes: Array<{ id: string; name: string }>;
    };
  };
}

interface NodeTemplatesResponse {
  result: { node_templates: Array<{ id: string; name: string }> };
}

test('AGENT-E2E-028: code node test-run endpoint rejects non-code nodes without mutating the draft graph', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-028',
    area: 'agents',
    userGoal: 'Verify the code execution node test-run endpoint is wired, rejects non-code nodes with a 400 error, and leaves the saved draft graph unchanged.',
    steps: [
      'create a draft agent graph and seed an llm_prompt node via the public API',
      'POST to /agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/test-run/ for the non-code node',
      'confirm the endpoint returns HTTP 400 and does not mutate the draft version or node',
    ],
    backendChecks: [
      'POST /agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/test-run/ returns HTTP 400 for non-code nodes',
      'GET /agent-playground/graphs/{id}/ preserves the seeded draft version and node list unchanged',
    ],
  }),
}, async ({ actor }, testInfo) => {
  const name = `e2e-code-node-test-run-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const graph = (await actor.api.post<GraphDetailResponse>(GRAPHS, { name })).result;
  const versionId = graph.active_version.id;
  expect(graph.active_version.status).toBe('draft');

  const templates = await actor.api.get<NodeTemplatesResponse>(TEMPLATES);
  const promptTemplate = templates.result.node_templates.find((item) => item.name === 'llm_prompt');
  expect(promptTemplate).toBeDefined();

  const nodeId = randomUUID();
  const nodeName = `e2e_non_code_${testInfo.workerIndex}_${Date.now().toString(36)}`;
  const versionPath = `${GRAPHS}${graph.id}/versions/${versionId}/`;
  await actor.api.post(`${versionPath}nodes/`, {
    id: nodeId,
    type: 'atomic',
    name: nodeName,
    node_template_id: promptTemplate!.id,
    position: { x: 240, y: 120 },
  });

  await test.step('POST test-run on a non-code node returns HTTP 400', async () => {
    let caught: ApiError | null = null;
    try {
      await actor.api.post(`${versionPath}nodes/${nodeId}/test-run/`, { inputs: {} });
    } catch (err) {
      if (err instanceof ApiError) {
        caught = err;
      } else {
        throw err;
      }
    }
    expect(caught).not.toBeNull();
    expect(caught!.status).toBe(400);
  });

  await test.step('draft graph and seeded node remain unchanged', async () => {
    const after = (await actor.api.get<GraphDetailResponse>(`${GRAPHS}${graph.id}/`)).result;
    expect(after.active_version.id).toBe(versionId);
    expect(after.active_version.status).toBe('draft');
    expect(after.active_version.nodes.map((n) => ({ id: n.id, name: n.name }))).toEqual([
      { id: nodeId, name: nodeName },
    ]);
  });
});
