import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { CREATE, MODEL, ROWS, resultCells, seedScope } from '../datasets/experiment-scope-seed';

const UI_READY = 60_000;
const detailPath = (id: string) => `${CREATE}${id}/`;
const catalogPath = (id: string) => `/model-hub/datasets/${id}/runs/`;
const recordPath = (experiment: string, run: string) => `${detailPath(experiment)}runs/${run}/record/`;
type Envelope<T> = { status: boolean; result: T };
type Run = { run_id: string; label: string; experiment_id: string; recorded: boolean;
  listed: boolean; expires_at: string | null; start_from_experiment_id: string | null };
type Detail = { id: string; name: string; record: boolean; start_from_experiment_id: string | null;
  snapshot_dataset_id: string; runs: Run[] };
type Metric = { id: string; name: string; template_id: string; model: string };
type Seed = { actor: ScopeActor; seed: Awaited<ReturnType<typeof seedScope>>;
  sourceId: string; sourceName: string; sourceRun: Run };
type StoredRun = { metadata: { _futureagi_run_write: { recording: {
  recorded: boolean; start_from_experiment_id: string | null } } }; [key: string]: unknown };
const createdId = (body: Envelope<string | { experiment_id: string }>) =>
  typeof body.result === 'string'
    ? /experiment_id=([0-9a-f-]{36})/.exec(body.result)?.[1] ?? ''
    : body.result.experiment_id;

