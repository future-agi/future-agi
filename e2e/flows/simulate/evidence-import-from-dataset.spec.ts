import type { Page, Request } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';

// Coverage this flow does not claim, and what covers it instead:
// - A JSON-messages conversation cell, a row whose cell does not parse, a plain-text request, a
//   deleted row or dataset, the import's size budget, and the org and workspace fence: the
//   backend's simulate/tests/test_evidence_datasets.py.
// - Select all, more than 20 rows, the 2,000-row cap, a media column never offered a role, and
//   a role held once: DevelopDataSelectionActive.evidence.test.jsx, DatasetPanel.test.tsx and
//   CreateEnvironmentTestDialog.test.jsx.
// - The builder's draft and the add to the suite: as in SIM-E2E-003 and SIM-E2E-004, this stack
//   starts no sandbox, so the draft POST is stubbed in the browser (FAKE below);
//   test_evidence_drafts.py drafts a dataset import. With nothing drafted the drawer's Review
//   stays disabled, so the review is reached as a person reaches it then: close the drafting
//   view, Resume the import. The review's own layout: the review flows.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. tick the decoy row too in the drawer: the POST names three rows.
// 2. leave intent on Ignore: the stored persona list is empty.
// 3. seed the second chat as JSON cut short: the POST is unchanged, but its case cannot be
//    fingerprinted, so it is stored with a blank digest.
// 4. read the dataset's own cells instead of the import's rows: the first ask is found, which
//    proves the probe reads the text it searches.
// 5. seed the first chat without the email: the row reads without it and no finding names it.
// 6. skip the cell edit: the edited row does not read as changed.
// 7. hand the dialog's Continue a different environment id: the URL leaves the seeded
//    environment.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Copy, pinned from frontend/src/sections/simulate/environments/evidence/evidence.constants.js
// (EVIDENCE_COPY.action, datasetDialogBody, continue) and importCopy.ts (DATASET_COPY.continue,
// roleFor, ROLE_LABELS, SETTINGS_COPY.create).
const ACTION = 'Create environment test';
const DIALOG_BODY = 'Pick the environment these rows test. You set what each column becomes there.';
const CONTINUE = 'Continue';
const PICK_ROWS = 'Continue with 2 rows';
const CREATE = 'Create 2 drafts';
const roleFor = (column: string) => `What ${column} becomes`;
// The drawer's subtitle, pinned from AddScenariosDrawer.jsx: on screen while the drawer is open.
const DRAWER = /Add the ones it couldn't work out from your agent/;
// The persona role's label note, pinned from simulate/pydantic_schemas/evidence_import.py.
const PERSONA_NOTE = 'Who the caller is: a fact the simulated caller plays.';
// Routes, pinned from model_hub/urls.py and simulate/views/harness_environment.py.
const CREATE_DATASET = '/model-hub/develops/create-empty-dataset/';
const addColumns = (dataset: string) => `/model-hub/develops/${dataset}/add_columns/`;
const addRows = (dataset: string) => `/model-hub/develops/${dataset}/add_rows/`;
const updateCell = (dataset: string) => `/model-hub/develops/${dataset}/update_cell_value/`;
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const draft = (env: string, id: string) => `${imports(env)}${id}/draft/`;

interface Case {
  id: string;
  source_id: string;
  status: string;
  changed_since_import: boolean | null;
  transcript: { status: string; turns: { role: string; text: string }[] };
  labels: { status: string; labels: { name: string; kind: string; value: unknown; notes: string; target: string }[] };
  expected_outcome: { status: string; reason: string; text: string };
}
interface Bundle {
  id: string;
  source_kind: string;
  dataset_id: string | null;
  production: boolean;
  cases: Case[];
  redaction: { method: string; total: number;
    findings: { case_id: string; part: string; value: string; replacement: string }[] };
}

/** FAKE: this stack starts no sandbox, so the browser's one POST to an import's draft route is
 * answered here and never reaches the server. Every other request goes to the real backend. */
