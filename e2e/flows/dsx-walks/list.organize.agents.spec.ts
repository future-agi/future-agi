import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// frontend/src/utils/axios.js; ManuallyCreateDatasetView and GetDatasetsView
// in futureagi/model_hub/views/develop_dataset.py.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const LIST = '/model-hub/develops/get-datasets/';
// GraphViewSet.create/list, futureagi/agent_playground/views/graph.py.
const GRAPHS = '/agent-playground/graphs/';
// dataset-org.js:putOrg and EditDatasetBehaviorView's atomic settings PUT.
const behavior = (id: string) => `/model-hub/develops/${id}/edit_dataset_behavior/`;
// e2e/README.md: browser first-paint budget, not a CDC wait.
const UI_READY = 60_000;
// Direct primary-PG reads after committed responses; bounded separately from UI.
const STORAGE_READ = 10_000;

type Created = { result: { dataset_id: string } };
type GraphCreated = { result: { id: string; name: string } };
type Listed = { result: { total_count: number; datasets: {
  id: string; name: string; agent_ids: string[]; agents: { id: string; name: string }[];
}[] } };
type Graphs = { result: { graphs: { id: string; name: string; active_version_number: number }[] } };
type Seed = { actor: ScopeActor; id: string; name: string; graphId: string; graphName: string };
type Stored = {
  id: string; name: string; organization_id: string; workspace_id: string;
  dataset_config: Record<string, unknown>; agent_ids: string[] | null;
};

