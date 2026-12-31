import { test, expect } from '../../lib/fixtures';
import { expectGridRows, openDatasetData } from '../../lib/dataset-grid';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// SharingPolicyUpdateSerializer: the workspace allows public links or not.
const policyPath = (workspaceId: string) => `/model-hub/workspaces/${workspaceId}/sharing-policy/`;
// DatasetBehaviorRequestSerializer: which columns the table shows.
const settingsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/edit_dataset_behavior/`;
const SHARED_LINKS = '/tracer/shared-links/';
const resolvePath = (token: string) => `/tracer/shared/${token}/`;
const UI_READY = 60_000;

test('DATA-E2E-209: a dataset opens through its public link signed out, and no longer after the link is turned off', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-209', area: 'datasets',
    userGoal: 'Show a dataset to someone without an account, then take that access back',
    steps: ['allow public links in the workspace and hide one column of the dataset',
      'open the dataset, choose Share and create a public link',
      'open the link in a browser that is not signed in and read the rows',
      'forbid public links in the workspace, open the link, and allow them again',
      'turn the link off and open the same link again'],
    backendChecks: ['without a sign-in, the link answers this dataset with its two rows',
      'the answer holds neither the hidden column, nor the owner\'s email, nor a second dataset of the workspace',
      'while the workspace forbids public links, the link answers 404 and the same create request is refused with 403',
      'the same create request is accepted once the workspace allows public links again',
      'after the link is turned off, it answers 404 and no row'],
    browserChecks: ['the signed-out page shows the visible column and both rows, and no way to change them',
      'after the link is turned off, the page says "Link not found"'],
  }),
}, async ({ page, browser, actor }, testInfo) => {
  // 9 UI_READY steps (540 s) + headroom.
  test.setTimeout(600_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const name = `e2e-public-${suffix}`;
  const questions = [`What opens first? ${suffix}`, `What opens last? ${suffix}`];
  const hiddenNote = `not for visitors ${suffix}`;
  const otherQuestion = `Not shared ${suffix}`;
  const { datasetId, rowIds } = await seedDataset(actor, {
    name, columns: [{ name: 'question', type: 'text' }, { name: 'internal note', type: 'text' }],
    rows: questions.map((question) => ({ question, 'internal note': hiddenNote })),
  });
  const other = await seedDataset(actor, {
    name: `e2e-private-${suffix}`, columns: [{ name: 'question', type: 'text' }], rows: [{ question: otherQuestion }],
  });
  const allowLinks = (publicLinks: boolean) =>
    actor.api.put(policyPath(actor.workspaceId), { public_links: publicLinks });
  // A browser of its own: no init script, no stored session.
  const signedOut = await browser.newContext({ baseURL: E2E.appUrl });
  const visitor = await signedOut.newPage();
  visitor.setDefaultTimeout(UI_READY);
  try {
    await test.step('API: allow public links and hide the note column', async () => {
      await allowLinks(true);
      const stored = await readDataset(actor, datasetId);
      await actor.api.put(settingsPath(datasetId), {
        column_order: stored.columns.map((column) => column.id),
        column_config: {
          [columnId(stored, 'question')]: { is_visible: true, is_frozen: null },
          [columnId(stored, 'internal note')]: { is_visible: false, is_frozen: null },
        },
      });
    });

    const dialog = page.getByRole('dialog').filter({ hasText: `Share “${name}”` });
    const { link, createRequest } = await test.step('UI: create a public link', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      await page.getByRole('button', { name: 'Share', exact: true }).click();
      await dialog.getByRole('button', { name: 'Create public link', exact: true }).click();
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === SHARED_LINKS
        && r.request().method() === 'POST', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Create', exact: true }).click();
      const response = await created;
      expect(response.status(), await response.text()).toBe(201);
      const field = dialog.getByRole('textbox', { name: 'Public link', exact: true });
      await expect(field).toHaveValue(/\/shared\/[^/]+$/, { timeout: UI_READY });
      return { link: new URL(await field.inputValue()),
        createRequest: response.request().postDataJSON() as Record<string, unknown> };
    });
    const token = link.pathname.split('/').at(-1) ?? '';

    // One signed-out visit: the page's own read of the link, and that read's raw answer.
    const visit = async () => {
      const read = visitor.waitForResponse((r) => new URL(r.url()).pathname === resolvePath(token)
        && r.request().method() === 'GET', { timeout: UI_READY });
      await visitor.goto(link.pathname, { waitUntil: 'domcontentloaded' });
      const response = await read;
      expect(await response.request().headerValue('authorization')).toBeNull();
      return { status: response.status(), text: await response.text() };
    };
    const opensNothing = async () => {
      const { status, text } = await visit();
      expect(status).toBe(404);
      await expect(visitor.getByText('Link not found', { exact: true })).toBeVisible({ timeout: UI_READY });
      for (const question of questions) {
        expect(text).not.toContain(question);
        await expect(visitor.getByText(question)).toHaveCount(0);
      }
    };

    await test.step('signed out: the link shows the visible part of this dataset only', async () => {
      const { status, text } = await visit();
      expect(status, text).toBe(200);
      for (const question of questions) {
        expect(text).toContain(question);
        await expect(visitor.getByRole('cell', { name: question, exact: true })).toBeVisible({ timeout: UI_READY });
      }
      await expect(visitor.getByRole('columnheader', { name: 'question', exact: true }))
        .toBeVisible({ timeout: UI_READY });
      for (const secret of [hiddenNote, 'internal note', actor.email, otherQuestion, other.datasetId]) {
        expect(text).not.toContain(secret);
      }
      await expect(visitor.getByRole('button', { name: /^(Add rows|New experiment|Delete|Share)$/ })).toHaveCount(0);
    });

    await test.step('a workspace that forbids public links closes this one and refuses the next', async () => {
      await allowLinks(false);
      await opensNothing();
      expect((await actor.api.request('post', SHARED_LINKS, { data: createRequest })).status).toBe(403);
      await allowLinks(true);
      expect((await visit()).status).toBe(200);
    });

    await test.step('UI: turn the link off; it opens nothing', async () => {
      await dialog.getByRole('button', { name: 'Turn off', exact: true }).click();
      await expect(dialog.getByRole('button', { name: 'Create public link', exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await opensNothing();
    });

    await test.step('API: the refused request was refused for the workspace only', async () => {
      expect((await actor.api.request('post', SHARED_LINKS, { data: createRequest })).status).toBe(201);
      // The new link does not bring the old address back.
      await opensNothing();
    });
  } finally {
    await signedOut.close();
    // Other flows of this worker share the workspace: leave it as it was, with public links off.
    await actor.api.request('put', policyPath(actor.workspaceId), { data: { public_links: false } });
    await deleteDataset(actor, datasetId);
    await deleteDataset(actor, other.datasetId);
  }
});