async function stubDrafting(page: Page, env: string): Promise<void> {
  await page.route(
    (url) => url.pathname.startsWith(imports(env)) && url.pathname.endsWith('/draft/'),
    (route) => (route.request().method() === 'POST'
      ? route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
      : route.continue()),
  );
}

test(
  'SIM-E2E-005: a person picks dataset rows, lands in the environment\'s Add scenarios drawer with them ticked, sets each column\'s role there and drafts them as evidence read live from the dataset',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-005',
      area: 'simulate',
      userGoal:
        "A person picks rows in a dataset, chooses only the environment, then in that environment's Add scenarios drawer says what each column becomes and drafts the rows as evidence read live from the dataset",
      steps: [
        'seed a built, versioned environment (lib/environment-seed.ts) and a dataset with text columns chat, intent and expected, and three rows',
        'open the dataset and tick the two rows whose chat holds a minted ask',
        'choose Create environment test, pick the environment and Continue',
        "land in the environment's Add scenarios drawer on the dataset, with exactly the two rows ticked",
        "set chat to Caller's request and intent to Persona (expected is guessed as Expected outcome), pick the rows and create 2 drafts (drafting stubbed: no sandbox)",
        'see the drafting view stay in the drawer with nothing to review yet, and close it',
        "resume the import from Draft imports: its review opens on the Scenarios tab",
        "edit one picked row's expected cell through the dataset API and read the import again",
      ],
      backendChecks: [
        "from the Create click on, the only mutating /simulate/ requests are one POST to the environment evidence-imports route, answered 201, naming the dataset, the two ticked rows, selected_all_rows false and the three columns' roles, with no goal and no production, then one POST to that import's draft route with all_pending",
        'simulate_evidence_import has one row for the actor org and the seeded environment: source_kind dataset, no project, the seeded dataset, not declared production, goal reproduce, starting_data synthetic, with the roles stored as conversation chat, persona [intent] and expected expected; its two cases are pending, store no transcript and carry a 64-character digest',
        'no simulate_evidence_import or simulate_evidence_import_case row holds the minted asks, email or expected text',
        'the bundle read again shows the first row as the dataset holds it now, a transcript finding that replaces the minted email with <EMAIL_ADDRESS>, the intent cell as a persona label on the row, the minted expected text as the expected outcome, and is not production',
        'after the cell edit the bundle says only the edited row changed since import, and shows its new expected text',
        'from the Continue click on, the URL stays on the environment at every step: the drawer never navigates away',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding + nine UI_READY browser steps (grid, two ticks, dialog, drawer, settings,
    // drafting, strip, review).
    test.setTimeout(480_000);
    // Hex, not base 36 or decimal: the redaction model reads base-36 letter runs as names and
    // 13-digit runs as phone numbers, which would add findings the assertion below does not expect.
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(16)}`;
    const asks = [`e2e-ask-${suffix}-a`, `e2e-ask-${suffix}-b`];
    const decoy = `e2e-decoy-${suffix}`;
    const email = `e2e-${suffix}@example.com`;
    const expected = [`e2e-expected-${suffix}-a`, `e2e-expected-${suffix}-b`];
    const edited = `${expected[0]}-edited`;
    const rowIds = [randomUUID(), randomUUID(), randomUUID()];
    const datasetName = `e2e-sim5-${suffix}`;

    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim5-env-${suffix}`,
    });
    const env = environment.environmentId;
    await stubDrafting(page, env);

    // Bodies pinned from model_hub/serializers/contracts.py: CreateEmptyDatasetRequestSerializer,
    // DatasetAddColumnsRequestSerializer ({name, data_type} read by AddColumnsView) and
    // DatasetAddRowsRequestSerializer (rows keep the id given; cells name their column).
    const created = await actor.api.post<{ result: { dataset_id: string } }>(CREATE_DATASET, {
      new_dataset_name: datasetName, row: 0,
    });
    const datasetId = created.result.dataset_id;
    await actor.api.post(addColumns(datasetId), {
      new_columns_data: ['chat', 'intent', 'expected'].map((name) => ({ name, data_type: 'text' })),
    });
    const row = (id: string, chat: string, intent: string, outcome: string) => ({
      id, cells: [{ column_name: 'chat', value: chat }, { column_name: 'intent', value: intent },
        { column_name: 'expected', value: outcome }],
    });
    await actor.api.post(addRows(datasetId), { rows: [
      row(rowIds[0], `User: ${asks[0]}: my refund never arrived, write to ${email}\nAgent: I have issued a second refund.`,
        'refund', expected[0]),
      row(rowIds[1], `User: ${asks[1]}: where is my parcel?\nAgent: It left the depot today.`, 'delivery', expected[1]),
      // The decoy: never ticked, so it must never be imported.
      row(rowIds[2], `User: ${decoy}: hello\nAgent: Hello.`, 'greeting', 'Say hello.'),
    ] });
    const columnRows = await probe.pg<{ id: string; name: string }>(
      'SELECT id::text, name FROM model_hub_column WHERE dataset_id = $1 AND deleted = false', [datasetId]);
    const column = Object.fromEntries(columnRows.map((one) => [one.name, one.id]));
    expect(Object.keys(column).sort()).toEqual(['chat', 'expected', 'intent']);
    await testInfo.attach('seeded', { contentType: 'application/json',
      body: JSON.stringify({ environment, datasetId, rowIds, column, asks, expected }) });

    await test.step('tick the two rows holding the asks', async () => {
      await page.goto(`/dashboard/develop/${datasetId}?tab=data`);
      // DevelopDataV2's getRowId is the row id, so each row is addressed by the id it was seeded with.
      for (const id of rowIds.slice(0, 2)) {
        const checkbox = page.locator(`.ag-row[row-id="${id}"] .ag-checkbox-input`).first();
        // AG Grid redraws the cell as it selects the row, so check()'s own read of
        // the old input can miss it; the selected row below is the assertion.
        await checkbox.click({ force: true, timeout: UI_READY });
        await expect(page.locator(`.ag-row.ag-row-selected[row-id="${id}"]`).first()).toBeVisible({ timeout: UI_READY });
      }
    });

    // Check 6, run after every step from Continue on: the drawer keeps the person on the
    // environment.
    const onEnvironment = () => expect(page).toHaveURL(
      new RegExp(`/simulate/environments/${env}\\?tab=scenarios(&|$)`), { timeout: UI_READY });
    const drawer = page.getByText(DRAWER);

    await test.step('pick the environment and continue', async () => {
      await page.getByRole('button', { name: ACTION }).click({ timeout: UI_READY });
      const dialog = page.getByRole('dialog').filter({ hasText: DIALOG_BODY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      // The dialog asks for the environment only: the columns are set in the drawer.
      await expect(dialog.getByRole('combobox')).toHaveCount(1);
      await dialog.getByRole('combobox', { name: 'Environment' }).click();
      await page.getByRole('option', { name: environment.name }).click();
      await dialog.getByRole('button', { name: CONTINUE }).click();
      await expect(page).toHaveURL(
        new RegExp(`/simulate/environments/${env}\\?tab=scenarios&add=dataset&dataset=${datasetId}$`),
        { timeout: UI_READY });
    });

    const tableRow = (text: string) => page.getByRole('row').filter({ hasText: text });
    await test.step('land in the drawer on the dataset with the two rows ticked', async () => {
      await expect(drawer).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(datasetName).first()).toBeVisible({ timeout: UI_READY });
      for (const ask of asks) {
        await expect(tableRow(ask).getByRole('checkbox')).toBeChecked({ timeout: UI_READY });
      }
      await expect(tableRow(decoy).getByRole('checkbox')).not.toBeChecked();
      await onEnvironment();
    });

    await test.step('say what each column becomes and pick the rows', async () => {
      // importCopy.ts guesses from the names: expected is the expected outcome; chat and intent
      // match no rule, so they start as Ignore.
      await expect(page.getByRole('combobox', { name: roleFor('expected') })).toHaveText('Expected outcome');
      await page.getByRole('combobox', { name: roleFor('chat') }).click();
      await page.getByRole('option', { name: "Caller's request" }).click();
      await page.getByRole('combobox', { name: roleFor('intent') }).click();
      await page.getByRole('option', { name: 'Persona' }).click();
      await page.getByRole('button', { name: PICK_ROWS }).click();
      await expect(page.getByText(`2 rows from ${datasetName}`)).toBeVisible({ timeout: UI_READY });
      await expect(drawer).toBeVisible();
      await onEnvironment();
    });

    // Check 1 records from here: every request the import makes.
    const sent: Request[] = [];
    page.on('request', (request) => sent.push(request));

    let bundle!: Bundle;
    await test.step('create the drafts', async () => {
      const answered = page.waitForResponse((r) => r.url().endsWith(imports(env))
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: CREATE }).click();
      const response = await answered;
      expect(response.status()).toBe(201);
      bundle = await response.json() as Bundle;
      // The drafting view stays in the drawer; Review waits for a first draft, which this
      // stack never makes.
      const drafting = page.getByTestId('drafting-progress');
      await expect(drafting).toBeVisible({ timeout: UI_READY });
      await expect(drafting.getByRole('button', { name: 'Review 0 drafts' })).toBeDisabled();
      await expect(page).not.toHaveURL(/[?&]import=/);
      await onEnvironment();
    });

    await test.step('close the drafting view and resume the import', async () => {
      // The drafting view's own Close, not SideDrawer's X beside it.
      await page.getByTestId('drafting-progress').getByRole('button', { name: 'Close' }).click();
      await expect(drawer).toBeHidden({ timeout: UI_READY });
      // Closing ends the hand-off: add= and dataset= leave the URL.
      await expect(page).toHaveURL(new RegExp(`/simulate/environments/${env}\\?tab=scenarios$`), { timeout: UI_READY });
      // Status copy pinned from EVIDENCE_COPY.importStatus in evidence.constants.js.
      const row = page.getByTestId(`draft-import-${bundle.id}`);
      await expect(row).toContainText('waiting to be drafted', { timeout: UI_READY });
      await row.getByRole('button', { name: 'Resume' }).click();
      await expect(page).toHaveURL(new RegExp(`/simulate/environments/${env}\\?tab=scenarios&import=${bundle.id}$`), { timeout: UI_READY });
      await expect(page.getByTestId('evidence-review')).toBeVisible({ timeout: UI_READY });
    });
    await testInfo.attach('import', { contentType: 'application/json', body: JSON.stringify({ importId: bundle.id }) });

    // Check 1.
    const mutating = sent.filter((r) => r.url().startsWith(E2E.apiUrl) && r.url().includes('/simulate/')
      && r.method() !== 'GET');
    expect(mutating.map((r) => `${r.method()} ${new URL(r.url()).pathname}`)).toEqual(
      [`POST ${imports(env)}`, `POST ${draft(env, bundle.id)}`]);
    const posted = mutating[0].postDataJSON() as { ids: string[] } & Record<string, unknown>;
    expect([...posted.ids].sort()).toEqual(rowIds.slice(0, 2).sort());
    expect(posted).toEqual({
      source_kind: 'dataset', dataset_id: datasetId, ids: posted.ids, selected_all_rows: false,
      columns: { roles: { [column.chat]: 'request', [column.intent]: 'persona', [column.expected]: 'expected' } },
      starting_data: 'synthetic', production: false,
    });
    expect(mutating[1].postDataJSON()).toEqual({ all_pending: true });

    // Check 2. The roles are stored as DatasetColumns (simulate/pydantic_schemas/evidence_import.py,
    // columns_from_roles): labels stays empty for a roles body.
    const rows = await probe.pg<{ organization_id: string; project_id: string | null; dataset_id: string;
      source_kind: string; declared_production: boolean; goal: string; starting_data: string;
      dataset_columns: string }>(
      `SELECT organization_id::text, project_id::text, dataset_id::text, source_kind, declared_production,
              goal, starting_data, dataset_columns::text FROM simulate_evidence_import WHERE environment_id = $1`, [env]);
    expect(rows.map(({ dataset_columns: _, ...rest }) => rest)).toEqual([{ organization_id: actor.organizationId,
      project_id: null, dataset_id: datasetId, source_kind: 'dataset', declared_production: false,
      goal: 'reproduce', starting_data: 'synthetic' }]);
    expect(JSON.parse(rows[0].dataset_columns)).toEqual({ conversation: column.chat, labels: [],
      expected: column.expected, account: [], persona: [column.intent], record: [] });
    // Drafting is stubbed, so the cases are as create left them.
    const cases = await probe.pg<{ source_id: string; status: string; stored: boolean; digest: number }>(
      `SELECT source_id, status, transcript IS NOT NULL AS stored, length(digest) AS digest
         FROM simulate_evidence_import_case WHERE evidence_import_id = $1 ORDER BY position`, [bundle.id]);
    expect(cases.map((one) => one.source_id).sort()).toEqual(rowIds.slice(0, 2).sort());
    expect(cases.map(({ source_id: _, ...rest }) => rest)).toEqual(
      [0, 1].map(() => ({ status: 'pending', stored: false, digest: 64 })));

    // Check 3: nothing of the rows is stored; they are read again on every view.
    const kept = await probe.pg<{ text: string }>(
      `SELECT row_to_json(i)::text AS text FROM simulate_evidence_import i WHERE i.id = $1
        UNION ALL
       SELECT row_to_json(c)::text FROM simulate_evidence_import_case c WHERE c.evidence_import_id = $1`, [bundle.id]);
    expect(kept).toHaveLength(3);
    for (const minted of [...asks, email, ...expected]) {
      expect(kept.map((one) => one.text).join('\n')).not.toContain(minted);
    }

    // Check 4: read again through the route the review reads. As for Observe, the review shows
    // the source as it is now and lists what redaction replaces before any of it becomes scenario
    // text (only a transcript, which has no source to read again, stores redacted text).
    const read = () => actor.api.get<Bundle>(`${imports(env)}${bundle.id}/`);
    const caseOf = (got: Bundle, rowId: string) => got.cases.find((one) => one.source_id === rowId)!;
    const again = await read();
    const first = caseOf(again, rowIds[0]);
    expect(first.transcript.turns.map((t) => [t.role, t.text])).toEqual([
      ['user', `${asks[0]}: my refund never arrived, write to ${email}`],
      ['agent', 'I have issued a second refund.'],
    ]);
    expect(again.redaction.findings.filter((one) => one.case_id === first.id && one.part === 'transcript')
      .map((one) => [one.value, one.replacement])).toEqual([[email, '<EMAIL_ADDRESS>']]);
    expect(first.labels.labels).toEqual(
      [{ name: 'intent', kind: 'text', value: 'refund', notes: PERSONA_NOTE, target: 'row' }]);
    expect(first.expected_outcome).toEqual({ status: 'present', reason: '', text: expected[0] });
    expect([again.source_kind, again.dataset_id, again.production]).toEqual(['dataset', datasetId, false]);

    // Body pinned from DatasetUpdateCellValueRequestSerializer: the call the dataset grid makes
    // on a committed edit (catalog-column-lifecycle.spec.ts captures it).
    await actor.api.post(updateCell(datasetId), { row_id: rowIds[0], column_id: column.expected, new_value: edited });

    // Check 5.
    const after = await read();
    expect(caseOf(after, rowIds[0]).changed_since_import).toBe(true);
    expect(caseOf(after, rowIds[0]).expected_outcome.text).toBe(edited);
    expect(caseOf(after, rowIds[1]).changed_since_import).toBe(false);
  },
);
