import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { inspectManagedMock, registerMockModel, MOCK_MODEL } from '../../lib/managed-mock';
import { MockUpstream } from '../../lib/upstream';
import { POLL } from '../../lib/state-probe';

// Real APIs and UI, with only the provider HTTP response supplied by the existing
// loopback fixture. The candidate must claim the surface; no launch overrides.
const EXPERIMENTS = '/model-hub/experiments/v2/';
const templatePath = (id: string, action: string) => `/model-hub/eval-templates/${id}/${action}/`;
type Envelope<T> = { status: boolean; result: T };
type Pin = { metric_id: string; evaluator_version_id: string; version_number: number };
type Run = { id: string; status: string; dataset_version_id: string; evaluator_versions: Pin[];
  metadata: { native_identity: { selected_parent_run_id?: string } } };
type Item = { id: string; run_id: string; example_id: string; trial_number: number;
  status: string; output: unknown; score_refs: { metric_id: string; evaluator_version_id: string; status: string; value: number }[] };
type Detail = { id: string; snapshot_dataset_id: string; status: string;
  runs: { run_id: string }[]; user_eval_metrics: { id: string; template_id: string; pinned_version_id: string }[] };
type Preview = { template_id: string; run_id: string; run_label: string; run_version: string; version: string;
  preview_complete: boolean; definition_complete: boolean; would_flip: string[];
  uncomputed_cells: number; unassessed_cells: number; judge_calls: number | null; estimate_usd: number | null;
  version_action: { kind: string; metric_id: string; experiment_id: string };
  changes: { field: string; from: string; to: string }[] };

