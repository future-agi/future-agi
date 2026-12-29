import type { Request, Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/agent_playground/urls.py and frontend/src/utils/axios.js endpoints.agentPlayground.
const GRAPHS = '/agent-playground/graphs/';
const DELETE_GRAPHS = `${GRAPHS}delete/`;
// e2e/README.md: first-paint budget, not a model or CDC wait.
const UI_READY = 60_000;
// frontend/src/sections/agent-playground/AgentListView/AgentListView.jsx PAGE_SIZE_DEFAULT.
const PAGE_SIZE = 25;
// futureagi/agent_playground/serializers/graph.py GraphUpdateSerializer.name max_length is 255.
const REFUSED_LENGTH = 300;

type Graph = { id: string; name: string };
type GraphResponse = { result: Graph };
type GraphRow = { id: string; name: string; deleted: boolean };

test('AGENT-E2E-045: paging, deleting and renaming playground agents keeps the right rows and names over a dropped connection', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-045',
    area: 'agents',
    userGoal:
      'A developer pages, deletes and renames Agent Playground agents, also while the connection drops, and always sees the right rows and the name the server saved',
    steps: [
      'seed 26 agents with one shared prefix through the public API',
      'sign in through the sign-in page',
      'open Agents from the sidebar, then the Agent Playground tab, and search for the prefix',
      'lose the connection, press Next page and still see the first page, then reconnect and see the second page',
      'select the one agent on the second page and delete it',
      'open the newest agent, lose the connection, rename it twice to names the server refuses, then reconnect',
      'rename the agent to an allowed name and go back to the list',
    ],
    backendChecks: [
      'after the connection returns, GET /agent-playground/graphs/ answers page 2 of the search with the oldest agent alone',
      'POST /agent-playground/graphs/delete/ carries only the selected id, and Postgres marks that agent alone as deleted',
      'both refused renames answer 400, and the API and Postgres still hold the seeded name',
      'the allowed rename answers 200, and the API and Postgres hold the new name',
    ],
  }),
}, async ({ page, context, actor, probe }, testInfo) => {
  test.setTimeout(10 * UI_READY + 60_000);
  page.setDefaultTimeout(UI_READY);

  const prefix = `e2e-agent45-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seeded: Graph[] = [];
  try {
    for (let index = 0; index <= PAGE_SIZE; index += 1) {
      const name = `${prefix}-${String(index).padStart(2, '0')}`;
      const graph = (await actor.api.post<GraphResponse>(GRAPHS, { name })).result;
      expect(graph.name).toBe(name);
      seeded.push({ id: graph.id, name });
    }
  } finally {
    await testInfo.attach('seeded-agents', {
      contentType: 'application/json',
      body: JSON.stringify({ prefix, graphs: seeded, organizationId: actor.organizationId, workspaceId: actor.workspaceId }),
    });
  }

  const [oldest, ...rest] = seeded;
  const newestFirst = [...rest].reverse();
  const newest = newestFirst[0];
  const firstPage = newestFirst.map(({ name }) => name);
  const newestPath = `${GRAPHS}${newest.id}/`;
  const refused = ['a', 'b'].map((letter) => `${prefix}-refused-${letter}-`.padEnd(REFUSED_LENGTH, letter));
  const renamed = `${prefix}-renamed`;

  const names = page.getByTestId('agent-name-link');
  const search = page.getByPlaceholder('Search', { exact: true });
  // frontend/src/components/editable-text/EditableText.jsx: the shown name and its Edit button share one parent.
  const editName = page.getByRole('button', { name: 'Edit', exact: true });
  const shownName = editName.locator('..');
  // frontend/src/sections/agent-playground/components/AgentName.jsx: the field's placeholder.
  const nameField = page.getByPlaceholder('Enter agent name', { exact: true });

  const answerTo = (method: string, path: string, matches: (request: Request, url: URL) => boolean) =>
    page.waitForResponse((res) => {
      const url = new URL(res.url());
      return res.request().method() === method && url.pathname.endsWith(path) && matches(res.request(), url);
    }, { timeout: UI_READY });
  const listAnswer = (pageNumber: number) => answerTo('GET', GRAPHS, (_request, url) =>
    url.searchParams.get('page_number') === String(pageNumber)
    && url.searchParams.get('page_size') === String(PAGE_SIZE)
    && url.searchParams.get('search') === prefix);
  const renameAnswer = (name: string) =>
    answerTo('PATCH', newestPath, (request) => request.postDataJSON()?.name === name);

  const whileDisconnected = async (
    work: () => Promise<void>,
    answersOnceBack: () => Promise<Response>[],
  ): Promise<Response[]> => {
    await context.setOffline(true);
    try {
      await work();
      const [answers] = await Promise.all([Promise.all(answersOnceBack()), context.setOffline(false)]);
      return answers;
    } finally {
      await context.setOffline(false);
    }
  };

  const searchSeeded = async () => {
    await expect(names.first()).toBeVisible({ timeout: UI_READY });
    await search.fill(prefix);
  };

  const rename = async (name: string) => {
    await editName.click();
    await nameField.fill(name);
    await nameField.press('Enter');
    await expect(shownName).toHaveText(name, { timeout: UI_READY });
  };

  const expectSavedName = async (name: string) => {
    const graph = (await actor.api.get<GraphResponse>(newestPath)).result;
    expect(graph.name).toBe(name);
    const rows = await probe.pg<{ name: string }>('SELECT name FROM agent_playground_graph WHERE id = $1', [newest.id]);
    expect(rows).toEqual([{ name }]);
  };

  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('open the Agent Playground list and search for the seeded agents', async () => {
    await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
    await page.getByRole('tab', { name: 'Agent Playground', exact: true }).click();
    const [answer] = await Promise.all([listAnswer(1), searchSeeded()]);
    expect(answer.status()).toBe(200);
    await expect(names).toHaveText(firstPage, { timeout: UI_READY });
    await expect(page.getByText('1–25 of 26', { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('the connection drops on Next page: the first page stays until the second arrives', async () => {
    const [secondPage] = await whileDisconnected(async () => {
      await page.getByRole('button', { name: 'Next page', exact: true }).click();
      await expect(page.getByText('26–26 of 26', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(names).toHaveText(firstPage, { timeout: UI_READY });
    }, () => [listAnswer(2)]);
    expect(secondPage.status()).toBe(200);
    await expect(names).toHaveText([oldest.name], { timeout: UI_READY });
  }, { timeout: 2 * UI_READY });

  await test.step('delete the agent on the second page and see the other 25', async () => {
    const row = page.getByRole('row').filter({ hasText: oldest.name });
    await row.hover();
    await row.getByRole('checkbox').check();
    await expect(page.getByText('1 selected', { exact: true })).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Delete', exact: true }).click();
    const dialog = page.getByRole('dialog').filter({ hasText: 'Are you sure you want to delete 1 agent?' });
    const [deletion] = await Promise.all([
      answerTo('POST', DELETE_GRAPHS, () => true),
      dialog.getByRole('button', { name: 'Delete', exact: true }).click(),
    ]);
    expect(deletion.status()).toBe(200);
    expect(deletion.request().postDataJSON()).toEqual({ ids: [oldest.id] });
    await expect(dialog).toHaveCount(0, { timeout: UI_READY });
    await expect(names).toHaveText(firstPage, { timeout: UI_READY });

    const rows = await probe.pg<GraphRow>(
      'SELECT id::text AS id, name, deleted FROM agent_playground_graph WHERE id = ANY($1::uuid[]) ORDER BY name',
      [seeded.map(({ id }) => id)],
    );
    expect(rows).toEqual(seeded.map((graph) => ({ ...graph, deleted: graph.id === oldest.id })));
  }, { timeout: UI_READY });

  await test.step('open the newest agent in Agent Builder', async () => {
    await names.filter({ hasText: newest.name }).click();
    await expect(page).toHaveURL(
      (url) => url.pathname === `/dashboard/agents/playground/${newest.id}/build`, { timeout: UI_READY });
    await expect(page.getByText('Add first node', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(shownName).toHaveText(newest.name, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('two renames made offline are both refused: the saved name comes back', async () => {
    const sent: string[] = [];
    page.on('request', (request) => {
      if (request.method() === 'PATCH' && new URL(request.url()).pathname.endsWith(newestPath)) {
        sent.push(request.postDataJSON()?.name);
      }
    });
    const answers = await whileDisconnected(async () => {
      for (const name of refused) await rename(name);
      expect(sent).toEqual([]);
    }, () => refused.map(renameAnswer));
    expect(answers.map((answer) => answer.status())).toEqual([400, 400]);
    expect([...sent].sort()).toEqual(refused);
    await expect(shownName).toHaveText(newest.name, { timeout: UI_READY });
    await expectSavedName(newest.name);
  }, { timeout: 2 * UI_READY });

  await test.step('an allowed rename is saved', async () => {
    const [answer] = await Promise.all([renameAnswer(renamed), rename(renamed)]);
    expect(answer.status()).toBe(200);
    expect(((await answer.json()) as GraphResponse).result.name).toBe(renamed);
    await expect(shownName).toHaveText(renamed, { timeout: UI_READY });
    await expectSavedName(renamed);
  }, { timeout: UI_READY });

  await test.step('go back and see the new name in the list', async () => {
    await page.getByRole('button', { name: 'Back', exact: true }).click();
    await searchSeeded();
    await expect(names).toHaveText([renamed, ...firstPage.slice(1)], { timeout: UI_READY });
  }, { timeout: UI_READY });
});
