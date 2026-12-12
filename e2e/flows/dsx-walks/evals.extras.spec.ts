import { randomUUID } from 'node:crypto';
import type { Page, Response, Route } from '@playwright/test';
import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { inspectManagedMock, registerMockModel } from '../../lib/managed-mock';
import { MockUpstream } from '../../lib/upstream';

// DRAFT: no managed run or fallibility proof. Enabled Error Localization and
// live-model quality are NOT covered. Legacy composite/playground foreign-ID
// admission returns 400, not the required universal 404; that remains a blocker.
// No product success response is intercepted. Only list-read failures are injected.
// Wires: model_hub/serializers/contracts.py; develop_dataset_contracts.py;
// EvalCreatePage.jsx:buildUpdatePayload/handleSaveComposite; applyGroupModel.js.
const CREATE = '/model-hub/eval-templates/create-v2/';
const COMPOSITE = '/model-hub/eval-templates/create-composite/';
const DATASETS = '/model-hub/develops/get-datasets/';
const GROUPS = '/model-hub/eval-groups/';
const APPLY_GROUP = `${GROUPS}apply-eval-group/`;
const PLAYGROUND = '/model-hub/eval-playground/';
const templatePath = (id: string, action: string) => `/model-hub/eval-templates/${id}/${action}/`;
const datasetPath = (id: string, action: string) => `/model-hub/develops/${id}/${action}/`;
// README: UI first-paint budget. test.step deadlines bound whole phases, not just individual waits.
const UI_READY = 60_000;
const SETUP = 120_000;
const FINAL_CHECKS = 120_000;
const CLEANUP = 60_000;

type Envelope<T> = { result: T };
type Named = { id: string; name: string };
type Dataset = Named & { rowId: string; columnId: string; sentinel: string };
type Message = { role: string; content: string };
type TemplateRow = {
  id: string; name: string; config: { messages: Message[]; few_shot_examples: Named[] };
  output_type_normalized: string; pass_threshold: number; error_localizer_enabled: boolean;
  visible_ui: boolean; organization_id: string; workspace_id: string;
};
type VersionRow = { id: string; version_number: number; is_default: boolean;
  prompt_messages: Message[]; config_snapshot: Record<string, unknown>; output_type_normalized: string;
  pass_threshold: number; error_localizer_enabled: boolean; organization_id: string; workspace_id: string };
type Tenant = { actor: ScopeActor; label: string; prefix: string; model: string; scenario: string;
  reference: Dataset; target: Dataset; child: Named; group: Named; editor: Named; composite: Named;
  added: Named; messages: Message[]; reason: string };