test('@DSX-WALK-RES-64: Inspect an evaluation version change, adopt it for new runs and confirm a stored-output rescore without crossing organizations.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-64', area: 'dsx-walks',
    userGoal: 'Understand an evaluation definition change before choosing whether to pin future runs or re-score a completed run.',
    steps: [
      'seed a one-row native experiment through the API, score it on V1 and save a changed V2 rubric',
      'open the experiment Results page, click its version-drift notice and inspect the real preview',
      'cancel a rescore confirmation and prove neither preview nor cancellation admitted work',
      'refuse adoption when the previewed version no longer belongs to this organization or workspace, without changing the pin or stored evidence',
      'restore the test version scope, adopt V2 through the default workspace on a legacy null-workspace dataset and verify only the reusable binding pin changed',
      'reopen See changes and explicitly confirm Use V2 on the completed run',
      'verify a separate child pins V2 and preserves the original output, then refuse organization B reads and writes',
    ],
    backendChecks: [
      'Postgres retains the V1 run and its score receipt unchanged during preview, pin adoption and V2 rescore',
      'same-template versions with a foreign tenant stamp return 400 Selected version not found; the dialog stays open and no work or binding write occurs',
      'the UI sends run:false with V2 UUID for adoption and the selected run/metric/version map for rerun',
      'legacy adoption accepts the authorized default-workspace version without changing the dataset organization or null workspace',
      'exactly one completed scoring child records the selected parent and V2 score; the producer is not called again',
      'foreign preview, binding edit and run read return 404; foreign rerun returns the existing 400 Experiment not found response',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(900_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  const stem = `e2e-res64-${testInfo.workerIndex}-${randomUUID().slice(0, 8)}`;
  const datasetName = `${stem}-data`, experimentName = `${stem}-experiment`, evalName = `${stem}-quality`;
  const producerMarker = `${stem}-produce`, judgeMarker = `${stem}-judge`;
  const oldRubric = `${judgeMarker}: assess {{output}}.`;
  const newRubric = `${judgeMarker}: assess the complete answer {{output}}.`;
  const attach = async (name: string, data: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(data),
  });
  const receipt = inspectManagedMock();
  const model = await registerMockModel(scopes.owners[0], probe, () => expect(inspectManagedMock()).toEqual(receipt));
  await attach('seeded-model', { modelId: model.id, model: model.model, organizationId: a.organizationId });
  const mock = new MockUpstream();
  await mock.registerReplyRules(stem, [
    { user_contains: judgeMarker, body: JSON.stringify({ result: 'Pass', explanation: `${stem}-pass` }) },
    { user_contains: producerMarker, body: `${stem}-stored-answer` },
  ]);
  const context = await scopes.openContext(browser, a);
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    return ['localhost', '127.0.0.1'].includes(url.hostname) || ['data:', 'blob:'].includes(url.protocol)
      ? route.continue() : route.abort('blockedbyclient');
  });
  try {
    const createdDataset = await a.api.post<Envelope<{ dataset_id: string }>>('/model-hub/develops/create-dataset-manually/', {
      dataset_name: datasetName, model_type: 'GenerativeLLM', number_of_rows: 1, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    const datasetId = createdDataset.result.dataset_id;
    await attach('seeded-dataset', { datasetId, organizationId: a.organizationId, workspaceId: a.workspaceId });
    const rows = await probe.pg<{ id: string }>('SELECT id FROM model_hub_row WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    const columns = await probe.pg<{ id: string }>('SELECT id FROM model_hub_column WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    expect(rows).toHaveLength(1);
    expect(columns).toHaveLength(1);
    await a.api.post(`/model-hub/develops/${datasetId}/update_cell_value/`, {
      row_id: rows[0].id, column_id: columns[0].id, new_value: `${stem}-input`,
    });
    const cells = await probe.pg<{ id: string }>('SELECT id FROM model_hub_cell WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    await attach('seeded-dataset-grid', { rows, columns, cells });
    const prompt = await a.api.post<Envelope<{ id: string }>>('/model-hub/prompt-templates/create-draft/', {
      name: `${stem}-prompt`, is_draft: false, variable_names: {},
      prompt_config: [{ messages: [{ role: 'user', content: producerMarker }],
        configuration: { model: MOCK_MODEL, temperature: 0, max_tokens: 64, tools: [] } }],
    });
    const promptVersions = await a.api.get<{ results: { id: string; is_draft: boolean }[] }>(
      '/model-hub/prompt-history-executions/', { template_id: prompt.result.id });
    expect(promptVersions.results).toHaveLength(1);
    expect(promptVersions.results[0].is_draft).toBe(false);
    const promptVersionId = promptVersions.results[0].id;
    await attach('seeded-prompt', { promptId: prompt.result.id, promptVersionId });
    const template = await a.api.post<Envelope<{ id: string }>>('/model-hub/eval-templates/create-v2/', {
      name: evalName, eval_type: 'llm', model: MOCK_MODEL, output_type: 'pass_fail',
      instructions: oldRubric, pass_threshold: 0.5, check_internet: false, error_localizer_enabled: false,
    });
    const templateId = template.result.id;
    const versions = await a.api.get<Envelope<{ versions: { id: string; version_number: number }[] }>>(templatePath(templateId, 'versions'));
    expect(versions.result.versions.map(v => v.version_number)).toEqual([1]);
    const v1 = versions.result.versions[0].id;
    await attach('seeded-evaluator', { templateId, v1 });
    await model.assertReady();
    const createdExperiment = await a.api.post<Envelope<string>>(EXPERIMENTS, {
      name: experimentName, dataset_id: datasetId, experiment_type: 'llm',
      prompt_config: [{ name: `${stem}-variant`, prompt_id: prompt.result.id, prompt_version: promptVersionId,
        model: MOCK_MODEL, model_params: { temperature: 0, max_tokens: 64 } }],
      user_eval_metrics: [{ name: evalName, template_id: templateId, pinned_version_id: v1,
        model: MOCK_MODEL, config: { mapping: { output: 'output' } } }],
    });
    const match = /experiment_id=([0-9a-f-]{36})/.exec(createdExperiment.result);
    expect(match).not.toBeNull();
    const experimentId = match![1];
    const detailPath = `${EXPERIMENTS}${experimentId}/`;
    const detail = async () => (await a.api.get<Envelope<Detail>>(detailPath)).result;
    await attach('seeded-experiment', { experimentId });
    await expect.poll(async () => (await detail()).status, POLL.ASYNC_JOB).toBe('Completed');
    const initial = await detail();
    expect(initial.runs).toHaveLength(1);
    expect(initial.user_eval_metrics).toHaveLength(1);
    const runId = initial.runs[0].run_id, metricId = initial.user_eval_metrics[0].id;
    expect(initial.user_eval_metrics[0]).toMatchObject({ template_id: templateId, pinned_version_id: v1 });
    const scope = [experimentId, a.organizationId, a.workspaceId];
    const runState = async () => probe.pg<Run>(`SELECT r.id,r.status,r.dataset_version_id,r.evaluator_versions,r.metadata
      FROM model_hub_experimentrun r JOIN model_hub_experimentstable e ON e.id=r.experiment_id
      JOIN model_hub_dataset d ON d.id=e.dataset_id
      WHERE e.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3 AND NOT r.deleted ORDER BY r.id`, scope);
    const itemState = async () => probe.pg<Item>(`SELECT i.id,i.run_id,i.example_id,i.trial_number,i.status,i.output,i.score_refs
      FROM model_hub_experimentrunitem i JOIN model_hub_experimentrun r ON r.id=i.run_id
      JOIN model_hub_experimentstable e ON e.id=r.experiment_id JOIN model_hub_dataset d ON d.id=e.dataset_id
      WHERE e.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3 AND NOT i.deleted AND NOT r.deleted ORDER BY i.id`, scope);
    const bindingState = async () => probe.pg<{ id: string; pinned_version_id: string; config: unknown; status: string }>(
      `SELECT id,pinned_version_id,config,status FROM model_hub_userevalmetric
       WHERE id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted`, [metricId, a.organizationId, a.workspaceId]);
    const originalRuns = await runState(), originalItems = await itemState(), originalBinding = await bindingState();
    expect(originalRuns).toHaveLength(1);
    expect(originalRuns[0]).toMatchObject({ id: runId, status: 'completed',
      evaluator_versions: [expect.objectContaining({ metric_id: metricId, evaluator_version_id: v1, version_number: 1 })] });
    expect(originalItems).toHaveLength(1);
    expect(originalItems[0]).toMatchObject({ run_id: runId, status: 'completed', output: `${stem}-stored-answer`,
      score_refs: [expect.objectContaining({ metric_id: metricId, evaluator_version_id: v1, status: 'assessed', value: 1 })] });
    expect(originalBinding).toHaveLength(1);
    await attach('seeded-run-identities', { runId, metricId, snapshotDatasetId: initial.snapshot_dataset_id,
      datasetVersionId: originalRuns[0].dataset_version_id, items: originalItems.map(({ id, example_id }) => ({ id, example_id })) });
    const countProducerCalls = async () => (await mock.requests(stem)).filter(r =>
      JSON.stringify(r.body).includes(producerMarker)).length;
    expect(await countProducerCalls()).toBe(1);
    await a.api.put(templatePath(templateId, 'update'), { instructions: newRubric });
    const target = await a.api.post<Envelope<{ id: string; version_number: number }>>(templatePath(templateId, 'versions/create'), {});
    expect(target.result.version_number).toBe(2);
    const v2 = target.result.id;
    await attach('seeded-new-evaluator-version', { templateId, v2 });
    const previewPath = templatePath(templateId, 'versions/v2/preview');
    const editPath = `/model-hub/develops/${datasetId}/edit_and_run_user_eval/${metricId}/`;
    const rerunPath = `${detailPath}rerun-cells/`;
    const page = await context.newPage();
    page.setDefaultTimeout(60_000);
    await page.setViewportSize({ width: 1800, height: 1100 });
    // The Results page is the landing surface; the dialog is reached by its
    // real group-header button, never mounted directly or driven through mocks.
    await page.goto(`/dashboard/develop/experiment/${experimentId}/data?datasetId=${datasetId}&runs=${runId}&baseline=${runId}&cand=${runId}`,
      { waitUntil: 'domcontentloaded' });
    const drift = page.getByTestId('eval-version-drift');
    const changes = page.getByRole('dialog', { name: `${evalName} v2: what changes`, exact: true });
    const writes: string[] = [];
    page.on('request', r => {
      if (r.method() === 'POST' && [editPath, rerunPath].includes(new URL(r.url()).pathname)) writes.push(new URL(r.url()).pathname);
    });
    await expect(drift).toHaveCount(1);
    await expect(drift).toHaveText('v1 · v2 available');
    const previewing = page.waitForResponse(r => new URL(r.url()).pathname === previewPath && r.request().method() === 'GET');
    await drift.click();
    const previewResponse = await previewing;
    expect(previewResponse.status()).toBe(200);
    const preview = (await previewResponse.json() as Envelope<Preview>).result;
    expect(new URL(previewResponse.url()).searchParams.get('run_id')).toBe(runId);
    expect(new URL(previewResponse.url()).searchParams.get('metric_id')).toBe(metricId);
    expect(preview).toMatchObject({ template_id: templateId, run_id: runId, run_version: 'v1', version: 'v2',
      preview_complete: false, definition_complete: true, would_flip: [], uncomputed_cells: 1, unassessed_cells: 0,
      judge_calls: null, estimate_usd: null,
      version_action: { kind: 'experiment', metric_id: metricId, experiment_id: experimentId } });
    expect(preview.changes).toContainEqual(expect.objectContaining({ field: 'instructions', from: oldRubric, to: newRubric }));
    await expect(changes.getByTestId('eval-version-diff')).toContainText(`From v1 (what ${preview.run_label} was scored with) to v2`);
    await expect(changes.getByText('Rubric / prompt', { exact: true })).toBeVisible();
    await expect(changes.getByTestId('eval-version-flips')).toHaveText('Impact is not fully known');
    await expect(changes.getByText('The scoring definition changed. Re-score to determine which rows flip; this preview did not run an evaluation.', { exact: true })).toBeVisible();
    await expect(changes.getByTestId('eval-version-cost')).toHaveText('This preview does not estimate re-scoring. Nothing runs until you confirm.');
    await expect(changes.getByTestId('eval-version-use')).toHaveText(`Use v2 on ${preview.run_label}`);
    expect(writes).toEqual([]);
    expect(await runState()).toEqual(originalRuns);
    expect(await itemState()).toEqual(originalItems);
    await changes.getByTestId('eval-version-use').click();
    await expect(page.getByTestId('rescore-confirm')).toBeVisible();
    await expect(page.getByTestId('rescore-cost')).toHaveText("Judge calls can't be counted before this starts.");
    await page.getByRole('button', { name: 'Cancel', exact: true }).click();
    expect(writes).toEqual([]);
    expect(await runState()).toEqual(originalRuns);
    await drift.click();
    await expect(changes.getByTestId('eval-version-diff')).toBeVisible();
    const versionScope = async (organizationId: string | null, workspaceId: string | null) =>
      probe.pg<{ id: string; organization_id: string | null; workspace_id: string | null }>(
        `UPDATE model_hub_eval_template_version SET organization_id=$3,workspace_id=$4
         WHERE id=$1 AND eval_template_id=$2 AND version_number=2 AND NOT deleted
         RETURNING id,organization_id,workspace_id`, [v2, templateId, organizationId, workspaceId]);
    const targetScope = await probe.pg<{ organization_id: string; workspace_id: string }>(
      'SELECT organization_id,workspace_id FROM model_hub_eval_template_version WHERE id=$1 AND eval_template_id=$2',
      [v2, templateId]);
    expect(targetScope).toEqual([{ organization_id: a.organizationId, workspace_id: a.workspaceId }]);
    const requestsBeforeRefusal = await mock.requests(stem);
    // Test-only database fixture on the UUID created above. Public APIs cannot
    // create a mis-stamped version. Keep the real preview open and exercise its
    // actual adoption request; never replace a product response. Restore even
    // when a refusal assertion fails.
    try {
      for (const [organizationId, workspaceId] of [
        [b.organizationId, null], [null, b.workspaceId],
      ]) {
        expect(await versionScope(organizationId, workspaceId)).toEqual([
          { id: v2, organization_id: organizationId, workspace_id: workspaceId },
        ]);
        const refusing = page.waitForResponse(r => new URL(r.url()).pathname === editPath && r.request().method() === 'POST');
        await changes.getByRole('button', { name: 'Use v2 in new runs', exact: true }).click();
        const refused = await refusing;
        expect(refused.status()).toBe(400);
        expect(refused.request().postDataJSON()).toEqual({ experiment_id: experimentId, run: false, pinned_version_id: v2, config: {} });
        expect(await refused.json()).toMatchObject({ status: false, result: 'Selected version not found' });
        await expect(changes).toBeVisible();
        await expect(page.getByText('Selected version not found', { exact: true }).last()).toBeVisible();
        await expect(page.getByText(`New runs score ${evalName} with v2.`, { exact: true })).toHaveCount(0);
        expect(await bindingState()).toEqual(originalBinding);
        expect(await runState()).toEqual(originalRuns);
        expect(await itemState()).toEqual(originalItems);
        expect(await mock.requests(stem)).toEqual(requestsBeforeRefusal);
      }
    } finally {
      expect(await versionScope(targetScope[0].organization_id, targetScope[0].workspace_id)).toEqual([
        { id: v2, ...targetScope[0] },
      ]);
    }
    const refusedAdoptions = [editPath, editPath];
    expect(writes).toEqual(refusedAdoptions);
    await attach('version-scope-refusal', { versionId: v2, templateId,
      refusedOrganizationId: b.organizationId, refusedWorkspaceId: b.workspaceId,
      status: 400, result: 'Selected version not found' });
    const userInfo = await a.api.get<{ default_workspace_id: string }>('/accounts/user-info/');
    expect(userInfo.default_workspace_id).toBe(a.workspaceId);
    const datasetWorkspace = async (workspaceId: string | null) => probe.pg<{ id: string; workspace_id: string | null }>(
      `UPDATE model_hub_dataset SET workspace_id=$3 WHERE id=$1 AND organization_id=$2 AND NOT deleted
       RETURNING id,workspace_id`, [datasetId, a.organizationId, workspaceId]);
    // Only the test-created source dataset becomes legacy for this adoption.
    // Restore its stored scope before native run queries and rescore validation.
    try {
      expect(await datasetWorkspace(null)).toEqual([{ id: datasetId, workspace_id: null }]);
      const adopting = page.waitForResponse(r => new URL(r.url()).pathname === editPath && r.request().method() === 'POST');
      await changes.getByRole('button', { name: 'Use v2 in new runs', exact: true }).click();
      const adopted = await adopting;
      expect(adopted.status()).toBe(200);
      expect(adopted.request().postDataJSON()).toEqual({ experiment_id: experimentId, run: false, pinned_version_id: v2, config: {} });
      await expect(changes).toBeHidden();
      expect(await probe.pg<{ organization_id: string; workspace_id: string | null }>(
        'SELECT organization_id,workspace_id FROM model_hub_dataset WHERE id=$1', [datasetId],
      )).toEqual([{ organization_id: a.organizationId, workspace_id: null }]);
    } finally {
      expect(await datasetWorkspace(a.workspaceId)).toEqual([{ id: datasetId, workspace_id: a.workspaceId }]);
    }
    expect(await mock.requests(stem)).toEqual(requestsBeforeRefusal);
    expect(await bindingState()).toEqual([{ ...originalBinding[0], pinned_version_id: v2 }]);
    expect(await runState()).toEqual(originalRuns);
    expect(await itemState()).toEqual(originalItems);
    expect(writes).toEqual([...refusedAdoptions, editPath]);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(drift).toHaveText('v1 · v2 available');
    await drift.click();
    await changes.getByTestId('eval-version-use').click();
    await expect(page.getByTestId('rescore-confirm')).toBeVisible();
    expect(writes).toEqual([...refusedAdoptions, editPath]);
    await model.assertReady();
    const rescoring = page.waitForResponse(r => new URL(r.url()).pathname === rerunPath && r.request().method() === 'POST');
    await page.getByRole('button', { name: 'Use v2', exact: true }).click();
    const rescored = await rescoring;
    expect(rescored.status()).toBe(200);
    expect(rescored.request().postDataJSON()).toEqual({ source_ids: [runId], user_eval_metric_ids: [metricId], evaluator_version_ids: { [metricId]: v2 } });
    expect(rescored.request().headers()['idempotency-key']).toMatch(/^[0-9a-f-]{36}$/);
    await expect(page.getByTestId('rescore-confirm')).toBeHidden();
    await expect.poll(async () => (await runState()).map(r => r.status), POLL.ASYNC_JOB).toEqual(['completed', 'completed']);
    const finishedRuns = await runState(), finishedItems = await itemState();
    expect(finishedRuns.find(r => r.id === runId)).toEqual(originalRuns[0]);
    expect(finishedItems.filter(i => i.run_id === runId)).toEqual(originalItems);
    const children = finishedRuns.filter(r => r.id !== runId);
    expect(children).toHaveLength(1);
    const child = children[0];
    expect(child).toMatchObject({ dataset_version_id: originalRuns[0].dataset_version_id,
      evaluator_versions: [expect.objectContaining({ metric_id: metricId, evaluator_version_id: v2, version_number: 2 })],
      metadata: { native_identity: { selected_parent_run_id: runId } } });
    const childItems = finishedItems.filter(i => i.run_id === child.id);
    expect(childItems).toHaveLength(1);
    expect(childItems[0]).toMatchObject({ example_id: originalItems[0].example_id, trial_number: 1,
      status: 'completed', output: originalItems[0].output,
      score_refs: [expect.objectContaining({ metric_id: metricId, evaluator_version_id: v2, status: 'assessed', value: 1 })] });
    expect(await bindingState()).toEqual([{ ...originalBinding[0], pinned_version_id: v2 }]);
    expect(await countProducerCalls()).toBe(1);
    expect(writes).toEqual([...refusedAdoptions, editPath, rerunPath]);
    await attach('rescored-child-identities', { parentId: runId, childId: child.id, itemIds: childItems.map(i => i.id), versionId: v2 });
    await page.goto(`/dashboard/develop/experiment/${experimentId}/data?datasetId=${datasetId}&runs=${child.id}&baseline=${child.id}&cand=${child.id}`,
      { waitUntil: 'domcontentloaded' });
    const scoredHeader = page.locator('.ag-header-group-cell').filter({ hasText: evalName });
    await expect(scoredHeader).toHaveCount(1);
    await expect(scoredHeader.getByText('v2', { exact: true })).toBeVisible();
    await expect(page.getByTestId('eval-version-drift')).toHaveCount(0);
    await expect(page.locator(`[data-results-grid-root] .ag-row[row-id="${originalItems[0].example_id}"]`)
      .getByText(`${stem}-stored-answer`, { exact: true })).toBeVisible();
    const foreignPreview = await scopes.send(b, 'GET', previewPath, undefined, { run_id: runId, metric_id: metricId });
    expect(foreignPreview.status).toBe(404);
    expect((await scopes.send(b, 'GET', `/model-hub/experiment-runs/${runId}/`)).status).toBe(404);
    expect((await scopes.send(b, 'GET', `/model-hub/datasets/${datasetId}/runs/`)).status).toBe(404);
    expect((await scopes.send(b, 'POST', editPath, { experiment_id: experimentId, run: false, pinned_version_id: v1, config: {} })).status).toBe(404);
    const foreignRerun = await scopes.send<Envelope<string>>(b, 'POST', rerunPath, {
      source_ids: [runId], user_eval_metric_ids: [metricId], evaluator_version_ids: { [metricId]: v2 },
    });
    expect(foreignRerun.status).toBe(400);
    expect(foreignRerun.body.result).toBe('Experiment not found.');
    expect(await runState()).toEqual(finishedRuns);
    expect(await itemState()).toEqual(finishedItems);
    expect(await bindingState()).toEqual([{ ...originalBinding[0], pinned_version_id: v2 }]);
    await attach('scope-proof', { ownerOrganizationId: a.organizationId, refusedOrganizationId: b.organizationId,
      previewStatus: foreignPreview.status, rerunStatus: foreignRerun.status });
  } finally {
    await context.close();
    await mock.clearReplies(stem);
  }
});
