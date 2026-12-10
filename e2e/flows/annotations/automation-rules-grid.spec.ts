import { test, expect as baseExpect } from '../../lib/fixtures';
import type { Response as PwResponse } from '@playwright/test';
import { flowAnnotation } from '../../lib/flow-meta';

// Seed routes and bodies as the queue item resize flow pins them
// (queue-items-column-resize.spec.ts:8-10, 84-103).
const QUEUES = '/model-hub/annotation-queues/';
const LABELS = '/model-hub/annotations-labels/';
const DATASETS = '/model-hub/develops/';
// frontend/src/routes/paths.js annotations.queueDetail, as pinned in queue-items-column-resize.spec.ts:11-12.
const QUEUE_PAGE = '/dashboard/annotations/queues/';
// Browser first-paint budget, per e2e/README.md "Writing a flow".
const UI_READY = 60_000;
const expect = baseExpect.configure({ timeout: UI_READY });
// Rules routes: futureagi/model_hub/urls.py:280-292 registers automation-rules under
// annotation-queues/<uuid:queue_id>/; frontend/src/api/annotation-queues/annotation-queues.js:93-101
// builds the same list and detail paths. Only the Rules tab's grid is mounted on that tab
// (queue-detail-view.jsx:569-576), so these rows are the rules grid's rows.
const ROWS = '.ag-center-cols-container .ag-row';
// automation-rules-tab.jsx:329 header, :330-337 add button, :304-312 empty state (EmptyContent renders
// title and description as text: frontend/src/components/empty-content/empty-content.jsx:77-105).
const HEADER = 'Automation Rules';
const ADD_RULE = 'Add Rule';
const EMPTY_TITLE = 'No automation rules configured.';
const EMPTY_DESCRIPTION = 'Create a rule to automatically add items to this queue.';
// frontend/src/sections/annotations/queues/view/create-rule-dialog.jsx:957 dialog title, :976-988 name
// field, :1078-1086 submit; source and trigger labels from frontend/src/sections/annotations/queues/constants.js:66, 74.
const CREATE_DIALOG = 'Create Automation Rule';
const SOURCE_LABEL = 'Dataset Row';
const TRIGGER_LABEL = 'Manually';
// Wire values behind those labels (constants.js:66, 74). The grid's Source cell prints the raw
// source_type, not the label (automation-rules-tab.jsx:72-81); TH-14656 will change that text later.
const SOURCE_VALUE = 'dataset_row';
const TRIGGER_VALUE = 'manual';
// automation-rules-tab.jsx:126: a rule that never ran.
const NEVER = 'Never';
// automation-rules-tab.jsx:421-422: the delete confirmation's title and copy.
const DELETE_TITLE = 'Delete Automation Rule';
const deleteCopy = (name: string) =>
  `Are you sure you want to delete the rule "${name}"? This action cannot be undone.`;
// Methods that change state; the recorder keeps every one sent under the queue's rules path.
const WRITE_METHODS = ['POST', 'PUT', 'PATCH', 'DELETE'];

type Envelope<T> = { result: T };
type UserRow = { id: string };
type ItemRow = { id: string };
// futureagi/model_hub/models/annotation_queues.py:1008-1045 (AutomationRule, no db_table, so the
// default model_hub_automationrule) plus BaseModel's deleted, deleted_at and updated_at
// (futureagi/tfc/utils/base_model.py:106-114).
type RuleRow = { id: string; name: string; queue_id: string; source_type: string; trigger_frequency: string;
  enabled: boolean; organization_id: string; created_by_id: string | null; deleted: boolean;
  deleted_at: Date | null; trigger_count: number; last_triggered_at: Date | null; updated_at: Date };
// AutomationRuleSerializer fields (futureagi/model_hub/serializers/annotation_queues.py:1990-2019), the ones read here.
type ListedRule = { id: string; name: string; source_type: string; trigger_frequency: string; enabled: boolean;
  trigger_count: number; last_triggered_at: string | null };
// The list is the raw DRF page plus total_pages and current_page (futureagi/tfc/utils/pagination.py:9-18),
// with no result envelope; the tab reads it as-is (automation-rule-list-read.js:33-37).
type RulePage = { count: number; next: string | null; previous: string | null; total_pages: number;
  current_page: number; results: ListedRule[] };