// Draft until a lead-pinned candidate exposes the existing Agents door and this
// spec has managed-browser and one-sided fallibility evidence. Never bypass it.
test('DSX-WALK-ORG-61: Attach and detach a dataset agent across reloads without exposing another workspace', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-ORG-61',
    area: 'dsx-walks',
    userGoal: 'Attach an agent to my dataset, reopen the saved choice and remove it without exposing another organization’s data',
    steps: [
      'seed a uniquely named dataset and graph through public APIs in each organization and workspace',
      'open the dataset row’s Agents dialog, select its own graph and save',
      'reload and reopen the dialog with the saved graph checked',
      'open organization B’s dataset and verify that only its own graph is offered',
      'refuse foreign dataset reads, writes and graph attachments without changing storage',
      'detach organization A’s graph, save, reload and reopen with the graph unchecked',
    ],
    backendChecks: [
      'each browser PUT sends exactly the attach_agent_ids or detach_agent_ids delta; the scoped dataset list returns the exact saved agent_ids and agents after attach and detach',
      'Postgres dataset_config.agent_ids equals the saved set under the original organization_id and workspace_id after each committed PUT',
      'foreign behavior GET/PUT and foreign graph attachment return 404 without changing either stored dataset; foreign dataset searches are empty',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000); // Eight UI stages × 60s + 120s for seeds/API/storage.
  const ui = expect.configure({ timeout: UI_READY });
  const stem = `e2e-agents-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetStem = `${stem}-dataset`;
  const seeds: Seed[] = [];
  for (const [actor, suffix] of [[scopes.ownerA, 'a'], [scopes.ownerB, 'b']] as const) {
    const name = `${datasetStem}-${suffix}`;
    const graphName = `${stem}-graph-${suffix}`;
    // contracts.py:ManualDatasetCreateRequestSerializer and blank-grid schema.
    const dataset = await scopes.send<Created>(actor, 'POST', CREATE, {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: 1, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(dataset.status).toBe(200);
    // GraphCreateSerializer accepts name/description; create returns 201 and a
    // draft v1. Its auto-created execution dataset is not the manual dataset.
    const graph = await scopes.send<GraphCreated>(actor, 'POST', GRAPHS, { name: graphName });
    expect(graph.status).toBe(201);
    expect(graph.body.result.name).toBe(graphName);
    const seed = { actor, id: dataset.body.result.dataset_id, name, graphId: graph.body.result.id, graphName };
    seeds.push(seed);
    await testInfo.attach(`seeded-${suffix}`, { contentType: 'application/json', body: JSON.stringify({
      datasetId: seed.id, datasetName: name, graphId: seed.graphId, graphName,
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });
  }
  const [a, b] = seeds;
  expect(a.actor.organizationId).not.toBe(b.actor.organizationId);
  expect(a.actor.workspaceId).not.toBe(b.actor.workspaceId);

  // Dataset model uses model_hub_dataset; dataset_agents.py persists references
  // in dataset_config, not GraphDataset (which links graph execution datasets).
  const stored = () => test.step('Read the two committed dataset records', () => probe.pg<Stored>(
    `SELECT id, name, organization_id, workspace_id, dataset_config,
            dataset_config->'agent_ids' AS agent_ids
       FROM model_hub_dataset WHERE id=ANY($1::uuid[]) AND NOT deleted ORDER BY name`,
    [seeds.map(seed => seed.id)],
  ), { timeout: STORAGE_READ });
  const assertStored = async (agentIds: string[]) => {
    const rows = await stored();
    expect(rows.map(({ id, name, organization_id, workspace_id }) => ({ id, name, organization_id, workspace_id })))
      .toEqual(seeds.map(seed => ({ id: seed.id, name: seed.name,
        organization_id: seed.actor.organizationId, workspace_id: seed.actor.workspaceId })));
    expect(rows[0].agent_ids).toEqual(agentIds);
    return rows;
  };
  const assertList = async (seed: Seed, agentIds: string[]) => {
    const response = await scopes.send<Listed>(seed.actor, 'GET', LIST, undefined, {
      search_text: seed.name, page: 0, page_size: 25,
    });
    expect(response.status).toBe(200);
    expect(response.body.result.total_count).toBe(1);
    expect(response.body.result.datasets.map(({ id, name, agent_ids, agents }) => ({ id, name, agent_ids, agents })))
      .toEqual([{ id: seed.id, name: seed.name, agent_ids: agentIds,
        agents: agentIds.map(id => ({ id, name: seed.graphName })) }]);
  };
  await assertList(a, []);
  await assertList(b, []);
  const initial = await stored();

  const contextA = await scopes.openContext(browser, a.actor);
  try {
    const contextB = await scopes.openContext(browser, b.actor);
    try {
      for (const context of [contextA, contextB]) {
        // Keep this draft's future browser run on its configured local app/API.
        await context.route(url => ['http:', 'https:'].includes(url.protocol) &&
          ![new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin].includes(url.origin), route => route.abort());
        context.setDefaultTimeout(UI_READY);
      }
      const pageA = await contextA.newPage();
      const pageB = await contextB.newPage();
      // DatasetListCells.jsx:NameCell/RowMenu and AgentsDialog.jsx:label/group.
      const namesA = pageA.locator('.MuiDataGrid-row [data-field="name"] a');
      const namesB = pageB.locator('.MuiDataGrid-row [data-field="name"] a');
      const dialogA = pageA.getByRole('dialog');
      const dialogB = pageB.getByRole('dialog');
      // annotate_graph_list_fields uses the latest version, including draft v1.
      const checkboxA = dialogA.getByRole('checkbox', { name: `${a.graphName} · v1`, exact: true });
      const checkboxB = dialogB.getByRole('checkbox', { name: `${b.graphName} · v1`, exact: true });

      await test.step('Find only the owning dataset in organization A', async () => {
        await pageA.goto(`/dashboard/develop?q=${encodeURIComponent(datasetStem)}`, { waitUntil: 'domcontentloaded' });
        await ui(namesA).toHaveText([a.name]);
      }, { timeout: UI_READY });
      await test.step('Open Agents and inspect the exact available graph', async () => {
        await pageA.getByRole('button', { name: `${a.name} actions`, exact: true }).click();
        const door = pageA.getByRole('menuitem', { name: 'Agents…', exact: true });
        await ui(door).toBeEnabled(); // Hidden/unavailable is a failure, not a skip.
        await door.click();
        await ui(dialogA.getByText(`Agents of ${a.name}`, { exact: true })).toBeVisible();
        await ui(dialogA.getByRole('group', { name: 'Agents', exact: true }).locator('label'))
          .toHaveText([`${a.graphName} · v1`]);
        await ui(checkboxA).toBeEnabled();
        await ui(checkboxA).not.toBeChecked();
      }, { timeout: UI_READY });
      await test.step('Attach the graph through Save', async () => {
        await checkboxA.check();
        const saved = pageA.waitForResponse(r => new URL(r.url()).pathname === behavior(a.id) &&
          r.request().method() === 'PUT', { timeout: UI_READY });
        await dialogA.getByRole('button', { name: 'Save', exact: true }).click();
        const response = await saved;
        expect(response.request().postDataJSON()).toEqual({ attach_agent_ids: [a.graphId] });
        expect(response.status()).toBe(200);
        expect(await response.json()).toEqual({ status: true, result: 'Dataset behavior updated successfully' });
        await ui(dialogA).toBeHidden();
      }, { timeout: UI_READY });
      await assertList(a, [a.graphId]);
      const attached = await assertStored([a.graphId]);
      expect(attached[1]).toEqual(initial[1]);

      await test.step('Reload and reopen the saved selection', async () => {
        await pageA.reload({ waitUntil: 'domcontentloaded' });
        await ui(namesA).toHaveText([a.name]);
        await pageA.getByRole('button', { name: `${a.name} actions`, exact: true }).click();
        await pageA.getByRole('menuitem', { name: 'Agents…', exact: true }).click();
        await ui(dialogA.getByText(`Agents of ${a.name}`, { exact: true })).toBeVisible();
        await ui(checkboxA).toBeEnabled();
        await ui(checkboxA).toBeChecked();
      }, { timeout: UI_READY });
      await test.step('Find only the owning dataset in organization B', async () => {
        await pageB.goto(`/dashboard/develop?q=${encodeURIComponent(datasetStem)}`, { waitUntil: 'domcontentloaded' });
        await ui(namesB).toHaveText([b.name]);
      }, { timeout: UI_READY });
      await test.step('Offer only organization B’s graph in its Agents dialog', async () => {
        await pageB.getByRole('button', { name: `${b.name} actions`, exact: true }).click();
        await pageB.getByRole('menuitem', { name: 'Agents…', exact: true }).click();
        await ui(dialogB.getByText(`Agents of ${b.name}`, { exact: true })).toBeVisible();
        await ui(dialogB.getByRole('group', { name: 'Agents', exact: true }).locator('label'))
          .toHaveText([`${b.graphName} · v1`]);
        await ui(checkboxB).toBeEnabled();
        await ui(checkboxB).not.toBeChecked();
        await dialogB.getByRole('button', { name: 'Cancel', exact: true }).click();
        await ui(dialogB).toBeHidden();
      }, { timeout: UI_READY });

      for (const [own, foreign] of [[a, b], [b, a]] as const) {
        const graphs = await scopes.send<Graphs>(own.actor, 'GET', GRAPHS, undefined, { page_number: 1, page_size: 25 });
        expect(graphs.status).toBe(200);
        expect(graphs.body.result.graphs.map(({ id, name, active_version_number }) => ({ id, name, active_version_number })))
          .toEqual([{ id: own.graphId, name: own.graphName, active_version_number: 1 }]);
        for (const method of ['GET', 'PUT']) {
          const refused = await scopes.send(own.actor, method, behavior(foreign.id),
            method === 'PUT' ? { detach_agent_ids: [foreign.graphId] } : undefined);
          expect(refused.status).toBe(404);
          expect(await stored()).toEqual(attached);
        }
        // A mixed attachment must reject the entire write, not retain its valid subset.
        const refused = await scopes.send(own.actor, 'PUT', behavior(own.id), {
          attach_agent_ids: [own.graphId, foreign.graphId],
        });
        expect(refused.status).toBe(404);
        expect(await stored()).toEqual(attached);
        const foreignList = await scopes.send<Listed>(own.actor, 'GET', LIST, undefined, {
          search_text: foreign.name, page: 0, page_size: 25,
        });
        expect(foreignList.status).toBe(200);
        expect(foreignList.body.result.total_count).toBe(0);
        expect(foreignList.body.result.datasets).toEqual([]);
      }
      await assertList(a, [a.graphId]);
      await assertList(b, []);

      await test.step('Detach the saved graph through Save', async () => {
        await ui(checkboxA).toBeChecked();
        await checkboxA.uncheck();
        const saved = pageA.waitForResponse(r => new URL(r.url()).pathname === behavior(a.id) &&
          r.request().method() === 'PUT', { timeout: UI_READY });
        await dialogA.getByRole('button', { name: 'Save', exact: true }).click();
        const response = await saved;
        expect(response.request().postDataJSON()).toEqual({ detach_agent_ids: [a.graphId] });
        expect(response.status()).toBe(200);
        expect(await response.json()).toEqual({ status: true, result: 'Dataset behavior updated successfully' });
        await ui(dialogA).toBeHidden();
      }, { timeout: UI_READY });
      await assertList(a, []);
      const detached = await assertStored([]);
      expect(detached[1]).toEqual(initial[1]);
      await test.step('Reload and reopen the cleared selection', async () => {
        await pageA.reload({ waitUntil: 'domcontentloaded' });
        await ui(namesA).toHaveText([a.name]);
        await pageA.getByRole('button', { name: `${a.name} actions`, exact: true }).click();
        await pageA.getByRole('menuitem', { name: 'Agents…', exact: true }).click();
        await ui(dialogA.getByText(`Agents of ${a.name}`, { exact: true })).toBeVisible();
        await ui(checkboxA).toBeEnabled();
        await ui(checkboxA).not.toBeChecked();
        await dialogA.getByRole('button', { name: 'Cancel', exact: true }).click();
        await ui(dialogA).toBeHidden();
      }, { timeout: UI_READY });
      await assertList(a, []);
      await assertList(b, []);
      expect(await stored()).toEqual(detached);
    } finally { await contextB.close(); }
  } finally { await contextA.close(); }
});
