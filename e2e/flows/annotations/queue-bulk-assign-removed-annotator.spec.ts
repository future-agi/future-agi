import { randomUUID } from 'node:crypto';
import { test, expect, scopePrefix } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

const QUEUES = '/model-hub/annotation-queues/';
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const UI_READY = 60_000;

type QueueItemRow = {
  id: string;
  assigned_users?: { id?: string; user_id?: string; email?: string; name?: string }[];
  assigned_to_name?: string;
};

test('ANNOT-E2E-011: removing an annotator while bulk-assign dialog is open assigns only remaining chosen annotators', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-011',
    area: 'annotations',
    userGoal: 'Assign queue items to only the remaining chosen annotators when one is removed from the queue while the bulk-assign dialog is open',
    steps: [
      'provision an organization owner and two annotators using the scope-actors fixture',
      'create a manual annotation queue with both annotators and one dataset-row item',
      'open the queue detail page, select the item, open Assign Selected, and check both annotators',
      'remove the second annotator from the queue via API while the dialog stays open and refresh queue membership',
      'submit Assign in the dialog and verify only the remaining annotator is assigned in both the UI and API',
    ],
    backendChecks: [
      'POST /model-hub/annotation-queues/{id}/items/assign/ sends only the remaining annotator user_id',
      'GET /model-hub/annotation-queues/{id}/items/ reports only the remaining annotator assigned to the item',
      'the removed annotator receives zero assigned items in Postgres',
    ],
  }),
}, async ({ browser, scopeActors, scopeProbe }, testInfo) => {
  test.setTimeout(180_000);
  const prefix = `${scopePrefix(testInfo)}-bulk-assign`;
  const owner = scopeActors.ownerA;

  const alice = await scopeActors.inviteMember(`${prefix}-alice`);
  const bob = await scopeActors.inviteMember(`${prefix}-bob`);

  const datasetId = (
    await owner.api.post<{ result: { dataset_id: string } }>(CREATE_DATASET, {
      dataset_name: `${prefix}-ds`,
      number_of_rows: 1,
      number_of_columns: 1,
    })
  ).result.dataset_id;

  const rowId = randomUUID();
  await owner.api.post(`/model-hub/develops/${datasetId}/add_rows/`, {
    rows: [
      {
        id: rowId,
        cells: [{ column_name: 'Column 1', value: `${prefix}-row-value` }],
      },
    ],
  });

  const labelId = (
    await owner.api.post<{ result: { id: string } }>('/model-hub/annotations-labels/', {
      name: `${prefix}-label`,
      type: 'star',
      settings: { no_of_stars: 5 },
    })
  ).result.id;

  // The owner stays in annotator_ids (manager role only) so it keeps managing the
  // queue; it is not listed as an assignee in the bulk-assign dialog.
  const queue = await owner.api.post<{ id: string }>(QUEUES, {
    name: `${prefix}-queue`,
    auto_assign: false,
    assignment_strategy: 'manual',
    annotations_required: 1,
    requires_review: false,
    label_ids: [labelId],
    annotator_ids: [owner.userId, alice.userId, bob.userId],
    annotator_roles: {
      [owner.userId]: ['manager'],
      [alice.userId]: ['annotator'],
      [bob.userId]: ['annotator'],
    },
  });

  await owner.api.post(`${QUEUES}${queue.id}/items/add-items/`, {
    items: [{ source_type: 'dataset_row', source_id: rowId }],
  });

  const seededItems = await scopeProbe.pg<{ id: string }>(
    'SELECT id FROM model_hub_queueitem WHERE queue_id = $1 AND NOT deleted',
    [queue.id],
  );
  expect(seededItems).toHaveLength(1);
  const itemId = seededItems[0].id;

  const context = await scopeActors.openContext(browser, owner);
  const page = await context.newPage();
  page.setDefaultTimeout(UI_READY);

  await page.goto(`/dashboard/annotations/queues/${queue.id}`);
  // setDefaultTimeout does not cover expect(); the lazy queue route can take
  // over 10 s to boot on a cold CI stack, so the first UI waits get UI_READY.
  await expect(page.getByText(`${prefix}-queue`)).toBeVisible({ timeout: UI_READY });

  // Select the single queue item row (AG Grid renders div rows, keyed by item id).
  const rowCheckbox = page
    .locator(`.ag-row[row-id="${itemId}"] [col-id="ag-Grid-SelectionColumn"]`)
    .getByRole('checkbox');
  await expect(rowCheckbox).toBeVisible({ timeout: UI_READY });
  await rowCheckbox.check();

  const assignSelectedBtn = page.getByRole('button', { name: /Assign Selected \(1\)/i });
  await expect(assignSelectedBtn).toBeVisible();
  await assignSelectedBtn.click();

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();

  const aliceCheckbox = dialog.getByLabel(new RegExp(alice.email.split('@')[0], 'i'));
  const bobCheckbox = dialog.getByLabel(new RegExp(bob.email.split('@')[0], 'i'));
  await expect(aliceCheckbox).toBeVisible();
  await expect(bobCheckbox).toBeVisible();

  await aliceCheckbox.check();
  await bobCheckbox.check();
  await expect(aliceCheckbox).toBeChecked();
  await expect(bobCheckbox).toBeChecked();

  // Remove bob from the queue via API while the bulk-assign dialog remains open.
  // The owner is listed again so it keeps its manager role.
  await owner.api.patch(`${QUEUES}${queue.id}/`, {
    annotator_ids: [owner.userId, alice.userId],
    annotator_roles: {
      [owner.userId]: ['manager'],
      [alice.userId]: ['annotator'],
    },
  });

  // Trigger a window-focus refetch so the open dialog receives updated queue
  // membership. TanStack Query v5 listens for `visibilitychange` on window (not
  // `focus`), and the queue detail query has staleTime 0. Match only the detail
  // path, not /items/ or /progress/.
  const queueRefresh = page.waitForResponse(
    resp =>
      resp.request().method() === 'GET' &&
      resp.status() === 200 &&
      new URL(resp.url()).pathname.endsWith(`${QUEUES}${queue.id}/`),
  );
  await page.evaluate(() => window.dispatchEvent(new Event('visibilitychange')));
  await queueRefresh;

  await expect(bobCheckbox).toHaveCount(0);
  await expect(aliceCheckbox).toBeChecked();

  const assignBtn = dialog.getByRole('button', { name: /^Assign$/i });
  await expect(assignBtn).toBeEnabled();

  const assignRequestPromise = page.waitForRequest(
    req => req.url().includes(`${QUEUES}${queue.id}/items/assign/`) && req.method() === 'POST',
  );
  const assignResponsePromise = page.waitForResponse(
    resp => resp.url().includes(`${QUEUES}${queue.id}/items/assign/`) && resp.request().method() === 'POST',
  );

  await assignBtn.click();
  const assignReq = await assignRequestPromise;
  const assignResp = await assignResponsePromise;
  expect(assignResp.status()).toBe(200);

  const sentBody = assignReq.postDataJSON() as { user_ids?: string[]; action?: string };
  expect(sentBody.user_ids).toEqual([alice.userId]);
  expect(sentBody.action).toBe('set');

  await expect(dialog).toBeHidden();

  // Verify via API that only alice is assigned and bob has no assignment.
  const listResp = await owner.api.get<{ results?: QueueItemRow[] } | QueueItemRow[]>(
    `${QUEUES}${queue.id}/items/`,
  );
  const rows = Array.isArray(listResp) ? listResp : (listResp.results ?? []);
  const target = rows.find(r => r.id === itemId);
  expect(target).toBeDefined();
  const assignedIds = (target?.assigned_users ?? []).map(u => String(u.user_id ?? u.id));
  expect(assignedIds).toEqual([alice.userId]);
  expect(assignedIds).not.toContain(bob.userId);

  // Verify in Postgres that bob has zero active assignments on this queue item.
  // assigned_users goes through QueueItemAssignment, whose rows are soft-deleted.
  const dbAssignments = await scopeProbe.pg<{ user_id: string }>(
    'SELECT user_id::text AS user_id FROM model_hub_queueitemassignment WHERE queue_item_id = $1 AND NOT deleted',
    [itemId],
  );
  expect(dbAssignments.map(r => r.user_id)).toEqual([alice.userId]);
});