type Write = { method: string; path: string; body: unknown };

const pageSummary = (p: RulePage) => ({ count: p.count, ids: p.results.map(r => r.id),
  total_pages: p.total_pages, current_page: p.current_page });
// An empty Django page still has one page (Paginator.num_pages), which is also what the
// tab's reader requires for count 0 (automation-rule-list-read.js:38-40, 58).
const EMPTY_PAGE = { count: 0, ids: [], total_pages: 1, current_page: 1 };
const listedFields = (r: ListedRule) => ({ id: r.id, name: r.name, source_type: r.source_type,
  trigger_frequency: r.trigger_frequency, enabled: r.enabled, trigger_count: r.trigger_count,
  last_triggered_at: r.last_triggered_at });
const responseTo = (method: string, path: string) => (r: PwResponse) =>
  r.request().method() === method && new URL(r.url()).pathname === path;

test('ANNOT-E2E-009: queue managers add, switch off and on, and delete an automation rule in the Rules tab', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-009', area: 'annotations',
    userGoal: 'A queue manager opens a queue\'s Rules tab, sees it has no automation rules, adds one, turns it off and back on, and deletes it, and the tab returns to its empty state.',
    steps: [
      'seed a numeric label, a one-row synthetic dataset with a minted name and a manual queue through public APIs; the actor creates the queue and so manages it',
      'open the queue and click the Rules tab',
      'see the Automation Rules header, Add Rule, and the empty state No automation rules configured. / Create a rule to automatically add items to this queue.',
      'click Add Rule, type the minted rule name, choose Source type Dataset Row and the minted dataset, leave Trigger at Manually, and click Create Rule',
      'see exactly one row: the minted name, source dataset_row, the Enabled switch on, Trigger Manually, Triggers 0 and Last Triggered Never',
      'turn the row\'s Enabled switch off and see the switch off and Run Now disabled',
      'turn it back on and see the switch on and Run Now enabled',
      'click the row\'s delete control, see the Delete Automation Rule confirmation naming the rule, and click Delete',
      'see the empty state again, and still see it after a reload',
    ],
    backendChecks: [
      'before any rule exists, PG model_hub_automationrule has no row (deleted or not) for the minted queue, the rules list API the tab calls returns count 0, and the tab shows the empty state',
      'Create Rule sends exactly one POST to /model-hub/annotation-queues/<queue>/automation-rules/ with the dialog\'s body (the minted name, source_type dataset_row, trigger_frequency manual, conditions scoped to the minted dataset, enabled true) and gets 201',
      'PG model_hub_automationrule then holds exactly one row for the queue, with the minted name, dataset_row, manual, enabled, the actor\'s organization and user, not deleted, trigger_count 0 and never triggered',
      'the rules list API returns exactly that rule, and the grid shows exactly one row reading its name, dataset_row, Manually, 0 and Never, with the Enabled switch on',
      'turning Enabled off sends exactly one PATCH {enabled: false} to the rule and turning it on sends exactly one PATCH {enabled: true}; after each, PG enabled matches and every other column except updated_at is unchanged, and the row\'s switch and Run Now follow',
      'confirming Delete sends exactly one DELETE to the rule and gets 204; PG soft-deletes the row (deleted true, deleted_at set, row kept), the list API returns count 0, and the tab shows the empty state again, also after a reload',
      'the browser never POSTs to the rule\'s evaluate/ endpoint, and the queue gains no items in PG model_hub_queueitem',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seed (3 API calls and one PG read, about 20 s) + seven UI_READY steps (7 x 60 = 420 s)
  // + 30 s headroom = 470 s.
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);
  // The rule grid's minimum widths add up to 990 px (automation-rules-tab.jsx:215-268); at this
  // width every column, actions included, renders without horizontal scroll.
  await page.setViewportSize({ width: 1440, height: 900 });
  const prefix = `e2e-annot9-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `${prefix}-dataset`;
  const ruleName = `${prefix}-rule`;

  // Seed. create-dataset-manually stores source BUILD (futureagi/model_hub/views/develop_dataset.py:5566-5573),
  // which the dialog's dataset list includes (develop_dataset.py:4528-4539).
  const label = (await actor.api.post<Envelope<{ id: string }>>(LABELS, {
    name: `${prefix}-label`, type: 'numeric', allow_notes: false,
    settings: { min: 0, max: 100, step_size: 1, display_type: 'slider' },
  })).result;
  const datasetId = (await actor.api.post<Envelope<{ dataset_id: string }>>(`${DATASETS}create-dataset-manually/`, {
    dataset_name: datasetName, number_of_rows: 1, number_of_columns: 1,
  })).result.dataset_id;
  // Queue create returns the object directly, with no result envelope. The creator becomes its
  // manager, and only managers see the Rules tab (queue-detail-view.jsx:142, 177-187, 543).
  // No items are added: check 7 needs the queue to start empty.
  const queue = await actor.api.post<{ id: string }>(QUEUES, {
    name: `${prefix}-queue`, auto_assign: false, assignment_strategy: 'manual', annotations_required: 1,
    requires_review: false, label_ids: [label.id],
  });
  // As digest-email-links.spec.ts:37-38 reads the actor's user id.
  const users = await probe.pg<UserRow>('SELECT id FROM accounts_user WHERE email = $1', [actor.email]);
  expect(users).toHaveLength(1);
  const userId = users[0].id;
  const rulesPath = `${QUEUES}${queue.id}/automation-rules/`;
  await testInfo.attach('seeded-ids', { contentType: 'application/json', body: JSON.stringify({
    queueId: queue.id, datasetId, labelId: label.id, userId, datasetName, ruleName,
    organizationId: actor.organizationId, workspaceId: actor.workspaceId,
  }) });

  // No deleted filter: check 1 sees no row at all, check 6 sees the soft-deleted one.
  const readRules = () => probe.pg<RuleRow>(
    `SELECT id, name, queue_id, source_type, trigger_frequency, enabled, organization_id, created_by_id,
            deleted, deleted_at, trigger_count, last_triggered_at, updated_at
     FROM model_hub_automationrule WHERE queue_id = $1 ORDER BY created_at`, [queue.id]);
  // model_hub_queueitem as read in queue-items-column-resize.spec.ts:117-119; any row, deleted or not.
  const readItems = () => probe.pg<ItemRow>('SELECT id FROM model_hub_queueitem WHERE queue_id = $1', [queue.id]);

  // Recorders: every write under this queue's rules path (checks 2, 5, 6), and every POST to a
  // rule's evaluate/ action (check 7; annotation-queues.js:102-109, 1648-1656).
  const writes: Write[] = [];
  const evaluates: string[] = [];
  page.on('request', req => {
    const path = new URL(req.url()).pathname;
    if (!path.startsWith(rulesPath)) return;
    if (WRITE_METHODS.includes(req.method())) writes.push({ method: req.method(), path, body: req.postDataJSON() });
    if (req.method() === 'POST' && path.endsWith('/evaluate/')) evaluates.push(`${req.method()} ${path}`);
  });

  // queue-detail-view.jsx:539-543: the tab is labelled Rules.
  const rulesTab = page.getByRole('tab', { name: 'Rules', exact: true });
  const emptyTitle = page.getByText(EMPTY_TITLE, { exact: true });
  const emptyDescription = page.getByText(EMPTY_DESCRIPTION, { exact: true });
  const rows = page.locator(ROWS);

  const listParams = await test.step('open the Rules tab and see no automation rules', async () => {
    const listed = page.waitForResponse(responseTo('GET', rulesPath), { timeout: UI_READY });
    await page.goto(`${QUEUE_PAGE}${queue.id}`);
    await rulesTab.click();
    const res = await listed;
    expect(res.status(), 'backend check 1: list status').toBe(200);
    // annotation-queues.js:1556-1562 sends page and limit only; limit is AUTOMATION_RULE_LIST_PAGE_SIZE
    // (frontend/src/config/runtime_limits.js:341-345), read back here rather than pinned.
    const params = Object.fromEntries(new URL(res.url()).searchParams);
    expect(params).toEqual({ page: '1', limit: expect.stringMatching(/^[1-9][0-9]*$/) });
    expect(pageSummary((await res.json()) as RulePage), 'backend check 1: list the tab reads').toEqual(EMPTY_PAGE);
    expect(await readRules(), 'backend check 1: no rule row for the queue').toEqual([]);
    expect(pageSummary(await actor.api.get<RulePage>(rulesPath, params)), 'backend check 1: list API')
      .toEqual(EMPTY_PAGE);
    await expect(page.getByText(HEADER, { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: ADD_RULE, exact: true })).toBeVisible();
    await expect(emptyTitle).toBeVisible();
    await expect(emptyDescription).toBeVisible();
    await expect(rows).toHaveCount(0);
    return params;
  }, { timeout: UI_READY });

  // The dialog's body: create-rule-dialog.jsx:912-920, with queueId stripped by the mutation
  // (annotation-queues.js:1595-1596). conditions come from the dataset branch of buildConditionsForRule
  // (frontend/src/sections/annotations/queues/utils/automation-rule-utils.js:223-235): the default
  // dataset filter has column_id '' (:32-40), so isDatasetFilterValid drops it (:68-72) and filter is [];
  // scope.dataset_id is the picked option's dataset_id (getDatasetOptionId, :19-21), because the queue
  // has no dataset of its own and is not a default queue (resolveRuleScopeId, :23-26).
  const createBody = {
    name: ruleName, source_type: SOURCE_VALUE, trigger_frequency: TRIGGER_VALUE,
    conditions: { operator: 'and', filter: [], scope: { dataset_id: datasetId } }, enabled: true,
  };

  const { ruleId, created } = await test.step('create a rule in the Add Rule dialog', async () => {
    await page.getByRole('button', { name: ADD_RULE, exact: true }).click();
    const dialog = page.getByRole('dialog', { name: CREATE_DIALOG, exact: true });
    await expect(dialog).toBeVisible();
    // Existing hook on the name input (create-rule-dialog.jsx:987). The label text also matches
    // the submit wrapper's aria-label "Enter a rule name", so a label lookup is ambiguous.
    await dialog.getByTestId('automation-rule-name-input').fill(ruleName);
    // Existing hook on the Select's display element (create-rule-dialog.jsx:1005-1009); its menu
    // renders in a portal, so the option is found on the page.
    const sourceSelect = dialog.getByTestId('automation-rule-source-select');
    await sourceSelect.click();
    await page.getByRole('option', { name: SOURCE_LABEL, exact: true }).click();
    await expect(sourceSelect).toHaveText(SOURCE_LABEL);
    // create-rule-dialog.jsx:140-182: the Dataset Autocomplete, options from get-datasets-names (:108-115).
    // exact keeps it apart from the Source type control, whose name now includes "Dataset Row".
    const datasetBox = dialog.getByRole('combobox', { name: 'Dataset', exact: true });
    await datasetBox.fill(datasetName);
    await page.getByRole('option', { name: datasetName, exact: true }).click();
    await expect(datasetBox).toHaveValue(datasetName);
    // Trigger is left at its default (create-rule-dialog.jsx:877; hook :1028-1032).
    await expect(dialog.getByTestId('automation-rule-trigger-select')).toHaveText(TRIGGER_LABEL);
    const submit = dialog.getByRole('button', { name: 'Create Rule', exact: true });
    await expect(submit).toBeEnabled();
    const posted = page.waitForResponse(responseTo('POST', rulesPath), { timeout: UI_READY });
    await submit.click();
    const res = await posted;
    expect(res.request().postDataJSON(), 'backend check 2: the dialog\'s create body').toEqual(createBody);
    expect(res.status(), 'backend check 2: create status').toBe(201);
    expect(writes, 'backend check 2: exactly one write, the create POST')
      .toEqual([{ method: 'POST', path: rulesPath, body: createBody }]);
    // The 201 body is the raw serializer data (views/annotation_queues.py:8464-8489, 8509-8524).
    const id = ((await res.json()) as { id: string }).id;
    await expect(dialog).toBeHidden();
    // perform_create commits before the 201 returns, so no poll.
    const stored = await readRules();
    expect(stored, 'backend check 3: one stored rule for the queue').toEqual([{
      id, name: ruleName, queue_id: queue.id, source_type: SOURCE_VALUE, trigger_frequency: TRIGGER_VALUE,
      enabled: true, organization_id: actor.organizationId, created_by_id: userId, deleted: false,
      deleted_at: null, trigger_count: 0, last_triggered_at: null, updated_at: expect.any(Date),
    }]);
    await testInfo.attach('created-rule', { contentType: 'application/json',
      body: JSON.stringify({ ruleId: id, row: stored[0] }) });
    return { ruleId: id, created: stored[0] };
  }, { timeout: UI_READY });

  const rulePath = `${rulesPath}${ruleId}/`;
  // Every write the flow expects, in order: the create, the two toggles, the delete (no body,
  // annotation-queues.js:1630-1636).
  const createWrite = { method: 'POST', path: rulesPath, body: createBody };
  const offWrite = { method: 'PATCH', path: rulePath, body: { enabled: false } };
  const onWrite = { method: 'PATCH', path: rulePath, body: { enabled: true } };
  const deleteWrite = { method: 'DELETE', path: rulePath, body: null };
  // getRowId is data.id (automation-rules-tab.jsx:302); column ids are the field names (:215-268).
  const row = page.locator(`${ROWS}[row-id="${ruleId}"]`);
  // MUI Switch renders an input type=checkbox (automation-rules-tab.jsx:83-94); its cell does not
  // open the edit dialog (:295-299).
  const enabledSwitch = row.locator('[col-id="enabled"]').getByRole('checkbox');
  // automation-rules-tab.jsx:132-173: disabled while the rule is off.
  const runNow = row.getByRole('button', { name: 'Run Now', exact: true });

  await test.step('read the new rule in the grid', async () => {
    const api = await actor.api.get<RulePage>(rulesPath, listParams);
    expect({ count: api.count, rules: api.results.map(listedFields) }, 'backend check 4: list API').toEqual({
      count: 1, rules: [{ id: ruleId, name: ruleName, source_type: SOURCE_VALUE, trigger_frequency: TRIGGER_VALUE,
        enabled: true, trigger_count: 0, last_triggered_at: null }],
    });
    await expect(page.locator(`${ROWS} [col-id="name"]`), 'backend check 4: grid rule names').toHaveText([ruleName]);
    await expect(rows, 'backend check 4: grid row count').toHaveCount(1);
    await expect(row.locator('[col-id="source_type"]')).toHaveText(SOURCE_VALUE);
    await expect(row.locator('[col-id="trigger_frequency"]')).toHaveText(TRIGGER_LABEL);
    await expect(row.locator('[col-id="trigger_count"]')).toHaveText('0');
    await expect(row.locator('[col-id="last_triggered_at"]')).toHaveText(NEVER);
    await expect(enabledSwitch).toBeChecked();
    await expect(runNow).toBeEnabled();
    await expect(emptyTitle).toBeHidden();
  }, { timeout: UI_READY });

  // automation-rules-tab.jsx:288-289 sends { enabled: !rule.enabled } through annotation-queues.js:1611-1618.
  // The switch is controlled by the row data, so it only moves after the PATCH and the list refetch;
  // waiting for it before the second click keeps the second PATCH from reading stale data.
  await test.step('turn the rule off', async () => {
    const patched = page.waitForResponse(responseTo('PATCH', rulePath), { timeout: UI_READY });
    await enabledSwitch.click();
    const res = await patched;
    expect(res.request().postDataJSON(), 'backend check 5: first PATCH body').toEqual({ enabled: false });
    expect(res.status(), 'backend check 5: first PATCH status').toBe(200);
    await expect(enabledSwitch, 'backend check 5: the switch follows, off').not.toBeChecked();
    // The actions column's field (actions) holds no value, so this also proves the grid re-renders that
    // cell when only enabled changes (automation-rules-tab.jsx:135, 260-268).
    await expect(runNow, 'backend check 5: Run Now follows, disabled').toBeDisabled();
    expect(writes, 'backend check 5: one PATCH after the create').toEqual([createWrite, offWrite]);
    expect(await readRules(), 'backend check 5: PG after turning off')
      .toEqual([{ ...created, enabled: false, updated_at: expect.any(Date) }]);
  }, { timeout: UI_READY });

  await test.step('turn the rule back on', async () => {
    const patched = page.waitForResponse(responseTo('PATCH', rulePath), { timeout: UI_READY });
    await enabledSwitch.click();
    const res = await patched;
    expect(res.request().postDataJSON(), 'backend check 5: second PATCH body').toEqual({ enabled: true });
    expect(res.status(), 'backend check 5: second PATCH status').toBe(200);
    await expect(enabledSwitch, 'backend check 5: the switch follows, on').toBeChecked();
    await expect(runNow, 'backend check 5: Run Now follows, enabled').toBeEnabled();
    expect(writes, 'backend check 5: exactly two PATCHes, off then on').toEqual([createWrite, offWrite, onWrite]);
    expect(await readRules(), 'backend check 5: PG after turning back on')
      .toEqual([{ ...created, updated_at: expect.any(Date) }]);
  }, { timeout: UI_READY });

  await test.step('delete the rule and see the empty state', async () => {
    // Row actions are opacity 0 until the row is hovered (frontend/src/theme/overrides/components/
    // css-baseline.js:26-40); hover first, as the item grid's Remove item step does.
    await row.hover();
    // The delete IconButton has no accessible name (automation-rules-tab.jsx:175-185), so it is the
    // actions cell's one button that is not Run Now.
    const deleteButton = row.locator('[col-id="actions"]').getByRole('button').filter({ hasNotText: 'Run Now' });
    await expect(deleteButton).toHaveCount(1);
    await deleteButton.click();
    // ConfirmDialog puts a Close dialog button inside its title (frontend/src/components/custom-dialog/
    // confirm-dialog.jsx:34-56), so the dialog is found by its title text, not an exact accessible name.
    const confirm = page.getByRole('dialog').filter({ has: page.getByText(DELETE_TITLE, { exact: true }) });
    await expect(confirm.getByText(deleteCopy(ruleName), { exact: true })).toBeVisible();
    const deleted = page.waitForResponse(responseTo('DELETE', rulePath), { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Delete', exact: true }).click();
    const res = await deleted;
    expect(res.status(), 'backend check 6: delete status').toBe(204);
    expect(writes, 'backend check 6: exactly one DELETE after the create and two PATCHes')
      .toEqual([createWrite, offWrite, onWrite, deleteWrite]);
    // DRF destroy -> BaseModel.delete sets deleted and deleted_at and saves (base_model.py:164-167).
    expect(await readRules(), 'backend check 6: PG soft-deletes and keeps the row')
      .toEqual([{ ...created, deleted: true, deleted_at: expect.any(Date), updated_at: expect.any(Date) }]);
    expect(pageSummary(await actor.api.get<RulePage>(rulesPath, listParams)), 'backend check 6: list API')
      .toEqual(EMPTY_PAGE);
    await expect(confirm).toBeHidden();
    await expect(emptyTitle).toBeVisible();
    await expect(emptyDescription).toBeVisible();
    await expect(rows).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('reload and still see the empty state', async () => {
    // The active tab is component state (queue-detail-view.jsx:84), so a reload opens Items again.
    await page.reload();
    const listed = page.waitForResponse(responseTo('GET', rulesPath), { timeout: UI_READY });
    await rulesTab.click();
    const res = await listed;
    expect(res.status(), 'backend check 6: list status after reload').toBe(200);
    expect(pageSummary((await res.json()) as RulePage), 'backend check 6: list the tab reads after reload')
      .toEqual(EMPTY_PAGE);
    await expect(emptyTitle).toBeVisible();
    await expect(emptyDescription).toBeVisible();
    await expect(rows).toHaveCount(0);
    expect(writes, 'backend check 6: the reload sent no write').toEqual([createWrite, offWrite, onWrite, deleteWrite]);
    expect(evaluates, 'backend check 7: no POST to evaluate/').toEqual([]);
    expect(await readItems(), 'backend check 7: the queue has no items').toEqual([]);
  }, { timeout: UI_READY });
});