test('@DSX-WALK-XP-12: Start from a saved experiment, keep its new run off the leaderboard, then record it without rerunning.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-XP-12', area: 'dsx-walks',
    userGoal: 'Copy my saved run settings, choose Record off, and later list the completed run without losing results or exposing it to another organization.',
    steps: [
      'seed two organizations with minted datasets, saved prompts, evaluations and recorded source experiments through served APIs',
      'from each dataset landing page click New experiment, open More settings and choose its own source experiment',
      'continue to Review, turn Record off and submit the real wizard',
      'read exact saved provenance and completed output/score evidence through the API and Postgres probe',
      'refuse the other actor a detail read, recording-settings edit, record action, catalog read and foreign start-from create',
      'create a newer recorded run, bound real inclusive catalog pages to one run, and abort its continuation while ordinary leaderboard reads succeed',
      'retry the visible footer error, follow every catalog page, click Record it, and reload to see the same run listed without changing execution evidence',
    ],
    backendChecks: [
      'create sends record=false and the selected start_from_experiment_id; experiment preferences and the new run snapshot persist both',
      'the default catalog excludes the unrecorded run and include=quick_tests returns it with recorded=false, listed=false and no expiry',
      'cross-organization requests return exactly 404 and preserve both experiment and run rows',
      'inclusive catalog offsets 0, 1 and 2 are read before exposing the older unrecorded run; failed continuation never looks empty',
      'recording changes only the run recording flag, preserves every result item and the source experiment, and is idempotent',
      'recording-preference PUT changes future preferences but not the completed run or its source provenance',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(900_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const call = async <T,>(actor: ScopeActor, method: string, path: string, body?: unknown,
    params?: Record<string, string | number>): Promise<T> => {
    const response = await scopes.send<T>(actor, method, path, body, params);
    expect(response.status, `${method} ${path}`).toBe(200);
    return response.body;
  };
  const detail = async (actor: ScopeActor, id: string) =>
    (await call<Envelope<Detail>>(actor, 'GET', detailPath(id))).result;
  const catalog = async (actor: ScopeActor, dataset: string, include = 'config') =>
    (await call<Envelope<{ count: number; results: Run[] }>>(actor, 'GET', catalogPath(dataset),
      undefined, { include, limit: 500 })).result;
  const storedExperiment = (id: string) => probe.pg(
    'SELECT to_jsonb(e) AS row FROM model_hub_experimentstable e WHERE id=$1', [id]);
  const storedRun = (id: string) => probe.pg<{ row: StoredRun }>(
    'SELECT to_jsonb(r) AS row FROM model_hub_experimentrun r WHERE id=$1', [id]);
  const evidence = (id: string) => probe.pg(
    'SELECT to_jsonb(i) AS row FROM model_hub_experimentrunitem i WHERE run_id=$1 ORDER BY id', [id]);
  const completed = async (id: string, marker: string) => {
    await expect.poll(async () => (await resultCells(probe, id)).map(cell => ({
      source: cell.source, status: cell.status, value: cell.value,
    })), POLL.ASYNC_JOB).toEqual([
      ...Array.from({ length: ROWS }, () => ({ source: 'experiment', status: 'pass',
        value: `echo: [{"type":"text","text":"SCOPE:${marker}"}]` })),
      ...Array.from({ length: ROWS }, () => ({ source: 'experiment_evaluation', status: 'pass', value: 'Passed' })),
    ]);
    // Cell completion can precede Temporal's final run seal; snapshot only terminal evidence.
    await expect.poll(() => probe.pg(`SELECT r.status, r.completed_at IS NOT NULL AS sealed,
      lower(e.status) AS experiment_status FROM model_hub_experimentrun r
      JOIN model_hub_experimentstable e ON e.id=r.experiment_id
      WHERE e.id=$1 AND NOT r.deleted ORDER BY r.id`, [id]), POLL.ASYNC_JOB)
      .toEqual([{ status: 'completed', sealed: true, experiment_status: 'completed' }]);
  };
  const seeds: Seed[] = [];
  for (const [actor, label] of [[scopes.ownerA, 'a'], [scopes.ownerB, 'b']] as const) {
    // Reuse the existing API-only native experiment seed, including managed mock-llm routing.
    const seed = await seedScope(actor, probe, `${label}-${suffix}`, scopes);
    const metrics = (await call<Envelope<{ evals: Metric[] }>>(actor, 'GET',
      `/model-hub/develops/${seed.datasetId}/get_evals_list/`, undefined, { eval_type: 'user' })).result.evals;
    expect(metrics).toHaveLength(1);
    await testInfo.attach(`seeded-input-ids-${label}`, { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, datasetId: seed.datasetId,
      rowIds: seed.rowIds, columnId: seed.columnId, promptId: seed.promptId, promptVersionId: seed.promptVersion,
      evaluationIds: metrics.map(metric => ({ bindingId: metric.id, templateId: metric.template_id })),
    }) });
    const sourceName = `walk-record-source-${label}-${suffix}`;
    const source = await call<Envelope<string>>(actor, 'POST', CREATE, {
      name: sourceName, dataset_id: seed.datasetId, record: true,
      prompt_config: [{ prompt_id: seed.promptId, prompt_version: seed.promptVersion,
        model: MODEL, model_params: { max_tokens: 1000 } }],
      user_eval_metrics: metrics.map(metric => ({ name: metric.name, template_id: metric.template_id,
        model: MODEL, config: { mapping: { output: 'output' } } })),
    });
    const sourceId = createdId(source);
    expect(sourceId).not.toBe('');
    await testInfo.attach(`seeded-source-id-${label}`, {
      contentType: 'application/json', body: JSON.stringify({ sourceId }),
    });
    const read = await detail(actor, sourceId);
    expect(read.runs).toHaveLength(1);
    expect(read).toMatchObject({ name: sourceName, record: true, start_from_experiment_id: null });
    expect(read.runs[0]).toMatchObject({ recorded: true, listed: true, expires_at: null });
    await testInfo.attach(`seeded-source-run-ids-${label}`, { contentType: 'application/json',
      body: JSON.stringify({ experimentId: sourceId, snapshotDatasetId: read.snapshot_dataset_id,
        runIds: read.runs.map(run => run.run_id) }) });
    await completed(sourceId, seed.suffix);
    seeds.push({ actor, seed, sourceId, sourceName, sourceRun: read.runs[0] });
  }

  for (const own of seeds) {
    const other = seeds.find(candidate => candidate !== own)!;
    const { actor, seed } = own;
    const childName = `walk-record-child-${seed.suffix}`;
    const sourceBefore = await storedExperiment(own.sourceId);
    const sourceRunBefore = await storedRun(own.sourceRun.run_id);
    const sourceEvidence = await evidence(own.sourceRun.run_id);
    const context = await scopes.openContext(browser, actor);
    let paginateCatalog = false;
    let failContinuation = true;
    const inclusiveOffsets: number[] = [];
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.hostname !== 'localhost') return route.abort('blockedbyclient');
      if (paginateCatalog && url.pathname === catalogPath(seed.datasetId)
        && url.searchParams.get('include')?.split(',').includes('quick_tests')) {
        const offset = Number(url.searchParams.get('offset') ?? 0);
        inclusiveOffsets.push(offset);
        if (failContinuation && offset === 1) return route.abort('failed');
        // Real served pages, not fulfilled responses. The focused UI regression
        // uses the production 500-run boundary; here three native runs exercise
        // the same continuation protocol without hundreds of model executions.
        url.searchParams.set('limit', '1');
        return route.continue({ url: url.toString() });
      }
      return route.continue();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    try {
      // No query auto-opens the wizard and no launch state is overridden.
      await page.goto(`/dashboard/develop/${seed.datasetId}?tab=experiments`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'New experiment', exact: true }).click();
      const wizard = page.getByRole('dialog', { name: 'New experiment', exact: true });
      await expect(wizard).toBeVisible();
      const startFrom = wizard.getByRole('button', { name: 'Start from experiment', exact: true });
      if (!await startFrom.isVisible()) await wizard.getByRole('button', { name: /^More settings/ }).click();
      await expect(startFrom).toBeEnabled();
      await startFrom.click();
      await expect(page.getByRole('menuitem').filter({ hasText: other.sourceName })).toHaveCount(0);
      const copied = page.waitForResponse(response => response.request().method() === 'GET'
        && new URL(response.url()).pathname === detailPath(own.sourceId));
      await page.getByRole('menuitem').filter({ hasText: own.sourceName }).click();
      expect((await copied).status()).toBe(200);
      await expect(wizard.getByText(seed.promptName, { exact: true })).toBeVisible();
      await expect(wizard.getByRole('button', { name: 'Version', exact: true })).toHaveText('v1');
      await expect(wizard.getByTestId('start-from')).toHaveAttribute('aria-busy', 'false');
      await wizard.getByRole('textbox', { name: /^Experiment name/ }).fill(childName);
      const next = wizard.getByRole('button', { name: /^Continue/ });
      await next.click();
      await expect(wizard.getByText('None of these runs use {{variables}} — nothing to map.', { exact: true })).toBeVisible();
      await next.click();
      await expect(wizard.getByText(seed.evalName, { exact: true }).first()).toBeVisible();
      await next.click();
      const recordSwitch = wizard.getByTestId('review-record-switch');
      await expect(recordSwitch).toBeChecked();
      await expect(wizard.getByText('Turn off to keep runs off the leaderboard. You can record them later.', { exact: true })).toBeVisible();
      await recordSwitch.uncheck();
      await expect(recordSwitch).not.toBeChecked();
      const runButton = wizard.getByRole('button', { name: /^Run experiment/ });
      await expect(runButton).toBeEnabled();
      const posted = page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === CREATE);
      await runButton.click();
      const response = await posted;
      expect(response.status()).toBe(200);
      const sent = response.request().postDataJSON();
      expect(sent).toMatchObject({ name: childName, dataset_id: seed.datasetId,
        record: false, start_from_experiment_id: own.sourceId });
      expect(sent.prompt_config).toHaveLength(1);
      expect(sent.prompt_config[0]).toMatchObject({ prompt_id: seed.promptId, prompt_version: seed.promptVersion });
      const childId = createdId(await response.json());
      expect(childId).not.toBe('');
      await testInfo.attach(`created-experiment-${seed.suffix}`, {
        contentType: 'application/json', body: JSON.stringify({ childId, sent }),
      });
      const child = await detail(actor, childId);
      expect(child).toMatchObject({ name: childName, record: false, start_from_experiment_id: own.sourceId });
      expect(child.runs).toHaveLength(1);
      const run = child.runs[0];
      expect(run).toMatchObject({ recorded: false, listed: false, expires_at: null,
        start_from_experiment_id: own.sourceId });
      await testInfo.attach(`created-run-${seed.suffix}`, { contentType: 'application/json',
        body: JSON.stringify({ childId, runId: run.run_id, snapshotDatasetId: child.snapshot_dataset_id }) });
      await completed(childId, seed.suffix);
      const storedPreferences = await probe.pg(`SELECT e.run_metadata, d.organization_id, d.workspace_id
        FROM model_hub_experimentstable e JOIN model_hub_dataset d ON d.id=e.dataset_id WHERE e.id=$1`, [childId]);
      expect(storedPreferences).toEqual([expect.objectContaining({ organization_id: actor.organizationId,
        workspace_id: actor.workspaceId, run_metadata: expect.objectContaining({
          _futureagi_run_write: expect.objectContaining({ recording: {
            record: false, start_from_experiment_id: own.sourceId } }),
        }) })]);
      expect((await catalog(actor, seed.datasetId)).results.map(item => item.run_id)).toEqual([own.sourceRun.run_id]);
      const inclusive = await catalog(actor, seed.datasetId, 'config,quick_tests');
      expect(inclusive.count).toBe(2);
      expect(inclusive.results.find(item => item.run_id === run.run_id)).toMatchObject({
        recorded: false, listed: false, expires_at: null, start_from_experiment_id: own.sourceId,
      });
      // Place a recorded run ahead of the Record-off child in the real catalog.
      const newerId = createdId(await call<Envelope<string>>(actor, 'POST', CREATE, {
        ...sent, name: `walk-record-newer-${seed.suffix}`, record: true,
      }));
      expect(newerId).not.toBe('');
      await completed(newerId, seed.suffix);
      const newer = await detail(actor, newerId);
      expect(newer.runs).toHaveLength(1);
      expect(newer.runs[0]).toMatchObject({ recorded: true, listed: true });
      const firstPage = (await call<Envelope<{ count: number; results: Run[]; next: number;
        has_more: boolean; scope: { complete: boolean } }>>(actor, 'GET', catalogPath(seed.datasetId),
        undefined, { include: 'config,quick_tests', limit: 1, offset: 0 })).result;
      expect(firstPage).toMatchObject({ count: 3, next: 1, has_more: true, scope: { complete: false } });
      expect(firstPage.results.map(item => item.run_id)).toEqual([newer.runs[0].run_id]);
      await testInfo.attach(`seeded-newer-run-${seed.suffix}`, { contentType: 'application/json',
        body: JSON.stringify({ experimentId: newerId, runId: newer.runs[0].run_id, firstPage }) });
      const beforeExperiment = await storedExperiment(childId);
      const beforeRun = await storedRun(run.run_id);
      expect(beforeRun).toHaveLength(1);
      expect(beforeRun[0].row.metadata._futureagi_run_write.recording).toEqual({
        recorded: false, start_from_experiment_id: own.sourceId,
      });
      const beforeEvidence = await evidence(run.run_id);
      expect(beforeEvidence).toHaveLength(ROWS);
      const experimentCount = () => probe.pg(
        'SELECT count(*)::int AS count FROM model_hub_experimentstable WHERE dataset_id=$1', [seed.datasetId]);
      const countBefore = await experimentCount();
      for (const [method, path, body] of [
        ['GET', detailPath(childId), undefined],
        ['PUT', detailPath(childId), { record: true, start_from_experiment_id: null }],
        ['POST', recordPath(childId, run.run_id), {}],
        ['GET', catalogPath(seed.datasetId), undefined],
        ['POST', CREATE, { ...sent, name: `denied-dataset-${seed.suffix}` }],
        ['POST', CREATE, { ...sent, name: `denied-source-${seed.suffix}`, dataset_id: other.seed.datasetId }],
      ] as const) {
        const denied = await scopes.send(other.actor, method, path, body);
        expect(denied.status, `${method} ${path}`).toBe(404);
        expect(JSON.stringify(denied.body)).not.toContain(childName);
      }
      expect(await experimentCount()).toEqual(countBefore);
      expect(await storedExperiment(childId)).toEqual(beforeExperiment);
      expect(await storedRun(run.run_id)).toEqual(beforeRun);
      expect(await evidence(run.run_id)).toEqual(beforeEvidence);
      expect((await catalog(other.actor, other.seed.datasetId)).results.some(item => item.run_id === run.run_id)).toBe(false);

      paginateCatalog = true;
      const ordinaryRead = page.waitForResponse(answer => {
        const url = new URL(answer.url());
        return answer.request().method() === 'GET' && url.pathname === catalogPath(seed.datasetId)
          && !url.searchParams.get('include')?.split(',').includes('quick_tests');
      });
      await page.goto(`/dashboard/develop/${seed.datasetId}?tab=experiments`, { waitUntil: 'domcontentloaded' });
      const ordinary = await ordinaryRead;
      expect(ordinary.status()).toBe(200);
      const ordinaryBody = await ordinary.json();
      expect(ordinaryBody.result.count).toBe(2);
      expect(ordinaryBody.result.results.map((item: Run) => item.run_id).sort())
        .toEqual([own.sourceRun.run_id, newer.runs[0].run_id].sort());
      await expect(page.getByTestId('leaderboard-footer')).toBeVisible();
      const readError = page.getByTestId('not-recorded-error');
      await expect(readError).toHaveText("Couldn't load runs not recorded.Retry");
      await expect(page.getByTestId('not-recorded-link')).toHaveCount(0);
      expect(inclusiveOffsets).toContain(1);
      const failedOffsets = [...inclusiveOffsets];
      inclusiveOffsets.length = 0;
      failContinuation = false;
      await readError.getByRole('button', { name: 'Retry', exact: true }).click();
      await expect(page.getByTestId('not-recorded-link')).toHaveText('1 not recorded · Show');
      await expect(readError).toHaveCount(0);
      await expect(page.getByTestId('not-recorded-loading')).toHaveCount(0);
      expect(inclusiveOffsets).toEqual([0, 1, 2]);
      await testInfo.attach(`catalog-recovery-${seed.suffix}`, { contentType: 'application/json',
        body: JSON.stringify({ failedOffsets, retryOffsets: inclusiveOffsets,
          olderRunId: run.run_id, newerRunId: newer.runs[0].run_id }) });
      await page.getByTestId('not-recorded-toggle').click();
      const popover = page.getByRole('dialog', { name: 'Runs not recorded', exact: true });
      await expect(popover.getByText('These runs stay off the leaderboard until you record them.', { exact: true })).toBeVisible();
      const row = popover.getByTestId('not-recorded-row');
      await expect(row).toHaveCount(1);
      await expect(row).toHaveAttribute('data-run-id', run.run_id);
      const recordedResponse = page.waitForResponse(answer => answer.request().method() === 'POST'
        && new URL(answer.url()).pathname === recordPath(childId, run.run_id));
      await row.getByRole('button', { name: 'Record it', exact: true }).click();
      const recorded = await recordedResponse;
      expect(recorded.status()).toBe(200);
      expect(await recorded.json()).toEqual({ status: true, result: {
        run_id: run.run_id, label: run.label, recorded: true, listed: true,
      } });
      await expect(page.getByTestId('not-recorded-link')).toHaveCount(0);
      await expect(page.getByTestId('not-recorded-error')).toHaveCount(0);
      const afterRun = await storedRun(run.run_id);
      const expectedRun = JSON.parse(JSON.stringify(beforeRun));
      expectedRun[0].row.metadata._futureagi_run_write.recording.recorded = true;
      expect(afterRun).toEqual(expectedRun);
      expect(await storedExperiment(childId)).toEqual(beforeExperiment);
      expect(await evidence(run.run_id)).toEqual(beforeEvidence);
      expect((await catalog(actor, seed.datasetId)).results.find(item => item.run_id === run.run_id))
        .toMatchObject({ recorded: true, listed: true, expires_at: null, start_from_experiment_id: own.sourceId });
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.getByTestId('leaderboard-footer')).toBeVisible();
      await expect(page.getByTestId('not-recorded-loading')).toHaveCount(0);
      await expect(page.getByTestId('not-recorded-error')).toHaveCount(0);
      await expect(page.getByTestId('not-recorded-link')).toHaveCount(0);
      const listedIdentity = page.locator(`[row-id="${run.run_id}"]`).getByTestId('run-identity');
      await expect(listedIdentity).toBeVisible();
      await expect(listedIdentity.getByText(run.label, { exact: true })).toBeVisible();
      await call(actor, 'POST', recordPath(childId, run.run_id), {});
      expect(await storedRun(run.run_id)).toEqual(afterRun);
      expect(await evidence(run.run_id)).toEqual(beforeEvidence);

      // The preference endpoint applies only to future runs, not this completed run.
      const updated = await call<Envelope<Detail>>(actor, 'PUT', detailPath(childId), {
        record: true, start_from_experiment_id: null,
      });
      expect(updated.result).toMatchObject({ record: true, start_from_experiment_id: null });
      expect(await detail(actor, childId)).toMatchObject({ record: true, start_from_experiment_id: null });
      expect(await storedRun(run.run_id)).toEqual(afterRun);
      expect(await evidence(run.run_id)).toEqual(beforeEvidence);
      expect(await experimentCount()).toEqual(countBefore);
      expect(await storedExperiment(own.sourceId)).toEqual(sourceBefore);
      expect(await storedRun(own.sourceRun.run_id)).toEqual(sourceRunBefore);
      expect(await evidence(own.sourceRun.run_id)).toEqual(sourceEvidence);
      await testInfo.attach(`record-proof-${seed.suffix}`, { contentType: 'application/json',
        body: JSON.stringify({ childId, runId: run.run_id, storedPreferences,
          beforeRun, afterRun, resultItemCount: beforeEvidence.length, countBefore }) });
    } finally {
      await context.close();
    }
  }
});