// Task-specific title rule: no item code in the test title; identity lives in the annotation.
test('Configure evaluation options and reuse them in my dataset without exposing another organization', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-EVAL-94', area: 'dsx-walks',
    userGoal: 'Configure, test and reuse evaluation editor options, weighted composites and groups in my dataset without exposing another organization; draft with a stand-in judge, not enabled-localizer or live-model qualification.',
    steps: [
      'seed reference and target rows, a scoring child and a group in each of two organizations',
      'configure an LLM judge, recover failed few-shot and test-dataset list reads, and select only own datasets',
      'test the mapped row with a labelled stand-in and require selected few-shot content in the captured judge request',
      'publish and reload the editor, then create and reload an ordered weighted composite',
      'use the dataset Create New Eval and Save & Add Evaluation path',
      'recover a failed group list read and apply the selected group with exact member mappings',
      'require own positive controls, unfiltered-list exclusion and foreign template read/write 404s in both directions',
    ],
    backendChecks: [
      'published editor and its sole default V1 preserve exact messages, few-shot selection, threshold and tenant scope in PostgreSQL',
      'native Test returns 0.8 and the minted reason without changing the saved definition; captured upstream messages include only the own few-shot sentinel',
      'composite ordered child links, weights and aggregation settings match the initial PostgreSQL snapshot',
      'Save-and-add and group application persist exactly the two chosen template bindings and answer-column mappings',
      'successful unfiltered dataset reads include own seeds and exclude foreign IDs; foreign template reads and updates return 404 and leave PostgreSQL unchanged',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(1_500_000);
  // 120s setup + 2 owners * 10 deadline-bound UI phases * 60s + 120s final + 60s cleanup.
  const ui = expect.configure({ timeout: UI_READY });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const mock = new MockUpstream();
  const tenants: Tenant[] = [];
  const scenarios: string[] = [];
  const contexts: Awaited<ReturnType<typeof scopes.openContext>>[] = [];
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value),
  });
  const phase = (name: string, work: () => Promise<void>, timeout = UI_READY) =>
    test.step(name, work, { timeout });
  const call = async <T,>(actor: ScopeActor, method: string, path: string, body?: unknown,
    params?: Record<string, string | number>): Promise<T> => {
    const response = await scopes.send<T>(actor, method, path, body, params);
    expect(response.status, `${method} ${path}`).toBe(200);
    return response.body;
  };
  const responseFor = (page: Page, path: string, method: string, publish = false) =>
    page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === method
      && (!publish || r.request().postDataJSON()?.publish === true), { timeout: UI_READY });
  const successful = async <T,>(pending: Promise<Response>): Promise<{ result: T; body: Record<string, unknown> }> => {
    const response = await pending;
    expect(response.status()).toBe(200);
    return { result: ((await response.json()) as Envelope<T>).result,
      body: response.request().postDataJSON() as Record<string, unknown> };
  };
  // Tables/columns: model_hub/models/evals_metric.py; IDs are always parameter-bound.
  const template = (id: string) => probe.pg<TemplateRow>(
    `SELECT id::text, name, config, output_type_normalized, pass_threshold, error_localizer_enabled,
       visible_ui, organization_id::text, workspace_id::text FROM model_hub_evaltemplate WHERE id=$1`, [id]);
  const versions = (id: string) => probe.pg<VersionRow>(
    `SELECT id::text, version_number, is_default, prompt_messages, config_snapshot, output_type_normalized,
       pass_threshold, error_localizer_enabled, organization_id::text, workspace_id::text
     FROM model_hub_eval_template_version WHERE eval_template_id=$1 AND NOT deleted ORDER BY version_number`, [id]);
  const bindings = (id: string) => probe.pg<{ id: string; template_id: string; config: { mapping: Record<string, string> };
    organization_id: string; workspace_id: string }>(
    `SELECT id::text, template_id::text, config, organization_id::text, workspace_id::text
     FROM model_hub_userevalmetric WHERE dataset_id=$1 AND NOT deleted ORDER BY template_id`, [id]);

  // `columns` are created in order; the first one holds the sentinel. Dataset few-shot expansion reads only
  // datasets with columns named `input` and `output` (model_hub/utils/few_shot_examples.py), so the
  // reference dataset is seeded with those and the target keeps `answer`.
  async function seedDataset(actor: ScopeActor, name: string, sentinel: string, columnNames = ['answer']): Promise<Dataset> {
    // Same create/column/row contract as evals/eval-create-output-type.spec.ts:93-109.
    const created = await call<Envelope<{ dataset_id: string }>>(actor, 'POST',
      '/model-hub/develops/create-empty-dataset/', { new_dataset_name: name });
    const id = created.result.dataset_id;
    const rowId = randomUUID();
    await attach(`dataset-created-${name}`, { id, name, organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    for (const columnName of columnNames)
      await call(actor, 'POST', datasetPath(id, 'add_static_column'), { new_column_name: columnName, column_type: 'text' });
    await call(actor, 'POST', datasetPath(id, 'add_rows'), { rows: [{ id: rowId,
      cells: columnNames.map((column_name, index) => ({ column_name, value: index === 0 ? sentinel : `${sentinel}-expected` })) }] });
    const columns = await probe.pg<{ id: string }>(
      'SELECT id::text FROM model_hub_column WHERE dataset_id=$1 AND name=$2 AND NOT deleted', [id, columnNames[0]]);
    expect(columns).toHaveLength(1);
    const dataset = { id, name, rowId, columnId: columns[0].id, sentinel };
    await attach(`dataset-row-${name}`, dataset);
    return dataset;
  }
  async function unfilteredDatasets(own: Tenant, foreign: Tenant) {
    const ids: string[] = [];
    let totalPages = 1;
    for (let page = 0; page < totalPages; page += 1) {
      const list = await call<Envelope<{ datasets: Named[]; total_pages: number }>>(own.actor, 'GET', DATASETS,
        undefined, { page, page_size: 100 });
      totalPages = list.result.total_pages;
      // Fresh scope fixture: bounded enumeration fails rather than silently truncating.
      expect(totalPages).toBeLessThanOrEqual(10);
      ids.push(...list.result.datasets.map(d => d.id));
    }
    expect(ids).toContain(own.reference.id);
    expect(ids).toContain(own.target.id);
    expect(ids).not.toContain(foreign.reference.id);
    expect(ids).not.toContain(foreign.target.id);
  }
  // Fault an entire read episode (React Query retries once in frontend/src/app.jsx).
  // Release BEFORE Retry, so recovery is always a genuine backend read, never a fixture success.
  async function failRead(page: Page, matches: (url: URL) => boolean) {
    const handler = async (route: Route) => {
      if (route.request().method() === 'GET' && matches(new URL(route.request().url())))
        await route.fulfill({ status: 503, contentType: 'application/json', body: '{"status":false}' });
      else await route.fallback();
    };
    await page.route('**/*', handler);
    return () => page.unroute('**/*', handler);
  }
  async function describeJudge(page: Page, t: Tenant, messages: Message[]) {
    // EvalCreatePage + LLMPromptEditor/MessageEditor; existing companion pins rich-text/model controls.
    await page.getByRole('tab', { name: 'LLM-As-A-Judge', exact: true }).click();
    await page.locator('.ql-editor[contenteditable="true"]').first().fill(messages[0].content);
    if (messages.length === 2) {
      await page.getByRole('button', { name: 'Message', exact: true }).click();
      await page.locator('.ql-editor[contenteditable="true"]').nth(1).fill(messages[1].content);
    }
    await page.getByText('Select model', { exact: true }).first().click();
    await page.getByPlaceholder('Search models...').fill(t.model);
    await page.getByRole('menuitem').filter({ has: page.getByText(t.model, { exact: true }) }).first().click();
  }
  async function scoring(page: Page, percentage: number) {
    // OutputTypeConfig.jsx; selecting Scoring seeds one mapping row, as in the companion.
    await page.getByRole('radio', { name: 'Scoring', exact: true }).check();
    const choice = page.getByPlaceholder('Choice name', { exact: true });
    await ui(choice).toHaveValue('Choice 1');
    await choice.locator('..').locator('..').locator('..').getByRole('button').click();
    const threshold = page.getByRole('slider', { name: 'Pass threshold', exact: true });
    await ui(threshold).toHaveAttribute('aria-valuenow', '50');
    await threshold.focus();
    for (let i = 50; i < percentage; i += 1) await threshold.press('ArrowRight');
    await ui(threshold).toHaveAttribute('aria-valuenow', String(percentage));
  }
  async function openEvaluate(page: Page, t: Tenant) {
    // DevelopDataRightSection.jsx and eval-create-output-type.spec.ts:171-180.
    await page.goto(`/dashboard/develop/${t.target.id}`, { waitUntil: 'domcontentloaded' });
    await page.locator('[data-action-bar="grid"]').getByRole('button', { name: 'More actions', exact: true }).click();
    const evaluate = page.getByRole('menuitem', { name: /^Evaluate(?! guide)/ });
    await ui(evaluate).toBeEnabled();
    await evaluate.click();
  }
  const evalRow = (page: Page, name: string) => page.getByTestId('saved-eval-row').filter({ visible: true })
    .filter({ has: page.getByText(name, { exact: true }) });

  try {
    await phase('Seed independent reference rows and stand-in judges', async () => {
      const routing = inspectManagedMock({ evalBackground: true });
      await attach('qualification-limitations', {
        stage: 'DRAFT, not launch proof', judge: 'STANDIN: programmable loopback reply, not live-model accuracy',
        blockers: ['Enabled Error Localization execution is not covered', 'Few-shot injection must pass the captured-request assertion',
          'Legacy composite/playground foreign admission returns 400, not universal 404',
          'Managed and one-sided fallibility runs are still required'],
      });
      const models = new Map<string, string>();
      for (const owner of scopes.owners) {
        const registered = await registerMockModel(owner, probe,
          () => expect(inspectManagedMock({ evalBackground: true })).toEqual(routing));
        models.set(owner.organizationId, registered.model);
        await attach(`standin-model-${owner.organizationId}`, { id: registered.id, model: registered.model,
          organizationId: owner.organizationId, workspaceId: owner.workspaceId, label: 'STANDIN' });
      }
      for (const [actor, label] of [[scopes.ownerA, 'a'], [scopes.ownerB, 'b']] as const) {
        const prefix = `e2e-eval94-${suffix}-${label}`;
        const scenario = `${prefix}-judge`;
        scenarios.push(scenario);
        const reason = `${prefix}-standin-reason`;
        const reference = await seedDataset(actor, `${prefix}-reference`, `${prefix}-fewshot-only`, ['input', 'output']);
        const target = await seedDataset(actor, `${prefix}-target`, `${prefix}-input-only`);
        const model = models.get(actor.organizationId)!;
        const childName = `${prefix}-child`;
        const child = (await call<Envelope<Named>>(actor, 'POST', CREATE, {
          name: childName, eval_type: 'llm', instructions: 'Assess {{answer}}', model,
          output_type: 'percentage', pass_threshold: 0.65, error_localizer_enabled: false,
        })).result;
        expect(child.name).toBe(childName);
        await attach(`child-${label}`, child);
        const groupName = `${prefix}-group`;
        const group = (await call<Envelope<Named>>(actor, 'POST', GROUPS, {
          name: groupName, description: 'Synthetic scoring checks', eval_template_ids: [child.id],
        })).result;
        const messages = [{ role: 'system', content: `Assess the answer numerically: {{answer}}` },
          { role: 'user', content: `${prefix}-judge-marker {{answer}}` }];
        // README programmable rules capture matched unscoped managed traffic under this scenario.
        await mock.registerReplyRules(scenario, [{ user_contains: `${prefix}-judge-marker`,
          body: JSON.stringify({ result: 0.8, explanation: reason }) }]);
        const t: Tenant = { actor, label, prefix, model, scenario, reference, target, child,
          group: { id: group.id, name: groupName }, messages, reason,
          editor: { id: '', name: `${prefix}-editor` }, composite: { id: '', name: `${prefix}-composite` },
          added: { id: '', name: `${prefix}-added` } };
        tenants.push(t);
        await attach(`seeded-identities-${label}`, { organizationId: actor.organizationId, workspaceId: actor.workspaceId,
          reference, target, child, group: t.group });
      }
    }, SETUP);

    for (const t of tenants) {
      const foreign = tenants.find(other => other !== t)!;
      const context = await scopes.openContext(browser, t.actor);
      contexts.push(context);
      await context.route(url => /^https?:$/.test(url.protocol) && url.hostname !== 'localhost', route => route.abort());
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      let releaseFewShot: () => Promise<void>;
      let releaseDataset: () => Promise<void>;
      await phase(`Configure editor and expose failed few-shot read (${t.label})`, async () => {
        releaseFewShot = await failRead(page, u => u.pathname === DATASETS && !u.searchParams.has('page_size'));
        releaseDataset = await failRead(page, u => u.pathname === DATASETS && u.searchParams.get('page_size') === '25');
        const draft = responseFor(page, CREATE, 'POST');
        await page.goto('/dashboard/evaluations/create', { waitUntil: 'domcontentloaded' });
        t.editor.id = (await successful<Named>(draft)).result.id;
        await attach(`draft-${t.label}`, t.editor);
        await page.getByPlaceholder('e.g. hallucination_detector').fill(t.editor.name);
        await describeJudge(page, t, t.messages);
        await scoring(page, 65);
        const fewShot = page.getByText('Few-shot Examples', { exact: true }).locator('..').locator('..');
        await ui(fewShot.getByRole('alert').getByText('Datasets could not be loaded.', { exact: true }))
          .toHaveText('Datasets could not be loaded.');
        await ui(fewShot.getByRole('alert').getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();
        await ui(fewShot.getByText('No datasets found', { exact: true })).toHaveCount(0);
      });
      await phase(`Recover unfiltered few-shot list and exclude foreign seeds (${t.label})`, async () => {
        await releaseFewShot();
        const fewShot = page.getByText('Few-shot Examples', { exact: true }).locator('..').locator('..');
        const loaded = page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === DATASETS && !url.searchParams.has('page_size') && !url.searchParams.has('search_text');
        }, { timeout: UI_READY });
        await fewShot.getByRole('button', { name: 'Retry', exact: true }).click();
        const response = await loaded;
        expect(response.status()).toBe(200);
        const datasets = ((await response.json()) as Envelope<{ datasets: Named[] }>).result.datasets;
        // Positive and negative controls on the SAME successful, unfiltered UI response.
        expect(datasets.map(d => d.id)).toContain(t.reference.id);
        expect(datasets.map(d => d.id)).not.toContain(foreign.reference.id);
        expect(datasets.map(d => d.id)).not.toContain(foreign.target.id);
        await unfilteredDatasets(t, foreign);
        const search = fewShot.getByRole('combobox');
        await search.fill(foreign.reference.name);
        await ui(page.getByRole('option')).toHaveCount(0);
        await ui(page.getByText('No datasets found', { exact: true })).toBeVisible();
        await search.fill(t.reference.name);
        const own = page.getByRole('option').filter({ has: page.getByText(t.reference.name, { exact: true }) });
        await ui(own).toHaveCount(1);
        await own.click();
        await page.keyboard.press('Escape');
        await ui(fewShot.getByText(t.reference.name, { exact: true })).toHaveText(t.reference.name);
      });
      await phase(`Recover test dataset list and map the row (${t.label})`, async () => {
        await page.getByRole('tab', { name: 'Test Evaluation', exact: true }).click();
        await page.getByRole('tab', { name: 'Dataset', exact: true }).click();
        const panel = page.getByRole('tabpanel', { name: 'Test Evaluation', exact: true });
        await ui(panel.getByRole('alert').getByText('Datasets could not be loaded.', { exact: true }))
          .toHaveText('Datasets could not be loaded.');
        await ui(panel.getByRole('alert').getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();
        await ui(panel.getByText('No datasets found', { exact: true })).toHaveCount(0);
        await releaseDataset();
        const recovered = responseFor(page, DATASETS, 'GET');
        await panel.getByRole('button', { name: 'Retry', exact: true }).click();
        expect((await recovered).status()).toBe(200);
        const picker = panel.getByPlaceholder('Choose from dataset list');
        await picker.fill(t.target.name);
        await page.getByRole('option').filter({ has: page.getByText(t.target.name, { exact: true }) }).click();
        const cell = panel.getByTitle(t.target.sentinel, { exact: true });
        await ui(cell).toHaveText(`"${t.target.sentinel}"`);
        // DatasetTestMode Columns/Value row; useMapToVariable.jsx exposes this existing action.
        const row = cell.locator('..').locator('..');
        await row.hover();
        await row.getByRole('button', { name: 'Map to answer', exact: true }).click();
      });
      await phase(`Test native mapped input and require few-shot injection (${t.label})`, async () => {
        // Flush autosave by observing the exact persisted editor values, not a sleep.
        await expect.poll(async () => (await template(t.editor.id))[0]?.config,
          { timeout: UI_READY }).toMatchObject({ messages: t.messages,
          few_shot_examples: [{ id: t.reference.id, name: t.reference.name }] });
        const before = await template(t.editor.id);
        const pending = responseFor(page, PLAYGROUND, 'POST');
        await page.getByRole('button', { name: 'Test Evaluation', exact: true }).click();
        const tested = await successful<{ output: number; reason: string }>(pending);
        expect(tested.body).toMatchObject({ template_id: t.editor.id, error_localizer: false,
          config: { mapping: { answer: t.target.sentinel } } });
        expect(tested.result).toMatchObject({ output: 0.8, reason: t.reason });
        const panel = page.getByRole('tabpanel', { name: 'Test Evaluation', exact: true });
        await ui(panel.getByText('0.80', { exact: true })).toHaveText('0.80');
        await ui(panel.locator('pre')).toHaveText(t.reason);
        expect(await template(t.editor.id)).toEqual(before);
        const requests = await mock.requests(t.scenario);
        expect(requests.length).toBeGreaterThan(0);
        const messages = requests.map(r => (r.body as { messages: Message[] }).messages);
        // Never attach recorded headers. Missing real injection is a blocker, not an excuse to remove this check.
        await attach(`captured-judge-messages-${t.label}`, messages);
        for (const sent of messages) {
          expect(JSON.stringify(sent)).toContain(t.reference.sentinel);
          expect(JSON.stringify(sent)).toContain(t.target.sentinel);
          expect(JSON.stringify(sent)).not.toContain(foreign.reference.sentinel);
          expect(JSON.stringify(sent)).not.toContain(foreign.target.sentinel);
        }
      });
      await phase(`Publish and reload exact editor options (${t.label})`, async () => {
        // useDeploymentMode.js + utils/axios.js: deployment-info is authoritative, not control absence alone.
        const deployment = await call<Envelope<{ mode: string }>>(t.actor, 'GET', '/api/deployment-info/');
        const localizer = page.getByRole('checkbox', { name: 'Error Localization', exact: true });
        if (deployment.result.mode === 'oss') await ui(localizer).toHaveCount(0);
        else {
          expect(['cloud', 'ee']).toContain(deployment.result.mode);
          await ui(localizer).toBeVisible();
          await ui(localizer).not.toBeChecked();
        }
        await attach(`localizer-unqualified-${t.label}`, { mode: deployment.result.mode,
          enabledExecution: 'NOT COVERED: no entitlement override or fake localized output' });
        const pending = responseFor(page, templatePath(t.editor.id, 'update'), 'PUT', true);
        await page.getByRole('button', { name: 'Save Evaluation', exact: true }).click();
        const published = await successful<Named>(pending);
        expect(published.body).toMatchObject({ name: t.editor.name, publish: true, messages: t.messages,
          few_shot_examples: [{ id: t.reference.id, name: t.reference.name }], output_type: 'percentage',
          pass_threshold: 0.65, choice_scores: null, error_localizer_enabled: false });
        await ui(page).toHaveURL(new RegExp(`/dashboard/evaluations/${t.editor.id}$`));
        const rows = await template(t.editor.id);
        expect(rows).toHaveLength(1);
        expect(rows[0]).toMatchObject({ name: t.editor.name, visible_ui: true, output_type_normalized: 'percentage',
          pass_threshold: 0.65, error_localizer_enabled: false,
          organization_id: t.actor.organizationId, workspace_id: t.actor.workspaceId,
          config: { messages: t.messages, few_shot_examples: [{ id: t.reference.id, name: t.reference.name }] } });
        const saved = await versions(t.editor.id);
        expect(saved).toHaveLength(1);
        expect(saved[0]).toMatchObject({ version_number: 1, is_default: true, prompt_messages: t.messages,
          config_snapshot: rows[0].config, output_type_normalized: 'percentage', pass_threshold: 0.65,
          error_localizer_enabled: false, organization_id: t.actor.organizationId, workspace_id: t.actor.workspaceId });
        await attach(`editor-version-${t.label}`, { templateId: t.editor.id, versionId: saved[0].id });
        await page.reload({ waitUntil: 'domcontentloaded' });
        await ui(page.getByRole('radio', { name: 'Scoring', exact: true })).toBeChecked();
        await ui(page.getByRole('slider', { name: 'Pass threshold', exact: true })).toHaveAttribute('aria-valuenow', '65');
        await ui(page.locator('.ql-editor[contenteditable="true"]')).toHaveText(t.messages.map(m => m.content));
        await ui(page.getByText(t.reference.name, { exact: true })).toHaveText(t.reference.name);
      });
      await phase(`Choose ordered composite children and weights (${t.label})`, async () => {
        await page.goto('/dashboard/evaluations/create', { waitUntil: 'domcontentloaded' });
        await page.getByRole('tab', { name: 'Composite', exact: true }).click();
        // CompositeDetailPanel.jsx: Name's required marker is in the Typography container.
        await page.getByText(/^Name\s*\*$/).locator('..').getByRole('textbox').fill(t.composite.name);
        await page.getByRole('tab', { name: 'Score', exact: true }).click();
        // Add one child at a time so display order is explicitly user-selected.
        for (const child of [t.editor, t.child]) {
          await page.getByRole('button', { name: 'Add evaluation', exact: true }).click();
          await page.getByPlaceholder('Search evaluations...').fill(child.name);
          await page.getByRole('checkbox', { name: `Select ${child.name}`, exact: true }).check();
          await page.getByRole('button', { name: 'Add selected', exact: true }).click();
        }
        const aggregate = page.getByText('Aggregate child eval scores', { exact: true }).locator('..').locator('..');
        await aggregate.getByRole('checkbox').check();
        await page.getByText('Aggregation function', { exact: true }).locator('..').getByRole('combobox').click();
        await page.getByRole('option', { name: 'Weighted Average', exact: true }).click();
        for (const [child, weight] of [[t.editor, '2.5'], [t.child, '0.5']] as const) {
          const row = page.getByText(child.name, { exact: true }).locator('..').locator('..');
          await row.getByRole('spinbutton', { name: 'Weight', exact: true }).fill(weight);
        }
      });
      await phase(`Save and reload composite snapshot (${t.label})`, async () => {
        const pending = responseFor(page, COMPOSITE, 'POST');
        await page.getByRole('button', { name: 'Save Evaluation', exact: true }).click();
        const created = await successful<Named>(pending);
        t.composite.id = created.result.id;
        expect(created.body).toMatchObject({ name: t.composite.name,
          child_template_ids: [t.editor.id, t.child.id], aggregation_enabled: true,
          aggregation_function: 'weighted_avg', composite_child_axis: 'percentage',
          child_weights: { [t.editor.id]: 2.5, [t.child.id]: 0.5 } });
        await attach(`composite-${t.label}`, t.composite);
        expect(await probe.pg(
          `SELECT name, aggregation_enabled, aggregation_function, composite_child_axis,
             organization_id::text, workspace_id::text FROM model_hub_evaltemplate WHERE id=$1`, [t.composite.id]))
          .toEqual([{ name: t.composite.name, aggregation_enabled: true, aggregation_function: 'weighted_avg',
            composite_child_axis: 'percentage', organization_id: t.actor.organizationId, workspace_id: t.actor.workspaceId }]);
        const links = await probe.pg<{ child_id: string; order: number; weight: number }>(
          'SELECT child_id::text, "order", weight FROM model_hub_composite_eval_child WHERE parent_id=$1 AND NOT deleted ORDER BY "order"', [t.composite.id]);
        expect(links).toEqual([{ child_id: t.editor.id, order: 0, weight: 2.5 }, { child_id: t.child.id, order: 1, weight: 0.5 }]);
        const saved = await versions(t.composite.id);
        expect(saved).toHaveLength(1);
        expect(saved[0]).toMatchObject({ version_number: 1, is_default: true,
          organization_id: t.actor.organizationId, workspace_id: t.actor.workspaceId,
          config_snapshot: { aggregation_enabled: true, aggregation_function: 'weighted_avg', composite_child_axis: 'percentage' } });
        const children = saved[0].config_snapshot.children as { child_id: string; order: number; weight: number }[];
        expect(children.map(({ child_id, order, weight }) => ({ child_id, order, weight }))).toEqual(links);
        await attach(`composite-version-${t.label}`, { versionId: saved[0].id, children: links });
        await ui(page).toHaveURL(new RegExp(`/dashboard/evaluations/${t.composite.id}$`));
        await page.reload({ waitUntil: 'domcontentloaded' });
        await ui(page.getByText('Children (2)', { exact: true })).toHaveText('Children (2)');
        for (const [child, weight] of [[t.editor, '2.5'], [t.child, '0.5']] as const)
          await ui(page.getByText(child.name, { exact: true }).locator('..').locator('..')
            .getByRole('spinbutton', { name: 'Weight', exact: true })).toHaveValue(weight);
      });
      await phase(`Create and save an evaluation from the dataset (${t.label})`, async () => {
        await openEvaluate(page, t);
        await page.getByText(/^(?:Evals \(\d+\)|\d+ of \d+ selected)$/).locator('..')
          .getByRole('button', { name: 'Add', exact: true }).click();
        const draft = responseFor(page, CREATE, 'POST');
        await page.getByRole('button', { name: 'Create New Eval', exact: true }).click();
        t.added.id = (await successful<Named>(draft)).result.id;
        await attach(`dataset-draft-${t.label}`, t.added);
        await describeJudge(page, t, [{ role: 'system', content: 'Assess {{answer}}' }]);
        await page.getByPlaceholder('e.g. hallucination_detector').fill(t.added.name);
        await scoring(page, 60);
        const published = responseFor(page, templatePath(t.added.id, 'update'), 'PUT', true);
        const added = responseFor(page, datasetPath(t.target.id, 'add_user_eval'), 'POST');
        await page.getByRole('button', { name: 'Save & Add Evaluation', exact: true }).click();
        expect((await successful<Named>(published)).body).toMatchObject({ publish: true, name: t.added.name,
          output_type: 'percentage', pass_threshold: 0.6 });
        expect((await successful<unknown>(added)).body).toMatchObject({ template_id: t.added.id,
          config: { mapping: { answer: t.target.columnId } } });
        const rows = await bindings(t.target.id);
        expect(rows.map(r => ({ template_id: r.template_id, mapping: r.config.mapping })))
          .toEqual([{ template_id: t.added.id, mapping: { answer: t.target.columnId } }]);
        await attach(`saved-binding-${t.label}`, rows);
        await ui(evalRow(page, t.added.name)).toHaveCount(1);
        await ui(evalRow(page, t.added.name).getByText(t.added.name, { exact: true })).toHaveText(t.added.name);
      });
      await phase(`Recover failed group list without an empty-state claim (${t.label})`, async () => {
        const release = await failRead(page, u => u.pathname === GROUPS);
        await page.goto('/dashboard/evaluations/groups', { waitUntil: 'domcontentloaded' });
        await ui(page.getByRole('alert').getByText('Groups could not be loaded.', { exact: true }))
          .toHaveText('Groups could not be loaded.');
        await ui(page.getByRole('alert').getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();
        await ui(page.getByText('No groups yet', { exact: true })).toHaveCount(0);
        await ui(page.getByText('Groups (0)', { exact: true })).toHaveCount(0);
        await release();
        const recovered = responseFor(page, GROUPS, 'GET');
        await page.getByRole('button', { name: 'Retry', exact: true }).click();
        expect((await recovered).status()).toBe(200);
        await ui(page.getByText(t.group.name, { exact: true })).toHaveText(t.group.name);
        await ui(page.getByText(foreign.group.name, { exact: true })).toHaveCount(0);
      });
      await phase(`Apply the exact group member to the dataset (${t.label})`, async () => {
        await openEvaluate(page, t);
        await page.getByRole('button', { name: 'Add a group', exact: true }).click();
        await page.getByPlaceholder('Search groups').fill(t.group.name);
        await page.getByTestId('add-eval-group-menu').getByText(t.group.name, { exact: true }).click();
        const dialog = page.getByTestId('apply-group-dialog');
        const members = dialog.getByTestId('apply-group-members');
        await ui(members.getByRole('checkbox')).toHaveCount(1);
        await ui(members.getByRole('checkbox')).toBeChecked();
        await ui(members.getByText(t.child.name, { exact: true })).toHaveText(t.child.name);
        // Existing inputProps hook is on the Select's input; its value is the column UUID.
        await ui(dialog.getByTestId('apply-group-key-answer')).toHaveValue(t.target.columnId);
        const applied = responseFor(page, APPLY_GROUP, 'POST');
        await dialog.getByTestId('apply-group-apply').click();
        expect((await successful<unknown>(applied)).body).toEqual({ eval_group_id: t.group.id,
          page_id: 'DATASET', filters: { dataset_id: t.target.id }, mapping: { answer: t.target.columnId }, deselected_evals: [] });
        await ui(dialog).toHaveCount(0);
        await ui(evalRow(page, t.child.name).getByText(t.child.name, { exact: true })).toHaveText(t.child.name);
        const rows = await bindings(t.target.id);
        expect(rows.map(r => r.template_id).sort()).toEqual([t.added.id, t.child.id].sort());
        for (const row of rows) expect(row).toMatchObject({ config: { mapping: { answer: t.target.columnId } },
          organization_id: t.actor.organizationId, workspace_id: t.actor.workspaceId });
        await attach(`applied-bindings-${t.label}`, rows);
      });
    }
    await phase('Own positive controls and foreign refusal leave storage unchanged', async () => {
      for (const own of tenants) {
        const foreign = tenants.find(other => other !== own)!;
        await unfilteredDatasets(own, foreign);
        for (const item of [foreign.editor, foreign.composite, foreign.added, foreign.child]) {
          const before = await template(item.id);
          const snapshots = await versions(item.id);
          const positive = await call<Envelope<Named>>(foreign.actor, 'GET', templatePath(item.id, 'detail'));
          expect(positive.result).toMatchObject(item);
          const denied = await scopes.send(own.actor, 'GET', templatePath(item.id, 'detail'));
          expect(denied.status).toBe(404);
          expect(JSON.stringify(denied.body)).not.toContain(item.name);
          expect((await scopes.send(own.actor, 'PUT', templatePath(item.id, 'update'), { pass_threshold: 0.1 })).status).toBe(404);
          expect(await template(item.id)).toEqual(before);
          expect(await versions(item.id)).toEqual(snapshots);
        }
        const group = await call<Envelope<{ members: { eval_template_id: string }[] }>>(own.actor, 'GET', `${GROUPS}${own.group.id}/`);
        expect(group.result.members.map(m => m.eval_template_id)).toEqual([own.child.id]);
        const listed = await call<Envelope<{ evals: { template_id: string }[] }>>(own.actor, 'GET',
          datasetPath(own.target.id, 'get_evals_list'), undefined, { eval_type: 'user' });
        expect(listed.result.evals.map(e => e.template_id).sort()).toEqual([own.added.id, own.child.id].sort());
      }
      await attach('tenant-probe-receipts', scopes.receipts);
    }, FINAL_CHECKS);
  } finally {
    await phase('Remove only owned stand-in replies and close browser contexts', async () => {
      const results = await Promise.allSettled([
        ...scenarios.map(scenario => mock.clearReplies(scenario)), ...contexts.map(context => context.close()),
      ]);
      expect(results.filter(result => result.status === 'rejected'), 'cleanup failures').toEqual([]);
    }, CLEANUP);
  }
});
