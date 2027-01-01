import { randomUUID } from 'node:crypto';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/agent_playground/urls.py and e2e/flows/agents/saved-agent-node-position.spec.ts.
const GRAPHS = '/agent-playground/graphs/';
const TEMPLATES = '/agent-playground/node-templates/';
// e2e/README.md: first-paint budget, not a model or CDC wait.
const UI_READY = 60_000;
// frontend/src/sections/agent-playground/components/VersionLoadError.tsx: the panel's title.
const LOAD_ERROR_TITLE = "Couldn't load this version";
// futureagi/tfc/utils/error_codes.py VERSION_NOT_FOUND.
const NOT_FOUND_DETAIL = 'Version not found.';
// frontend/src/sections/agent-playground/hooks/useRecoveryVersion.js: the label when an active version exists.
const OPEN_ACTIVE = 'Open active version';

type Version = { id: string; status: string; version_number: number };
type GraphResponse = { result: { id: string; name: string; active_version: Version } };
type VersionResponse = { result: Version };
type VersionListResponse = { result: { versions: Version[] } };
type TemplatesResponse = { result: { node_templates: Array<{ id: string; name: string }> } };
type VersionRow = { id: string; version_number: number; status: string; deleted: boolean };

test('AGENT-E2E-044: a playground address whose version was deleted says so and opens the active version', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-044',
    area: 'agents',
    userGoal:
      'A developer whose open Agent Playground address names a version that has since been deleted is told the version could not be loaded, and gets back to the working version with one button',
    steps: [
      'seed an agent with an active version 1 and a draft version 2, each with its own node, through the public API',
      'sign in through the sign-in page',
      'open Agents from the sidebar, then the Agent Playground tab, and click the agent, which opens version 2',
      'a teammate deletes the draft version 2 through the API while the page is open',
      'reload the page and read why the version did not load',
      'press Open active version and see version 1 on the canvas',
    ],
    backendChecks: [
      'after the delete, GET /agent-playground/graphs/<id>/versions/<version 2>/ answers 404 to the reloaded page',
      'pressing Open active version reads version 1 and the API answers 200 with its id',
      'Postgres agent_playground_graph_version keeps version 1 active, marks version 2 deleted, and holds no third version',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(6 * UI_READY + 60_000);
  page.setDefaultTimeout(UI_READY);

  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const agentName = `e2e-agent44-${suffix}`;
  const graph = (await actor.api.post<GraphResponse>(GRAPHS, { name: agentName })).result;
  const versionsPath = `${GRAPHS}${graph.id}/versions/`;
  const savedPath = `${versionsPath}${graph.active_version.id}/`;

  // futureagi/agent_playground/management/commands/seed_node_templates.py ships llm_prompt.
  const templates = (await actor.api.get<TemplatesResponse>(TEMPLATES)).result.node_templates;
  const template = templates.find((item) => item.name === 'llm_prompt');
  expect(template).toBeDefined();

  const addNode = async (versionPath: string, name: string): Promise<string> => {
    const id = randomUUID();
    await actor.api.post(`${versionPath}nodes/`, {
      id, type: 'atomic', name, node_template_id: template!.id, position: { x: 240, y: 120 },
    });
    return id;
  };

  const savedNodeId = await addNode(savedPath, `saved-step-${suffix}`);
  // futureagi/agent_playground/serializers/graph_version.py VersionMetadataUpdateSerializer.
  const saved = (await actor.api.patch<VersionResponse>(savedPath, {
    status: 'active', commit_message: 'Saved version',
  })).result;
  expect(saved).toMatchObject({ id: graph.active_version.id, status: 'active', version_number: 1 });

  // futureagi/agent_playground/serializers/graph_version.py VersionCreateSerializer.
  const draft = (await actor.api.post<VersionResponse>(versionsPath, { base_version_id: saved.id })).result;
  expect(draft).toMatchObject({ status: 'draft', version_number: 2 });
  const draftPath = `${versionsPath}${draft.id}/`;
  const draftNodeId = await addNode(draftPath, `draft-step-${suffix}`);

  await testInfo.attach('seeded-agent', {
    contentType: 'application/json',
    body: JSON.stringify({
      graphId: graph.id, agentName, savedVersionId: saved.id, savedNodeId, draftVersionId: draft.id, draftNodeId,
    }),
  });

  const canvasNode = (id: string) => page.locator(`.react-flow__node[data-id="${id}"]`);
  const versionAnswer = (path: string) => page.waitForResponse(
    (res) => res.request().method() === 'GET' && new URL(res.url()).pathname.endsWith(path),
    { timeout: UI_READY },
  );
  const expectOpenVersion = (versionId: string) => expect(page).toHaveURL(
    (url) => url.pathname === `/dashboard/agents/playground/${graph.id}/build`
      && url.searchParams.get('version') === versionId,
    { timeout: UI_READY },
  );
  const loadError = page.getByRole('alert').filter({ hasText: LOAD_ERROR_TITLE });

  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('open the agent from the Agent Playground list on its draft', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    await page.getByRole('tab', { name: 'Agent Playground', exact: true }).click();
    await page.getByTestId('agent-name-link').filter({ hasText: agentName }).click();
    await expectOpenVersion(draft.id);
    await expect(canvasNode(draftNodeId)).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText('Version 2', { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('meanwhile a teammate deletes that draft through the API', async () => {
    await actor.api.delete(draftPath);
    const versions = (await actor.api.get<VersionListResponse>(versionsPath)).result.versions;
    expect(versions.map(({ id, status }) => ({ id, status }))).toEqual([{ id: saved.id, status: 'active' }]);
    await testInfo.attach('deleted-version', {
      contentType: 'application/json',
      body: JSON.stringify({ graphId: graph.id, deletedVersionId: draft.id, remainingVersionIds: versions.map(({ id }) => id) }),
    });
  }, { timeout: UI_READY });

  await test.step('reload the open address and read why the version did not load', async () => {
    const [answer] = await Promise.all([
      versionAnswer(draftPath),
      page.reload({ waitUntil: 'domcontentloaded' }),
    ]);
    expect(answer.status()).toBe(404);
    await expect(loadError).toBeVisible({ timeout: UI_READY });
    await expect(loadError.getByText(NOT_FOUND_DETAIL, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(loadError.getByRole('button', { name: 'Retry', exact: true })).toBeEnabled({ timeout: UI_READY });
    await expect(loadError.getByRole('button', { name: OPEN_ACTIVE, exact: true })).toBeEnabled({ timeout: UI_READY });
    await expectOpenVersion(draft.id);
  }, { timeout: UI_READY });

  await test.step('press Open active version and see version 1 on the canvas', async () => {
    const [answer] = await Promise.all([
      versionAnswer(savedPath),
      loadError.getByRole('button', { name: OPEN_ACTIVE, exact: true }).click(),
    ]);
    expect(answer.status()).toBe(200);
    expect(((await answer.json()) as VersionResponse).result.id).toBe(saved.id);
    await expectOpenVersion(saved.id);
    await expect(canvasNode(savedNodeId)).toBeVisible({ timeout: UI_READY });
    await expect(canvasNode(draftNodeId)).toHaveCount(0);
    await expect(page.getByText('Version 1', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(loadError).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('the server kept version 1 active and made no other version', async () => {
    const rows = await probe.pg<VersionRow>(
      'SELECT id::text AS id, version_number, status, deleted FROM agent_playground_graph_version WHERE graph_id = $1 ORDER BY version_number',
      [graph.id],
    );
    expect(rows).toEqual([
      { id: saved.id, version_number: 1, status: 'active', deleted: false },
      { id: draft.id, version_number: 2, status: 'draft', deleted: true },
    ]);
  }, { timeout: UI_READY });
});
