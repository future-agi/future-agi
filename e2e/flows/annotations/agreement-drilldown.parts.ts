import { expect as baseExpect, type ScopeActor, type ScopeActors } from '../../lib/scope-actors';
import type { Locator, Page, TestInfo } from '@playwright/test';

// model_hub/serializers/annotation_queues.py and develop_annotations.py;
// routes are also consumed by frontend/src/api/annotation-queues/annotation-queues.js.
export const QUEUES = '/model-hub/annotation-queues/';
export const LABELS = '/model-hub/annotations-labels/';
// Dataset seed wire bodies captured in the isolated #924 acceptance run, 3 Nov 2026.
export const DATASETS = '/model-hub/develops/';
// frontend/src/routes/paths.js: annotations.queueDetail / annotate.
export const QUEUE_PAGE = '/dashboard/annotations/queues/';
export const UI_READY = 60_000;
export const expect = baseExpect.configure({ timeout: UI_READY });
// useQueueAgreement (frontend/src/api/annotation-queues/annotation-queues.js):
// staleTime is two minutes. The annotator page runs on Playwright's clock,
// installed before its first load, and jumps the browser's time past it
// (fastForward, like a laptop lid closed and reopened) instead of waiting two
// real minutes per reconnect. React Query reads Date.now() for staleness, so
// the refetch on reconnect is the product's own; a staleTime above this jump
// still fails the flow.
export const AGREEMENT_STALE = 125_000;
export const API_CONCURRENCY = 4;
export const UI_CONCURRENCY = 2;

export const roleSets = {
  manager: ['manager'],
  reviewer: ['reviewer'],
  annotator: ['annotator'],
  dual: ['reviewer', 'annotator'],
};
export type Role = keyof typeof roleSets;
export type Envelope<T> = { result: T };
export type Label = { id: string; name: string };
export type Item = { id: string; rowId: string; marker: string };
export type Agreement = {
  labels: Record<string, {
    label_name: string;
    disagreement_count: number;
    disagreement_items: string[];
  }>;
};
// QueueAnnotateDetailResultSerializer + ScoreSerializer: annotator, not annotator_id.
export type Detail = {
  item: { id: string; source_content: { row_id: string } };
  annotations: { annotator: string; label_id: string; value: { value: number } }[];
};

export async function runPool<T>(
  items: readonly T[],
  limit: number,
  fn: (item: T, index: number) => Promise<void>,
): Promise<void> {
  let cursor = 0;
  let failed = false;
  const settled = await Promise.allSettled(
    Array.from({ length: Math.min(limit, items.length) }, async () => {
      while (!failed) {
        const index = cursor++;
        if (index >= items.length) return;
        try {
          await fn(items[index], index);
        } catch (err) {
          failed = true;
          throw err;
        }
      }
    }),
  );
  const rejected = settled.find((r): r is PromiseRejectedResult => r.status === 'rejected');
  if (rejected) throw rejected.reason;
}

export function labelRow(page: Page, label: Label) {
  return page.getByRole('row', { includeHidden: true }).filter({
    has: page.getByRole('cell', { name: label.name, exact: true, includeHidden: true }),
  });
}

export function countCell(page: Page, label: Label) {
  return labelRow(page, label).getByRole('cell', { includeHidden: true }).last();
}

export function trigger(page: Page, label: Label) {
  return countCell(page, label).getByRole('button', { includeHidden: true });
}

export function popup(page: Page, label: Label) {
  return page.getByRole('dialog', { name: `Disagreed Items: ${label.name}`, exact: true });
}

export async function noHorizontalOverflow(locator: Locator) {
  const sizes = await locator.evaluate(el => ({ client: el.clientWidth, scroll: el.scrollWidth }));
  expect(sizes.scroll).toBeLessThanOrEqual(sizes.client + 2);
}

