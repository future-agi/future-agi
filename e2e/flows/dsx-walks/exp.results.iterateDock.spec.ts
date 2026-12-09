import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { inspectManagedMock, registerMockModel, MOCK_MODEL } from '../../lib/managed-mock';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// DRAFT: no attach/managed run or one-sided fallibility proof yet. The launch
// surface must be claimed separately; this flow never changes gates or fakes HTTP.
// ExperimentCreateV2Serializer; PromptTemplateViewSet.create_draft;
// PasteRowsDialog.jsx; existing PROMPT-E2E-006 public seed bodies.
const EXPERIMENTS = '/model-hub/experiments/v2/';
// writing-e2e-flows: first paint/request budget, not an execution timeout.
const UI_READY = 60_000;
type Envelope<T> = { status: boolean; result: T };
type Run = { run_id: string; experiment_id: string; status: string; label: string };
type Detail = { id: string; name: string; status: string; runs: Run[] };
type Draft = { scope: string; rows: string[]; messages: string[];
  model: { temperature: number; maxTokens: number }; trials: number;
  carryOver: boolean; quickTest: boolean; tab: string };
type Session = Envelope<{ experiment_id: string; run_id: string; draft: Draft }>;

test('DSX-WALK-RES-52: Edit a prompt in Test a fix, reopen its draft and start a new run in the same experiment', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-52', area: 'dsx-walks',
    userGoal: 'Keep my prompt fix and settings across visits, run it as a new run of the same experiment, and keep other organizations out',
    steps: ['seed a uniquely named dataset, saved prompt and evaluated experiment through public APIs',
      'open Test a fix and edit the existing user message, temperature and max tokens',
      'close the browser context and reopen the exact saved draft in a fresh authenticated context',
      'run the fix and verify the returned new run belongs to the original experiment',
      'deny organization B session reads, session writes and new-run creation, then read back unchanged owner state'],
    backendChecks: ['session GET and Postgres iterate_session metadata return the exact browser-saved prompt, settings and scope after reopening',
      'Postgres records the child run and edited prompt snapshot in the same experiment while preserving the parent',
      'the new run reaches completed within EVAL_RESULT and appears with its returned identity in the experiment detail',
      'foreign session GET/POST and run POST return 404 without changing the owner draft or run set'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  // Two execution stages (2 x 90s), three UI stages (3 x 60s), 60s setup headroom.
  test.setTimeout(420_000);
  const ui = expect.configure({ timeout: UI_READY });
  const a = scopes.ownerA, b = scopes.ownerB;
  const stem = `e2e-dsx-res52-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const originalPrompt = `${stem}-original`, editedPrompt = `${stem}-fixed`;
  const receipt = inspectManagedMock();
  await testInfo.attach('loopback-LLM-STANDIN', { contentType: 'application/json', body: JSON.stringify(receipt) });
  const model = await registerMockModel(scopes.owners[0], probe, async () => expect(inspectManagedMock()).toEqual(receipt));
  await model.assertReady();
  const dataset = await a.api.post<Envelope<{ dataset_id: string }>>('/model-hub/develops/create-empty-dataset/', {
    new_dataset_name: `${stem}-data`,
  });
  const datasetId = dataset.result.dataset_id, rowId = randomUUID();
  await a.api.post(`/model-hub/develops/${datasetId}/add_static_column/`, { new_column_name: 'question', column_type: 'text' });
  await a.api.post(`/model-hub/develops/${datasetId}/add_rows/`, {
    rows: [{ id: rowId, cells: [{ column_name: 'question', value: `${stem}-question` }] }],
  });
  const prompt = await a.api.post<Envelope<{ id: string }>>('/model-hub/prompt-templates/create-draft/', {
    name: `${stem}-prompt`, is_draft: false,
    prompt_config: [{ messages: [{ role: 'user', content: originalPrompt }],
      configuration: { model: MOCK_MODEL, temperature: 0, max_tokens: 128, tools: [] } }],
  });
  const versions = await a.api.get<{ results: { id: string }[] }>('/model-hub/prompt-history-executions/', { template_id: prompt.result.id });
  expect(versions.results).toHaveLength(1);
  const evaluator = await a.api.post<Envelope<{ id: string }>>('/model-hub/eval-templates/create-v2/', {
    name: `${stem}-judge`, eval_type: 'llm', model: MOCK_MODEL, output_type: 'deterministic',
    instructions: `Reply with exactly this JSON: {"result":"Pass","explanation":"${stem}-verdict"}\nMapped input: {{output}}`,
    pass_threshold: 0.5, choice_scores: { Pass: 1, Fail: 0 }, check_internet: false,
    error_localizer_enabled: false, template_format: 'mustache',
  });
  const created = await a.api.post<Envelope<string>>(EXPERIMENTS, {
    name: `${stem}-experiment`, dataset_id: datasetId, experiment_type: 'llm',
    prompt_config: [{ name: 'Prompt', prompt_id: prompt.result.id, prompt_version: versions.results[0].id,
      model: MOCK_MODEL, model_params: { temperature: 0, max_tokens: 128 } }],
    user_eval_metrics: [{ name: `${stem}-check`, template_id: evaluator.result.id,
      model: MOCK_MODEL, config: { mapping: { output: 'output' } } }],
  });
  const experimentId = /experiment_id=([0-9a-f-]{36})/.exec(created.result)?.[1];
  expect(experimentId).toBeTruthy();
  const detailPath = `${EXPERIMENTS}${experimentId}/`, runsPath = `${detailPath}runs/`;
  const detail = async () => (await a.api.get<Envelope<Detail>>(detailPath)).result;
  await testInfo.attach('seeded-ids', { contentType: 'application/json', body: JSON.stringify({
    datasetId, rowId, experimentId, promptId: prompt.result.id, promptVersionId: versions.results[0].id,
    evaluatorId: evaluator.result.id, organizationA: a.organizationId, organizationB: b.organizationId,
    workspaceA: a.workspaceId,
  }) });
  await expect.poll(async () => (await detail()).status, POLL.EVAL_RESULT).toBe('Completed');
  const initial = await detail();
  expect(initial.name).toBe(`${stem}-experiment`);
  expect(initial.runs).toHaveLength(1);
  const parent = initial.runs[0];
  expect(parent.experiment_id).toBe(experimentId);
  const sessionPath = `${runsPath}${parent.run_id}/session/`;
  // models/experiments.py ExperimentRun, models/run_prompt.py PromptVersion and models/dataset_versions.py
  // DatasetVersion (table model_hub_dataset_version).
  const readRun = (id: string) => probe.pg<{ id: string; experiment_id: string; dataset_version_id: string;
    model_config: unknown; prompt_version_id: string; metadata: unknown; prompt: unknown;
    organization_id: string; workspace_id: string }>(
    `SELECT r.id, r.experiment_id, r.dataset_version_id, r.model_config, r.prompt_version_id,
       r.metadata - 'iterate_session' AS metadata, p.prompt_config_snapshot AS prompt, v.organization_id, v.workspace_id
     FROM model_hub_experimentrun r JOIN model_hub_promptversion p ON p.id=r.prompt_version_id
     JOIN model_hub_dataset_version v ON v.id=r.dataset_version_id WHERE r.id=$1`, [id]);
  const parentBefore = await readRun(parent.run_id);
  expect(parentBefore).toHaveLength(1);
  expect(parentBefore[0]).toMatchObject({ organization_id: a.organizationId, workspace_id: a.workspaceId,
    prompt: { messages: [{ role: 'user', content: originalPrompt }] } });
  await testInfo.attach('parent-run-id', { contentType: 'application/json', body: JSON.stringify({ parentRunId: parent.run_id }) });
  const draft: Draft = { scope: 'all', rows: [], messages: [editedPrompt],
    model: { temperature: 0.4, maxTokens: 256 }, trials: 1, carryOver: true, quickTest: false, tab: 'model' };
  const expectedSession = () => ({ status: true, result: { experiment_id: experimentId, run_id: parent.run_id, draft } });
  const readSession = () => a.api.get<Session>(sessionPath);
  // Backend lane's agreed durable contract: ExperimentRun.metadata.iterate_session
  // holds the draft directly; it is deliberately excluded from immutable evidence above.
  const storedDraft = () => probe.pg<{ draft: Draft }>(
    "SELECT metadata->'iterate_session' AS draft FROM model_hub_experimentrun WHERE id=$1 AND experiment_id=$2",
    [parent.run_id, experimentId]);
  // IterateButton.jsx mounts on the experiment Data route; all locators below
  // are shipped semantics from PromptChange, ModelChange, ScopePane and RunPane.
  const open = async () => {
    const context = await scopes.openContext(browser, a);
    await context.route('**/*', route => new URL(route.request().url()).hostname === 'localhost'
      ? route.continue() : route.abort('blockedbyclient'));
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    await page.setViewportSize({ width: 1600, height: 1000 });
    await page.goto(`/dashboard/develop/experiment/${experimentId}/data`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Test a fix', exact: true }).click();
    const dock = page.getByTestId('iterate-dock');
    await ui(dock).toBeVisible();
    return { context, page, dock };
  };
  const first = await open();
  try {
    await first.dock.getByRole('tab', { name: 'Prompt', exact: true }).click();
    await ui(first.dock.getByRole('textbox', { name: 'user message', exact: true })).toHaveValue(originalPrompt);
    await first.dock.getByRole('textbox', { name: 'user message', exact: true }).fill(editedPrompt);
    await first.dock.getByRole('tab', { name: 'Model & params', exact: true }).click();
    await ui(first.dock.getByRole('combobox', { name: 'Model', exact: true })).toHaveText(MOCK_MODEL);
    await first.dock.getByRole('spinbutton', { name: 'Temperature', exact: true }).fill('0.4');
    await first.dock.getByRole('spinbutton', { name: 'Max tokens', exact: true }).fill('256');
    await expect.poll(readSession, POLL.ASYNC_JOB).toEqual(expectedSession());
    expect(await storedDraft()).toEqual([{ draft }]);
  } finally { await first.context.close(); }
  const reopened = await open();
  let childId = '';
  try {
    await ui(reopened.dock.getByRole('tab', { name: 'Model & params', exact: true })).toHaveAttribute('aria-selected', 'true');
    await ui(reopened.dock.getByRole('spinbutton', { name: 'Temperature', exact: true })).toHaveValue('0.4');
    await ui(reopened.dock.getByRole('spinbutton', { name: 'Max tokens', exact: true })).toHaveValue('256');
    await ui(reopened.dock.getByRole('spinbutton', { name: 'Trials', exact: true })).toHaveValue('1');
    await ui(reopened.dock.getByRole('combobox', { name: 'Rerun scope', exact: true })).toHaveText('All (1)');
    await reopened.dock.getByRole('tab', { name: 'Prompt', exact: true }).click();
    await ui(reopened.dock.getByRole('textbox', { name: 'user message', exact: true })).toHaveValue(editedPrompt);
    draft.tab = 'prompt';
    await expect.poll(readSession, POLL.ASYNC_JOB).toEqual(expectedSession());
    expect(await storedDraft()).toEqual([{ draft }]);
    const responsePromise = reopened.page.waitForResponse(r => new URL(r.url()).pathname === runsPath && r.request().method() === 'POST', { timeout: UI_READY });
    await reopened.dock.getByRole('button', { name: 'Run the fix on 1 row', exact: true }).click();
    const response = await responsePromise;
    expect(response.status()).toBe(200);
    // iterateModel.js buildIterateBody / collectChanges: plural changes, snake-case wire settings.
    expect(response.request().postDataJSON()).toEqual({ parent_run_id: parent.run_id, kind: 'iteration',
      scope: { type: 'all' }, trials: 1, carry_over: true, changes: [
        { axis: 'prompt', field: 'messages.0', value: editedPrompt },
        { axis: 'params', field: 'temperature', value: 0.4 },
        { axis: 'params', field: 'max_tokens', value: 256 },
      ] });
    const result = (await response.json() as Envelope<Run>).result;
    expect(result.experiment_id).toBe(experimentId);
    expect(result.run_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(result.run_id).not.toBe(parent.run_id);
    childId = result.run_id;
    await testInfo.attach('iteration-ids', { contentType: 'application/json', body: JSON.stringify({ experimentId, parentRunId: parent.run_id, childRunId: childId }) });
    await expect.poll(async () => (await detail()).runs.find(r => r.run_id === childId)?.status, POLL.EVAL_RESULT).toBe('completed');
    // A returned id alone is not a UI success: the real compare page must select both identities.
    await ui(reopened.page).toHaveURL(url => url.pathname === `/dashboard/develop/${datasetId}/compare/data`
      && url.searchParams.get('runs') === `${parent.run_id},${childId}`);
  } finally { await reopened.context.close(); }
  const child = await readRun(childId);
  expect(child).toHaveLength(1);
  expect(child[0]).toMatchObject({ experiment_id: experimentId, dataset_version_id: parentBefore[0].dataset_version_id,
    model_config: { model: { name: MOCK_MODEL, params: { temperature: 0.4, max_tokens: 256 } } },
    prompt: { messages: [{ role: 'user', content: editedPrompt }] } });
  expect(child[0].prompt_version_id).not.toBe(parentBefore[0].prompt_version_id);
  expect(await readRun(parent.run_id)).toEqual(parentBefore);
  const ids = () => detail().then(d => d.runs.map(r => r.run_id).sort());
  expect(await ids()).toEqual([parent.run_id, childId].sort());
  const saved = await readSession();
  expect(saved).toEqual(expectedSession());
  expect((await scopes.send(b, 'GET', sessionPath)).status).toBe(404);
  expect((await scopes.send(b, 'POST', sessionPath, { draft: { ...draft, messages: [`${stem}-foreign`] } })).status).toBe(404);
  expect((await scopes.send(b, 'POST', runsPath, { parent_run_id: parent.run_id, kind: 'iteration',
    scope: { type: 'all' }, trials: 1, carry_over: true, changes: [] })).status).toBe(404);
  expect(await readSession()).toEqual(saved);
  expect(await storedDraft()).toEqual([{ draft }]);
  expect(await ids()).toEqual([parent.run_id, childId].sort());
  expect(await readRun(parent.run_id)).toEqual(parentBefore);
  expect(await readRun(childId)).toEqual(child);
});