export async function seedAgreementQueue(scopes: ScopeActors, testInfo: TestInfo, prefix: string) {
  const owner = scopes.ownerA;
  const roles = Object.keys(roleSets) as Role[];
  const actors = {} as Record<Role, ScopeActor>;
  await runPool(roles, API_CONCURRENCY, async role => {
    actors[role] = await scopes.inviteMember(`${prefix}-${role}`);
    const info = await actors[role].api.get<{ org_level: number; ws_level: number }>('/accounts/user-info/');
    expect(info).toMatchObject({ org_level: 3, ws_level: 3 });
  });

  const labelNames = [`${prefix}-zero`, `${prefix}-few`, `${prefix}-${'LongUnbrokenDisagreementLabel'.repeat(6)}`];
  const labels = new Array<Label>(labelNames.length);
  const [dataset] = await Promise.all([
    owner.api.post<Envelope<{ dataset_id: string }>>(`${DATASETS}create-dataset-manually/`, {
      dataset_name: `${prefix}-dataset`, number_of_rows: 28, number_of_columns: 1,
    }),
    runPool(labelNames, labelNames.length, async (name, index) => {
      const created = await owner.api.post<Envelope<Label>>(LABELS, {
        name, type: 'numeric', allow_notes: false,
        settings: { min: 0, max: 100, step_size: 1, display_type: 'slider' },
      });
      labels[index] = created.result;
    }),
  ]);
  const datasetId = dataset.result.dataset_id;
  const table = (await owner.api.get<Envelope<{
    table: { row_id: string; order: number }[];
    column_config: { id: string }[];
  }>>(`${DATASETS}${datasetId}/get-dataset-table/`, { page_size: 100 })).result;
  expect(table.table).toHaveLength(28);
  const rows = [...table.table].sort((a, b) => Number(a.order) - Number(b.order));
  const markers = rows.map((_, i) => `${prefix}-row-${i}`);
  await runPool(rows, API_CONCURRENCY, async (row, i) => {
    await owner.api.post(`${DATASETS}${datasetId}/update_cell_value/`, {
      row_id: row.row_id, column_id: table.column_config[0].id, new_value: markers[i],
    });
  });

  const queue = await owner.api.post<{ id: string; name: string }>(QUEUES, {
    name: `${prefix}-queue`, auto_assign: false, assignment_strategy: 'manual', annotations_required: 2,
    requires_review: false, label_ids: labels.map(l => l.id), annotator_ids: roles.map(r => actors[r].userId),
    annotator_roles: Object.fromEntries(roles.map(r => [actors[r].userId, roleSets[r]])),
  });
  await owner.api.post(`${QUEUES}${queue.id}/update-status/`, { status: 'active' });
  const added = await owner.api.post<Envelope<{ added: number }>>(`${QUEUES}${queue.id}/items/add-items/`, {
    items: rows.map(row => ({ source_type: 'dataset_row', source_id: row.row_id })),
  });
  expect(added.result.added).toBe(28);
  // QueueItemSerializer.source_id is write-only. Public source_preview.row_order
  // joins the exact dataset row; list order and random UUID order are irrelevant.
  const listed = await owner.api.get<{ results: { id: string; source_preview: { row_order: number } }[] }>(
    `${QUEUES}${queue.id}/items/`, { limit: 100 });
  expect(listed.results).toHaveLength(28);
  const items: Item[] = rows.map((row, i) => {
    const item = listed.results.find(it => Number(it.source_preview.row_order) === Number(row.order));
    expect(item, `queue item for seeded row ${i}`).toBeDefined();
    return { id: item!.id, rowId: row.row_id, marker: markers[i] };
  });
  await testInfo.attach('seeded-agreement-identities', {
    contentType: 'application/json',
    body: JSON.stringify({
      queue, labels, datasetId, items, organizationId: owner.organizationId, workspaceId: owner.workspaceId,
      actors: roles.map(role => ({ role, userId: actors[role].userId, viewer_roles: roleSets[role] })),
    }),
  });
  // Disjoint item_ids: items[1..27] to annotator+dual; never score item 0 as
  // annotator because old scores can independently grant access.
  await Promise.all([
    owner.api.post(`${QUEUES}${queue.id}/items/assign/`, {
      item_ids: items.slice(1).map(i => i.id), user_ids: [actors.annotator.userId, actors.dual.userId], action: 'set',
    }),
    owner.api.post(`${QUEUES}${queue.id}/items/assign/`, {
      item_ids: [items[0].id], user_ids: [actors.manager.userId, actors.dual.userId], action: 'set',
    }),
  ]);

  const submit = async (actor: ScopeActor, item: Item, values: number[]) => {
    const response = await actor.api.post<Envelope<{ submitted: number }>>(
      `${QUEUES}${queue.id}/items/${item.id}/annotations/submit/`, {
        annotations: labels.map((label, i) => ({ label_id: label.id, value: { value: values[i] } })),
      });
    expect(response.result.submitted).toBe(3);
  };
  // Pool across distinct items (each worker submits both annotators for its own
  // exclusive item sequentially so two writers never contend on one QueueItem row).
  await runPool(items, API_CONCURRENCY, async (item, i) => {
    await submit(i === 0 ? actors.manager : actors.annotator, item, [10, 10, 10]);
    await submit(actors.dual, item, [10, i < 3 ? 90 : 10, i < 25 ? 90 : 10]);
  });

  const agreementPath = `${QUEUES}${queue.id}/agreement/`;
  const agreement = async (actor: ScopeActor) => (await actor.api.get<Envelope<Agreement>>(agreementPath)).result;
  const detailPath = (item: Item) => `${QUEUES}${queue.id}/items/${item.id}/annotate-detail/`;
  const openAgreement = async (page: Page, role: Role) => {
    const loaded = page.waitForResponse(r => new URL(r.url()).pathname === `${QUEUES}${queue.id}/` && r.status() === 200,
      { timeout: UI_READY });
    await page.goto(`${QUEUE_PAGE}${queue.id}`);
    await loaded;
    // Existing manager tab-index race is excluded: wait for the role-dependent
    // Settings tab before choosing Agreement; do not describe this as a race fix.
    if (role === 'manager') await expect(page.getByRole('tab', { name: 'Settings', exact: true })).toBeVisible({ timeout: UI_READY });
    const fetched = page.waitForResponse(r => new URL(r.url()).pathname === agreementPath && r.status() === 200,
      { timeout: UI_READY });
    await page.getByRole('tab', { name: 'Agreement', exact: true }).click();
    const displayed = (await (await fetched).json() as Envelope<Agreement>).result;
    await expect(countCell(page, labels[0])).toHaveText('0', { timeout: UI_READY });
    // The backend does not order its capped sample. Compare against the response
    // this browser actually received, not a separate request's equally valid 20.
    return displayed;
  };
  const assertList = async (page: Page, label: Label, truth: Agreement) => {
    const dialog = popup(page, label);
    await expect(dialog).toBeVisible({ timeout: UI_READY });
    const expected = truth.labels[label.id];
    const buttons = dialog.getByRole('button', { name: /^Item #/ });
    await expect(buttons).toHaveCount(expected.disagreement_items.length, { timeout: UI_READY });
    expect((await buttons.allTextContents()).map(s => s.trim()).sort())
      .toEqual(expected.disagreement_items.map(id => `Item #${id.slice(0, 8)}`).sort());
    return dialog;
  };
  const screenshot = async (page: Page, name: string) => testInfo.attach(name, {
    contentType: 'image/png', body: await page.screenshot({ fullPage: true }),
  });

  return {
    owner, roles, actors, labels, queue, items, agreementPath,
    submit, agreement, detailPath, openAgreement, assertList, screenshot,
  };
}
